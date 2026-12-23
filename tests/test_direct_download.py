"""video_understand 直链下载经 HttpEngine 与 SafeHTTP 的适配测试。"""

from __future__ import annotations

import asyncio

import httpx
import pytest

from video_insight_plugin.core.direct_download import download_direct_media
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.security import SafeHTTP


def _http(handler) -> SafeHTTP:
    return SafeHTTP(transport=httpx.MockTransport(handler))


def test_direct_download_writes_media_and_preserves_safe_headers(tmp_path):
    payload = b"0123456789abcdef"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            content=payload,
            headers={
                "content-type": "video/mp4",
                "content-length": str(len(payload)),
            },
        )

    async def scenario() -> object:
        http = _http(handler)
        try:
            return await download_direct_media(
                http,
                "https://93.184.216.34/videos/sample.mp4",
                tmp_path / "source",
                headers={"Referer": "https://example.com/page"},
                max_bytes=1024,
                download_timeout_sec=5.0,
            )
        finally:
            await http.aclose()

    path = asyncio.run(scenario())
    assert path == tmp_path / "source.mp4"
    assert path.read_bytes() == payload
    assert len(requests) == 1
    assert requests[0].headers["accept-encoding"] == "identity"
    assert requests[0].headers["referer"] == "https://example.com/page"
    assert "range" not in requests[0].headers
    assert not list(tmp_path.glob("*.part"))


class _FailAfterChunk(httpx.AsyncByteStream):
    async def __aiter__(self):
        yield b"01234567"
        raise httpx.ReadError("simulated connection drop")


class _ShortStream(httpx.AsyncByteStream):
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    async def __aiter__(self):
        yield self._payload


def test_direct_download_retries_httpx_transport_error(tmp_path):
    payload = b"full-transport-video"
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(
                200,
                headers={"content-type": "video/mp4", "content-length": "20"},
                stream=_FailAfterChunk(),
            )
        return httpx.Response(
            200,
            content=payload,
            headers={
                "content-type": "video/mp4",
                "content-length": str(len(payload)),
            },
        )

    async def scenario() -> object:
        http = _http(handler)
        try:
            return await download_direct_media(
                http,
                "https://93.184.216.34/video.mp4",
                tmp_path / "source",
                max_bytes=1024,
                download_timeout_sec=5.0,
            )
        finally:
            await http.aclose()

    path = asyncio.run(scenario())
    assert path == tmp_path / "source.mp4"
    assert path.read_bytes() == payload
    assert len(requests) == 2
    assert not list(tmp_path.glob("*.part"))


def test_direct_download_resumes_partial_file_after_incomplete_response(tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.headers.get("range") == "bytes=8-":
            return httpx.Response(
                206,
                content=b"89abcdef",
                headers={
                    "content-type": "video/mp4",
                    "content-length": "8",
                    "content-range": "bytes 8-15/16",
                },
            )
        return httpx.Response(
            200,
            headers={"content-type": "video/mp4", "content-length": "16"},
            stream=_ShortStream(b"01234567"),
        )

    async def scenario() -> object:
        http = _http(handler)
        try:
            return await download_direct_media(
                http,
                "https://93.184.216.34/video.mp4",
                tmp_path / "source",
                max_bytes=1024,
                download_timeout_sec=5.0,
            )
        finally:
            await http.aclose()

    path = asyncio.run(scenario())
    assert path == tmp_path / "source.mp4"
    assert path.read_bytes() == b"0123456789abcdef"
    assert len(requests) == 2
    assert requests[1].headers["range"] == "bytes=8-"
    assert not list(tmp_path.glob("*.part"))


def test_direct_download_rejects_non_media_and_hls(tmp_path):
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/json":
            return httpx.Response(
                200, text="{}", headers={"content-type": "application/json"}
            )
        return httpx.Response(
            200, content=b"#EXTM3U", headers={"content-type": "video/mp2t"}
        )

    async def scenario() -> None:
        http = _http(handler)
        try:
            with pytest.raises(InsightError, match="不是视频或音频"):
                await download_direct_media(
                    http,
                    "https://93.184.216.34/json",
                    tmp_path / "json",
                    max_bytes=1024,
                )
            with pytest.raises(InsightError, match="HLS/DASH"):
                await download_direct_media(
                    http,
                    "https://93.184.216.34/stream.m3u8",
                    tmp_path / "stream",
                    max_bytes=1024,
                )
            assert not list(tmp_path.glob("*.part"))
            assert not (tmp_path / "json.mp4").exists()
            assert not (tmp_path / "stream.mp4").exists()
        finally:
            await http.aclose()

    asyncio.run(scenario())


def test_direct_download_blocks_redirect_to_private_address(tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            302, headers={"location": "http://127.0.0.1/secret.mp4"}
        )

    async def scenario() -> None:
        http = _http(handler)
        try:
            with pytest.raises(InsightError, match="内网或保留地址"):
                await download_direct_media(
                    http,
                    "https://93.184.216.34/redirect",
                    tmp_path / "redirect",
                    max_bytes=1024,
                )
            assert len(requests) == 1
            assert not list(tmp_path.glob("*.part"))
        finally:
            await http.aclose()

    asyncio.run(scenario())


def test_direct_download_reports_incomplete_and_oversize_without_partial(tmp_path):
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/large":
            return httpx.Response(
                200,
                headers={"content-type": "video/mp4", "content-length": "2048"},
                content=b"v" * 2048,
            )
        return httpx.Response(
            200,
            headers={"content-type": "video/mp4", "content-length": "8"},
            stream=_ShortStream(b"abc"),
        )

    async def scenario() -> None:
        http = _http(handler)
        try:
            with pytest.raises(InsightError, match="媒体下载不完整"):
                await download_direct_media(
                    http,
                    "https://93.184.216.34/incomplete",
                    tmp_path / "incomplete",
                    max_bytes=1024,
                    download_timeout_sec=5.0,
                )
            with pytest.raises(InsightError, match="大小超过"):
                await download_direct_media(
                    http,
                    "https://93.184.216.34/large",
                    tmp_path / "large",
                    max_bytes=1024,
                )
            assert len(requests) == 3
            assert not list(tmp_path.glob("*.part"))
            assert not (tmp_path / "incomplete.mp4").exists()
            assert not (tmp_path / "large.mp4").exists()
        finally:
            await http.aclose()

    asyncio.run(scenario())
