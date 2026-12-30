"""Parse Telegram channel posts (web preview + Telethon MTProto fallback)."""

from __future__ import annotations

import asyncio
import builtins
import inspect
import mimetypes
import os
import re
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, suppress
from datetime import datetime
from itertools import product
from pathlib import Path
from typing import Any, ClassVar
from urllib.parse import parse_qs
from uuid import uuid4

from aiohttp import ClientError, ClientSession, ClientTimeout, TCPConnector
from ...compat import logger
from bs4 import BeautifulSoup
from bs4.element import Tag

from ...config import PluginConfig
from ...downloaders import AiohttpDownloader
from ...exception import (
    ContentUnavailableError,
    DurationLimitException,
    ParseException,
    RedirectException,
    SizeLimitException,
)
from ...models import (
    AudioContent,
    Author,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    MediaContent,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from ...utils.counts import parse_count
from ...utils.url import is_trusted_https_url
from ..base import BaseParser, handle
from .client import (
    TelegramClientPool,
    TelegramQRLogin,
    build_socks_connector,
    is_socks_proxy,
    read_telethon_credentials,
    sanitize_error,
)

# MTProto GetFile allows at most 512 KiB per request; latency dominates serial
# downloads, so large documents are fetched as concurrent 512 KiB parts.
_PART_SIZE = 512 * 1024
_PARALLEL_WORKERS = 8
# Anything needing more than one request benefits from concurrent parts.
_PARALLEL_MIN_SIZE = _PART_SIZE + 1
_PART_RETRIES = 3

# Album scan parameters: initial single RPC window covers common gaps, and
# edge-triggered expansion handles busy groups with larger ID gaps.
_ALBUM_INITIAL_RADIUS = 15
_ALBUM_EXPAND_STEP = 20
_ALBUM_MAX_SPAN = 60
_ALBUM_MAX_ITEMS = 10
_ALBUM_EDGE_MARGIN = 2

_MEDIA_HOSTS = (
    "telesco.pe",
    "cdn-telegram.org",
    "telegram.org",
    "t.me",
    "telegram.me",
    "telegram.dog",
)

_RESERVED_CHANNELS = frozenset(
    {
        "c",
        "s",
        "addstickers",
        "addemoji",
        "addtheme",
        "addlist",
        "joinchat",
        "proxy",
        "socks",
        "share",
        "iv",
        "bg",
        "setlanguage",
        "confirmphone",
        "login",
        "self",
        "giftcode",
        "boost",
        "nft",
        "invoice",
        "m",
    }
)

_RESERVED_PATTERN = "|".join(sorted(_RESERVED_CHANNELS, key=len, reverse=True))
_END_BOUNDARY_CHARS = r"\s<>\"'\]\)}.,!?:;，。！？；、#）】【》」』”’"

_POST_RE = (
    r"(?i)(?<![A-Za-z0-9_.@/%-])(?:https?://)?(?:t\.me|telegram\.me|telegram\.dog)/"
    r"(?:c/(?P<chat_id>[1-9][0-9]{0,18})"
    rf"|(?:s/)?(?!(?:{_RESERVED_PATTERN})/)(?P<channel>(?a:[A-Za-z][A-Za-z0-9_]{{3,31}})))"
    r"(?:/(?P<topic_id>[1-9][0-9]{0,12}))?"
    r"/(?P<msg_id>[1-9][0-9]{0,12})"
    rf"(?:/?(?:\?(?P<query>[^{_END_BOUNDARY_CHARS}]*))?)"
    rf"(?=$|[{_END_BOUNDARY_CHARS}])"
)


def _handle_telegram_links(func):
    # The shared router checks a literal keyword before running the regex.
    # Keep existing keys first. Mixed-case hosts only need a suffix hint,
    # since the regex still requires a full Telegram hostname.
    for host in ("t.me", "telegram.me", "telegram.dog"):
        handle(f"{host}/", _POST_RE)(func)
        handle(f"{host}/c/", _POST_RE)(func)
    for suffix in ("me", "dog"):
        for letters in product(*((c, c.upper()) for c in suffix)):
            handle(f".{''.join(letters)}/", _POST_RE)(func)
    return func


_BG_URL_RE = re.compile(
    r"url\(\s*['\"]?(https?://[^'\")\s]+)['\"]?\s*\)", re.IGNORECASE
)

_UNSUPPORTED_WEB_MEDIA_SELECTOR = (
    ".tgme_widget_message_document_wrap, "
    ".tgme_widget_message_document, "
    ".tgme_widget_message_voice_player, "
    ".tgme_widget_message_voice, "
    ".tgme_widget_message_audio_player, "
    ".tgme_widget_message_audio, "
    ".tgme_widget_message_sticker_wrap, "
    ".tgme_widget_message_sticker, "
    ".tgme_widget_message_videosticker, "
    ".tgme_widget_message_poll"
)

_WEB_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}

_FALSY_QUERY_VALUES = frozenset({"0", "false", "no", "off"})


def _extract_bg_url(tag: Tag | None) -> str | None:
    if tag is None:
        return None
    style = str(tag.get("style") or "")
    match = _BG_URL_RE.search(style)
    if not match:
        return None
    url = match.group(1).strip()
    return url if is_trusted_https_url(url, _MEDIA_HOSTS) else None


def _parse_duration(raw: str | None) -> float:
    if not raw:
        return 0.0
    parts = [p.strip() for p in raw.strip().split(":")]
    if not all(p.isdigit() for p in parts):
        return 0.0
    if len(parts) == 2:
        return float(int(parts[0]) * 60 + int(parts[1]))
    if len(parts) == 3:
        return float(int(parts[0]) * 3600 + int(parts[1]) * 60 + int(parts[2]))
    return 0.0


def _extract_message_text(text_el: Tag | None) -> str:
    if text_el is None:
        return ""
    clone = BeautifulSoup(str(text_el), "html.parser")
    for br in clone.find_all("br"):
        br.replace_with("\n")
    text = clone.get_text()
    lines = [line.rstrip() for line in text.splitlines()]
    return "\n".join(lines).strip()


def _parse_tg_views(raw: str | None) -> int | None:
    if not raw:
        return None
    text = raw.strip().replace(",", "")
    if not text:
        return None
    multipliers = {"k": 1_000, "m": 1_000_000, "b": 1_000_000_000}
    last = text[-1].lower()
    if last in multipliers:
        try:
            return int(round(float(text[:-1]) * multipliers[last]))
        except (ValueError, OverflowError):
            return None
    return parse_count(text)


def _has_single_flag(query: str | None) -> bool:
    if not query:
        return False
    params = parse_qs(query, keep_blank_values=True)
    values = [v for k, vals in params.items() if k.lower() == "single" for v in vals]
    if not values:
        return False
    return any(v.strip().lower() not in _FALSY_QUERY_VALUES for v in values)


def _group_media_items(items: list[Content]) -> list[Content]:
    """Preserve item order while grouping adjacent ImageContent runs into GalleryContent."""
    grouped: list[Content] = []
    image_run: list[ImageContent] = []

    def flush_images() -> None:
        if not image_run:
            return
        if len(image_run) == 1:
            grouped.append(image_run[0])
        else:
            grouped.append(GalleryContent(tuple(image_run)))
        image_run.clear()

    for item in items:
        if isinstance(item, ImageContent):
            image_run.append(item)
        else:
            flush_images()
            grouped.append(item)
    flush_images()
    return grouped


def _count_post_media(post: Post) -> int:
    total = 0
    for item in post.contents:
        if isinstance(item, GalleryContent):
            total += len(item.items)
        elif isinstance(item, MediaContent):
            total += 1
    return total


def _extract_doc_filename(doc: Any) -> str:
    for attr in getattr(doc, "attributes", None) or ():
        name = getattr(attr, "file_name", None)
        if isinstance(name, str) and name.strip():
            filename = Path(name.strip().replace("\\", "/")).name
            return re.sub(r"[\x00-\x1f\x7f\u202a-\u202e\u2066-\u2069]", "", filename)[
                :180
            ]
    return ""


def _guess_doc_suffix(doc: Any, default: str) -> str:
    name = _extract_doc_filename(doc)
    if name and "." in name:
        ext = Path(name).suffix.lower()
        if re.fullmatch(r"\.[a-z0-9]{1,7}", ext) and (
            default == ".bin"
            or mimetypes.guess_type("file" + ext)[0] == getattr(doc, "mime_type", None)
        ):
            return ext
    mime = (getattr(doc, "mime_type", None) or "").lower()
    if mime == "video/mp4":
        return ".mp4"
    if mime == "video/webm":
        return ".webm"
    if mime == "image/jpeg":
        return ".jpg"
    if mime == "image/png":
        return ".png"
    if mime == "image/webp":
        return ".webp"
    if mime == "audio/ogg":
        return ".ogg"
    if mime == "application/pdf":
        return ".pdf"
    if mime == "application/zip":
        return ".zip"
    guessed = mimetypes.guess_extension(mime) if mime else None
    return guessed or default


def _thumb_sort_key(thumb: Any) -> tuple[int, int]:
    cls_name = type(thumb).__name__
    if cls_name in {"PhotoStrippedSize", "PhotoCachedSize"}:
        raw = getattr(thumb, "bytes", b"") or b""
        return 1, len(raw)
    if cls_name == "PhotoSize":
        return 1, int(getattr(thumb, "size", 0) or 0)
    if cls_name == "PhotoSizeProgressive":
        sizes = getattr(thumb, "sizes", None) or ()
        return 1, int(max(sizes)) if sizes else 0
    if cls_name == "VideoSize" or cls_name.startswith("VideoSize"):
        return 2, int(getattr(thumb, "size", 0) or 0)
    return 0, 0


def _select_image_thumb(thumbs: Any) -> str | int | None:
    """Select the best static image thumbnail, avoiding VideoSize and PhotoPathSize."""
    if not thumbs:
        return None
    filtered = [
        t
        for t in sorted(thumbs, key=_thumb_sort_key)
        if type(t).__name__ != "PhotoPathSize"
    ]
    if not filtered:
        return None
    static_candidates = [
        (idx, t)
        for idx, t in enumerate(filtered)
        if not type(t).__name__.startswith("VideoSize")
    ]
    if not static_candidates:
        return None
    idx, best = static_candidates[-1]
    thumb_type = getattr(best, "type", None)
    if isinstance(thumb_type, str) and thumb_type:
        same_type = [t for t in filtered if getattr(t, "type", None) == thumb_type]
        if same_type and same_type[0] is best:
            return thumb_type
    return idx


_BASE_EXCEPTION_GROUP = getattr(builtins, "BaseExceptionGroup", None)


def _iter_leaf_exceptions(exc: BaseException) -> list[BaseException]:
    if _BASE_EXCEPTION_GROUP is not None and isinstance(exc, _BASE_EXCEPTION_GROUP):
        leaves: list[BaseException] = []
        for sub in exc.exceptions:
            leaves.extend(_iter_leaf_exceptions(sub))
        return leaves
    return [exc]


def _match_error_by_name(
    exc: BaseException, names: tuple[str, ...]
) -> BaseException | None:
    for leaf in _iter_leaf_exceptions(exc):
        for cls in type(leaf).__mro__:
            if cls.__name__ in names:
                return leaf
    return None


async def _close_download_iter(it: Any) -> None:
    close = getattr(it, "close", None)
    if callable(close):
        res = close()
        if inspect.isawaitable(res):
            await res
        return
    aclose = getattr(it, "aclose", None)
    if callable(aclose):
        res = aclose()
        if inspect.isawaitable(res):
            await res


def _pwrite_all(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    written = 0
    total = len(data)
    while written < total:
        n = os.pwrite(fd, view[written:], offset + written)
        if n <= 0:
            raise OSError("short pwrite")
        written += n


def _write_all_at_seek(fd: int, data: bytes, offset: int) -> None:
    view = memoryview(data)
    os.lseek(fd, offset, os.SEEK_SET)
    written = 0
    total = len(data)
    while written < total:
        n = os.write(fd, view[written:])
        if n <= 0:
            raise OSError("short write")
        written += n


class _TelegramAiohttpDownloader(AiohttpDownloader):
    """AiohttpDownloader with SOCKS ProxyConnector support and dynamic proxy hot-reload."""

    def __init__(
        self,
        config: PluginConfig,
        *,
        headers: dict[str, str] | None = None,
        proxy_getter: Callable[[], str | None],
    ) -> None:
        super().__init__(config, headers=headers, proxy=proxy_getter())
        self._proxy_getter = proxy_getter
        self._client_proxy: str | None = None
        self._stale_clients: list[ClientSession] = []

    async def _check_media_host(self, request, handler):
        # aiohttp runs session middleware on every redirect, including SOCKS.
        if not is_trusted_https_url(str(request.url), _MEDIA_HOSTS):
            raise RedirectException()
        return await handler(request)

    @property
    def client(self) -> ClientSession:
        current_proxy = self._proxy_getter()
        if (
            self._client is not None
            and not self._client.closed
            and self._client_proxy != current_proxy
        ):
            self._stale_clients.append(self._client)
            self._client = None
        if self._client is None or self._client.closed:
            self.proxy = current_proxy
            self._client_proxy = current_proxy
            if current_proxy and is_socks_proxy(current_proxy):
                self._client = ClientSession(
                    connector=build_socks_connector(current_proxy),
                    timeout=self._timeout,
                    middlewares=(self._check_media_host,),
                )
            else:
                self._client = ClientSession(
                    proxy=current_proxy,
                    connector=None
                    if current_proxy
                    else TCPConnector(socket_factory=self._public_socket),
                    timeout=self._timeout,
                    middlewares=(self._check_media_host,),
                )
        return self._client

    async def _close_stale_clients(self) -> None:
        while self._stale_clients:
            old = self._stale_clients.pop()
            if not old.closed:
                with suppress(Exception):
                    await old.close()

    async def _download_once(self, *args: Any, **kwargs: Any) -> str | None:
        await self._close_stale_clients()
        return await super()._download_once(*args, **kwargs)

    async def close(self) -> None:
        await self._close_stale_clients()
        await super().close()


class TelegramParser(BaseParser):
    """Parse public and Telethon-accessible Telegram channel posts."""

    platform: ClassVar[Platform] = Platform("telegram", "Telegram")

    def __init__(self, config: PluginConfig):
        super().__init__(config)
        self.mycfg = config.parser.telegram
        self._session_proxy: str | None = None
        self._dialogs_lock = asyncio.Lock()
        self._last_dialog_refresh = float("-inf")
        self._download_locks: dict[Path, tuple[asyncio.Lock, int]] = {}
        self._resources.push_async_callback(self._close_web_session)
        self.downloader = _TelegramAiohttpDownloader(
            config,
            headers=_WEB_HEADERS,
            proxy_getter=lambda: self.proxy,
        )
        self._resources.push_async_callback(self.downloader.close)
        self.tg_pool = TelegramClientPool(config)
        self._resources.push_async_callback(self.tg_pool.close)
        self._prewarm_task: asyncio.Task[None] | None = None
        if read_telethon_credentials(config) is not None:
            with suppress(RuntimeError):
                self._prewarm_task = asyncio.get_running_loop().create_task(
                    self.tg_pool.prewarm()
                )
                self._resources.push_async_callback(self._cancel_prewarm)
        qr_login = TelegramQRLogin(config)
        self.login_flow = qr_login.run
        self.check_login = qr_login.check

    @property
    def _respect_single_param(self) -> bool:
        return getattr(self.mycfg, "respect_single_param", False) is True

    @property
    def session(self) -> ClientSession:
        """Lazily create web ClientSession with SOCKS ProxyConnector support."""
        current_proxy = self.proxy
        if self._session is None or self._session.closed:
            timeout = ClientTimeout(total=self.cfg.network.common_timeout)
            if current_proxy and is_socks_proxy(current_proxy):
                self._session = ClientSession(
                    connector=build_socks_connector(current_proxy),
                    timeout=timeout,
                )
            else:
                self._session = ClientSession(
                    proxy=current_proxy,
                    connector=None
                    if current_proxy
                    else TCPConnector(socket_factory=AiohttpDownloader._public_socket),
                    timeout=timeout,
                )
            self._session_proxy = current_proxy
        return self._session

    async def _close_web_session(self) -> None:
        if self._session is not None and not self._session.closed:
            with suppress(Exception):
                await self._session.close()
        self._session = None
        self._session_proxy = None

    async def _get_web_session(self) -> ClientSession:
        current_proxy = self.proxy
        if (
            self._session is not None
            and not self._session.closed
            and self._session_proxy != current_proxy
        ):
            await self._close_web_session()
        return self.session

    @asynccontextmanager
    async def _path_lock(self, target: Path) -> AsyncIterator[None]:
        key = target.resolve(strict=False)
        existing = self._download_locks.get(key)
        if existing is None:
            lock = asyncio.Lock()
            refs = 1
        else:
            lock, refs = existing[0], existing[1] + 1
        self._download_locks[key] = (lock, refs)
        try:
            async with lock:
                yield
        finally:
            cur_lock, cur_refs = self._download_locks[key]
            if cur_refs <= 1:
                self._download_locks.pop(key, None)
            else:
                self._download_locks[key] = (cur_lock, cur_refs - 1)

    @_handle_telegram_links
    async def _parse_post(self, searched: re.Match[str]) -> Post:
        msg_id = int(searched.group("msg_id"))
        single = _has_single_flag(searched.group("query"))
        topic = searched.group("topic_id")
        path = f"{topic}/{msg_id}" if topic else str(msg_id)
        if chat_id := searched.group("chat_id"):
            return await self.parse_private_post(
                int(chat_id),
                msg_id,
                url=f"https://t.me/c/{chat_id}/{path}",
                single=single,
            )
        channel = searched.group("channel")
        return await self.parse_public_post(
            channel, msg_id, url=f"https://t.me/{channel}/{path}", single=single
        )

    async def _fetch_embed_html(
        self, channel: str, msg_id: int, *, single: bool
    ) -> str:
        embed_url = f"https://t.me/{channel}/{msg_id}?embed=1&mode=tme"
        if single:
            embed_url += "&single=1"
        session = await self._get_web_session()
        async with session.get(
            embed_url,
            headers=_WEB_HEADERS,
            allow_redirects=False,
        ) as resp:
            if resp.status != 200:
                raise ParseException(f"Telegram 网页预览请求失败: HTTP {resp.status}")
            body = bytearray()
            async for chunk in resp.content.iter_chunked(65536):
                if len(body) + len(chunk) > 2 * 1024 * 1024:
                    raise ParseException("Telegram 网页预览过大")
                body.extend(chunk)
            return body.decode("utf-8", errors="replace")

    def _parse_embed_html(
        self,
        html: str,
        *,
        channel: str,
        msg_id: int,
        url: str,
    ) -> tuple[Post | None, bool, str | None, str | None]:
        """Parse Telegram embed HTML.

        Returns:
            (post, needs_telethon, web_avatar_url, web_video_thumb_url)
        """
        soup = BeautifulSoup(html, "html.parser")
        error_el = soup.select_one(".tgme_widget_message_error")
        if error_el is not None:
            return None, True, None, None

        owner_el = soup.select_one(
            ".tgme_widget_message_owner_name, .tgme_widget_message_author_name"
        )
        author_name = owner_el.get_text(" ", strip=True) if owner_el else channel

        avatar_el = soup.select_one(".tgme_widget_message_user_photo img")
        raw_avatar = str(avatar_el.get("src") or "").strip() if avatar_el else ""
        avatar_url = (
            raw_avatar if is_trusted_https_url(raw_avatar, _MEDIA_HOSTS) else None
        )

        timestamp = None
        time_el = soup.select_one("time[datetime]")
        if time_el and time_el.get("datetime"):
            with suppress(ValueError):
                timestamp = int(
                    datetime.fromisoformat(str(time_el["datetime"])).timestamp()
                )

        views_el = soup.select_one(".tgme_widget_message_views")
        view_count = (
            _parse_tg_views(views_el.get_text(strip=True))
            if views_el is not None
            else None
        )

        body_text = _extract_message_text(soup.select_one(".tgme_widget_message_text"))

        contents: list[Content] = []
        if body_text:
            contents.append(TextContent(body_text))

        ordered_media: list[Content] = []
        has_videos = False
        video_thumb_url: str | None = None
        video_duration = 0.0
        needs_telethon = False

        if soup.select_one(_UNSUPPORTED_WEB_MEDIA_SELECTOR) is not None:
            needs_telethon = True

        for el in soup.select(
            ".tgme_widget_message_video_player, "
            ".tgme_widget_message_roundvideo_player, "
            "a.tgme_widget_message_photo_wrap"
        ):
            classes = set(el.get("class") or [])
            if "tgme_widget_message_photo_wrap" in classes:
                img_url = _extract_bg_url(el)
                if not img_url:
                    needs_telethon = True
                else:
                    ordered_media.append(
                        ImageContent(
                            self.downloader.download(
                                img_url, default_suffix=".jpg", headers=_WEB_HEADERS
                            )
                        )
                    )
                continue

            thumb = _extract_bg_url(
                el.select_one(
                    ".tgme_widget_message_video_thumb, "
                    ".tgme_widget_message_roundvideo_thumb"
                )
            )
            if thumb and video_thumb_url is None:
                video_thumb_url = thumb
            dur_el = el.select_one(
                ".message_video_duration, .tgme_widget_message_roundvideo_duration"
            )
            dur = _parse_duration(dur_el.get_text(strip=True) if dur_el else None)
            if dur > 0 and video_duration == 0.0:
                video_duration = dur

            is_round_video = "tgme_widget_message_roundvideo_player" in classes
            video_tag = el.select_one("video[src]")
            src = str(video_tag.get("src") or "").strip() if video_tag else ""
            if src and is_trusted_https_url(src, _MEDIA_HOSTS):
                has_videos = True
                is_gif = (not is_round_video) and (
                    "js-message_gif" in classes
                    or (
                        video_tag is not None
                        and video_tag.has_attr("loop")
                        and dur == 0.0
                    )
                )
                raw_source = self.downloader.download(
                    src, default_suffix=".mp4", headers=_WEB_HEADERS
                )
                ordered_media.append(
                    VideoContent(
                        self._bounded_duration_source(raw_source, duration=dur),
                        cover=self.downloader.download(
                            thumb, default_suffix=".jpg", headers=_WEB_HEADERS
                        )
                        if thumb
                        else None,
                        duration=dur,
                        animated=is_gif,
                    )
                )
            else:
                needs_telethon = True
                if thumb:
                    ordered_media.append(
                        ImageContent(
                            self.downloader.download(
                                thumb, default_suffix=".jpg", headers=_WEB_HEADERS
                            )
                        )
                    )

        # Check orphan video_thumb outside standard player wrappers
        if not has_videos and video_thumb_url is None:
            orphan_thumb = _extract_bg_url(
                soup.select_one(
                    ".tgme_widget_message_video_thumb, "
                    ".tgme_widget_message_roundvideo_thumb"
                )
            )
            if orphan_thumb:
                video_thumb_url = orphan_thumb
                dur_el = soup.select_one(
                    ".message_video_duration, .tgme_widget_message_roundvideo_duration"
                )
                video_duration = _parse_duration(
                    dur_el.get_text(strip=True) if dur_el else None
                )
                needs_telethon = True
                ordered_media.append(
                    ImageContent(
                        self.downloader.download(
                            orphan_thumb, default_suffix=".jpg", headers=_WEB_HEADERS
                        )
                    )
                )

        # Telegram includes a hidden browser warning even on playable videos.
        # Missing sources and unsupported media types are handled above.
        for label in soup.select(".message_media_not_supported_label"):
            if not ordered_media or not label.find_parent(
                class_=[
                    "tgme_widget_message_video_player",
                    "tgme_widget_message_roundvideo_player",
                    "media_not_supported_cont",
                ]
            ):
                needs_telethon = True

        if ordered_media:
            contents.extend(_group_media_items(ordered_media))
        elif video_thumb_url:
            contents.append(
                ImageContent(
                    self.downloader.download(
                        video_thumb_url, default_suffix=".jpg", headers=_WEB_HEADERS
                    )
                )
            )

        author = Author(
            author_name,
            avatar=self.downloader.download(
                avatar_url, default_suffix=".jpg", headers=_WEB_HEADERS
            )
            if avatar_url
            else None,
            source_id=channel,
            profile_url=f"https://t.me/{channel}",
        )

        if not contents:
            needs_telethon = True
            return None, True, avatar_url, video_thumb_url

        post = Post(
            platform=self.platform,
            source_id=f"{channel}/{msg_id}",
            url=url,
            title="",
            author=author,
            contents=contents,
            timestamp=timestamp,
            duration=int(video_duration) if video_duration > 0 else None,
            view_count=view_count,
        )
        return post, needs_telethon, avatar_url, video_thumb_url

    async def parse_public_post(
        self, channel: str, msg_id: int, *, url: str, single: bool = False
    ) -> Post:
        started = time.monotonic()
        effective_single = bool(single and self._respect_single_param)
        if (
            not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{3,31}", channel)
            or channel.lower() in _RESERVED_CHANNELS
            or not 0 < msg_id <= 2**31 - 1
        ):
            raise ParseException("Telegram 公开链接无效")
        web_post: Post | None = None
        needs_telethon = False
        web_avatar_url: str | None = None
        web_video_thumb_url: str | None = None

        try:
            html = await self._fetch_embed_html(
                channel, msg_id, single=effective_single
            )
            web_post, needs_telethon, web_avatar_url, web_video_thumb_url = (
                self._parse_embed_html(html, channel=channel, msg_id=msg_id, url=url)
            )
        except (ClientError, TimeoutError, ParseException, ValueError) as exc:
            logger.warning(
                "[telegram] Web preview failed for %s/%s (%s), trying Telethon",
                channel,
                msg_id,
                sanitize_error(exc),
            )
            needs_telethon = True

        if not needs_telethon and web_post is not None:
            logger.info(
                "[telegram] Parsed %s/%s via web in %.2fs (media=%d)",
                channel,
                msg_id,
                time.monotonic() - started,
                _count_post_media(web_post),
            )
            return web_post

        # Attempt Telethon MTProto fallback (e.g. >10MB videos or restricted preview)
        try:
            async with asyncio.timeout(60):
                tg_post = await self._parse_via_telethon(
                    entity_ref=channel,
                    scope=f"pub_{channel}",
                    msg_id=msg_id,
                    url=url,
                    single=effective_single,
                    web_avatar_url=web_avatar_url,
                    web_video_thumb_url=web_video_thumb_url,
                )
            if tg_post is not None:
                logger.info(
                    "[telegram] Parsed %s/%s via telethon in %.2fs (media=%d)",
                    channel,
                    msg_id,
                    time.monotonic() - started,
                    _count_post_media(tg_post),
                )
                return tg_post
        except (ContentUnavailableError, DurationLimitException, SizeLimitException):
            raise
        except Exception as exc:
            logger.warning(
                "[telegram] Telethon fallback failed for %s/%s (%s): %s",
                channel,
                msg_id,
                type(exc).__name__,
                sanitize_error(exc),
            )

        if web_post is not None:
            hint = TextContent(
                "（部分媒体未能获取，可能受网页预览上限、登录状态或网络影响，当前仅展示可用内容）"
            )
            degraded = Post(
                platform=web_post.platform,
                source_id=web_post.source_id,
                url=web_post.url,
                title=web_post.title,
                author=web_post.author,
                contents=[*web_post.contents, hint],
                timestamp=web_post.timestamp,
                duration=web_post.duration,
                view_count=web_post.view_count,
            )
            logger.info(
                "[telegram] Parsed %s/%s via web_fallback in %.2fs (media=%d)",
                channel,
                msg_id,
                time.monotonic() - started,
                _count_post_media(degraded),
            )
            return degraded

        raise ParseException(
            "无法解析该 Telegram 帖子（可能需要配置或扫码登录 Telegram）"
        )

    async def parse_private_post(
        self, chat_id: int, msg_id: int, *, url: str, single: bool = False
    ) -> Post:
        started = time.monotonic()
        effective_single = bool(single and self._respect_single_param)
        if getattr(self.mycfg, "allow_private", False) is not True:
            raise ContentUnavailableError("Telegram 私密群组和频道解析已关闭")
        if not 0 < chat_id < 10**12 or not 0 < msg_id <= 2**31 - 1:
            raise ParseException("Telegram 私密链接无效")
        peer_id = -(10**12 + chat_id)
        async with asyncio.timeout(60):
            tg_post = await self._parse_via_telethon(
                entity_ref=peer_id,
                scope=f"c_{chat_id}",
                msg_id=msg_id,
                url=url,
                single=effective_single,
            )
        if tg_post is None:
            raise ParseException(
                "私密频道/群组链接需要配置并扫码登录 Telegram 账号后才可解析"
            )
        logger.info(
            "[telegram] Parsed private/%s via telethon in %.2fs (media=%d)",
            msg_id,
            time.monotonic() - started,
            _count_post_media(tg_post),
        )
        return tg_post

    async def _cancel_prewarm(self) -> None:
        task = self._prewarm_task
        self._prewarm_task = None
        if task is not None and not task.done():
            task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await task

    async def _parallel_download(
        self, client: Any, msg: Any, partial: Path, size: int
    ) -> None:
        """Fetch a document as concurrent 512 KiB parts written at their offsets."""
        parts = -(-size // _PART_SIZE)
        indices = iter(range(parts))
        slots = self.tg_pool.part_slots
        media = msg.media

        async def fetch(offset: int) -> bytes:
            for attempt in range(_PART_RETRIES):
                try:
                    async with slots:
                        it = client.iter_download(
                            media, offset=offset, limit=1, request_size=_PART_SIZE
                        )
                        try:
                            async for chunk in it:
                                return bytes(chunk)
                        finally:
                            try:
                                await asyncio.wait_for(
                                    asyncio.shield(_close_download_iter(it)),
                                    timeout=5,
                                )
                            except asyncio.CancelledError:
                                raise
                            except Exception:
                                pass
                    return b""
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    if _match_error_by_name(exc, ("FloodWaitError",)) is not None:
                        wait_seconds = int(getattr(exc, "seconds", 0) or 0)
                        if wait_seconds > 30 or attempt == _PART_RETRIES - 1:
                            raise
                        await asyncio.sleep(wait_seconds + 1)
                    elif isinstance(exc, (ConnectionError, TimeoutError)):
                        if attempt == _PART_RETRIES - 1:
                            raise
                        await asyncio.sleep(0.5 * (attempt + 1))
                    else:
                        raise
            return b""

        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_BINARY", 0)
        fd = os.open(partial, flags, 0o600)
        use_pwrite = hasattr(os, "pwrite")
        try:
            os.ftruncate(fd, size)

            async def worker() -> None:
                for idx in indices:
                    offset = idx * _PART_SIZE
                    data = await fetch(offset)
                    if len(data) != min(_PART_SIZE, size - offset):
                        raise ParseException("Telegram 分片长度异常")
                    if use_pwrite:
                        # A cancelled to_thread call can outlive the file descriptor.
                        write = asyncio.create_task(
                            asyncio.to_thread(_pwrite_all, fd, data, offset)
                        )
                        try:
                            await asyncio.shield(write)
                        except asyncio.CancelledError:
                            await write
                            raise
                    else:
                        _write_all_at_seek(fd, data, offset)

            async with asyncio.TaskGroup() as group:
                for _ in range(min(_PARALLEL_WORKERS, parts)):
                    group.create_task(worker())
        finally:
            os.close(fd)

    def _bounded_duration_source(
        self, source: MediaSource, *, duration: float
    ) -> MediaSource:
        if duration <= 0:
            return source

        async def load() -> Path:
            if duration > self.cfg.max_duration:
                raise DurationLimitException
            return await source.get_path()

        return MediaSource(
            load,
            url=source.url,
            filename=source.download_filename or "",
        )

    async def _resolve_entity(self, client: Any, entity_ref: str | int) -> Any:
        """Resolve channel/chat entity; refresh dialogs if private channel hash is missing."""
        try:
            return await client.get_entity(entity_ref)
        except ValueError:
            if not isinstance(entity_ref, int):
                raise
            get_dialogs = getattr(client, "get_dialogs", None)
            if get_dialogs is None:
                raise
            async with self._dialogs_lock:
                if time.monotonic() - self._last_dialog_refresh >= 60:
                    self._last_dialog_refresh = time.monotonic()
                    async with asyncio.timeout(30):
                        await get_dialogs()
            return await client.get_entity(entity_ref)

    async def _refresh_telethon_message(
        self, client: Any, msg: Any, *, entity: Any = None
    ) -> Any:
        get_messages = getattr(client, "get_messages", None)
        msg_id = getattr(msg, "id", None)
        target_entity = (
            entity
            if entity is not None
            else getattr(msg, "peer_id", None) or getattr(msg, "chat_id", None)
        )
        if get_messages is None or msg_id is None or target_entity is None:
            return None
        refreshed = await get_messages(target_entity, ids=msg_id)
        if isinstance(refreshed, list):
            return refreshed[0] if refreshed else None
        return refreshed

    def _telethon_download_source(
        self,
        *,
        client: Any,
        msg: Any,
        cache_name: str,
        display_name: str | None = None,
        entity: Any = None,
        max_size: int | None = None,
        duration: float = 0.0,
        thumb: int | str | None = None,
        select_thumb: bool = False,
    ) -> MediaSource:
        target = self.cfg.temp_dir / cache_name

        async def load() -> Path:
            if duration > 0 and duration > self.cfg.max_duration:
                raise DurationLimitException
            if max_size is not None and max_size > self.cfg.max_size:
                raise SizeLimitException

            raw_timeout = getattr(self.cfg.network, "download_timeout", None)
            timeout_sec = (
                float(raw_timeout)
                if isinstance(raw_timeout, (int, float)) and raw_timeout > 0
                else None
            )

            expected_size = (
                int(max_size)
                if thumb is None and isinstance(max_size, int) and max_size > 0
                else None
            )

            def check_progress(received: int, total: int | None) -> None:
                if max(received, total or 0) > self.cfg.max_size:
                    raise SizeLimitException

            async with asyncio.timeout(timeout_sec):
                async with self._path_lock(target):
                    if target.is_file():
                        cached_size = target.stat().st_size
                        if cached_size > self.cfg.max_size:
                            raise SizeLimitException
                        if cached_size > 0 and (
                            expected_size is None or cached_size == expected_size
                        ):
                            with suppress(OSError):
                                os.utime(target, None)
                            return target

                    active_client = client
                    is_connected = getattr(active_client, "is_connected", None)
                    if callable(is_connected) and not is_connected():
                        refreshed_client = await self.tg_pool.get_client()
                        if refreshed_client is None or refreshed_client is not client:
                            raise ContentUnavailableError(
                                "Telegram 登录状态已变化，请重新解析"
                            )
                        active_client = refreshed_client

                    target.parent.mkdir(parents=True, exist_ok=True)
                    current_msg = msg
                    current_thumb = thumb

                    for refresh_attempt in range(2):
                        partial = target.with_name(
                            f".{uuid4().hex}.part{target.suffix}"
                        )
                        try:
                            kwargs: dict[str, Any] = {"file": str(partial)}
                            if current_thumb is not None:
                                kwargs["thumb"] = current_thumb
                            downloaded: Any = None
                            if (
                                current_thumb is None
                                and expected_size is not None
                                and expected_size >= _PARALLEL_MIN_SIZE
                                and getattr(current_msg, "document", None) is not None
                            ):
                                try:
                                    await self._parallel_download(
                                        active_client,
                                        current_msg,
                                        partial,
                                        expected_size,
                                    )
                                    downloaded = str(partial)
                                except asyncio.CancelledError:
                                    raise
                                except BaseException as exc:
                                    leaves = _iter_leaf_exceptions(exc)
                                    if leaves and all(
                                        isinstance(leaf, asyncio.CancelledError)
                                        for leaf in leaves
                                    ):
                                        raise
                                    flood_exc = _match_error_by_name(
                                        exc, ("FloodWaitError",)
                                    )
                                    if flood_exc is not None:
                                        logger.warning(
                                            "[telegram] Parallel download hit FloodWaitError; skipping serial fallback"
                                        )
                                        raise flood_exc from exc
                                    file_ref_exc = _match_error_by_name(
                                        exc, ("FileReferenceExpiredError",)
                                    )
                                    if file_ref_exc is not None:
                                        raise file_ref_exc from exc
                                    leaf_names = ", ".join(
                                        dict.fromkeys(
                                            type(leaf).__name__ for leaf in leaves
                                        )
                                    )
                                    logger.warning(
                                        "[telegram] Parallel download failed (%s), using serial download",
                                        leaf_names or type(exc).__name__,
                                    )
                                    with suppress(OSError):
                                        partial.unlink(missing_ok=True)

                            if downloaded is None:
                                downloaded = await active_client.download_media(
                                    current_msg,
                                    progress_callback=check_progress,
                                    **kwargs,
                                )
                            if (
                                not downloaded
                                or not partial.is_file()
                                or partial.stat().st_size == 0
                            ):
                                raise ParseException("Telegram 媒体下载为空")
                            if partial.stat().st_size > self.cfg.max_size:
                                raise SizeLimitException
                            if (
                                expected_size is not None
                                and partial.stat().st_size != expected_size
                            ):
                                raise ParseException("Telegram 文件长度异常")
                            partial.replace(target)
                            return target
                        except Exception as exc:
                            file_ref_exc = _match_error_by_name(
                                exc, ("FileReferenceExpiredError",)
                            )
                            if file_ref_exc is not None and refresh_attempt == 0:
                                refreshed_msg = await self._refresh_telethon_message(
                                    active_client, current_msg, entity=entity
                                )
                                if refreshed_msg is not None:
                                    logger.info(
                                        "[telegram] Refreshed expired file_reference for msg %s",
                                        getattr(current_msg, "id", "?"),
                                    )
                                    for kind in ("document", "photo"):
                                        original = getattr(current_msg, kind, None)
                                        old_id = getattr(original, "id", None)
                                        fresh = getattr(refreshed_msg, kind, None)
                                        if (
                                            old_id is not None
                                            and getattr(fresh, "id", None) != old_id
                                        ):
                                            raise ContentUnavailableError(
                                                "Telegram 媒体已更换，请重新解析"
                                            )
                                    if getattr(refreshed_msg, "noforwards", False):
                                        raise ContentUnavailableError(
                                            "该 Telegram 消息限制转发"
                                        )
                                    current_msg = refreshed_msg
                                    if select_thumb:
                                        new_doc = getattr(current_msg, "document", None)
                                        current_thumb = _select_image_thumb(
                                            getattr(new_doc, "thumbs", None)
                                        )
                                        if current_thumb is None:
                                            raise ParseException(
                                                "Telegram 缩略图不可用"
                                            ) from file_ref_exc
                                    continue
                            raise
                        finally:
                            with suppress(OSError):
                                partial.unlink(missing_ok=True)

            raise ParseException("Telegram 媒体下载失败")

        return MediaSource(load, filename=display_name or cache_name)

    async def _collect_album_messages(
        self, client: Any, entity: Any, target_msg: Any, msg_id: int
    ) -> list[Any]:
        grouped_id = getattr(target_msg, "grouped_id", None)
        found: dict[int, Any] = {target_msg.id: target_msg}

        def ingest(batch: Any) -> tuple[int, int, int]:
            added = 0
            min_id = min(found)
            max_id = max(found)
            for m in batch or ():
                if m is not None and getattr(m, "grouped_id", None) == grouped_id:
                    if m.id not in found:
                        found[m.id] = m
                        added += 1
                    min_id = min(min_id, m.id)
                    max_id = max(max_id, m.id)
            return added, min_id, max_id

        left_edge = max(1, msg_id - _ALBUM_INITIAL_RADIUS)
        right_edge = min(2**31 - 1, msg_id + _ALBUM_INITIAL_RADIUS)
        initial_ids = list(range(left_edge, right_edge + 1))
        neighbors = await client.get_messages(entity, ids=initial_ids)
        _, min_found, max_found = ingest(neighbors)

        min_limit = max(1, msg_id - _ALBUM_MAX_SPAN)
        max_limit = min(2**31 - 1, msg_id + _ALBUM_MAX_SPAN)

        while (
            len(found) < _ALBUM_MAX_ITEMS
            and left_edge > min_limit
            and min_found <= left_edge + _ALBUM_EDGE_MARGIN
        ):
            new_left = max(min_limit, left_edge - _ALBUM_EXPAND_STEP)
            batch_ids = list(range(new_left, left_edge))
            if not batch_ids:
                break
            batch = await client.get_messages(entity, ids=batch_ids)
            added, min_found, max_found = ingest(batch)
            left_edge = new_left
            if added == 0:
                break

        while (
            len(found) < _ALBUM_MAX_ITEMS
            and right_edge < max_limit
            and max_found >= right_edge - _ALBUM_EDGE_MARGIN
        ):
            new_right = min(max_limit, right_edge + _ALBUM_EXPAND_STEP)
            batch_ids = list(range(right_edge + 1, new_right + 1))
            if not batch_ids:
                break
            batch = await client.get_messages(entity, ids=batch_ids)
            added, min_found, max_found = ingest(batch)
            right_edge = new_right
            if added == 0:
                break

        return sorted(found.values(), key=lambda m: m.id)

    async def _parse_via_telethon(
        self,
        *,
        entity_ref: str | int,
        scope: str,
        msg_id: int,
        url: str,
        single: bool = False,
        web_avatar_url: str | None = None,
        web_video_thumb_url: str | None = None,
    ) -> Post | None:
        client = await self.tg_pool.get_client()
        if client is None:
            return None

        entity = await self._resolve_entity(client, entity_ref)
        # A username may resolve to a User, including the signed-in account.
        if not (
            getattr(entity, "broadcast", False) or getattr(entity, "megagroup", False)
        ):
            raise ContentUnavailableError("仅支持 Telegram 群组和频道")
        if isinstance(entity_ref, str):
            active_names = {
                str(getattr(alias, "username", "")).lower()
                for alias in (getattr(entity, "usernames", None) or ())
                if getattr(alias, "active", False)
            }
            active_names.add(str(getattr(entity, "username", None) or "").lower())
            if entity_ref.lower() not in active_names:
                raise ContentUnavailableError("无法确认 Telegram 公开用户名")
        elif getattr(entity, "id", None) != -entity_ref - 10**12:
            raise ContentUnavailableError("Telegram 频道 ID 不匹配")
        if getattr(entity, "noforwards", False):
            raise ContentUnavailableError("该 Telegram 群组或频道限制转发")
        target_msg = await client.get_messages(entity, ids=msg_id)
        if target_msg is None or getattr(target_msg, "id", None) != msg_id:
            raise ContentUnavailableError("未找到该 Telegram 消息或无权限访问")

        messages = [target_msg]
        grouped_id = getattr(target_msg, "grouped_id", None)
        if grouped_id and not single:
            messages = await self._collect_album_messages(
                client, entity, target_msg, msg_id
            )

        if any(getattr(message, "noforwards", False) for message in messages):
            raise ContentUnavailableError("该 Telegram 消息限制转发")

        author_name = (
            getattr(entity, "title", None)
            or getattr(entity, "username", None)
            or str(entity_ref)
        )
        username = getattr(entity, "username", None)
        avatar_source: MediaSource | None = (
            self.downloader.download(
                web_avatar_url, default_suffix=".jpg", headers=_WEB_HEADERS
            )
            if web_avatar_url
            else None
        )
        author = Author(
            str(author_name),
            avatar=avatar_source,
            source_id=str(username or getattr(entity, "id", scope)),
            profile_url=f"https://t.me/{username}" if username else None,
        )

        # Combine caption text from the group (Telegram attaches album caption to one item)
        texts: list[str] = []
        for m in messages:
            caption = (getattr(m, "message", None) or "").strip()
            if caption and caption not in texts:
                texts.append(caption)
        body_text = "\n\n".join(texts)

        contents: list[Content] = []
        if body_text:
            contents.append(TextContent(body_text))

        ordered_media: list[Content] = []
        first_duration: float = 0.0

        for m in messages:
            photo_obj = getattr(m, "photo", None)
            if photo_obj is not None:
                media_tag = f"_{photo_obj.id}" if getattr(photo_obj, "id", None) else ""
                ordered_media.append(
                    ImageContent(
                        self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=f"tg_{scope}_{m.id}{media_tag}.jpg",
                        )
                    )
                )
                continue

            doc = getattr(m, "document", None)
            if doc is None:
                continue
            mime = str(getattr(doc, "mime_type", None) or "").lower()
            attrs = getattr(doc, "attributes", None) or ()
            doc_size = getattr(doc, "size", None)
            doc_id = getattr(doc, "id", None)
            media_tag = f"_{doc_id}" if doc_id else ""
            doc_filename = _extract_doc_filename(doc)

            sticker_attr = next(
                (
                    a
                    for a in attrs
                    if type(a).__name__
                    in {"DocumentAttributeSticker", "DocumentAttributeCustomEmoji"}
                ),
                None,
            )
            video_attr = next(
                (a for a in attrs if type(a).__name__ == "DocumentAttributeVideo"),
                None,
            )
            animated_attr = next(
                (a for a in attrs if type(a).__name__ == "DocumentAttributeAnimated"),
                None,
            )
            audio_attr = next(
                (a for a in attrs if type(a).__name__ == "DocumentAttributeAudio"),
                None,
            )

            # Skip Lottie stickers and video/webm stickers so they are not mistaken for normal MP4 videos.
            if mime == "application/x-tgsticker":
                continue
            if mime == "video/webm" and (
                sticker_attr is not None
                or "sticker" in doc_filename.lower()
                or video_attr is None
            ):
                continue
            if sticker_attr is not None and not mime.startswith("image/"):
                continue

            if mime.startswith("video/") or video_attr is not None:
                dur = float(getattr(video_attr, "duration", 0) or 0)
                if dur > 0 and first_duration == 0.0:
                    first_duration = dur
                w = int(getattr(video_attr, "w", 0) or 0)
                h = int(getattr(video_attr, "h", 0) or 0)
                dims = (w, h) if w > 0 and h > 0 else None
                is_round = bool(getattr(video_attr, "round_message", False))
                is_gif = (not is_round) and (
                    animated_attr is not None or mime == "image/gif"
                )
                ext = _guess_doc_suffix(doc, ".mp4")

                cover: MediaSource | None = None
                if m.id == msg_id and web_video_thumb_url:
                    cover = self.downloader.download(
                        web_video_thumb_url,
                        default_suffix=".jpg",
                        headers=_WEB_HEADERS,
                    )
                else:
                    thumb_spec = _select_image_thumb(getattr(doc, "thumbs", None))
                    if thumb_spec is not None:
                        cover = self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=f"tg_{scope}_{m.id}{media_tag}_thumb.jpg",
                            thumb=thumb_spec,
                            select_thumb=True,
                        )

                ordered_media.append(
                    VideoContent(
                        self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=f"tg_{scope}_{m.id}{media_tag}{ext}",
                            display_name=doc_filename or None,
                            max_size=int(doc_size)
                            if isinstance(doc_size, int)
                            else None,
                            duration=dur,
                        ),
                        cover=cover,
                        duration=dur,
                        dimensions=dims,
                        animated=is_gif,
                    )
                )
            elif mime.startswith("image/"):
                ext = _guess_doc_suffix(doc, ".jpg")
                ordered_media.append(
                    ImageContent(
                        self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=f"tg_{scope}_{m.id}{media_tag}{ext}",
                            display_name=doc_filename or None,
                            max_size=int(doc_size)
                            if isinstance(doc_size, int)
                            else None,
                        )
                    )
                )
            elif mime.startswith("audio/") or audio_attr is not None:
                dur = float(getattr(audio_attr, "duration", 0) or 0)
                ext = _guess_doc_suffix(doc, ".mp3")
                ordered_media.append(
                    AudioContent(
                        self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=f"tg_{scope}_{m.id}{media_tag}{ext}",
                            display_name=doc_filename or None,
                            max_size=int(doc_size)
                            if isinstance(doc_size, int)
                            else None,
                            duration=dur,
                        ),
                        duration=dur,
                        title=str(getattr(audio_attr, "title", None) or ""),
                    )
                )
            else:
                ext = _guess_doc_suffix(doc, ".bin")
                cache_name = f"tg_{scope}_{m.id}{media_tag}{ext}"
                ordered_media.append(
                    FileContent(
                        self._telethon_download_source(
                            client=client,
                            msg=m,
                            entity=entity,
                            cache_name=cache_name,
                            display_name=doc_filename or cache_name,
                            max_size=int(doc_size)
                            if isinstance(doc_size, int)
                            else None,
                        ),
                        description=doc_filename,
                    )
                )

        contents.extend(_group_media_items(ordered_media))

        if not contents:
            raise ParseException("该 Telegram 消息不包含可解析的文本或媒体内容")

        msg_date = getattr(target_msg, "date", None)
        timestamp = (
            int(msg_date.timestamp()) if isinstance(msg_date, datetime) else None
        )
        views = getattr(target_msg, "views", None)

        return Post(
            platform=self.platform,
            source_id=f"{scope}/{msg_id}",
            url=url,
            title="",
            author=author,
            contents=contents,
            timestamp=timestamp,
            duration=int(first_duration) if first_duration > 0 else None,
            view_count=int(views) if isinstance(views, int) and views >= 0 else None,
        )
