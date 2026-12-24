"""未命中平台解析器时的直链探测和 yt-dlp 兜底测试。"""

from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path
from typing import Any

import httpx
import pytest

from video_insight_plugin.core.errors import CredentialRequiredError, InsightError
from video_insight_plugin.core.parse_fallback import (
    DirectLinkProbe,
    parse_unmatched_link,
    probe_direct_link,
)
from video_insight_plugin.core.parser_engine.models import (
    AudioContent,
    MediaSource,
    TextContent,
    VideoContent,
)
from video_insight_plugin.core.security import SafeHTTP

_MP4_PREFIX = b"\x00\x00\x00\x18ftypmp42"
_AUDIO_PREFIX = b"ID3\x04\x00\x00\x00\x00\x00\x00"
_VIDEO_URL = "https://93.184.216.34/video.mp4"


class _Service:
    def __init__(self, platform: str = "", disabled: str = "") -> None:
        self.platform = platform
        self.disabled = disabled

    async def match_platform(self, text: str) -> str:
        del text
        return self.platform

    async def disabled_platform_name(self, text: str) -> str:
        del text
        return self.disabled


class _MatchOnlyService:
    async def match_platform(self, text: str) -> str:
        del text
        return ""


class _RecordingLogger:
    def __init__(self) -> None:
        self.messages: list[str] = []

    def warning(self, message: str, *args: Any) -> None:
        self.messages.append(message % args)


class _FakeYtDlpDownloader:
    def __init__(
        self,
        raw: dict[str, Any] | None = None,
        *,
        error: Exception | None = None,
        source_path: Path | None = None,
    ) -> None:
        self.raw = raw
        self.error = error
        self.source_path = source_path
        self.extract_calls: list[tuple[str, dict[str, Any]]] = []
        self.plan_calls: list[str] = []

    async def extract_raw(self, url: str, **kwargs: Any) -> dict[str, Any] | None:
        self.extract_calls.append((url, kwargs))
        if self.error is not None:
            raise self.error
        return self.raw

    def download_video_relaxed(self, url: str) -> MediaSource:
        self.plan_calls.append(url)
        assert self.source_path is not None
        return MediaSource.from_path(self.source_path)


def _async_getter(downloader: Any) -> Any:
    async def get() -> Any:
        return downloader

    return get


def _probe(http: SafeHTTP, url: str, max_bytes: int = 1024) -> DirectLinkProbe:
    async def scenario() -> DirectLinkProbe:
        try:
            return await probe_direct_link(http, url, max_bytes=max_bytes)
        finally:
            await http.aclose()

    return asyncio.run(scenario())


def _media_handler(body: bytes, content_type: str) -> Any:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("range") == "bytes=0-4095"
        assert request.headers.get("accept-encoding") == "identity"
        return httpx.Response(
            206,
            headers={
                "content-type": content_type,
                "content-range": f"bytes 0-{len(body) - 1}/{len(body)}",
            },
            content=body,
        )

    return handler


@pytest.mark.parametrize(
    ("url", "content_type", "body", "kind", "media_kind", "suffix"),
    [
        (
            _VIDEO_URL,
            "video/mp4",
            _MP4_PREFIX,
            "media",
            "video",
            ".mp4",
        ),
        (
            "https://93.184.216.34/audio.mp3",
            "audio/mpeg",
            _AUDIO_PREFIX,
            "media",
            "audio",
            ".mp3",
        ),
        (
            "https://93.184.216.34/hls.m3u8",
            "application/vnd.apple.mpegurl",
            b"#EXTM3U\n#EXT-X-VERSION:3\n",
            "stream",
            "video",
            ".m3u8",
        ),
        (
            "https://93.184.216.34/dash",
            "application/dash+xml",
            b"<?xml version='1.0'?><MPD></MPD>",
            "stream",
            "video",
            ".mpd",
        ),
        (
            "https://93.184.216.34/page",
            "text/html",
            b"<!DOCTYPE html><html><body>hi</body></html>",
            "page",
            "video",
            "",
        ),
        (
            "https://93.184.216.34/data",
            "application/json",
            b'{"ok":true}',
            "other",
            "video",
            "",
        ),
    ],
)
def test_probe_direct_link_classifies_media_stream_page_and_other(
    url: str,
    content_type: str,
    body: bytes,
    kind: str,
    media_kind: str,
    suffix: str,
) -> None:
    http = SafeHTTP(transport=httpx.MockTransport(_media_handler(body, content_type)))
    probe = _probe(http, url)
    assert probe.kind == kind
    assert probe.media_kind == media_kind
    assert probe.suffix == suffix
    assert probe.content_type == content_type
    assert probe.size_bytes == len(body)


def test_probe_direct_link_rejects_html_error_page_for_media_url() -> None:
    body = b"<!DOCTYPE html><html><body>expired</body></html>"
    http = SafeHTTP(
        transport=httpx.MockTransport(_media_handler(body, "text/html"))
    )
    with pytest.raises(InsightError, match="网页而不是视频或音频"):
        _probe(http, _VIDEO_URL)


def test_probe_direct_link_rejects_non_media_for_media_suffix() -> None:
    body = b'{"error":"no video"}'
    http = SafeHTTP(
        transport=httpx.MockTransport(_media_handler(body, "application/json"))
    )
    with pytest.raises(InsightError, match="不是视频或音频"):
        _probe(http, _VIDEO_URL)


def test_probe_direct_link_rejects_invalid_playlist_body() -> None:
    body = b"not a playlist"
    http = SafeHTTP(
        transport=httpx.MockTransport(_media_handler(body, "application/octet-stream"))
    )
    with pytest.raises(InsightError, match="不是有效的 HLS/DASH 播放列表"):
        _probe(http, "https://93.184.216.34/list.m3u8")


@pytest.mark.parametrize(
    ("status", "match"),
    [
        (401, "需要登录"),
        (403, "拒绝访问"),
        (404, "不存在或已失效"),
        (429, "请求过于频繁"),
        (503, "暂时不可用"),
    ],
)
def test_probe_direct_link_reports_http_status_with_readable_reason(
    status: int, match: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(status, text="error")

    http = SafeHTTP(transport=httpx.MockTransport(handler))
    with pytest.raises(InsightError, match=match):
        _probe(http, _VIDEO_URL)


def test_probe_direct_link_marks_401_as_credential_failure() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(401, text="error")

    http = SafeHTTP(transport=httpx.MockTransport(handler))
    with pytest.raises(CredentialRequiredError, match="需要登录"):
        _probe(http, _VIDEO_URL)


def test_probe_direct_link_rejects_declared_oversize_and_private_address() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200,
            headers={"content-type": "video/mp4", "content-length": "2048"},
            content=_MP4_PREFIX,
        )

    http = SafeHTTP(transport=httpx.MockTransport(handler))
    with pytest.raises(InsightError, match="媒体大小超过配置限制"):
        _probe(http, _VIDEO_URL, max_bytes=1024)

    calls: list[httpx.Request] = []

    def fail_handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    private_http = SafeHTTP(transport=httpx.MockTransport(fail_handler))
    with pytest.raises(InsightError, match="内网或保留地址"):
        _probe(private_http, "https://127.0.0.1/video.mp4")
    assert calls == []


def test_probe_direct_link_blocks_redirect_to_private_address() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(302, headers={"location": "http://127.0.0.1/secret.mp4"})

    http = SafeHTTP(transport=httpx.MockTransport(handler))
    with pytest.raises(InsightError, match="内网或保留地址"):
        _probe(http, _VIDEO_URL)
    assert len(calls) == 1


def test_parse_unmatched_link_returns_none_for_explicit_platform_or_enabled_match() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def scenario() -> list[Any]:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            common = {
                "http": http,
                "ytdlp_fallback_enabled": False,
                "get_ytdlp_downloader": None,
                "max_bytes": 1024,
                "max_duration_sec": 0,
                "download_timeout_sec": 5.0,
                "ffmpeg_path": "",
                "temp_dir": Path("unused"),
            }
            return [
                await parse_unmatched_link(
                    _MatchOnlyService(), _VIDEO_URL, platform="douyin", **common
                ),
                await parse_unmatched_link(
                    _Service(platform="bilibili"), _VIDEO_URL, platform="", **common
                ),
                await parse_unmatched_link(
                    _MatchOnlyService(), "这里没有链接", platform="", **common
                ),
                await parse_unmatched_link(
                    object(), _VIDEO_URL, platform="", **common
                ),
            ]
        finally:
            await http.aclose()

    assert asyncio.run(scenario()) == [None, None, None, None]
    assert calls == []


def test_parse_unmatched_link_rejects_disabled_platform_before_probing() -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(200)

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match="已关闭的平台（快手）"):
                await parse_unmatched_link(
                    _Service(disabled="快手"),
                    "看看 https://www.kuaishou.com/short-video/abc",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=False,
                    get_ytdlp_downloader=None,
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=Path("unused"),
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())
    assert calls == []


def test_parse_unmatched_link_builds_and_downloads_direct_media(tmp_path: Path) -> None:
    payload = _MP4_PREFIX + b"x" * 64
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.headers.get("range"):
            return httpx.Response(
                206,
                headers={
                    "content-type": "video/mp4",
                    "content-range": f"bytes 0-{len(payload) - 1}/{len(payload)}",
                },
                content=payload,
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "video/mp4",
                "content-length": str(len(payload)),
            },
            content=payload,
        )

    async def scenario() -> tuple[Any, Path]:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            result = await parse_unmatched_link(
                _Service(),
                f"看这个 {_VIDEO_URL}",
                platform="",
                http=http,
                ytdlp_fallback_enabled=False,
                get_ytdlp_downloader=None,
                max_bytes=1024,
                max_duration_sec=0,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=tmp_path,
            )
            assert result is not None
            path = await result.contents[0].source.get_path()
            return result, path
        finally:
            await http.aclose()

    result, path = asyncio.run(scenario())
    expected = tmp_path / f"direct-{hashlib.md5(_VIDEO_URL.encode()).hexdigest()[:16]}.mp4"
    assert path == expected
    assert path.read_bytes() == payload
    assert len(requests) == 2
    assert result.platform.name == "direct_media"
    assert result.platform.display_name == "直链媒体"
    assert result.url == _VIDEO_URL
    assert isinstance(result.contents[0], VideoContent)
    assert result.contents[0].source.url == _VIDEO_URL
    assert result.contents[0].title == "直链视频"
    assert result.contents[0].source.format == "mp4"
    assert result.contents[0].source.size_bytes == len(payload)


def test_parse_unmatched_link_builds_audio_content(tmp_path: Path) -> None:
    body = _AUDIO_PREFIX + b"audio"

    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers.get("range"):
            return httpx.Response(
                206,
                headers={
                    "content-type": "audio/mpeg",
                    "content-range": f"bytes 0-{len(body) - 1}/{len(body)}",
                },
                content=body,
            )
        return httpx.Response(
            200,
            headers={
                "content-type": "audio/mpeg",
                "content-length": str(len(body)),
            },
            content=body,
        )

    async def scenario() -> tuple[Any, Path]:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            result = await parse_unmatched_link(
                _Service(),
                "https://93.184.216.34/song.mp3",
                platform="",
                http=http,
                ytdlp_fallback_enabled=False,
                get_ytdlp_downloader=None,
                max_bytes=1024,
                max_duration_sec=0,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=tmp_path,
            )
            assert result is not None
            path = await result.contents[0].source.get_path()
            return result, path
        finally:
            await http.aclose()

    result, path = asyncio.run(scenario())
    assert result.platform.name == "direct_media"
    assert isinstance(result.contents[0], AudioContent)
    assert result.contents[0].title == "直链音频"
    assert result.contents[0].source.url == "https://93.184.216.34/song.mp3"
    assert result.contents[0].source.format == "mp3"
    assert result.contents[0].source.size_bytes == len(body)
    audio_url = "https://93.184.216.34/song.mp3"
    expected = (
        tmp_path / f"direct-{hashlib.md5(audio_url.encode()).hexdigest()[:16]}.mp3"
    )
    assert path == expected
    assert path.read_bytes() == body


def test_parse_unmatched_link_keeps_original_error_for_page_when_fallback_disabled() -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> Any:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            return await parse_unmatched_link(
                _Service(),
                "https://93.184.216.34/watch",
                platform="",
                http=http,
                ytdlp_fallback_enabled=False,
                get_ytdlp_downloader=_async_getter(None),
                max_bytes=1024,
                max_duration_sec=0,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=Path("unused"),
            )
        finally:
            await http.aclose()

    assert asyncio.run(scenario()) is None


def test_parse_unmatched_link_uses_disabled_fallback_by_default() -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    getter_called: list[bool] = []

    async def getter() -> Any:
        getter_called.append(True)
        return None

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> Any:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            return await parse_unmatched_link(
                _Service(),
                "https://93.184.216.34/watch",
                platform="",
                http=http,
                ytdlp_fallback_enabled=False,
                get_ytdlp_downloader=getter,
                max_bytes=1024,
                max_duration_sec=0,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=Path("unused"),
            )
        finally:
            await http.aclose()

    assert asyncio.run(scenario()) is None
    assert getter_called == []


def test_parse_unmatched_link_handles_stream_without_fallback_switch(tmp_path: Path) -> None:
    playlist = b"#EXTM3U\n#EXT-X-VERSION:3\n"
    source_path = tmp_path / "video.mp4"
    source_path.write_bytes(_MP4_PREFIX)
    downloader = _FakeYtDlpDownloader(
        {"title": "", "formats": [{"format_id": "18"}]},
        source_path=source_path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            206,
            headers={
                "content-type": "application/vnd.apple.mpegurl",
                "content-range": f"bytes 0-{len(playlist) - 1}/{len(playlist)}",
            },
            content=playlist,
        )

    async def scenario() -> Any:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            return await parse_unmatched_link(
                _Service(),
                "https://93.184.216.34/master.m3u8",
                platform="",
                http=http,
                ytdlp_fallback_enabled=False,
                get_ytdlp_downloader=_async_getter(downloader),
                max_bytes=1024,
                max_duration_sec=0,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=tmp_path,
            )
        finally:
            await http.aclose()

    result = asyncio.run(scenario())
    assert result is not None
    assert result.platform.name == "yt_dlp"
    assert result.title == "流媒体视频"
    assert downloader.extract_calls
    assert downloader.plan_calls == ["https://93.184.216.34/master.m3u8"]


def test_parse_unmatched_link_stream_requires_downloader(tmp_path: Path) -> None:
    playlist = b"#EXTM3U\n"

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            206,
            headers={
                "content-type": "application/vnd.apple.mpegurl",
                "content-range": f"bytes 0-{len(playlist) - 1}/{len(playlist)}",
            },
            content=playlist,
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match="没有可用的 yt-dlp 兜底下载组件"):
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/master.m3u8",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=False,
                    get_ytdlp_downloader=None,
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())


def test_parse_unmatched_link_reports_downloader_loader_failure(tmp_path: Path) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"

    async def getter() -> Any:
        raise ImportError("missing yt-dlp")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match="加载 yt-dlp 兜底下载组件失败"):
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=getter,
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())


def test_parse_unmatched_link_builds_ytdlp_result_and_hides_signed_urls(
    tmp_path: Path,
) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    source_path = tmp_path / "video.mp4"
    source_path.write_bytes(_MP4_PREFIX)
    downloader = _FakeYtDlpDownloader(
        {
            "title": "Example Video",
            "description": "A description",
            "channel": "Example Channel",
            "duration": 12,
            "timestamp": 1700000000,
            "formats": [{"format_id": "18"}],
            "webpage_url": "https://93.184.216.34/watch",
        },
        source_path=source_path,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> tuple[Any, Path]:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            result = await parse_unmatched_link(
                _Service(),
                "https://93.184.216.34/watch",
                platform="",
                http=http,
                ytdlp_fallback_enabled=True,
                get_ytdlp_downloader=_async_getter(downloader),
                max_bytes=1024,
                max_duration_sec=60,
                download_timeout_sec=5.0,
                ffmpeg_path="",
                temp_dir=tmp_path,
            )
            assert result is not None
            video = next(
                item for item in result.contents if isinstance(item, VideoContent)
            )
            path = await video.source.get_path()
            return result, path
        finally:
            await http.aclose()

    result, path = asyncio.run(scenario())
    assert path == source_path
    assert result.platform.name == "yt_dlp"
    assert result.platform.display_name == "yt-dlp 通用解析"
    assert result.title == "Example Video"
    assert [
        item.text for item in result.contents if isinstance(item, TextContent)
    ] == ["A description"]
    assert result.author is not None
    assert result.author.name == "Example Channel"
    assert result.timestamp == 1700000000
    assert result.url == "https://93.184.216.34/watch"
    content = next(
        item for item in result.contents if isinstance(item, VideoContent)
    )
    assert content.title == "Example Video"
    assert content.duration == 12.0
    assert content.source.format == "mp4"
    assert content.source.url == ""
    assert downloader.extract_calls == [
        ("https://93.184.216.34/watch", {"no_warnings": True})
    ]
    assert downloader.plan_calls == ["https://93.184.216.34/watch"]


@pytest.mark.parametrize(
    ("raw", "max_duration", "match"),
    [
        (None, 60, "没有从这个链接提取到可下载的视频信息"),
        ({"entries": [{"id": "a"}]}, 60, "播放列表或合集"),
        ({"_type": "playlist", "formats": [{}]}, 60, "播放列表或合集"),
        ({"is_live": True, "formats": [{}]}, 60, "直播"),
        ({"live_status": "is_upcoming", "formats": [{}]}, 60, "直播"),
        ({"title": "x"}, 60, "没有从这个链接提取到可下载的视频格式"),
        ({"title": "x", "formats": [{}], "duration": 120}, 60, "媒体时长超过配置限制"),
    ],
)
def test_parse_unmatched_link_rejects_invalid_or_oversize_ytdlp_metadata(
    tmp_path: Path, raw: Any, max_duration: float, match: str
) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    downloader = _FakeYtDlpDownloader(raw, source_path=tmp_path / "video.mp4")

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match=match):
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=_async_getter(downloader),
                    max_bytes=1024,
                    max_duration_sec=max_duration,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())
    assert downloader.plan_calls == []


def test_parse_unmatched_link_maps_ytdlp_failure_and_redacts_query_secrets(
    tmp_path: Path,
) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    logger = _RecordingLogger()
    downloader = _FakeYtDlpDownloader(
        error=RuntimeError(
            "ERROR: unable to download https://example.com/v?token=supersecret&sig=abc "
            "HTTP Error 403: Forbidden"
        )
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match="拒绝访问（HTTP 403）") as exc_info:
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=_async_getter(downloader),
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                    logger=logger,
                )
            assert not isinstance(exc_info.value, CredentialRequiredError)
        finally:
            await http.aclose()

    asyncio.run(scenario())
    logged = "\n".join(logger.messages)
    assert "supersecret" not in logged
    assert "abc" not in logged


@pytest.mark.parametrize(
    ("message", "expected_reason"),
    [
        (
            "ERROR: unable to download https://example.com/v?token=supersecret&sig=abc "
            "HTTP Error 401: Unauthorized",
            "需要登录",
        ),
        (
            "ERROR: Sign in to confirm your age. Use cookies or login",
            "需要登录或 Cookie",
        ),
    ],
)
def test_parse_unmatched_link_marks_ytdlp_credential_failures(
    tmp_path: Path, message: str, expected_reason: str
) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    logger = _RecordingLogger()
    downloader = _FakeYtDlpDownloader(error=RuntimeError(message))

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(CredentialRequiredError) as exc_info:
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=_async_getter(downloader),
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                    logger=logger,
                )
            assert expected_reason in str(exc_info.value)
            assert "supersecret" not in str(exc_info.value)
        finally:
            await http.aclose()

    asyncio.run(scenario())
    assert all("supersecret" not in item for item in logger.messages)


class _PlanFailingDownloader:
    def __init__(self, raw: dict[str, Any], error: Exception) -> None:
        self.raw = raw
        self.error = error
        self.plan_calls: list[str] = []

    async def extract_raw(self, url: str, **kwargs: Any) -> dict[str, Any]:
        del url, kwargs
        return self.raw

    def download_video_relaxed(self, url: str) -> MediaSource:
        self.plan_calls.append(url)
        raise self.error


def test_parse_unmatched_link_marks_ytdlp_plan_credential_failures(
    tmp_path: Path,
) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    downloader = _PlanFailingDownloader(
        {"title": "测试视频", "url": "https://media.example/video.mp4"},
        RuntimeError("ERROR: unable to access page: HTTP Error 401: Unauthorized"),
    )

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(
                CredentialRequiredError,
                match="无法为 yt-dlp 兜底结果创建下载计划",
            ):
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=_async_getter(downloader),
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())
    assert downloader.plan_calls == ["https://93.184.216.34/watch"]


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        ("ERROR: HTTP Error 401: Unauthorized", True),
        ("ERROR: HTTP Error 403: Forbidden; please sign in", False),
        ("ERROR: Please sign in to confirm your age", True),
        ("ERROR: Login required", True),
        ("ERROR: Use cookies to access this video", True),
        ("ERROR: The request timed out", False),
    ],
)
def test_ytdlp_requires_credentials_checks_status_before_wording(
    message: str, expected: bool
) -> None:
    from video_insight_plugin.core.parse_fallback import _ytdlp_requires_credentials

    assert _ytdlp_requires_credentials(RuntimeError(message)) is expected


def test_ytdlp_failure_reason_maps_missing_ffmpeg() -> None:
    from video_insight_plugin.core.parse_fallback import _ytdlp_failure_reason

    reason = _ytdlp_failure_reason(
        RuntimeError(
            "ERROR: ffprobe and ffmpeg not found. Please install and put it in your PATH"
        )
    )
    assert "找不到 ffmpeg 或 ffprobe" in reason
    assert "ffmpeg_path" in reason


def test_parse_unmatched_link_reports_security_check_failure(tmp_path: Path) -> None:
    body = b"<!DOCTYPE html><html><body>page</body></html>"
    downloader = _FakeYtDlpDownloader(error=RuntimeError("安全校验未通过：内网或保留地址"))

    def handler(request: httpx.Request) -> httpx.Response:
        del request
        return httpx.Response(
            200, headers={"content-type": "text/html"}, content=body
        )

    async def scenario() -> None:
        http = SafeHTTP(transport=httpx.MockTransport(handler))
        try:
            with pytest.raises(InsightError, match="没有通过安全校验"):
                await parse_unmatched_link(
                    _Service(),
                    "https://93.184.216.34/watch",
                    platform="",
                    http=http,
                    ytdlp_fallback_enabled=True,
                    get_ytdlp_downloader=_async_getter(downloader),
                    max_bytes=1024,
                    max_duration_sec=0,
                    download_timeout_sec=5.0,
                    ffmpeg_path="",
                    temp_dir=tmp_path,
                )
        finally:
            await http.aclose()

    asyncio.run(scenario())
