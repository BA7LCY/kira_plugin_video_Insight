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
from collections.abc import AsyncGenerator
from contextlib import aclosing
from dataclasses import asdict, dataclass, field
from math import isfinite
from mimetypes import guess_type
from pathlib import Path
from time import monotonic, time
from typing import Any
from uuid import uuid4

from .errors import ParserWebError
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
    FileContent,
    GraphicsContent,
    ImageContent,
    LinkContent,
    LivePhotoContent,
    LoginStatus,
    MediaSource,
    ParseResult,
    Platform,
    PollContent,
    QuoteContent,
    SearchResult,
    StickerContent,
    TextContent,
    VideoContent,
)
from .parser_engine.parsers.base import BaseParser
from .parser_engine.service import ParserService
from .parser_engine.utils.media_files import detect_image_mime_type
from .parser_engine.utils.time import get_friendly_time

_PARSE_JOB_TIMEOUT = 180
_SEARCH_THUMBNAIL_TIMEOUT = 5
_SEARCH_PAGE_SIZE = 12
_MAX_SEARCH_THUMBNAILS = 64 * _SEARCH_PAGE_SIZE
_MAX_PREVIEW_FILES = 512

_MEDIA_TYPES = {
    AudioContent: "audio",
    LivePhotoContent: "video",
    FileContent: "file",
    GraphicsContent: "image",
    ImageContent: "image",
    VideoContent: "video",
}


def _read_image_header(path: Path) -> bytes:
    """读取文件头用于识别图片 MIME；同步函数，由工作线程调用。"""
    with path.open("rb") as handle:
        return handle.read(64)


@dataclass(slots=True)
class WebMedia:
    """记录页面内容项的发布状态。"""

    kind: str
    content: TextContent | MediaSource
    status: str = "pending"
    preview_url: str | None = None
    path: Path | None = None
    cover: int | None = None
    error: str | None = None
    size_bytes: int | None = None

    @property
    def name(self) -> str | None:
        """返回附件名或已发布文件的文件名。"""
        name = self.content.name if isinstance(self.content, FileContent) else None
        return self.path.name if self.path is not None and not name else name

    @property
    def preview_status(self) -> str:
        """返回浏览器预览状态；没有预览地址时标记为不可用。"""
        if self.kind not in {"image", "audio", "video"}:
            return "unavailable"
        if self.status == "ready" and not self.preview_url:
            return "unavailable"
        return self.status

    def to_payload(self) -> dict[str, Any]:
        """把内容项转换为页面接口使用的字典。"""
        content = self.content
        dimensions = (
            content.dimensions
            if isinstance(content, (ImageContent, GraphicsContent, VideoContent))
            else None
        )
        playback = (
            content if isinstance(content, (AudioContent, VideoContent)) else None
        )
        duration = playback.duration if playback is not None else 0
        payload: dict[str, Any] = {
            "kind": self.kind,
            "text": (
                content.text
                if isinstance(content, (TextContent, GraphicsContent))
                else None
            ),
            "alt": content.alt
            if isinstance(content, (ImageContent, GraphicsContent))
            else None,
            "status": self.status,
            "preview_status": self.preview_status,
            "name": self.name,
            "url": self.preview_url,
            "cover": self.cover,
            "error": self.error,
            "title": playback.title if playback is not None else None,
            "duration": duration
            if playback is not None and duration > 0 and isfinite(duration)
            else None,
            "width": dimensions[0] if dimensions is not None else None,
            "height": dimensions[1] if dimensions is not None else None,
            "artists": content.artists if isinstance(content, AudioContent) else None,
            "album": content.album if isinstance(content, AudioContent) else None,
            "size_bytes": self.size_bytes,
        }
        return payload


@dataclass(slots=True)
class ParseJob:
    """一次页面解析任务的状态和结果。"""

    status: str = "parsing"
    result: dict[str, Any] | None = None
    error: str | None = None
    media: list[WebMedia] = field(default_factory=list)
    task: asyncio.Task[None] | None = None
    expires: float = 0


@dataclass(frozen=True, slots=True)
class SearchThumbnail:
    """缓存一条服务端缩略图的搜索结果。"""

    result: SearchResult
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
        self._search_thumbnails: OrderedDict[str, SearchThumbnail] = OrderedDict()
        self._preview_files: OrderedDict[str, PreviewFile] = OrderedDict()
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
        self._search_thumbnails.clear()
        self._preview_files.clear()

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
            item.name for item in self.service.searchable_platform_objects()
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
            payload.update(
                enabled=enabled,
                can_configure=configured,
                can_configure_cookies=item is not None and "cookies" in item.raw_data(),
            )
        return payload

    def save_platform_config(self, payload: Any) -> dict[str, Any]:
        """保存平台启停或 Cookie 并返回平台的最新公开状态。"""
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
        else:
            raise ParserWebError("invalidInput", 400)

        try:
            if enabled_value is not None:
                self.service.set_platform_enabled(parser_type, enabled_value)
            else:
                assert cookies_text is not None
                self.config.set_cookies(name, cookies_text)
        except Exception as exc:
            self.logger.warning(
                f"Could not save {name} platform settings ({type(exc).__name__})"
            )
            raise ParserWebError("platformSaveFailed", 500) from exc

        enabled = any(
            platform.name == name for platform in self.service.enabled_platforms()
        )
        return self._platform_payload(parser_type.platform, enabled, managed=True)

    async def search(self, payload: Any) -> list[dict[str, Any]]:
        """搜索指定平台的候选视频，并为服务端封面分配缩略图编号。"""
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
        ):
            raise ParserWebError("invalidInput", 400)
        if platform not in {
            item.name for item in self.service.searchable_platform_objects()
        }:
            raise ParserWebError("unsupported", 400)
        try:
            results = await self.service.search(
                platform, keyword.strip(), page=page, count=_SEARCH_PAGE_SIZE
            )
        except Exception as exc:
            self.logger.exception(f"Parser search failed for {platform}")
            raise ParserWebError("requestFailed", 502) from exc
        now = monotonic()
        thumbnails = self._search_thumbnails
        while thumbnails and next(iter(thumbnails.values())).expires <= now:
            thumbnails.popitem(last=False)

        items: list[dict[str, Any]] = []
        for result in results:
            item = result.to_dict()
            if result.thumbnail_via_server and result.thumbnail:
                if len(thumbnails) >= _MAX_SEARCH_THUMBNAILS:
                    thumbnails.popitem(last=False)
                key = uuid4().hex
                thumbnails[key] = SearchThumbnail(result, now + self.config.result_ttl)
                item["thumbnail"] = ""
                item["thumbnail_id"] = key
            items.append(item)
        return items

    async def search_thumbnail(self, thumbnail_id: str) -> dict[str, Any]:
        """下载并发布一张搜索封面，成功时返回预览状态和地址。"""
        thumbnail = self._search_thumbnails.get(thumbnail_id)
        if thumbnail is None or thumbnail.expires <= monotonic():
            raise ParserWebError("expiredResult", 404)

        try:
            update = await self.service.load_search_thumbnail(
                thumbnail.result, timeout=_SEARCH_THUMBNAIL_TIMEOUT
            )
            if update is not None and update.path is not None:
                media = WebMedia("image", update.source)
                await self._publish_media(media, update.path, update.size_bytes)
                if media.preview_url:
                    return {
                        "status": media.status,
                        "preview_status": media.preview_status,
                        "url": media.preview_url,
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
            self._parse_job(job, text.strip(), platform),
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
            "media": [item.to_payload() for item in job.media],
        }

    def download(self, job_id: str, item_index: int) -> tuple[Path, str]:
        """返回可下载媒体项的本地文件和下载名。"""
        job = self._current_job(job_id)
        if job is None or not 0 <= item_index < len(job.media):
            raise ParserWebError("expiredResult", 404)
        item = job.media[item_index]
        if item.path is None or not item.path.is_file():
            raise ParserWebError("mediaUnavailable", 404)
        return item.path, item.name or item.path.name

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

    async def _parse_job(
        self, job: ParseJob, text: str, platform: str | None = None
    ) -> None:
        """解析链接、序列化内容并依次下载媒体，直到任务成功或失败。"""
        media_by_source: dict[MediaSource, list[WebMedia]] = {}
        sticker_indexes: dict[MediaSource, int] = {}
        now = time()

        def add_media(item: WebMedia) -> int:
            index = len(job.media)
            job.media.append(item)
            if item.status == "pending" and isinstance(item.content, MediaSource):
                media_by_source.setdefault(item.content.origin, []).append(item)
            return index

        def serialize_comment(comment: Any) -> dict[str, Any]:
            body = []
            for part in comment.body:
                if isinstance(part, StickerContent):
                    source = part.source.origin
                    if (sticker := sticker_indexes.get(source)) is None:
                        sticker = add_media(WebMedia("image", source))
                        sticker_indexes[source] = sticker
                    body.append(
                        {
                            "text": part.fallback_text,
                            "image": sticker,
                            "layout": getattr(part, "layout", None),
                        }
                    )
                else:
                    body.append({"text": part.text})
            return {
                "author": comment.author,
                "text": comment.text,
                "timestamp": comment.timestamp,
                "timestamp_display": get_friendly_time(
                    comment.timestamp, self.config.timezone, now=now
                ),
                "like_count": comment.like_count,
                "avatar": add_media(WebMedia("image", comment.avatar.origin))
                if comment.avatar is not None
                else None,
                "pictures": [
                    add_media(WebMedia("image", picture.origin))
                    for picture in comment.pictures
                ],
                "body": body,
                "replies": [serialize_comment(reply) for reply in comment.replies],
                "reply_count": comment.reply_count,
                "location": comment.location,
                "device": getattr(comment, "device", ""),
                "reply_to": comment.reply_to,
                "pinned": comment.pinned,
                "author_liked": comment.author_liked,
            }

        async def serialize(result: ParseResult) -> dict[str, Any]:
            replacements: dict[int, WebMedia] = {}
            for group in result.send_groups:
                video = group.combined_video
                if video is None:
                    continue
                # 给逐条加载实况照片留出任务总时限的一半。
                timeout = min(
                    self.config.network.download_timeout, _PARSE_JOB_TIMEOUT / 2
                )
                async with aclosing(
                    self.service.load_media(result, sources=(video,), timeout=timeout)
                ) as updates:
                    combined = await anext(updates)
                if combined.path is None:
                    continue
                item = WebMedia("video", video)
                await self._publish_media(item, combined.path, combined.size_bytes)
                if item.preview_url:
                    replacements.update(
                        (id(clip), item)
                        for clip in group.contents
                        if isinstance(clip, LivePhotoContent)
                    )

            author = None
            if result.author:
                author = {
                    "name": result.author.name,
                    "avatar": (
                        add_media(WebMedia("image", result.author.avatar.origin))
                        if result.author.avatar is not None
                        else None
                    ),
                }

            indexes = []
            added: set[int] = set()
            for content in result.contents:
                if (replacement := replacements.get(id(content))) is not None:
                    if id(replacement) not in added:
                        video = replacement.content
                        if isinstance(video, VideoContent) and video.cover is not None:
                            replacement.cover = add_media(
                                WebMedia("image", video.cover)
                            )
                        indexes.append(add_media(replacement))
                        added.add(id(replacement))
                    continue
                if isinstance(content, TextContent):
                    indexes.append(add_media(WebMedia("text", content, status="ready")))
                    continue
                if isinstance(
                    content, (LinkContent, PollContent, QuoteContent, StickerContent)
                ):
                    text = (
                        content.fallback_text
                        if isinstance(content, StickerContent)
                        else content.plain_text
                    )
                    if isinstance(content, LinkContent) and content.preview is not None:
                        indexes.append(
                            add_media(
                                WebMedia(
                                    "image", GraphicsContent(content.preview, text=text)
                                )
                            )
                        )
                    else:
                        indexes.append(
                            add_media(
                                WebMedia("text", TextContent(text), status="ready")
                            )
                        )
                    continue
                if not isinstance(content, MediaSource):
                    continue
                item = WebMedia(_MEDIA_TYPES.get(type(content), "file"), content)
                if (
                    isinstance(content, (VideoContent, AudioContent))
                    and content.cover is not None
                ):
                    item.cover = add_media(WebMedia("image", content.cover.origin))
                if (
                    isinstance(content, LivePhotoContent)
                    and content.preview is not None
                ):
                    item.cover = add_media(WebMedia("image", content.preview))
                indexes.append(add_media(item))

            return {
                "platform": asdict(result.platform),
                "author": author,
                "title": result.title,
                "text": result.text,
                "timestamp": result.timestamp,
                "url": result.url,
                "items": indexes,
                "repost": await serialize(result.repost) if result.repost else None,
                "comments": [serialize_comment(comment) for comment in result.comments],
                "comment_count": result.comment_count,
            }

        try:
            async with asyncio.timeout(_PARSE_JOB_TIMEOUT):
                result = await self.service.parse_url(text, platform_name=platform)
                job.result = await serialize(result)
                if media_by_source:
                    job.status = "media"
                    async with aclosing(
                        self.service.load_media(result, sources=media_by_source)
                    ) as updates:
                        async for update in updates:
                            if update.error is not None and not isinstance(
                                update.error, DownloadLimitException
                            ):
                                cause = update.error.__cause__ or update.error
                                self.logger.warning(
                                    f"Parser WebUI could not load "
                                    f"{result.platform.name} media "
                                    f"({type(cause).__name__})"
                                )
                            for item in media_by_source[update.source]:
                                if update.path is not None:
                                    await self._publish_media(
                                        item, update.path, update.size_bytes
                                    )
                                else:
                                    item.status = "failed"
                                    item.error = (
                                        "limit"
                                        if isinstance(
                                            update.error, DownloadLimitException
                                        )
                                        else "mediaUnavailable"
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
            for item in job.media:
                if item.status == "pending":
                    item.status = "failed"
                    item.error = job.error or "mediaUnavailable"
            if job.error:
                job.status = "done" if job.result else "failed"
            job.expires = monotonic() + self.config.result_ttl

    async def _publish_media(
        self, item: WebMedia, path: Path, size_bytes: int | None
    ) -> None:
        """校验临时目录内的媒体文件，并为可预览类型登记令牌。"""
        try:
            path = path.resolve(strict=True)
            if (
                not path.is_relative_to(self.config.temp_dir.resolve())
                or not path.is_file()
            ):
                raise FileNotFoundError
            mime = guess_type(path.name)[0]
            if item.kind == "image" and not mime:
                header = await asyncio.to_thread(_read_image_header, path)
                mime = detect_image_mime_type(header)
            if (
                item.kind in {"image", "audio", "video"}
                and mime
                and mime.startswith(f"{item.kind}/")
                and mime != "image/svg+xml"
            ):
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
            item.path = path
            item.size_bytes = size_bytes
            item.status = "ready"
        except Exception as exc:  # noqa: BLE001 - 发布失败不能中断整个任务
            self.logger.warning(
                f"Parser WebUI could not publish {item.kind} media "
                f"({type(exc).__name__})"
            )
            item.status = "failed"
            item.error = "mediaUnavailable"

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
            try:
                async with aclosing(self.service.login(platform)) as updates:
                    async for update in updates:
                        data: dict[str, str] = {"status": update.status.value}
                        if update.status == LoginStatus.QR_READY and update.qr_code:
                            data["qr"] = base64.b64encode(update.qr_code).decode(
                                "ascii"
                            )
                        yield f"data: {json.dumps(data)}\n\n"
            except Exception as exc:  # noqa: BLE001 - SSE 异常要转成失败事件
                self.logger.warning(
                    f"Parser WebUI login stream failed for {platform} "
                    f"({type(exc).__name__})"
                )
                yield 'data: {"status":"failed"}\n\n'

        return events()


__all__ = ["ParserWebController"]
