"""解析引擎服务：负责平台注册、链接分派、搜索、媒体落盘与平台登录。

这是 astrbot_plugin_parser v2.4.2（74b7265）core/service.py 的插件内版本：
保留解析器实例化、路由匹配、parse_url、Post 解析、搜索和平台登录；
不含卡片发送、去抖、被动消息解析和 WebUI 控制器。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import re
from collections.abc import AsyncGenerator, Awaitable, Iterable
from contextlib import AsyncExitStack, aclosing
from dataclasses import dataclass, field, replace
from functools import partial
from typing import cast

from .cache import (
    CommentPageKey,
    Page,
    PagePosition,
    ParserCache,
    PostKey,
    SearchPageKey,
)
from .compat import logger
from .config import PluginConfig
from .exception import (
    LoginRequiredError,
    ParseException,
    SizeLimitException,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from .models import (
    Author,
    Comment,
    CommentThread,
    LoginEvent,
    LoginStatus,
    MediaSource,
    MediaUpdate,
    Platform,
    Post,
)
from .models.login import LoginCredential
from .parsers.base import BaseParser, LoginFlow


@dataclass(frozen=True, slots=True)
class SearchBatch:
    """一次搜索的结果、命中的平台和依次尝试过的平台代码。"""

    results: list[Post] = field(default_factory=list)
    platform: str = ""
    attempted_platforms: list[str] = field(default_factory=list)


class ParserService:
    """按启用平台实例化解析器，并把链接解析请求分派给对应平台。"""

    MEDIA_CONCURRENCY = 8

    def __init__(self, config: PluginConfig) -> None:
        self._config = config
        self._cache = ParserCache()
        self._parsers: dict[str, BaseParser] = {}
        self._classes: dict[str, type[BaseParser]] = {}
        self._routes: list[tuple[str, re.Pattern[str], str]] = []
        self._init_errors: dict[str, str] = {}
        self._media_slots = asyncio.Semaphore(self.MEDIA_CONCURRENCY)
        self._media_tasks: set[asyncio.Task[MediaUpdate]] = set()
        self._login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        self._active_logins: dict[
            str, AsyncGenerator[LoginEvent | LoginCredential, None]
        ] = {}
        self._login_tasks: set[
            asyncio.Future[LoginEvent | LoginCredential | None]
        ] = set()
        self._cookie_checks: dict[str, tuple[bytes, str]] = {}
        self._instances: dict[str, BaseParser] = {}
        self._resources: AsyncExitStack | None = None
        self._initialized = False

    async def initialize(self) -> None:
        """导入所有解析器并实例化启用的平台（幂等）。"""
        if self._initialized:
            return
        # 导入 parsers 包会触发各平台类的注册。
        importlib.import_module(f"{__package__}.parsers")

        if self._resources is None:
            self._resources = AsyncExitStack()
        self._init_errors = {}
        enabled = set(self._config.parser.enabled_platforms())
        for cls in BaseParser.get_all_subclass():
            name = cls.platform.name
            if name not in enabled:
                continue
            try:
                parser = cls(self._config)
            except Exception as exc:  # 单个平台失败不影响其他平台
                self._init_errors[name] = f"{type(exc).__name__}: {exc}"
                logger.exception("[parser] 平台 %s 初始化失败", name)
                continue
            self._instances[name] = parser
            self._resources.push_async_callback(parser.close_session)

        self._refresh_parser_routes()
        self._cache = ParserCache()
        self._initialized = True

        failed = sorted(self._init_errors)
        if failed:
            logger.warning(
                "[parser] 以下平台初始化失败，对应链接会返回可读错误：%s",
                ", ".join(failed),
            )

    def _refresh_parser_routes(self) -> None:
        """按当前平台启停状态刷新路由、平台类和登录入口。"""
        enabled = self._config.parser.enabled_platforms()
        enabled_set = set(enabled)
        self._parsers = {
            name: self._instances[name]
            for name in enabled
            if name in self._instances
        }
        classes: dict[str, type[BaseParser]] = {}
        routes: dict[str, tuple[re.Pattern[str], str]] = {}
        login_flows: dict[str, tuple[Platform, LoginFlow]] = {}
        for cls in BaseParser.get_all_subclass():
            name = cls.platform.name
            if name not in enabled_set:
                continue
            # 初始化失败的平台仍保留类信息，parse_url 会返回可读错误。
            classes[name] = cls
            parser = self._parsers.get(name)
            if parser is None:
                continue
            if parser.login_flow is not None:
                login_flows[name] = self._login_flows.get(name) or (
                    parser.platform,
                    parser.login_flow,
                )
            # 后注册的平台保留共享关键词的优先权（例如 metube 与 youtube）。
            for keyword, pattern in cls._key_patterns:
                routes[keyword] = (pattern, name)
        self._classes = classes
        self._routes = [
            (keyword, pattern, name)
            for keyword, (pattern, name) in sorted(
                routes.items(), key=lambda item: -len(item[0])
            )
        ]
        self._login_flows = login_flows

    def set_platform_enabled(
        self, parser_type: type[BaseParser], enabled: bool
    ) -> None:
        """切换平台启停并立即刷新路由、搜索和登录入口。"""
        resources = self._resources
        if resources is None:
            raise RuntimeError("Parser service is unavailable")

        name = parser_type.platform.name
        item = getattr(self._config.parser, name)
        if enabled and name not in self._instances:
            parser = parser_type(self._config)
            resources.push_async_callback(parser.close_session)
            self._instances[name] = parser
            self._init_errors.pop(name, None)

        previous = item.enable
        if previous is not enabled:
            item.enable = enabled
            try:
                self._config.save_config()
                self._config.notify_platform_enabled(name, enabled)
            except Exception:
                item.enable = previous
                raise
        self._cache.invalidate_platform(name)
        # Retain the instance so work already using its session can finish.
        self._refresh_parser_routes()

    async def terminate(self) -> None:
        """取消进行中的媒体下载和登录，并关闭所有解析器会话。"""
        self._initialized = False
        resources, self._resources = self._resources, None
        self._login_flows.clear()
        tasks = [*self._media_tasks, *self._login_tasks]
        for task in tasks:
            task.cancel()
        await self._cache.aclose()
        pending = cast("tuple[Awaitable[object], ...]", tasks)
        await asyncio.gather(*pending, return_exceptions=True)
        if self._active_logins:
            await asyncio.gather(
                *(
                    updates.aclose()
                    for updates in list(self._active_logins.values())
                ),
                return_exceptions=True,
            )
        self._active_logins.clear()
        self._routes.clear()
        self._classes.clear()
        self._init_errors.clear()
        self._cookie_checks.clear()
        self._parsers.clear()
        self._instances.clear()
        if resources is not None:
            await resources.aclose()

    def set_platform_cookies(
        self, platform_name: str, cookies: str, *, expected: str | None = None
    ) -> bool:
        """Save credentials and invalidate results from the previous credentials.

        Args:
            platform_name: Platform whose credentials are being replaced.
            cookies: Complete cookie text to save.
            expected: Previous cookie text required for a conditional update.

        Returns:
            Whether the replacement was saved.
        """
        saved = self._config.set_cookies(platform_name, cookies, expected=expected)
        if saved:
            self._cache.invalidate_platform(platform_name)
        return saved

    def _cache_scope(self, platform_name: str) -> str:
        """按当前 Cookie 区分缓存，凭据更换后不再复用旧结果。"""
        item = getattr(self._config.parser, platform_name, None)
        cookies = getattr(item, "cookies", None) or ""
        return hashlib.sha256(cookies.encode("utf-8", "surrogatepass")).hexdigest()

    def _match_text(self, text: str) -> tuple[str, re.Match[str], str] | None:
        """按关键词长度从长到短匹配，返回关键词、匹配对象和平台名。"""
        for keyword, pattern, platform_name in self._routes:
            if keyword in text and (match := pattern.search(text)):
                return keyword, match, platform_name
        return None

    async def _parse_match(
        self, parser: BaseParser, keyword: str, match: re.Match[str]
    ) -> Post:
        """把同一来源的解析结果按当前配置和凭据缓存起来。"""
        platform = parser.platform.name
        collection = self._config.collection
        # 同一链接的查询参数也可能改变结果，按完整匹配文本区分来源。
        source_id = hashlib.sha256(
            match.string.encode("utf-8", "surrogatepass")
        ).hexdigest()
        key = PostKey(
            platform=platform,
            access_scope=self._cache_scope(platform),
            content_type=keyword,
            source_id=source_id,
            variant=f"{collection.max_comments}:{collection.fetch_comment_replies}",
        )
        return await self._cache.get_post(
            key, load=partial(parser.parse, keyword, match)
        )

    def platforms(self) -> list[str]:
        """返回当前可用（已启用且已注册）的平台代码。"""
        return sorted(self._classes)

    def get_parser(self, platform_name: str) -> BaseParser | None:
        """按平台代码返回已启用的解析器实例。"""
        return self._parsers.get(platform_name)

    def enabled_platforms(self) -> list[Platform]:
        """按启用顺序返回当前可用解析器的平台信息。"""
        return [parser.platform for parser in self._parsers.values()]

    def _searchable_parsers(self) -> list[BaseParser]:
        """按启用顺序返回支持搜索的解析器实例。"""
        return [
            parser for parser in self._parsers.values() if parser.supports_search
        ]

    def searchable_platforms(self) -> list[Platform]:
        """返回当前已启用且支持搜索的平台信息。"""
        return [parser.platform for parser in self._searchable_parsers()]

    def searchable_platform_objects(self) -> list[Platform]:
        """返回当前已启用且支持搜索的平台信息（插件页面使用的别名）。"""
        return self.searchable_platforms()

    def search_platform_choices(self) -> list[tuple[str, str]]:
        """返回可搜索平台的 (代码, 显示名) 列表，供插件提示使用。"""
        return [
            (parser.platform.name, parser.platform.display_name)
            for parser in self._searchable_parsers()
        ]

    def platform_display_name(self, platform_name: str) -> str:
        """返回平台显示名；未知平台原样返回代码。"""
        parser = self._parsers.get(platform_name)
        if parser is None:
            return platform_name
        return parser.platform.display_name

    def resolve_search_platform(self, value: str) -> str | None:
        """把平台代码或显示名解析为可搜索平台代码，找不到返回 None。"""
        if not isinstance(value, str):
            return None
        key = value.strip().casefold()
        if not key:
            return None
        for name, display_name in self.search_platform_choices():
            if key == name.casefold() or key == display_name.casefold():
                return name
        return None

    async def search_batch(
        self,
        keyword: str,
        *,
        platform_name: str = "",
        page: int = 1,
        count: int = 10,
    ) -> SearchBatch:
        """在一个或逐个可搜索平台中查找候选。

        指定 platform_name 时只搜索该平台；省略时按启用顺序逐个尝试，返回
        首个非空平台的结果，并记录尝试过的平台。单个平台失败后继续，若没有
        任何候选且遇到登录或验证限制，则把首个限制交给调用方处理。
        """
        if not self._initialized:
            await self.initialize()

        available = self.searchable_platforms()
        if platform_name:
            selected = platform_name.strip().lower()
            if selected not in {platform.name for platform in available}:
                raise UnsupportedLinkError(
                    f"Search is unavailable for platform: {selected}"
                )
            results = await self.search(
                selected, keyword, page=page, count=count
            )
            return SearchBatch(
                results=list(results),
                platform=selected,
                attempted_platforms=[selected],
            )

        attempted: list[str] = []
        access_error: LoginRequiredError | VerificationRequiredError | None = None
        for platform in available:
            attempted.append(platform.name)
            try:
                results = await self.search(
                    platform.name,
                    keyword,
                    page=page,
                    count=count,
                )
            except Exception as exc:
                if isinstance(exc, (LoginRequiredError, VerificationRequiredError)):
                    access_error = access_error or exc
                logger.warning(
                    "Platform search failed for %s (%s)",
                    platform.name,
                    type(exc).__name__,
                )
                continue
            if results:
                return SearchBatch(
                    results=list(results),
                    platform=platform.name,
                    attempted_platforms=attempted,
                )
        if access_error is not None:
            raise access_error
        return SearchBatch(attempted_platforms=attempted)

    async def search_with_fallback(
        self,
        keyword: str,
        *,
        platform_name: str = "",
        page: int = 1,
        count: int = 10,
    ) -> list[Post]:
        """搜索一个平台，或按顺序回退到第一个有结果的平台。"""
        batch = await self.search_batch(
            keyword, platform_name=platform_name, page=page, count=count
        )
        return list(batch.results)

    async def search(
        self,
        platform_name: str,
        keyword: str,
        *,
        page: int = 1,
        count: int = 10,
    ) -> list[Post]:
        """在指定平台搜索，校验平台已启用且支持搜索。"""
        selected = (platform_name or "").strip().lower()
        parser = self._parsers.get(selected)
        if parser is None or not parser.supports_search:
            raise UnsupportedLinkError(
                f"Search is unavailable for platform: {selected}"
            )
        key = SearchPageKey(
            platform=platform_name,
            access_scope=self._cache_scope(platform_name),
            keyword=keyword,
            position=page,
            page_size=count,
        )

        async def load() -> Page[Post]:
            return Page(tuple(await parser.search(keyword, page=page, count=count)))

        # 列表式搜索在平台出错后也可能返回空列表，不能把空结果当缓存命中。
        result = await self._cache.get_search_page(key, load=load, cache_empty=False)
        return list(result.items)

    def search_thumbnail(self, result: Post) -> MediaSource | None:
        """返回搜索候选封面使用的媒体源，没有封面时返回 None。"""
        cover = getattr(result, "cover", None)
        if cover is None:
            return None
        source = getattr(cover, "source", None)
        return source if isinstance(source, MediaSource) else None

    async def load_search_thumbnail(
        self, result: Post, *, timeout: float | None = None
    ) -> MediaUpdate | None:
        """加载一条搜索候选的缩略图媒体，没有封面时返回 None。"""
        source = self.search_thumbnail(result)
        if source is None:
            return None
        async with aclosing(
            self.load_media(sources=(source,), timeout=timeout)
        ) as updates:
            return await anext(updates)

    async def match_platform(self, text: str) -> str:
        """返回文本匹配到的平台代码；没有匹配时返回空字符串。"""
        if not isinstance(text, str):
            return ""
        if not self._initialized:
            await self.initialize()
        matched = self._match_text(text)
        return matched[2] if matched else ""

    async def disabled_platform_name(self, text: str) -> str:
        """返回链接所属的已关闭平台显示名；未命中已关闭平台时返回空字符串。"""
        if not isinstance(text, str):
            return ""
        if not self._initialized:
            await self.initialize()
        if self._match_text(text):
            return ""
        for cls in BaseParser.get_all_subclass():
            name = cls.platform.name
            if name in self._classes or name in self._parsers:
                continue
            for keyword, pattern in cls._key_patterns:
                if keyword in text and pattern.search(text):
                    return cls.platform.display_name
        return ""

    async def parse_url(
        self, text: str, *, platform_name: str | None = None
    ) -> Post:
        """解析一个链接或包含链接的文本，返回新的 Post 模型。

        Args:
            text: 链接或包含链接的文本。
            platform_name: 指定平台代码时只在该平台内匹配。

        Raises:
            UnsupportedLinkError: 没有可用解析器匹配，或指定平台未启用。
            ParseException: 平台解析失败或解析器初始化失败。
        """
        if not self._initialized:
            await self.initialize()

        if platform_name is not None:
            name = platform_name.strip().lower()
            if name not in set(self._config.parser.enabled_platforms()):
                raise UnsupportedLinkError(f"平台未启用或不存在: {name}")
            cls = self._classes.get(name)
            if cls is None:
                raise UnsupportedLinkError(f"平台解析器未注册: {name}")
            parser = self._parsers.get(name)
            if parser is None:
                reason = self._init_errors.get(name, "解析器初始化失败")
                raise ParseException(f"平台 {name} 暂时不可用：{reason}")
            try:
                keyword, match = cls.search_url(text)
            except ParseException as exc:
                raise UnsupportedLinkError(str(exc)) from exc
            return await self._parse_match(parser, keyword, match)

        matched = self._match_text(text)
        if matched is None:
            raise UnsupportedLinkError(f"未匹配到支持的解析器: {text}")
        keyword, match, name = matched
        parser = self._parsers.get(name)
        if parser is None:
            reason = self._init_errors.get(name, "解析器初始化失败")
            raise ParseException(f"平台 {name} 暂时不可用：{reason}")
        return await self._parse_match(parser, keyword, match)

    async def parse_search_result(self, candidate: Post) -> Post:
        """解析选中的搜索候选，并用搜索结果的元数据补全缺失字段。"""
        if not candidate.url:
            raise UnsupportedLinkError("Search result has no URL")
        post = await self.parse_url(
            candidate.url, platform_name=candidate.platform.name
        )
        author = post.author or candidate.author
        if post.author is not None and candidate.author is not None:
            detail_author, search_author = post.author, candidate.author
            same_author = (
                detail_author.source_id == search_author.source_id
                if detail_author.source_id and search_author.source_id
                else not (detail_author.name and search_author.name)
                or detail_author.name == search_author.name
            )
            if same_author:
                author = Author(
                    name=detail_author.name or search_author.name,
                    avatar=detail_author.avatar or search_author.avatar,
                    description=detail_author.description or search_author.description,
                    source_id=detail_author.source_id or search_author.source_id,
                    profile_url=detail_author.profile_url or search_author.profile_url,
                )
        return replace(
            post,
            source_id=post.source_id or candidate.source_id,
            title=post.title or candidate.title,
            author=author,
            url=post.url or candidate.url,
            timestamp=post.timestamp
            if post.timestamp is not None
            else candidate.timestamp,
            updated_at=post.updated_at
            if post.updated_at is not None
            else candidate.updated_at,
            tags=post.tags or candidate.tags,
            contents=post.contents if post.contents is not None else candidate.contents,
            cover=post.cover or candidate.cover,
            summary=post.summary or candidate.summary,
            duration=post.duration if post.duration is not None else candidate.duration,
            view_count=post.view_count
            if post.view_count is not None
            else candidate.view_count,
            comment_count=post.comment_count
            if post.comment_count is not None
            else candidate.comment_count,
            like_count=post.like_count
            if post.like_count is not None
            else candidate.like_count,
            favorite_count=post.favorite_count
            if post.favorite_count is not None
            else candidate.favorite_count,
            share_count=post.share_count
            if post.share_count is not None
            else candidate.share_count,
            approximate_counts=post.approximate_counts or candidate.approximate_counts,
            extra=candidate.extra | post.extra,
        )

    async def get_comment_page(
        self, platform_name: str, thread: CommentThread, position: PagePosition | None
    ) -> Page[Comment]:
        """Load one page for a comment thread from a parsed post.

        Args:
            platform_name: Enabled parser that advertised the thread.
            thread: Platform comment resource.
            position: Continuation position, or None for the first page.

        Returns:
            The complete available page in platform order.

        Raises:
            UnsupportedLinkError: The parser or comment collection is disabled.
        """
        parser = self.get_parser(platform_name)
        if parser is None or self._config.collection.max_comments <= 0:
            raise UnsupportedLinkError("Comment collection is unavailable")
        key = CommentPageKey(
            platform=platform_name,
            access_scope=self._cache_scope(platform_name),
            resource_id=thread.source_id,
            resource_type=thread.kind,
            position=position,
            page_size=self._config.collection.max_comments,
        )

        async def load() -> Page[Comment]:
            page = await parser.get_comment_page(thread, position)
            if position is not None and page.next_position == position:
                raise ParseException("Comment pagination did not advance")
            return page

        return await self._cache.get_comment_page(key, load=load)

    def find_login_platforms(self, query: str = "") -> list[Platform]:
        """查找已启用并支持登录的平台，精确匹配优先。"""
        query = query.strip().casefold()
        if not query:
            return [platform for platform, _ in self._login_flows.values()]

        exact_matches = []
        partial_matches = []
        for platform, _ in self._login_flows.values():
            names = (platform.name.casefold(), platform.display_name.casefold())
            if query in names:
                exact_matches.append(platform)
            elif any(query in name for name in names):
                partial_matches.append(platform)
        return exact_matches or partial_matches

    async def login(self, platform_name: str) -> AsyncGenerator[LoginEvent, None]:
        """流式返回指定平台的登录事件（二维码和状态更新）。"""
        entry = self._login_flows.get(platform_name)
        if entry is None:
            raise ValueError(f"Unsupported login platform: {platform_name}")

        _, login_flow = entry
        if platform_name in self._active_logins:
            yield LoginEvent(LoginStatus.BUSY)
            return
        previous_cookies = self._config.get_cookies(platform_name)
        updates = login_flow()
        self._active_logins[platform_name] = updates
        try:
            async with aclosing(updates):
                while self._login_flows.get(platform_name) is entry:
                    pending = asyncio.ensure_future(anext(updates, None))
                    self._login_tasks.add(pending)
                    try:
                        update = await pending
                    finally:
                        self._login_tasks.discard(pending)
                    if (
                        update is None
                        or self._login_flows.get(platform_name) is not entry
                    ):
                        return
                    if isinstance(update, LoginCredential):
                        try:
                            saved = self.set_platform_cookies(
                                platform_name, update.cookies, expected=previous_cookies
                            )
                        except OSError as exc:
                            logger.warning(
                                "Could not save %s login (%s)",
                                platform_name,
                                type(exc).__name__,
                            )
                            saved = False
                        if saved:
                            self._cookie_checks[platform_name] = (
                                hashlib.sha256(update.cookies.encode()).digest(),
                                "valid",
                            )
                        yield LoginEvent(
                            LoginStatus.SUCCESS if saved else LoginStatus.SAVE_FAILED
                        )
                        return
                    yield update
        finally:
            self._active_logins.pop(platform_name, None)

    def credential_status(self, platform_name: str) -> str | None:
        """返回平台本地凭据状态；没有 Cookie 配置项时返回 None。"""
        item = getattr(self._config.parser, platform_name)
        if "cookies" not in item.raw_data() and platform_name not in self._login_flows:
            return None
        cookies = self._config.get_cookies(platform_name)
        if not cookies.strip():
            return "missing"
        fingerprint, status = self._cookie_checks.get(
            platform_name, (b"", "unverified")
        )
        if fingerprint == hashlib.sha256(cookies.encode()).digest():
            return status
        return "unverified"

    def can_check_login(self, platform_name: str) -> bool:
        """返回已启用解析器是否支持检测凭据。"""
        parser = self._parsers.get(platform_name)
        return parser is not None and parser.check_login is not None

    async def check_login(self, platform_name: str) -> str:
        """检测平台 Cookie 是否有效，并把结果缓存到当前 Cookie 值。"""
        parser = self._parsers.get(platform_name)
        if parser is None or parser.check_login is None:
            return "unavailable"
        check = parser.check_login
        cookies = self._config.get_cookies(platform_name)
        if not cookies.strip():
            return "missing"
        try:
            valid = await asyncio.wait_for(check(cookies), timeout=15)
        except Exception as exc:
            logger.warning(
                "Could not check %s login (%s)", platform_name, type(exc).__name__
            )
            return "unavailable"
        if cookies != self._config.get_cookies(
            platform_name
        ) or not self.can_check_login(platform_name):
            return self.credential_status(platform_name) or "unavailable"
        if valid is None:
            return "unavailable"
        status = "valid" if valid else "invalid"
        if not valid:
            self._cache.invalidate_platform(platform_name)
        self._cookie_checks[platform_name] = (
            hashlib.sha256(cookies.encode()).digest(),
            status,
        )
        return status

    async def load_media(
        self,
        *,
        sources: Iterable[MediaSource],
        timeout: float | None = None,
    ) -> AsyncGenerator[MediaUpdate, None]:
        """并发加载媒体源，每完成一个就产出一个结果。

        Args:
            sources: 要加载的媒体源，按原始来源对象去重。
            timeout: 单个媒体源开始加载后的限时（秒）。
        """

        async def load(source: MediaSource) -> MediaUpdate:
            try:
                async with self._media_slots, asyncio.timeout(timeout):
                    path = await source.get_path()
                    if (
                        source.size_bytes is not None
                        and source.size_bytes > self._config.max_size
                    ):
                        raise SizeLimitException
            except Exception as error:
                return MediaUpdate(source, error=error)
            return MediaUpdate(
                source, path=path, size_bytes=source.size_bytes, format=source.format
            )

        origins = dict.fromkeys(source.origin for source in sources)
        if not origins:
            return
        tasks = [asyncio.create_task(load(source)) for source in origins]
        self._media_tasks.update(tasks)
        try:
            for completed in asyncio.as_completed(tasks):
                yield await completed
        finally:
            for task in tasks:
                if not task.done():
                    task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._media_tasks.difference_update(tasks)


__all__ = ["ParserService", "SearchBatch"]
