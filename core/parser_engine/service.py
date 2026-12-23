"""解析引擎服务：负责平台注册、链接分派、搜索、媒体落盘与平台登录。

这是 astrbot_plugin_parser core/service.py 的插件内版本：
保留解析器实例化、路由匹配、parse_url、load_media、搜索和平台登录；
不含卡片渲染、消息发送、去抖和 WebUI 控制器。
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Iterable
from contextlib import AsyncExitStack, aclosing
from pathlib import Path
from stat import S_ISREG
from typing import cast

from .compat import logger
from .config import PluginConfig
from .exception import ParseException, SizeLimitException, UnsupportedLinkError
from .models import (
    LoginEvent,
    LoginStatus,
    MediaSource,
    MediaUpdate,
    ParseResult,
    Platform,
    SearchBatch,
    SearchResult,
)
from .models.login import LoginCredential
from .parsers.base import BaseParser, LoginFlow


class ParserService:
    """按启用平台实例化解析器，并把链接解析请求分派给对应平台。"""

    MEDIA_CONCURRENCY = 8

    def __init__(self, config: PluginConfig) -> None:
        self._config = config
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

    def _match_text(self, text: str) -> tuple[str, re.Match[str], str] | None:
        """按关键词长度从长到短匹配，返回关键词、匹配对象和平台名。"""
        for keyword, pattern, platform_name in self._routes:
            if keyword in text and (match := pattern.search(text)):
                return keyword, match, platform_name
        return None

    def platforms(self) -> list[str]:
        """返回当前启用且已注册的平台代码。"""
        return sorted(self._classes)

    def enabled_platforms(self) -> list[Platform]:
        """按启用顺序返回当前可用解析器的平台信息。"""
        return [parser.platform for parser in self._parsers.values()]

    def _searchable_parsers(self) -> list[BaseParser]:
        """按启用顺序返回支持搜索的解析器实例。"""
        return [
            parser for parser in self._parsers.values() if parser.supports_search
        ]

    def searchable_platforms(self) -> list[str]:
        """返回当前已启用且支持搜索的平台代码。"""
        return [
            parser.platform.name for parser in self._searchable_parsers()
        ]

    def searchable_platform_objects(self) -> list[Platform]:
        """返回当前已启用且支持搜索的平台信息。"""
        return [parser.platform for parser in self._searchable_parsers()]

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
        首个非空平台的结果，并记录尝试过的平台。单个平台失败只写日志并继续。
        """
        if not self._initialized:
            await self.initialize()

        if platform_name:
            selected = platform_name.strip().lower()
            if selected not in self.searchable_platforms():
                raise UnsupportedLinkError(
                    f"Search is unavailable for platform: {selected}"
                )
            results = await self.search(
                selected, keyword, page=page, count=count
            )
            return SearchBatch(
                results=results,
                platform=selected,
                attempted_platforms=[selected],
            )

        attempted: list[str] = []
        for parser in self._searchable_parsers():
            attempted.append(parser.platform.name)
            try:
                results = await self.search(
                    parser.platform.name,
                    keyword,
                    page=page,
                    count=count,
                )
            except Exception as exc:
                logger.warning(
                    "Platform search failed for %s: %s",
                    parser.platform.name,
                    exc,
                )
                continue
            if results:
                return SearchBatch(
                    results=results,
                    platform=parser.platform.name,
                    attempted_platforms=attempted,
                )
        return SearchBatch(attempted_platforms=attempted)

    async def search(
        self,
        platform_name: str,
        keyword: str,
        *,
        page: int = 1,
        count: int = 10,
    ) -> list[SearchResult]:
        """在指定平台搜索，校验平台已启用且支持搜索。"""
        selected = (platform_name or "").strip().lower()
        if selected not in self.searchable_platforms():
            raise UnsupportedLinkError(
                f"Search is unavailable for platform: {selected}"
            )
        parser = self._parsers.get(selected)
        if parser is None:
            raise UnsupportedLinkError(
                f"Search is unavailable for platform: {selected}"
            )
        results = await parser.search(keyword, page=page, count=count)
        return list(results)[:count]

    def search_thumbnail(self, result: SearchResult):
        """返回平台解析器按需下载封面所用的 ImageContent。"""
        parser = self._parsers.get(result.platform)
        if parser is None:
            return None
        return parser.search_thumbnail(result)

    async def load_search_thumbnail(
        self, result: SearchResult, *, timeout: float | None = None
    ) -> MediaUpdate | None:
        """加载一条搜索候选的缩略图媒体，没有封面时返回 None。"""
        source = self.search_thumbnail(result)
        if source is None:
            return None
        async with aclosing(
            self.load_media(None, sources=(source,), timeout=timeout)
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
    ) -> ParseResult:
        """解析一个链接或包含链接的文本。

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
            return await parser.parse(keyword, match)

        matched = self._match_text(text)
        if matched is None:
            raise UnsupportedLinkError(f"未匹配到支持的解析器: {text}")
        keyword, match, name = matched
        parser = self._parsers.get(name)
        if parser is None:
            reason = self._init_errors.get(name, "解析器初始化失败")
            raise ParseException(f"平台 {name} 暂时不可用：{reason}")
        return await parser.parse(keyword, match)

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
                            saved = self._config.set_cookies(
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
        self._cookie_checks[platform_name] = (
            hashlib.sha256(cookies.encode()).digest(),
            status,
        )
        return status

    async def load_media(
        self,
        result: ParseResult | None,
        *,
        sources: Iterable[MediaSource] | None = None,
        timeout: float | None = None,
    ) -> AsyncIterator[MediaUpdate]:
        """并发加载媒体源，每完成一个就产出一个结果。

        Args:
            result: parse_url 返回的解析结果；只传 sources 时可为 None。
            sources: 只加载指定的媒体源；默认加载结果里的全部媒体源。
            timeout: 单个媒体源开始加载后的限时（秒）。
        """

        async def load(source: MediaSource) -> MediaUpdate:
            try:
                async with self._media_slots, asyncio.timeout(timeout):
                    path: Path = await source.get_path()
                    info = path.stat()
                    if not S_ISREG(info.st_mode):
                        raise FileNotFoundError(path)
                    if info.st_size > self._config.max_size:
                        raise SizeLimitException
            except Exception as error:
                return MediaUpdate(source, error=error)
            return MediaUpdate(source, path=path, size_bytes=info.st_size)

        if sources is not None:
            selected = sources
        elif result is not None:
            selected = result.iter_media_sources()
        else:
            raise ValueError("load_media requires a parse result or media sources")
        origins = dict.fromkeys(source.origin for source in selected)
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


__all__ = ["ParserService"]
