"""CurlCffi 与 HTTPX 下载器：计划生成和 HttpEngine 执行。"""

from __future__ import annotations

import asyncio
from typing import Any

import pytest

from _parser_support import make_engine_config
from video_insight_plugin.core.parser_engine.downloaders.curl_cffi import (
    CurlCffiDownloader,
)
from video_insight_plugin.core.parser_engine.downloaders.httpx import HttpxDownloader
from video_insight_plugin.core.parser_engine.exception import DownloadException
from video_insight_plugin.core.parser_engine.utils.media_files import generate_file_name

VIDEO_URL = "https://media.example.test/video.mp4"
BACKUP_URL = "https://backup.example.test/video.mp4"


class _RawResponse:
    """同时提供 curl_cffi 与 HTTPX 使用的流式接口。"""

    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: tuple[bytes, ...] = (),
    ) -> None:
        self.status_code = status
        self.headers = dict(headers or {})
        self.chunks = chunks
        self.chunk_sizes: list[int | None] = []

    async def aiter_content(self):
        for chunk in self.chunks:
            yield chunk

    async def aiter_bytes(self, chunk_size: int | None = None):
        self.chunk_sizes.append(chunk_size)
        for chunk in self.chunks:
            yield chunk


class _StreamContext:
    def __init__(
        self,
        client: "_FakeClient",
        response: _RawResponse,
        method: str,
        url: str,
        kwargs: dict[str, Any],
    ) -> None:
        self.client = client
        self.response = response
        self.method = method
        self.url = url
        self.kwargs = kwargs

    async def __aenter__(self) -> _RawResponse:
        self.client.calls.append(
            {"method": self.method, "url": self.url, **self.kwargs}
        )
        return self.response

    async def __aexit__(self, exc_type, exc, tb) -> bool:
        return False


class _FakeClient:
    """模拟 curl_cffi.AsyncSession 与 httpx.AsyncClient 的 stream 接口。"""

    def __init__(self, responses: list[_RawResponse]) -> None:
        self.responses = list(responses)
        self.calls: list[dict[str, Any]] = []
        self.closed = False

    def stream(self, method: str, url: str, **kwargs: Any) -> _StreamContext:
        if not self.responses:
            raise AssertionError("测试客户端收到了预期之外的请求")
        return _StreamContext(self, self.responses.pop(0), method, url, kwargs)

    async def close(self) -> None:
        self.closed = True

    async def aclose(self) -> None:
        self.closed = True


def test_curl_cffi_builds_http_plans_with_request_options(tmp_path):
    config = make_engine_config(tmp_path, max_size=5000)
    downloader = CurlCffiDownloader(
        config,
        headers={"User-Agent": "test-agent", "Cookie": "session=secret"},
        impersonate="chrome136",
    )
    default_plan = downloader.build_download_plan(VIDEO_URL)
    assert default_plan.backend == "http"
    assert default_plan.merge == "none"
    assert default_plan.output_path == config.temp_dir / generate_file_name(VIDEO_URL)
    assert default_plan.max_size == 5000
    assert default_plan.retries == config.network.download_retry_times
    assert default_plan.options == {}
    default_track = default_plan.tracks[0]
    assert default_track.kind == "video"
    assert default_track.url == VIDEO_URL
    assert default_track.file_name is None
    assert default_track.max_size == 5000
    assert default_track.headers == downloader.default_headers
    assert default_track.headers is not downloader.default_headers

    plan = downloader.build_download_plan(
        "https://media.example.test/download",
        file_name="clip.mp4",
        headers={"Referer": "https://example.test/"},
        impersonate="chrome124",
        backup_urls=(BACKUP_URL,),
        retries=2,
        kind="image",
    )
    assert plan.options == {"impersonate": "chrome124"}
    assert plan.retries == 2
    assert plan.output_path == config.temp_dir / "clip.mp4"
    track = plan.tracks[0]
    assert track.kind == "image"
    assert track.url == "https://media.example.test/download"
    assert track.backup_urls == (BACKUP_URL,)
    assert track.headers == {"Referer": "https://example.test/"}
    assert track.headers is not downloader.default_headers
    assert track.file_name == "clip.mp4"
    assert downloader.default_headers == {
        "User-Agent": "test-agent",
        "Cookie": "session=secret",
    }

    source = downloader.download(VIDEO_URL)
    assert source.plan is not None
    assert source.plan.backend == "http"
    assert source.plan.options == {}
    assert source.plan.tracks[0].headers == downloader.default_headers


def test_curl_cffi_executes_plan_through_http_engine(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = CurlCffiDownloader(config)
        client = _FakeClient(
            [
                _RawResponse(
                    headers={
                        "Content-Length": "5",
                        "Content-Type": "video/mp4",
                    },
                    chunks=(b"he", b"llo"),
                )
            ]
        )
        downloader._client = client
        plan = downloader.build_download_plan(
            VIDEO_URL,
            file_name="clip.mp4",
            headers={"Referer": "https://example.test/"},
            impersonate="chrome124",
        )
        path = await downloader.execute_plan(plan)
        assert path == config.temp_dir / "clip.mp4"
        assert path.read_bytes() == b"hello"
        assert sorted(item.name for item in config.temp_dir.iterdir()) == ["clip.mp4"]
        assert len(client.calls) == 1
        call = client.calls[0]
        assert call["method"] == "GET"
        assert call["url"] == VIDEO_URL
        assert call["headers"]["Referer"] == "https://example.test/"
        assert call["headers"]["Accept-Encoding"] == "identity"
        assert "Range" not in call["headers"]
        assert call["impersonate"] == "chrome124"
        assert client.closed is False

        await downloader.close()
        assert client.closed is True
        assert downloader._client is None
        await downloader.close()
        assert client.closed is True

    asyncio.run(scenario())


def test_curl_cffi_maps_http_errors_and_removes_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = CurlCffiDownloader(config)
        client = _FakeClient(
            [
                _RawResponse(status=404),
                _RawResponse(status=403),
            ]
        )
        downloader._client = client
        with pytest.raises(DownloadException) as unavailable:
            await downloader.execute_plan(
                downloader.build_download_plan(
                    VIDEO_URL, file_name="missing.mp4", retries=3
                )
            )
        assert str(unavailable.value) == "媒体地址不可用（服务器返回 404 或 410）"
        with pytest.raises(DownloadException) as forbidden:
            await downloader.execute_plan(
                downloader.build_download_plan(
                    VIDEO_URL, file_name="forbidden.mp4", retries=3
                )
            )
        assert str(forbidden.value) == "服务器返回 HTTP 403，下载失败"
        assert len(client.calls) == 2
        assert list(config.temp_dir.iterdir()) == []

    asyncio.run(scenario())


def test_httpx_builds_http_plans_and_copies_headers(tmp_path):
    config = make_engine_config(tmp_path, max_size=6000)
    downloader = HttpxDownloader(
        config,
        headers={"User-Agent": "custom-agent", "Cookie": "session=secret"},
    )
    plan = downloader.build_download_plan(
        "https://media.example.test/stream",
        file_name="clip.mp4",
        backup_urls=(BACKUP_URL,),
        retries=4,
        kind="image",
    )
    assert plan.backend == "http"
    assert plan.merge == "none"
    assert plan.output_path == config.temp_dir / "clip.mp4"
    assert plan.max_size == 6000
    assert plan.retries == 4
    assert plan.options == {}
    track = plan.tracks[0]
    assert track.kind == "image"
    assert track.backup_urls == (BACKUP_URL,)
    assert track.headers == downloader.default_headers
    assert track.headers is not downloader.default_headers
    assert track.file_name == "clip.mp4"
    assert track.max_size == 6000
    assert downloader.default_headers == {
        "User-Agent": "custom-agent",
        "Cookie": "session=secret",
    }

    override_plan = downloader.build_download_plan(
        VIDEO_URL,
        headers={"Referer": "https://example.test/"},
        max_size=2048,
    )
    assert override_plan.max_size == 2048
    assert override_plan.tracks[0].max_size == 2048
    assert override_plan.tracks[0].headers == {"Referer": "https://example.test/"}
    assert override_plan.tracks[0].kind == "video"
    assert downloader.default_headers == {
        "User-Agent": "custom-agent",
        "Cookie": "session=secret",
    }

    source = downloader.download(VIDEO_URL)
    assert source.plan is not None
    assert source.plan.backend == "http"
    assert source.plan.max_size == 6000
    assert source.plan.tracks[0].headers == downloader.default_headers


def test_httpx_executes_plan_through_http_engine(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = HttpxDownloader(config)
        client = _FakeClient(
            [
                _RawResponse(
                    headers={
                        "Content-Length": "5",
                        "Content-Type": "video/mp4",
                    },
                    chunks=(b"he", b"llo"),
                )
            ]
        )
        downloader._client = client
        plan = downloader.build_download_plan(
            VIDEO_URL,
            file_name="clip.mp4",
            headers={"Referer": "https://example.test/"},
        )
        path = await downloader.execute_plan(plan)
        assert path == config.temp_dir / "clip.mp4"
        assert path.read_bytes() == b"hello"
        assert sorted(item.name for item in config.temp_dir.iterdir()) == ["clip.mp4"]
        assert len(client.calls) == 1
        call = client.calls[0]
        assert call["method"] == "GET"
        assert call["url"] == VIDEO_URL
        assert call["headers"]["Referer"] == "https://example.test/"
        assert call["headers"]["Accept-Encoding"] == "identity"
        assert "Range" not in call["headers"]
        assert "impersonate" not in call
        assert client.closed is False

        await downloader.close()
        assert client.closed is True
        assert downloader._client is None
        await downloader.close()
        assert client.closed is True

    asyncio.run(scenario())


def test_httpx_maps_http_errors_and_removes_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = HttpxDownloader(config)
        client = _FakeClient(
            [
                _RawResponse(status=404),
                _RawResponse(status=503),
            ]
        )
        downloader._client = client
        with pytest.raises(DownloadException) as unavailable:
            await downloader.execute_plan(
                downloader.build_download_plan(
                    VIDEO_URL, file_name="missing.mp4", retries=2
                )
            )
        assert str(unavailable.value) == "媒体地址不可用（服务器返回 404 或 410）"
        with pytest.raises(DownloadException) as server_error:
            await downloader.execute_plan(
                downloader.build_download_plan(
                    VIDEO_URL, file_name="busy.mp4", retries=0
                )
            )
        assert str(server_error.value) == "服务器返回 HTTP 503，下载失败"
        assert len(client.calls) == 2
        assert list(config.temp_dir.iterdir()) == []

    asyncio.run(scenario())
