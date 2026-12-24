"""parse_link 未命中平台解析器时的直链探测和 yt-dlp 通用兜底。

这里只处理平台解析器明确未命中的链接：先探测链接本身是不是可直接下载的
音视频（或 HLS/DASH 播放列表），再按配置决定是否交给 yt-dlp 解析普通网页。
所有网络访问都经过传入的 SafeHTTP；yt-dlp 下载器需要由调用方换成带安全
请求处理器的实现。
"""

from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .direct_download import download_direct_media
from .errors import CredentialRequiredError, InsightError
from .links import first_url
from .parser_engine.models import (
    AudioContent,
    Author,
    MediaSource,
    Platform,
    Post,
    TextContent,
    VideoContent,
)
from .security import (
    SafeHTTP,
    _AUDIO_EXTENSIONS,
    _OPAQUE_VIDEO_TYPES,
    _STREAM_CONTENT_TYPES,
    _VIDEO_EXTENSIONS,
    clean_text,
    human_size,
    safe_url_label,
    validate_url_syntax,
)

_STREAM_SUFFIXES = frozenset({".m3u8", ".mpd"})
_HTML_MARKERS = (b"<!doctype html", b"<html", b"<head", b"<body")
_PROBE_PREFIX_BYTES = 4096
_CONTENT_RANGE_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)
_URL_IN_TEXT_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_SECRET_QUERY_RE = re.compile(
    r"([?&](?:token|sig|signature|key|expires|auth|code)=)[^&\s]+", re.IGNORECASE
)
_STATUS_RE = re.compile(r"HTTP Error (\d{3})", re.IGNORECASE)
_DIRECT_PLATFORM = Platform(name="direct_media", display_name="直链媒体")
_YTDLP_PLATFORM = Platform(name="yt_dlp", display_name="yt-dlp 通用解析")
_VIDEO_TITLE = "直链视频"
_AUDIO_TITLE = "直链音频"
_FALLBACK_TITLE = "通用解析视频"


@dataclass(frozen=True, slots=True)
class DirectLinkProbe:
    """直链探测结果。

    kind 为 media、stream、page 或 other；page 表示看起来是普通网页，
    other 表示既不是可识别的媒体，也没有明显的网页特征。
    """

    kind: str
    media_kind: str = "video"
    suffix: str = ""
    content_type: str = ""
    size_bytes: int = 0


def _normalize_content_type(value: Any) -> str:
    if not isinstance(value, str):
        return ""
    return value.split(";", 1)[0].strip().lower()


def _looks_like_html(prefix: bytes, content_type: str) -> bool:
    if content_type in ("text/html", "application/xhtml+xml"):
        return True
    head = prefix.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith(_HTML_MARKERS)


def _looks_like_hls(prefix: bytes) -> bool:
    head = prefix.lstrip(b"\xef\xbb\xbf \t\r\n").lower()
    return head.startswith(b"#extm3u")


def _looks_like_dash(prefix: bytes) -> bool:
    return b"<mpd" in prefix.lower()


def _sniff_media_kind(prefix: bytes) -> str:
    """按常见容器文件头判断媒体类型，判断不了时返回空字符串。"""
    if len(prefix) < 4:
        return ""
    if prefix[:4] == b"fLaC" or prefix[:3] == b"ID3" or prefix[:4] == b"OggS":
        return "audio" if prefix[:4] == b"fLaC" or prefix[:3] == b"ID3" else "video"
    if prefix[:8] == b"\x30\x26\xb2\x75\x8e\x66\xcf\x11":
        return "video"
    if prefix[4:8] == b"ftyp" or prefix[:4] == b"\x1aE\xdf\xa3" or prefix[:3] == b"FLV":
        return "video"
    if len(prefix) >= 12 and prefix[:4] == b"RIFF":
        kind = prefix[8:12]
        if kind == b"WAVE":
            return "audio"
        if kind == b"AVI ":
            return "video"
    if prefix[:4] in (b"\x00\x00\x01\xba", b"\x00\x00\x01\xb3"):
        return "video"
    if prefix[0] == 0x47 and (len(prefix) < 189 or prefix[188] == 0x47):
        return "video"
    if len(prefix) >= 2 and prefix[0] == 0xFF and (prefix[1] & 0xE0) == 0xE0:
        return "audio"
    if prefix[:4] == b"ADIF":
        return "audio"
    return ""


def _media_kind_from_suffix(suffix: str) -> str:
    if suffix in _AUDIO_EXTENSIONS:
        return "audio"
    if suffix in _VIDEO_EXTENSIONS:
        return "video"
    return ""


def _url_suffix(*urls: str) -> str:
    for url in urls:
        try:
            suffix = Path(httpx.URL(url).path).suffix.lower()
        except Exception:
            suffix = ""
        if suffix:
            return suffix
    return ""


def _declared_size(headers: httpx.Headers, status_code: int) -> int:
    if status_code == 206:
        match = _CONTENT_RANGE_RE.search(headers.get("content-range", ""))
        if match:
            try:
                return int(match.group(1))
            except ValueError:
                return 0
        return 0
    raw = headers.get("content-length", "").strip()
    if raw.isdigit():
        return int(raw)
    return 0


def _status_reason(status: int) -> str:
    if status == 401:
        return "链接需要登录后才能访问（HTTP 401），当前工具没有该站点的登录状态"
    if status == 403:
        return "目标站点拒绝访问（HTTP 403），可能需要登录、权限或触发了站点访问限制"
    if status in (404, 410):
        return f"链接不存在或已失效（HTTP {status}）"
    if status == 429:
        return "目标站点请求过于频繁（HTTP 429），请稍后重试"
    if status >= 500:
        return f"目标站点暂时不可用（HTTP {status}），请稍后重试"
    return f"链接访问失败（HTTP {status}）"


def _network_reason(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "链接响应超时，请稍后重试"
    return "链接访问失败：网络请求错误"


async def _read_prefix(response: httpx.Response, limit: int) -> bytes:
    data = bytearray()
    try:
        async for chunk in response.aiter_bytes():
            remaining = limit - len(data)
            if remaining <= 0:
                break
            data.extend(chunk[:remaining])
            if len(data) >= limit:
                break
    except httpx.HTTPError as exc:
        raise InsightError("读取链接响应失败，请稍后重试") from exc
    return bytes(data)


def _classify_probe(
    *,
    content_type: str,
    suffix: str,
    prefix: bytes,
    size: int,
) -> DirectLinkProbe:
    html = _looks_like_html(prefix, content_type)
    hls_body = _looks_like_hls(prefix)
    dash_body = _looks_like_dash(prefix)
    stream_type = (
        content_type in _STREAM_CONTENT_TYPES
        or "mpegurl" in content_type
        or "dash+xml" in content_type
    )
    stream_suffix = suffix in _STREAM_SUFFIXES
    media_suffix_kind = _media_kind_from_suffix(suffix)
    strong_stream = stream_type or hls_body or dash_body

    if html:
        if stream_suffix or media_suffix_kind or stream_type:
            raise InsightError(
                "链接返回的是网页而不是视频或音频（可能已失效、需要登录或需要网页解析）"
            )
        return DirectLinkProbe(
            kind="page",
            suffix=suffix,
            content_type=content_type,
            size_bytes=size,
        )

    if strong_stream:
        if stream_suffix or content_type == "application/dash+xml" or dash_body:
            normalized_suffix = ".m3u8" if hls_body and not dash_body else suffix
            if hls_body and not dash_body:
                normalized_suffix = ".m3u8"
            elif dash_body:
                normalized_suffix = ".mpd"
        else:
            normalized_suffix = suffix
        return DirectLinkProbe(
            kind="stream",
            suffix=normalized_suffix,
            content_type=content_type,
            size_bytes=size,
        )

    if stream_suffix:
        raise InsightError("链接不是有效的 HLS/DASH 播放列表（没有找到播放列表内容）")

    if content_type.startswith("video/"):
        media_kind = "video"
    elif content_type.startswith("audio/"):
        media_kind = "audio"
    elif media_suffix_kind:
        if content_type and not content_type.startswith(("video/", "audio/")):
            if content_type not in _OPAQUE_VIDEO_TYPES:
                raise InsightError(
                    f"链接返回的内容不是视频或音频（Content-Type: {content_type}）"
                )
        sniffed = _sniff_media_kind(prefix)
        media_kind = media_suffix_kind if not sniffed else sniffed
        if not sniffed and content_type == "" and not prefix:
            raise InsightError("链接没有返回可用的音视频内容")
    else:
        sniffed = _sniff_media_kind(prefix)
        if sniffed and (not content_type or content_type in _OPAQUE_VIDEO_TYPES):
            media_kind = sniffed
        else:
            return DirectLinkProbe(
                kind="other",
                suffix=suffix,
                content_type=content_type,
                size_bytes=size,
            )

    return DirectLinkProbe(
        kind="media",
        media_kind=media_kind,
        suffix=suffix,
        content_type=content_type,
        size_bytes=size,
    )


async def probe_direct_link(
    http: SafeHTTP, url: str, *, max_bytes: int
) -> DirectLinkProbe:
    """探测未命中平台解析器的链接是否为直链媒体、流媒体或普通网页。"""
    clean_url = validate_url_syntax(url)
    headers = SafeHTTP._merged_headers(
        http, {"Range": f"bytes=0-{_PROBE_PREFIX_BYTES - 1}", "Accept-Encoding": "identity"}
    )
    try:
        response = await http._open_stream(
            clean_url, headers, http.request_timeout_sec
        )
    except httpx.HTTPError as exc:
        raise InsightError(_network_reason(exc)) from exc
    try:
        status = response.status_code
        if status == 401:
            raise CredentialRequiredError(_status_reason(status))
        if status not in (200, 206):
            raise InsightError(_status_reason(status))
        content_type = _normalize_content_type(response.headers.get("content-type"))
        final_url = str(response.url)
        size = _declared_size(response.headers, status)
        prefix = await _read_prefix(response, _PROBE_PREFIX_BYTES)
    finally:
        try:
            await response.aclose()
        except Exception:
            pass
    suffix = _url_suffix(final_url, clean_url)
    probe = _classify_probe(
        content_type=content_type,
        suffix=suffix,
        prefix=prefix,
        size=size,
    )
    if probe.kind == "media" and max_bytes > 0 and size > max_bytes:
        raise InsightError(
            f"媒体大小超过配置限制（上限 {human_size(max_bytes)}），已取消下载"
        )
    return probe


def _format_from_probe(probe: DirectLinkProbe) -> str:
    if probe.suffix in _VIDEO_EXTENSIONS or probe.suffix in _AUDIO_EXTENSIONS:
        return probe.suffix.lstrip(".")
    if probe.content_type:
        subtype = probe.content_type.split("/", 1)[-1]
        if subtype and subtype not in ("octet-stream", "x-matroska"):
            return subtype[:20]
    return ""


def _clean(value: Any, limit: int) -> str:
    return clean_text(value, limit)[0]


def _positive_float(value: Any) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return 0.0
    return number if math.isfinite(number) and number > 0 else 0.0


def _positive_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


async def ensure_duration_within_limit(
    path: Path,
    *,
    media_kind: str,
    max_duration_sec: float,
    ffmpeg_path: str = "",
    logger: Any = None,
) -> None:
    """用 ffprobe 再核对一次真实时长；无法探测时保留原流程。"""
    if not max_duration_sec or max_duration_sec <= 0:
        return
    try:
        from .media import probe_media, resolve_ffmpeg_tools
    except Exception:
        return
    try:
        tools = resolve_ffmpeg_tools(ffmpeg_path)
    except Exception as exc:
        if logger is not None:
            logger.warning("Video Insight could not probe media duration: %s", exc)
        return
    try:
        probe = await probe_media(tools, path, media_kind=media_kind)
    except Exception as exc:
        if logger is not None:
            logger.warning("Video Insight could not probe media duration: %s", exc)
        return
    if probe.duration_sec > max_duration_sec:
        raise InsightError(
            f"媒体时长超过配置限制（上限 {int(max_duration_sec)} 秒），已取消下载"
        )


def _direct_loader(
    *,
    http: SafeHTTP,
    url: str,
    temp_dir: Path,
    probe: DirectLinkProbe,
    max_bytes: int,
    download_timeout_sec: float,
    max_duration_sec: float,
    ffmpeg_path: str,
    logger: Any,
) -> Any:
    digest = hashlib.md5(url.encode("utf-8")).hexdigest()[:16]
    target = temp_dir / f"direct-{digest}"

    async def load() -> Path:
        path = await download_direct_media(
            http,
            url,
            target,
            max_bytes=max_bytes,
            media="auto",
            download_timeout_sec=download_timeout_sec,
        )
        await ensure_duration_within_limit(
            path,
            media_kind=probe.media_kind,
            max_duration_sec=max_duration_sec,
            ffmpeg_path=ffmpeg_path,
            logger=logger,
        )
        return path

    return load


def build_direct_media_result(
    url: str,
    probe: DirectLinkProbe,
    *,
    http: SafeHTTP,
    temp_dir: Path,
    max_bytes: int,
    download_timeout_sec: float,
    max_duration_sec: float,
    ffmpeg_path: str = "",
    logger: Any = None,
) -> Post:
    """把直链探测结果构造成解析引擎可下载的 Post。"""
    loader = _direct_loader(
        http=http,
        url=url,
        temp_dir=temp_dir,
        probe=probe,
        max_bytes=max_bytes,
        download_timeout_sec=download_timeout_sec,
        max_duration_sec=max_duration_sec,
        ffmpeg_path=ffmpeg_path,
        logger=logger,
    )
    source = MediaSource.from_url(url, loader)
    title = _AUDIO_TITLE if probe.media_kind == "audio" else _VIDEO_TITLE
    content: Any
    if probe.media_kind == "audio":
        content = AudioContent(source=source, title=title)
    else:
        content = VideoContent(source=source, title=title)
    return Post(
        platform=_DIRECT_PLATFORM,
        title=title,
        url=url,
        contents=[content],
    )


def _is_playlist(raw: dict[str, Any]) -> bool:
    if raw.get("entries") is not None:
        return True
    return raw.get("_type") in {"playlist", "multi_video"}


def _is_live(raw: dict[str, Any]) -> bool:
    if raw.get("is_live"):
        return True
    return raw.get("live_status") in {"is_live", "is_upcoming"}


def _sanitize_log_text(value: Any) -> str:
    text = str(value)
    text = _URL_IN_TEXT_RE.sub(
        lambda match: safe_url_label(match.group(0), 160), text
    )
    text = _SECRET_QUERY_RE.sub(lambda match: match.group(1) + "***", text)
    return clean_text(text, 400)[0]


def _ytdlp_requires_credentials(exc: Exception) -> bool:
    """判断 yt-dlp 异常是否明确要求登录或 Cookie。"""
    message = str(exc)
    match = _STATUS_RE.search(message)
    if match:
        return int(match.group(1)) == 401
    lowered = message.lower()
    return any(word in lowered for word in ("sign in", "login", "log in", "cookies"))


def _ytdlp_failure_reason(exc: Exception, logger: Any = None) -> str:
    message = str(exc)
    if logger is not None:
        logger.warning(
            "Video Insight yt-dlp fallback failed: %s: %s",
            type(exc).__name__,
            _sanitize_log_text(message),
        )
    if "安全校验未通过" in message:
        return "链接或它的重定向地址没有通过安全校验，已拒绝访问"
    if (
        "no supporting request handlers" in message.lower()
        or "no suitable request handler" in message.lower()
    ):
        return "当前网络设置（例如代理类型）不受 yt-dlp 安全下载层支持，请改用 HTTP 或 HTTPS 代理"
    if "Unsupported URL" in message or "No suitable extractor" in message:
        return "这个链接没有匹配的 yt-dlp 解析器；如页面需要登录或特殊站点接口，请使用平台解析器或开启对应平台"
    match = _STATUS_RE.search(message)
    if match:
        return _status_reason(int(match.group(1)))
    lowered = message.lower()
    if any(word in lowered for word in ("sign in", "login", "log in", "cookies")):
        return "目标站点需要登录或 Cookie 才能解析，请配置平台 Cookie 或直接使用平台解析器"
    if "private video" in lowered:
        return "这个视频不公开，无法通过通用兜底下载"
    if any(word in lowered for word in ("video unavailable", "not available", "removed")):
        return "这个视频不可用或已删除"
    if "requested format is not available" in lowered or "no video formats" in lowered:
        return "没有提取到可下载的视频格式"
    if "timed out" in lowered or "timeout" in lowered:
        return "访问目标站点超时，请稍后重试"
    if "max-filesize" in lowered or "file is larger than max-filesize" in lowered:
        return "媒体大小超过配置限制，已取消下载"
    if "ffmpeg" in lowered and ("not found" in lowered or "not installed" in lowered):
        return "找不到 ffmpeg 或 ffprobe，请安装后加入 PATH，或在插件配置「音视频预处理」中填写 ffmpeg_path"
    return "通用 yt-dlp 兜底没有提取到可下载的视频（可能站点不受支持或需要登录），详情请查看插件日志"


def _wrap_video_source(
    source: MediaSource,
    *,
    max_duration_sec: float,
    ffmpeg_path: str,
    logger: Any,
) -> MediaSource:
    plan = source.plan
    filename = source.filename

    async def load() -> Path:
        path = await source.get_path()
        await ensure_duration_within_limit(
            path,
            media_kind="video",
            max_duration_sec=max_duration_sec,
            ffmpeg_path=ffmpeg_path,
            logger=logger,
        )
        return path

    return MediaSource.from_url("", load, filename=filename, plan=plan)


async def _parse_with_ytdlp(
    downloader: Any,
    url: str,
    probe: DirectLinkProbe,
    *,
    max_duration_sec: float,
    ffmpeg_path: str,
    logger: Any,
) -> Post:
    try:
        raw = await downloader.extract_raw(url, no_warnings=True)
    except Exception as exc:
        reason = _ytdlp_failure_reason(exc, logger)
        if _ytdlp_requires_credentials(exc):
            raise CredentialRequiredError(reason) from exc
        raise InsightError(reason) from exc
    if not isinstance(raw, dict) or not raw:
        raise InsightError("yt-dlp 没有从这个链接提取到可下载的视频信息")
    if _is_playlist(raw):
        raise InsightError(
            "这个链接是播放列表或合集，当前通用 yt-dlp 兜底只处理单个视频，请提供单个视频链接"
        )
    if _is_live(raw):
        raise InsightError("这个链接是直播或尚未开始的直播，当前不支持下载直播")
    if not raw.get("formats") and not raw.get("url"):
        raise InsightError("yt-dlp 没有从这个链接提取到可下载的视频格式")
    duration = _positive_float(raw.get("duration"))
    if duration and max_duration_sec > 0 and duration > max_duration_sec:
        raise InsightError(
            f"媒体时长超过配置限制（上限 {int(max_duration_sec)} 秒），已取消下载"
        )

    title = _clean(raw.get("title"), 300)
    if not title:
        title = (
            "流媒体视频" if probe.kind == "stream" else _FALLBACK_TITLE
        )
    description = _clean(raw.get("description"), 2000)
    author_name = _clean(
        raw.get("channel") or raw.get("uploader") or raw.get("creator"), 120
    )
    author = Author(name=author_name) if author_name else None
    timestamp = _positive_int(raw.get("timestamp"))

    try:
        source = downloader.download_video_relaxed(url)
    except Exception as exc:
        reason = "无法为 yt-dlp 兜底结果创建下载计划：" + _ytdlp_failure_reason(
            exc, logger
        )
        if _ytdlp_requires_credentials(exc):
            raise CredentialRequiredError(reason) from exc
        raise InsightError(reason) from exc
    wrapped = _wrap_video_source(
        source,
        max_duration_sec=max_duration_sec,
        ffmpeg_path=ffmpeg_path,
        logger=logger,
    )
    content = VideoContent(
        source=wrapped,
        title=title,
        duration=duration,
    )
    contents: list[Any] = []
    if description:
        contents.append(TextContent(text=description))
    contents.append(content)
    return Post(
        platform=_YTDLP_PLATFORM,
        author=author,
        title=title,
        timestamp=timestamp,
        url=url,
        contents=contents,
    )


async def parse_unmatched_link(
    service: Any,
    text: str,
    *,
    http: SafeHTTP,
    platform: str,
    ytdlp_fallback_enabled: bool,
    get_ytdlp_downloader: Any,
    max_bytes: int,
    max_duration_sec: float,
    download_timeout_sec: float,
    ffmpeg_path: str,
    temp_dir: Path,
    logger: Any = None,
) -> Post | None:
    """在平台解析器未命中时尝试直链媒体、HLS/DASH 和可选的 yt-dlp 兜底。

    返回 None 表示继续沿用“未找到平台解析器”的原有错误，不改变调用方的
    错误映射；显式指定了 platform 参数时不接管。
    """
    if platform:
        return None
    matcher = getattr(service, "match_platform", None)
    if not callable(matcher):
        return None
    url = first_url(text)
    if not url:
        return None
    if await matcher(text):
        return None
    disabled_checker = getattr(service, "disabled_platform_name", None)
    if callable(disabled_checker):
        disabled_name = await disabled_checker(text)
        if disabled_name:
            raise InsightError(
                f"链接匹配到已关闭的平台（{disabled_name}），未做直链探测或通用兜底解析；"
                f"如需解析，请先在配置的“关闭的平台”里取消勾选“{disabled_name}”"
            )
    validate_url_syntax(url)
    probe = await probe_direct_link(http, url, max_bytes=max_bytes)
    if probe.kind == "media":
        return build_direct_media_result(
            url,
            probe,
            http=http,
            temp_dir=temp_dir,
            max_bytes=max_bytes,
            download_timeout_sec=download_timeout_sec,
            max_duration_sec=max_duration_sec,
            ffmpeg_path=ffmpeg_path,
            logger=logger,
        )
    if probe.kind != "stream" and not ytdlp_fallback_enabled:
        return None
    if get_ytdlp_downloader is None:
        raise InsightError("当前环境没有可用的 yt-dlp 兜底下载组件")
    try:
        downloader = await get_ytdlp_downloader()
    except Exception as exc:
        raise InsightError(
            "加载 yt-dlp 兜底下载组件失败，请确认 requirements.txt 中的依赖已安装"
        ) from exc
    if downloader is None:
        raise InsightError("当前环境没有可用的 yt-dlp 兜底下载组件")
    return await _parse_with_ytdlp(
        downloader,
        url,
        probe,
        max_duration_sec=max_duration_sec,
        ffmpeg_path=ffmpeg_path,
        logger=logger,
    )
