"""为插件页面提供解析、媒体预览和平台登录接口。

这是 astrbot_plugin_parser core/web_controller.py 的插件内版本：
去掉 AstrBot 的请求、鉴权和文件令牌服务，改为由 main.py 适配为
FastAPI 响应；页面使用插件自己的预览令牌，令牌只指向解析引擎
临时目录内的文件。
"""

from __future__ import annotations

import asyncio
import base64
import json
import tomllib
from collections import OrderedDict
from collections.abc import AsyncGenerator, Hashable, Iterable
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from math import isfinite
from mimetypes import guess_type
from pathlib import Path
from time import monotonic, time
from typing import Any
from uuid import uuid4

from .errors import ParserWebError
from .parser_engine.cache import PagePosition
from .parser_serialize import serialize_post
from .parser_engine.config import PluginConfig
from .parser_engine.exception import (
    ContentUnavailableError,
    DownloadLimitException,
    LoginRequiredError,
    ParseException,
    UnsupportedLinkError,
    VerificationRequiredError,
)
from .parser_engine.models import (
    AudioContent,
    Comment,
    CommentThread,
    FileContent,
    ImageContent,
    LivePhotoContent,
    LiveRoomContent,
    LoginStatus,
    MarkdownContent,
    MediaContent,
    MediaSource,
    Platform,
    PollContent,
    Post,
    PostReferenceContent,
    StickerContent,
    TextContent,
    VideoContent,
)
from .parser_engine.parsers.base import BaseParser
from .parser_engine.platform_defaults import LOGIN_TYPES
from .parser_engine.service import ParserService
from .parser_engine.utils.counts import interaction_count_labels
from .parser_engine.utils.gallery import iter_content_items
from .parser_engine.utils.markdown import render_markdown
from .parser_engine.utils.media_files import detect_image_mime_type
from .parser_engine.utils.time import get_friendly_time

_PARSE_JOB_TIMEOUT = 180
_SEARCH_THUMBNAIL_TIMEOUT = 5
_MAX_SEARCH_CANDIDATES = 768
_MAX_PREVIEW_FILES = 512

_MEDIA_TYPES = {
    AudioContent: "audio",
    LivePhotoContent: "video",
    FileContent: "file",
    ImageContent: "image",
    VideoContent: "video",
}
_PREVIEW_KINDS = {"image", "audio", "video"}


def _read_image_header(path: Path) -> bytes:
    """读取文件头用于识别图片 MIME；同步函数，由工作线程调用。"""
    with path.open("rb") as handle:
        return handle.read(64)


@dataclass(slots=True)
class WebAsset:
    """记录多个展示项共用的媒体文件状态。"""

    source: MediaSource
    status: str = "pending"
    path: Path | None = None
    error: str | None = None
    size_bytes: int | None = None

    @property
    def name(self) -> str | None:
        """返回附件建议使用的文件名。"""
        return self.source.download_filename or (
            self.path.name if self.path is not None else None
        )


@dataclass(slots=True)
class WebItem:
    """描述页面结果中的一个展示位置。"""

    kind: str
    fields: dict[str, object] = field(default_factory=dict)
    cover: int | None = None
    asset: WebAsset | None = None
    preview_url: str | None = None
    preview_failed: bool = False

    @classmethod
    def from_content(
        cls,
        content: TextContent
        | MarkdownContent
        | LiveRoomContent
        | MediaContent,
        *,
        cover: int | None = None,
        keyframe: int | None = None,
    ) -> "WebItem":
        """把解析出的内容组件转成页面展示项。"""
        if isinstance(content, TextContent):
            if content.markdown:
                return cls(
                    "markdown",
                    {
                        "text": content.text,
                        "html": "".join(render_markdown(content.markdown)),
                    },
                )
            return cls("text", {"text": content.text})
        if isinstance(content, MarkdownContent):
            return cls(
                "markdown",
                {"text": content.text, "html": "".join(render_markdown(content.text))},
            )
        if isinstance(content, LiveRoomContent):
            return cls(
                "live_room",
                {
                    "live_status": content.status,
                    "viewer_count": content.viewer_count,
                    "viewer_label": content.viewer_label,
                    "categories": content.categories,
                    "tags": content.tags,
                    "keyframe": keyframe,
                },
                cover=cover,
            )

        fields: dict[str, object] = {}
        if (
            isinstance(content, (ImageContent, VideoContent))
            and content.dimensions is not None
        ):
            fields["width"], fields["height"] = content.dimensions
        if isinstance(content, ImageContent):
            fields["alt"] = content.alt
        if isinstance(content, (AudioContent, VideoContent)):
            fields["title"] = content.title
        if isinstance(content, (AudioContent, LivePhotoContent, VideoContent)):
            duration = content.duration
            if duration > 0 and isfinite(duration):
                fields["duration"] = duration
        if isinstance(content, (AudioContent, FileContent, ImageContent, VideoContent)):
            fields["description"] = content.description
        if isinstance(content, AudioContent) and content.transcript:
            fields["transcript"] = content.transcript
        if isinstance(content, VideoContent):
            if content.description_markdown:
                fields["description_html"] = "".join(
                    render_markdown(content.description_markdown)
                )
            if content.chapters:
                fields["chapters"] = [asdict(chapter) for chapter in content.chapters]
            if content.subtitle_tracks:
                fields["subtitle_tracks"] = [
                    {
                        "language": track.language,
                        "format": track.format,
                        "url": track.source.url or None,
                        "automatic": track.automatic,
                        "name": track.name,
                    }
                    for track in content.subtitle_tracks
                ]
            fields["ai_summary"] = content.ai_summary
            if content.view_count is not None:
                fields["view_count"] = content.view_count
        return cls(_MEDIA_TYPES.get(type(content), "file"), fields, cover=cover)

    @property
    def preview_status(self) -> str:
        """返回浏览器预览状态。"""
        if self.asset is None or self.kind not in _PREVIEW_KINDS:
            return "unavailable"
        if self.asset.status != "ready":
            return self.asset.status
        if self.preview_failed:
            return "failed"
        return "ready" if self.preview_url else "unavailable"

    def to_payload(self) -> dict[str, Any]:
        """把展示字段和当前文件状态合并成页面接口使用的字典。"""
        asset = self.asset
        ready = asset is not None and asset.status == "ready"
        return {
            "kind": self.kind,
            "text": None,
            "alt": None,
            "status": asset.status if asset is not None else "ready",
            "preview_status": self.preview_status,
            "name": asset.name if asset is not None else None,
            "url": self.preview_url if ready else None,
            "cover": self.cover,
            "error": asset.error if asset is not None else None,
            "title": None,
            "duration": None,
            "width": None,
            "height": None,
            "format": asset.source.format
            if asset is not None and ready
            else None,
            "size_bytes": asset.size_bytes if asset is not None else None,
            **self.fields,
        }


@dataclass(slots=True)
class CommentFeed:
    """一次解析任务中某个评论续页游标的进度。"""

    platform: str
    thread: CommentThread
    position: PagePosition | None = None
    positions: set[PagePosition] = field(default_factory=set)
    seen: set[str] = field(default_factory=set)
    batches: set[frozenset[Hashable]] = field(default_factory=set)
    previous: tuple[str, dict[str, Any]] | None = None


@dataclass(slots=True)
class ParseJob:
    """一次页面解析任务的状态和结果。"""

    status: str = "parsing"
    result: dict[str, Any] | None = None
    error: str | None = None
    items: list[WebItem] = field(default_factory=list)
    assets: dict[MediaSource, WebAsset] = field(default_factory=dict)
    items_by_source: dict[MediaSource, list[WebItem]] = field(default_factory=dict)
    sticker_indexes: dict[MediaSource, int] = field(default_factory=dict)
    comment_cursors: dict[str, CommentFeed] = field(default_factory=dict)
    comment_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    task: asyncio.Task[None] | None = None
    expires: float = 0

    def add_item(self, item: WebItem, source: MediaSource | None = None) -> int:
        """追加展示项，并在已有同源预览时直接复用令牌。"""
        index = len(self.items)
        self.items.append(item)
        if source is not None:
            if (asset := self.assets.get(source)) is None:
                asset = self.assets[source] = WebAsset(source)
            item.asset = asset
            siblings = self.items_by_source.setdefault(source, [])
            if asset.status == "ready":
                item.preview_url = next(
                    (
                        sibling.preview_url
                        for sibling in siblings
                        if sibling.kind == item.kind and sibling.preview_url
                    ),
                    None,
                )
            siblings.append(item)
        return index

    def add_image(self, image: ImageContent | MediaSource | None) -> int | None:
        """追加图片展示项并返回下标。"""
        if isinstance(image, ImageContent):
            return self.add_item(WebItem.from_content(image), image.source)
        return self.add_item(WebItem("image"), image) if image is not None else None

    def add_content_media(self, content: MediaContent) -> int:
        """追加媒体项，并为视频或音频补上封面。"""
        cover = None
        if isinstance(content, (VideoContent, AudioContent)):
            cover = self.add_image(content.cover)
        elif isinstance(content, LivePhotoContent):
            cover = self.add_image(content.preview)
        return self.add_item(WebItem.from_content(content, cover=cover), content.source)


@dataclass(frozen=True, slots=True)
class SearchEntry:
    """缓存一条可供预览和继续解析的搜索候选。"""

    post: Post
    expires: float


@dataclass(frozen=True, slots=True)
class PreviewFile:
    """预览令牌指向的临时文件、MIME 和过期时间。"""

    path: Path
    mime: str
    expires: float


class ParserWebController:
    """把解析引擎的能力整理成插件页面使用的数据接口。"""

    PREVIEW_ROUTE_PREFIX = "/api/plugin/video-insight/files/"

    def __init__(
        self,
        config: PluginConfig,
        service: ParserService,
        *,
        logger: Any,
        preview_url_prefix: str = PREVIEW_ROUTE_PREFIX,
    ) -> None:
        self.config = config
        self.service = service
        self.logger = logger
        self.jobs: dict[str, ParseJob] = {}
        self._search_candidates: OrderedDict[str, SearchEntry] = OrderedDict()
        self._preview_files: OrderedDict[str, PreviewFile] = OrderedDict()
        self._login_verifications: dict[str, Any] = {}
        self.preview_url_prefix = preview_url_prefix.rstrip("/") + "/"

    async def close(self) -> None:
        """取消尚未完成的解析任务并清空内存状态。"""
        tasks = [
            job.task for job in self.jobs.values() if job.task and not job.task.done()
        ]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.jobs.clear()
        self._search_candidates.clear()
        self._preview_files.clear()
        for verification in self._login_verifications.values():
            verification.cancel()
        self._login_verifications.clear()

    def platforms(self, include_disabled: bool = False) -> list[dict[str, Any]]:
        """列出已启用平台；管理模式下返回包含禁用平台的完整目录。"""
        platforms = self.service.enabled_platforms()
        enabled_names = {platform.name for platform in platforms}
        if include_disabled:
            catalog = {
                parser.platform.name: parser.platform
                for parser in BaseParser.get_all_subclass()
            }
            order = dict.fromkeys((*self.config.parser.platforms(), *catalog))
            platforms = [catalog[name] for name in order if name in catalog]
        return [
            self._platform_payload(
                platform, platform.name in enabled_names, include_disabled
            )
            for platform in platforms
        ]

    def _platform_payload(
        self, platform: Platform, enabled: bool, managed: bool
    ) -> dict[str, Any]:
        """整理单个平台的登录、搜索和凭据状态。"""
        name = platform.name
        configured = name in self.config.parser.platforms()
        item = getattr(self.config.parser, name) if configured else None
        searchable_names = {
            item.name for item in self.service.searchable_platforms()
        }
        payload: dict[str, Any] = {
            **asdict(platform),
            "can_login": any(
                item.name == name for item in self.service.find_login_platforms()
            ),
            "can_check_login": self.service.can_check_login(name),
            "supports_search": name in searchable_names,
            "credential_status": self.service.credential_status(name)
            if configured
            else None,
        }
        if managed:
            login_types = (
                LOGIN_TYPES.get(name, ())
                if item is not None and "login_type" in item.raw_data()
                else ()
            )
            payload.update(
                enabled=enabled,
                can_configure=configured,
                can_configure_cookies=item is not None and "cookies" in item.raw_data(),
                login_type=(item.login_type or login_types[0]) if login_types else None,
                login_types=list(login_types),
            )
        return payload

    def save_platform_config(self, payload: Any) -> dict[str, Any]:
        """保存平台启停、登录方式或 Cookie 并返回平台的最新公开状态。"""
        if not isinstance(payload, dict):
            raise ParserWebError("invalidInput", 400)
        name = payload.get("platform")
        if not isinstance(name, str) or name not in self.config.parser.platforms():
            raise ParserWebError("unsupported", 400)
        parser_type = next(
            (cls for cls in BaseParser.get_all_subclass() if cls.platform.name == name),
            None,
        )
        if parser_type is None:
            raise ParserWebError("unsupported", 400)

        keys = set(payload)
        cookies_text: str | None = None
        enabled_value: bool | None = None
        login_type: str | None = None
        if keys == {"platform", "enabled"}:
            enabled = payload["enabled"]
            if not isinstance(enabled, bool):
                raise ParserWebError("invalidInput", 400)
            enabled_value = enabled
        elif keys == {"platform", "cookies"}:
            item = getattr(self.config.parser, name)
            if "cookies" not in item.raw_data():
                raise ParserWebError("unsupported", 400)
            cookies = payload["cookies"]
            if (
                not isinstance(cookies, str)
                or not cookies.strip()
                or len(cookies) > 65536
            ):
                raise ParserWebError("invalidCookie", 400)
            if any(
                (ord(char) < 32 and char not in "\t\r\n")
                or ord(char) == 127
                or 0xD800 <= ord(char) <= 0xDFFF
                for char in cookies
            ):
                raise ParserWebError("invalidCookie", 400)
            cookies_text = cookies.strip()
        elif keys == {"platform", "login_type"}:
            item = getattr(self.config.parser, name)
            login_types = LOGIN_TYPES.get(name, ())
            if not login_types or "login_type" not in item.raw_data():
                raise ParserWebError("unsupported", 400)
            login_type = payload["login_type"]
            if not isinstance(login_type, str) or login_type not in login_types:
                raise ParserWebError("invalidInput", 400)
        else:
            raise ParserWebError("invalidInput", 400)

        try:
            if enabled_value is not None:
                self.service.set_platform_enabled(parser_type, enabled_value)
            elif login_type is not None:
                self.config.set_login_type(name, login_type)
            else:
                assert cookies_text is not None
                if not self.service.set_platform_cookies(name, cookies_text):
                    raise ParserWebError("platformSaveFailed", 500)
        except Exception as exc:
            self.logger.warning(
                f"Could not save {name} platform settings ({type(exc).__name__})"
            )
            raise ParserWebError("platformSaveFailed", 500) from exc

        enabled = any(
            platform.name == name for platform in self.service.enabled_platforms()
        )
        return self._platform_payload(parser_type.platform, enabled, managed=True)

    async def search(self, payload: Any) -> dict[str, Any]:
        """搜索指定平台的候选视频，并为候选择缓存可继续解析的数据。"""
        if not isinstance(payload, dict):
            raise ParserWebError("invalidInput", 400)
        platform = payload.get("platform")
        keyword = payload.get("keyword")
        page = payload.get("page", 1)
        if (
            not isinstance(platform, str)
            or not isinstance(keyword, str)
            or not keyword.strip()
            or len(keyword) > 200
            or not isinstance(page, int)
            or isinstance(page, bool)
            or page < 1
            or page > 999999
        ):
            raise ParserWebError("invalidInput", 400)
        if platform not in {
            item.name for item in self.service.searchable_platforms()
        }:
            raise ParserWebError("unsupported", 400)
        count = self.config.collection.search_count
        try:
            posts = await self.service.search(
                platform, keyword.strip(), page=page, count=count
            )
        except LoginRequiredError:
            raise ParserWebError("loginRequired", 403) from None
        except VerificationRequiredError:
            raise ParserWebError("verificationRequired", 403) from None
        except Exception as exc:
            self.logger.warning(
                f"Parser search failed for {platform} ({type(exc).__name__})"
            )
            raise ParserWebError("requestFailed", 502) from exc
        now = monotonic()
        candidates = self._search_candidates
        while candidates and next(iter(candidates.values())).expires <= now:
            candidates.popitem(last=False)

        items: list[dict[str, Any]] = []
        for post in posts:
            while len(candidates) >= _MAX_SEARCH_CANDIDATES:
                candidates.popitem(last=False)
            key = uuid4().hex
            candidates[key] = SearchEntry(post, now + self.config.result_ttl)
            items.append(self._search_item(post, key))
        return {
            "items": items,
            "next_page": page + 1 if posts and page < 999999 else None,
        }

    def _search_item(self, post: Post, candidate_id: str) -> dict[str, Any]:
        """按上游 serialize_post 的字段集序列化候选，并附加候选编号。"""
        assets: dict[MediaSource, dict[str, Any]] = {}
        item = serialize_post(post, assets)
        # 搜索页只展示候选摘要，封面和头像通过带鉴权的缩略图接口加载。
        for asset in assets.values():
            asset["url"] = None
        return {**item, "candidate_id": candidate_id}

    async def search_thumbnail(
        self, candidate_id: str, kind: str = "cover"
    ) -> dict[str, Any]:
        """加载并发布一张候选封面或作者头像。"""
        candidate = self._search_candidates.get(candidate_id)
        if candidate is None or candidate.expires <= monotonic():
            raise ParserWebError("expiredResult", 404)
        if kind == "cover":
            cover = candidate.post.cover
            source = cover.source if cover is not None else None
        elif kind == "avatar":
            author = candidate.post.author
            source = author.avatar if author is not None else None
        else:
            raise ParserWebError("invalidInput", 400)
        if source is None:
            raise ParserWebError("expiredResult", 404)

        try:
            async with aclosing(
                self.service.load_media(
                    sources=(source,), timeout=_SEARCH_THUMBNAIL_TIMEOUT
                )
            ) as updates:
                update = await anext(updates, None)
            if update is not None and update.path is not None:
                asset = WebAsset(update.source)
                item = WebItem("image", asset=asset)
                await self._publish_asset(asset, [item], update.path, update.size_bytes)
                if item.preview_url:
                    return {
                        "status": asset.status,
                        "preview_status": item.preview_status,
                        "url": item.preview_url,
                    }
        except Exception as exc:  # noqa: BLE001 - 缩略图失败统一按不可用返回
            self.logger.debug(
                f"Parser WebUI could not load a search thumbnail ({type(exc).__name__})"
            )
        raise ParserWebError("mediaUnavailable", 404)

    async def parse(self, payload: Any) -> dict[str, str]:
        """创建后台解析任务并返回任务编号。"""
        if not isinstance(payload, dict):
            raise ParserWebError("invalidInput", 400)
        text = payload.get("text")
        if not isinstance(text, str) or not text.strip() or len(text) > 8000:
            raise ParserWebError("invalidInput", 400)
        platform = payload.get("platform")
        if platform is not None and (
            not isinstance(platform, str)
            or platform not in {item.name for item in self.service.enabled_platforms()}
        ):
            raise ParserWebError("unsupported", 400)

        now = monotonic()
        selection = payload.get("candidate_id")
        candidate = None
        if selection is not None:
            if not isinstance(selection, str):
                raise ParserWebError("invalidInput", 400)
            candidate = self._search_candidates.get(selection)
            if candidate is not None and candidate.expires <= now:
                candidate = None

        self.jobs = {
            key: job
            for key, job in self.jobs.items()
            if not job.expires or job.expires > now
        }
        if sum(job.status in {"parsing", "media"} for job in self.jobs.values()) >= 4:
            raise ParserWebError("busy", 429)
        if len(self.jobs) >= 64:
            oldest = next(key for key, job in self.jobs.items() if job.expires)
            del self.jobs[oldest]

        key = uuid4().hex
        job = ParseJob()
        self.jobs[key] = job
        job.task = asyncio.create_task(
            self._parse_job(
                job,
                text.strip(),
                platform,
                candidate=candidate.post if candidate is not None else None,
            ),
            name=f"video-insight-web-parse-{key[:8]}",
        )
        return {"id": key}

    async def samples(self) -> list[dict[str, Any]]:
        """返回每个已启用平台在测试样例文件中的样例。"""
        try:
            cases = tomllib.loads(
                await asyncio.to_thread(
                    self.config.sample_file.read_text, encoding="utf-8"
                )
            )
        except (OSError, UnicodeError, tomllib.TOMLDecodeError) as exc:
            self.logger.warning("Parser view could not read test samples")
            raise ParserWebError("requestFailed", 500) from exc

        groups: list[dict[str, Any]] = []
        for platform in self.service.enabled_platforms():
            samples = [
                {
                    "name": name,
                    "desc": case["desc"],
                    "text": case["url"],
                }
                for name, case in cases.get(platform.name, {}).items()
            ]
            if samples:
                groups.append({**asdict(platform), "samples": samples})
        return groups

    def _current_job(self, job_id: str) -> ParseJob | None:
        """按编号取未过期的任务。"""
        job = self.jobs.get(job_id)
        if job and (not job.expires or job.expires > monotonic()):
            return job
        return None

    def result(self, job_id: str) -> dict[str, Any]:
        """返回任务状态、解析结果以及媒体项当前状态。"""
        job = self._current_job(job_id)
        if job is None:
            raise ParserWebError("expiredResult", 404)
        return {
            "status": job.status,
            "result": job.result,
            "error": job.error,
            "media": [item.to_payload() for item in job.items],
        }

    async def comments(self, job_id: str, cursor: str = "") -> dict[str, Any]:
        """按解析任务保存的续页游标读取下一页评论。"""
        job = self._current_job(job_id)
        if job is None:
            raise ParserWebError("expiredResult", 404)

        async with job.comment_lock:
            if self._current_job(job_id) is not job:
                raise ParserWebError("expiredResult", 404)
            feed = job.comment_cursors.get(cursor)
            if feed is None:
                raise ParserWebError("invalidInput", 400)
            previous = feed.previous
            if previous is not None and cursor == previous[0]:
                return {
                    **previous[1],
                    "media": [item.to_payload() for item in job.items],
                }
            try:
                async with asyncio.timeout(self.config.network.common_timeout):
                    page = await self.service.get_comment_page(
                        feed.platform, feed.thread, feed.position
                    )
                if (
                    page.next_position is not None
                    and page.next_position in feed.positions
                ):
                    raise ParseException("Comment pagination repeated a position")
                batch = frozenset(
                    comment.source_id
                    or (
                        comment.author,
                        comment.timestamp,
                        comment.text,
                        tuple(
                            part.source.url
                            for part in comment.contents
                            if isinstance(part, ImageContent)
                        ),
                    )
                    for comment in page.items
                )
                if page.next_position is not None and batch and batch in feed.batches:
                    raise ParseException("Comment pagination repeated a batch")
            except LoginRequiredError:
                raise ParserWebError("loginRequired", 403) from None
            except Exception as exc:
                self.logger.debug(
                    f"Parser WebUI could not load {feed.platform} comments "
                    f"({type(exc).__name__})"
                )
                raise ParserWebError("commentsFailed", 502) from exc

            if self._current_job(job_id) is not job:
                raise ParserWebError("expiredResult", 404)
            comments: list[Comment] = []
            for comment in page.items:
                if comment.source_id:
                    if comment.source_id in feed.seen:
                        continue
                    feed.seen.add(comment.source_id)
                comments.append(comment)

            sources_before = set(job.assets)
            serialized = self._serialize_comments(job, comments)
            sources = tuple(
                source for source in job.assets if source not in sources_before
            )
            if batch:
                feed.batches.add(batch)
            if previous is not None:
                del job.comment_cursors[previous[0]]
            feed.position = page.next_position
            next_cursor = None
            if feed.position is not None:
                feed.positions.add(feed.position)
                next_cursor = uuid4().hex
                job.comment_cursors[next_cursor] = feed
            result = {
                "comments": serialized,
                "next_cursor": next_cursor,
                "comment_count": page.total,
                "first_page_only": page.first_page_only,
            }
            feed.previous = (cursor, result)
            try:
                await self._load_job_assets(
                    job,
                    sources,
                    platform=feed.platform,
                    timeout=self.config.network.common_timeout,
                )
            finally:
                for source in sources:
                    asset = job.assets[source]
                    if asset.status == "pending":
                        asset.status = "failed"
                        asset.error = "mediaUnavailable"
            return {
                **result,
                "media": [item.to_payload() for item in job.items],
            }

    def download(self, job_id: str, item_index: int) -> tuple[Path, str]:
        """返回可下载媒体项的本地文件和下载名。"""
        job = self._current_job(job_id)
        if job is None or not 0 <= item_index < len(job.items):
            raise ParserWebError("expiredResult", 404)
        asset = job.items[item_index].asset
        if asset is None or asset.path is None or not asset.path.is_file():
            raise ParserWebError("mediaUnavailable", 404)
        return asset.path, asset.name or asset.path.name

    def resolve_preview(self, token: str) -> tuple[Path, str] | None:
        """解析预览令牌并再次确认文件仍在解析临时目录内。"""
        entry = self._preview_files.get(token)
        if entry is None:
            return None
        if entry.expires <= monotonic():
            self._preview_files.pop(token, None)
            return None
        try:
            path = entry.path.resolve(strict=True)
            if (
                not path.is_relative_to(self.config.temp_dir.resolve())
                or not path.is_file()
            ):
                raise FileNotFoundError
        except OSError:
            self._preview_files.pop(token, None)
            return None
        return path, entry.mime

    def _serialize_comments(
        self, job: ParseJob, comments: Iterable[Comment]
    ) -> list[dict[str, Any]]:
        """把评论和楼中楼转成页面结构，并登记评论媒体。"""
        now = time()

        def serialize_comment(comment: Comment) -> dict[str, Any]:
            contents = []
            for part in iter_content_items(comment.contents):
                if isinstance(part, StickerContent):
                    source = part.source
                    if (sticker := job.sticker_indexes.get(source)) is None:
                        sticker = job.add_item(WebItem("image"), source)
                        job.sticker_indexes[source] = sticker
                    contents.append(
                        {
                            "text": part.alt,
                            "media": sticker,
                            "layout": "block" if part.block else "inline",
                        }
                    )
                elif isinstance(part, TextContent):
                    contents.append({"text": part.text})
                elif isinstance(part, MediaContent):
                    contents.append({"media": job.add_content_media(part)})
            return {
                "author": comment.author,
                "timestamp": comment.timestamp,
                "timestamp_display": get_friendly_time(
                    comment.timestamp, self.config.timezone, now=now
                ),
                "like_count": comment.like_count,
                "avatar": job.add_image(comment.avatar),
                "contents": contents,
                "replies": [],
                "reply_count": comment.reply_count,
                "location": comment.location,
                "device": comment.device,
                "source_id": comment.source_id,
                "reply_id": comment.reply_id,
                "reply_name": comment.reply_name,
                "pinned": comment.pinned,
                "author_liked": comment.author_liked,
                "author_replied": comment.author_replied,
            }

        return [
            {
                **serialize_comment(comment),
                "replies": [serialize_comment(reply) for reply in comment.replies],
            }
            for comment in comments
        ]

    async def _parse_job(
        self,
        job: ParseJob,
        text: str,
        platform: str | None = None,
        *,
        candidate: Post | None = None,
    ) -> None:
        """解析链接、序列化内容并依次下载媒体，直到任务成功或失败。"""
        add_item = job.add_item
        add_image = job.add_image
        add_content_media = job.add_content_media

        def serialize_preview(post: Post, *, include_reference: bool = True) -> dict[str, Any]:
            author = None
            if post.author:
                author = {
                    "name": post.author.name,
                    "avatar": add_image(post.author.avatar),
                    "source_id": post.author.source_id,
                    "profile_url": post.author.profile_url,
                }

            indexes = []
            cover_index = None
            for content in iter_content_items(post.contents or ()):
                if isinstance(content, PostReferenceContent):
                    if include_reference:
                        referenced = serialize_preview(
                            content.post, include_reference=include_reference
                        )
                        indexes.append(
                            add_item(
                                WebItem(
                                    "post_reference",
                                    {"relation": content.relation, "post": referenced},
                                )
                            )
                        )
                    continue
                if isinstance(content, (TextContent, MarkdownContent)):
                    indexes.append(add_item(WebItem.from_content(content)))
                    continue
                if isinstance(content, (PollContent, StickerContent)):
                    text = (
                        content.alt
                        if isinstance(content, StickerContent)
                        else content.plain_text
                    )
                    indexes.append(add_item(WebItem("text", {"text": text})))
                    continue
                if isinstance(content, LiveRoomContent):
                    indexes.append(
                        add_item(
                            WebItem.from_content(
                                content,
                                cover=add_image(content.cover),
                                keyframe=add_image(content.keyframe),
                            )
                        )
                    )
                    continue
                if isinstance(content, MediaContent):
                    index = add_content_media(content)
                    indexes.append(index)
                    if (
                        cover_index is None
                        and isinstance(content, ImageContent)
                        and post.cover is not None
                        and content.source is post.cover.source
                    ):
                        cover_index = index

            if cover_index is None:
                cover_index = add_image(post.cover)

            comment_cursor = None
            comment_state = None
            thread = post.comment_thread
            if thread is not None and thread.state == "preview_only":
                comment_state = "commentPreviewOnly"
            elif thread is not None and thread.state in ("more", "retry_first"):
                comment_cursor = uuid4().hex
                position = thread.next_position
                feed = CommentFeed(post.platform.name, thread, position=position)
                if position is not None:
                    feed.positions.add(position)
                feed.seen.update(
                    comment.source_id for comment in post.comments if comment.source_id
                )
                job.comment_cursors[comment_cursor] = feed

            return {
                "platform": asdict(post.platform),
                "source_id": post.source_id,
                "author": author,
                "title": post.title,
                "timestamp": post.timestamp,
                "updated_at": post.updated_at,
                "tags": list(post.tags),
                "url": post.url,
                "cover": cover_index,
                "items": indexes,
                "comments": self._serialize_comments(job, post.comments),
                "comment_cursor": comment_cursor,
                "comment_state": comment_state,
                "comment_count": post.comment_count,
                "comment_preview_limit": max(0, self.config.collection.max_comments),
                "view_count": post.view_count,
                "like_count": post.like_count,
                "favorite_count": post.favorite_count,
                "share_count": post.share_count,
                "approximate_counts": interaction_count_labels(
                    post.approximate_counts
                ),
            }

        try:
            async with asyncio.timeout(_PARSE_JOB_TIMEOUT):
                if candidate is None:
                    post = await self.service.parse_url(text, platform_name=platform)
                else:
                    post = await self.service.parse_search_result(candidate)
                job.result = serialize_preview(post)
                sources = tuple(job.assets)
                if sources:
                    job.status = "media"
                    await self._load_job_assets(
                        job, sources, platform=post.platform.name
                    )
                job.status = "done"
        except UnsupportedLinkError:
            job.error = "unsupported"
        except DownloadLimitException:
            job.error = "limit"
        except TimeoutError:
            job.error = "timeout"
        except LoginRequiredError:
            job.error = "loginRequired"
        except VerificationRequiredError:
            job.error = "verificationRequired"
        except ContentUnavailableError:
            job.error = "contentUnavailable"
        except ParseException:
            job.error = "parseFailed"
        except Exception as exc:  # noqa: BLE001 - 解析异常都转成页面错误码
            self.logger.warning(
                f"Parser view could not parse the submitted content "
                f"({type(exc).__name__})"
            )
            job.error = "parseFailed"
        finally:
            for asset in job.assets.values():
                if asset.status == "pending":
                    asset.status = "failed"
                    asset.error = job.error or "mediaUnavailable"
            if job.error:
                job.status = "done" if job.result else "failed"
            job.expires = monotonic() + self.config.result_ttl

    async def _load_job_assets(
        self,
        job: ParseJob,
        sources: tuple[MediaSource, ...],
        *,
        platform: str,
        timeout: float | None = None,
    ) -> None:
        """下载新增媒体文件并登记预览。"""
        if not sources:
            return
        async with aclosing(
            self.service.load_media(sources=sources, timeout=timeout)
        ) as updates:
            async for update in updates:
                if update.error is not None and not isinstance(
                    update.error, DownloadLimitException
                ):
                    cause = update.error.__cause__ or update.error
                    self.logger.warning(
                        f"Parser WebUI could not load {platform} media "
                        f"({type(cause).__name__})"
                    )
                asset = job.assets[update.source]
                if update.path is not None:
                    await self._publish_asset(
                        asset,
                        job.items_by_source[update.source],
                        update.path,
                        update.size_bytes,
                    )
                else:
                    asset.status = "failed"
                    asset.error = (
                        "limit"
                        if isinstance(update.error, DownloadLimitException)
                        else "mediaUnavailable"
                    )

    async def _preview_mime(
        self, kind: str, source: MediaSource, path: Path
    ) -> str | None:
        """按媒体项类型和实际文件判断能否在浏览器里预览。"""
        if kind not in _PREVIEW_KINDS:
            return None
        suffix = source.format
        mime = guess_type(f"media.{suffix}")[0] if suffix else None
        if not mime:
            mime = guess_type(path.name)[0]
        if kind == "image" and (not mime or not mime.startswith("image/")):
            header = await asyncio.to_thread(_read_image_header, path)
            detected = detect_image_mime_type(header)
            if detected:
                mime = detected
        if mime and mime.startswith(f"{kind}/") and mime != "image/svg+xml":
            return mime
        return None

    async def _publish_asset(
        self, asset: WebAsset, items: list[WebItem], path: Path, size_bytes: int | None
    ) -> None:
        """校验临时目录内的媒体文件，并为可预览类型登记令牌。"""
        try:
            path = path.resolve(strict=True)
            if (
                not path.is_relative_to(self.config.temp_dir.resolve())
                or not path.is_file()
            ):
                raise FileNotFoundError
        except Exception as exc:  # noqa: BLE001 - 发布失败不能中断整个任务
            self.logger.warning(
                f"Parser WebUI could not publish a media file "
                f"({type(exc).__name__})"
            )
            asset.status = "failed"
            asset.error = "mediaUnavailable"
            return

        for item in items:
            try:
                mime = await self._preview_mime(item.kind, asset.source, path)
                if mime is None:
                    continue
                token = uuid4().hex
                max_age = self.config.result_ttl + 180
                self._preview_files[token] = PreviewFile(
                    path=path,
                    mime=mime,
                    expires=monotonic() + max_age,
                )
                while len(self._preview_files) > _MAX_PREVIEW_FILES:
                    self._preview_files.popitem(last=False)
                item.preview_url = f"{self.preview_url_prefix}{token}"
            except Exception as exc:  # noqa: BLE001 - 单张预览失败不影响文件发布
                self.logger.warning(
                    f"Parser WebUI could not publish {item.kind} preview "
                    f"({type(exc).__name__})"
                )
                item.preview_failed = True
        asset.path = path
        asset.size_bytes = size_bytes
        asset.status = "ready"

    async def check_login(self, payload: Any) -> dict[str, str]:
        """检测平台当前凭据并返回状态码。"""
        platform = payload.get("platform") if isinstance(payload, dict) else None
        if not isinstance(platform, str) or not self.service.can_check_login(platform):
            raise ParserWebError("loginUnavailable", 404)
        return {"status": await self.service.check_login(platform)}

    def login_events(self, platform: str) -> AsyncGenerator[str, None]:
        """返回扫码登录的 SSE 事件流；平台不可登录时立即抛错。"""
        if platform not in {item.name for item in self.service.find_login_platforms()}:
            raise ParserWebError("loginUnavailable", 404)

        async def events() -> AsyncGenerator[str, None]:
            verification_ids: list[str] = []
            try:
                async with aclosing(self.service.login(platform)) as updates:
                    async for update in updates:
                        data: dict[str, Any] = {"status": update.status.value}
                        if update.message:
                            data["message"] = update.message
                        if update.status == LoginStatus.QR_READY and update.qr_code:
                            data["qr"] = base64.b64encode(update.qr_code).decode(
                                "ascii"
                            )
                        if (
                            update.status == LoginStatus.VERIFICATION_REQUIRED
                            and update.verification is not None
                        ):
                            payload = update.verification.public_payload()
                            verification_id = payload.get("id")
                            if isinstance(verification_id, str) and verification_id:
                                self._login_verifications[verification_id] = (
                                    update.verification
                                )
                                verification_ids.append(verification_id)
                            data["verification"] = payload
                        yield f"data: {json.dumps(data)}\n\n"
            except Exception as exc:  # noqa: BLE001 - SSE 异常要转成失败事件
                self.logger.warning(
                    f"Parser WebUI login stream failed for {platform} "
                    f"({type(exc).__name__})"
                )
                yield 'data: {"status":"failed"}\n\n'
            finally:
                for verification_id in verification_ids:
                    verification = self._login_verifications.pop(verification_id, None)
                    if verification is not None:
                        verification.cancel()

        return events()

    async def verify_login(self, payload: Any) -> dict[str, Any]:
        if not isinstance(payload, dict):
            raise ParserWebError("invalidVerification", 400)
        verification_id = payload.get("id")
        verification = (
            self._login_verifications.get(verification_id)
            if isinstance(verification_id, str)
            else None
        )
        if verification is None:
            raise ParserWebError("verificationExpired", 404)
        result = payload.get("result")
        if not isinstance(result, str):
            raise ParserWebError("invalidVerification", 400)
        try:
            return await verification.submit(result)
        except Exception as exc:
            self.logger.warning(
                f"Parser login verification failed ({type(exc).__name__})"
            )
            raise ParserWebError("requestFailed", 502) from None


__all__ = ["ParserWebController"]
