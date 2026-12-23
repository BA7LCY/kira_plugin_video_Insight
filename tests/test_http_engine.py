"""HTTP 单连接下载引擎：探测、续传、超时、重试、取消与合并。"""

from __future__ import annotations

import asyncio
from hashlib import md5
from pathlib import Path
from typing import Any

import pytest

from _parser_support import make_engine_config
from video_insight_plugin.core.parser_engine.downloaders.aiohttp import AiohttpDownloader
from video_insight_plugin.core.parser_engine.downloaders.http_engine import (
    HttpEngine,
    ProbeResult,
)
from video_insight_plugin.core.parser_engine.exception import (
    DownloadException,
    SizeLimitException,
)

VIDEO_URL = "https://media.example.test/video.mp4"
AUDIO_URL = "https://media.example.test/audio.m4s"


class _Body:
    def __init__(
        self,
        chunks: tuple[bytes, ...] = (),
        *,
        delay: float = 0.0,
        delays: tuple[float, ...] | None = None,
    ) -> None:
        self.chunks = list(chunks)
        self.delay = delay
        self.delays = delays
        self.reads = 0

    async def iter_chunked(self, size: int):
        for index, chunk in enumerate(self.chunks):
            wait = (
                self.delays[index]
                if self.delays is not None and index < len(self.delays)
                else self.delay
            )
            if wait:
                await asyncio.sleep(wait)
            self.reads += 1
            yield chunk


class _Response:
    def __init__(
        self,
        *,
        status: int = 200,
        headers: dict[str, str] | None = None,
        chunks: tuple[bytes, ...] = (),
        chunk_delay: float = 0.0,
        chunk_delays: tuple[float, ...] | None = None,
        enter_delay: float = 0.0,
        entered: asyncio.Event | None = None,
    ) -> None:
        self.status = status
        self.headers = dict(headers or {})
        self.content = _Body(chunks, delay=chunk_delay, delays=chunk_delays)
        self.enter_delay = enter_delay
        self.entered = entered

    async def __aenter__(self):
        if self.enter_delay:
            await asyncio.sleep(self.enter_delay)
        if self.entered is not None:
            self.entered.set()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        return False


class _Server:
    def __init__(self, responses: list[Any]) -> None:
        self.responses = list(responses)
        self.requests: list[dict[str, Any]] = []

    def open(self, url: str, headers: dict[str, str]) -> _Response:
        self.requests.append({"url": url, "headers": dict(headers)})
        if not self.responses:
            raise AssertionError("测试服务器收到了预期之外的请求")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


def _plan(
    config,
    *,
    url: str = VIDEO_URL,
    file_name: str = "video.mp4",
    backup_urls: tuple[str, ...] = (),
    retries: int = 0,
    max_size: int | None = None,
):
    return AiohttpDownloader(config).build_download_plan(
        url,
        file_name=file_name,
        backup_urls=backup_urls,
        retries=retries,
        max_size=max_size,
    )


def _partial(target: Path, url: str) -> Path:
    digest = md5(url.encode()).hexdigest()[:8]
    return target.with_name(f".{target.name}.{digest}.part")


def _names(directory: Path) -> list[str]:
    return sorted(path.name for path in directory.iterdir())


def _engine(config, server: _Server, **kwargs) -> HttpEngine:
    kwargs.setdefault("retry_delay", 0.0)
    return HttpEngine(
        config,
        open_response=server.open,
        retryable_errors=(ConnectionError,),
        **kwargs,
    )


def test_probe_uses_one_range_request_and_parses_response(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = AiohttpDownloader(config)
        track = downloader.build_download_plan(
            "https://media.example.test/probe.mp4",
            headers={
                "Range": "bytes=5-9",
                "If-Range": "etag",
                "Authorization": "Bearer secret",
            },
        ).tracks[0]
        cases = [
            (
                _Response(
                    status=206,
                    headers={
                        "Content-Range": "bytes 0-0/2048",
                        "Content-Length": "1",
                    },
                    chunks=(b"x",),
                ),
                ProbeResult(size=2048, accepts_range=True),
            ),
            (
                _Response(status=200, headers={"Content-Length": "4096"}),
                ProbeResult(size=4096, accepts_range=False),
            ),
            (_Response(status=404), ProbeResult()),
            (
                _Response(
                    status=206,
                    headers={
                        "Content-Range": "bytes 2-2/2048",
                        "Content-Length": "1",
                    },
                ),
                ProbeResult(),
            ),
        ]
        server = _Server([response for response, _ in cases])
        engine = _engine(config, server, probe_timeout=1.0)
        for _, expected in cases:
            assert await engine.probe(track) == expected
        assert len(server.requests) == len(cases)
        for request in server.requests:
            headers = request["headers"]
            assert headers["Range"] == "bytes=0-0"
            assert headers["Accept-Encoding"] == "identity"
            assert "If-Range" not in headers
            assert headers["Authorization"] == "Bearer secret"

        timeout_server = _Server(
            [
                _Response(
                    status=200,
                    headers={"Content-Length": "10"},
                    enter_delay=0.2,
                )
            ]
        )
        timeout_engine = _engine(config, timeout_server, probe_timeout=0.01)
        assert await timeout_engine.probe(track) == ProbeResult()

    asyncio.run(scenario())


def test_download_resumes_partial_with_range(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        target = config.temp_dir / "video.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        partial = _partial(target, VIDEO_URL)
        partial.write_bytes(b"abc")
        server = _Server(
            [
                _Response(
                    status=206,
                    headers={
                        "Content-Range": "bytes 3-5/6",
                        "Content-Length": "3",
                        "Content-Type": "video/mp4",
                    },
                    chunks=(b"def",),
                )
            ]
        )
        path = await _engine(config, server).download(_plan(config))
        assert path == target
        assert target.read_bytes() == b"abcdef"
        assert server.requests[0]["headers"]["Range"] == "bytes=3-"
        assert server.requests[0]["headers"]["Accept-Encoding"] == "identity"
        assert "If-Range" not in server.requests[0]["headers"]
        assert _names(config.temp_dir) == ["video.mp4"]

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("headers", "message"),
    [
        ({"Content-Length": "3"}, "服务器未返回分段响应范围"),
        (
            {"Content-Range": "bytes 2-5/6", "Content-Length": "4"},
            "服务器返回的分段起始位置与请求不一致",
        ),
        (
            {"Content-Range": "bytes 3-5/6", "Content-Length": "2"},
            "服务器返回的分段长度与 Content-Range 不一致",
        ),
        (
            {"Content-Range": "bytes 3-5/*", "Content-Length": "3"},
            "服务器返回的分段响应缺少总大小",
        ),
    ],
)
def test_download_rejects_invalid_range_response(tmp_path, headers, message):
    async def scenario():
        config = make_engine_config(tmp_path)
        target = config.temp_dir / "video.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        _partial(target, VIDEO_URL).write_bytes(b"abc")
        server = _Server(
            [_Response(status=206, headers=headers, chunks=(b"def",))]
        )
        with pytest.raises(DownloadException) as caught:
            await _engine(config, server).download(_plan(config))
        assert str(caught.value) == message
        assert len(server.requests) == 1
        assert not target.exists()
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_restarts_when_server_ignores_range(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        target = config.temp_dir / "video.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        _partial(target, VIDEO_URL).write_bytes(b"abc")
        server = _Server(
            [
                _Response(
                    headers={"Content-Length": "5", "Content-Type": "video/mp4"},
                    chunks=(b"he", b"llo"),
                )
            ]
        )
        path = await _engine(config, server).download(_plan(config))
        assert path == target
        assert target.read_bytes() == b"hello"
        assert server.requests[0]["headers"]["Range"] == "bytes=3-"
        assert _names(config.temp_dir) == ["video.mp4"]

    asyncio.run(scenario())


def test_download_detects_truncated_response_and_cleans_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [
                _Response(
                    headers={"Content-Length": "8", "Content-Type": "video/mp4"},
                    chunks=(b"abc",),
                )
            ]
        )
        with pytest.raises(DownloadException) as caught:
            await _engine(config, server).download(_plan(config))
        assert str(caught.value) == "媒体下载不完整（已接收 3/8 字节）"
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_retries_incomplete_response_with_range_resume(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [
                _Response(
                    headers={"Content-Length": "8"},
                    chunks=(b"abc",),
                ),
                _Response(
                    status=206,
                    headers={
                        "Content-Range": "bytes 3-7/8",
                        "Content-Length": "5",
                    },
                    chunks=(b"defgh",),
                ),
            ]
        )
        path = await _engine(config, server).download(_plan(config, retries=1))
        assert path.read_bytes() == b"abcdefgh"
        assert len(server.requests) == 2
        assert server.requests[0]["headers"].get("Range") is None
        assert server.requests[1]["headers"]["Range"] == "bytes=3-"
        assert _names(config.temp_dir) == ["video.mp4"]

    asyncio.run(scenario())


def test_download_permanent_http_error_is_not_retried(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server([_Response(status=403)])
        with pytest.raises(DownloadException) as caught:
            await _engine(config, server).download(_plan(config, retries=3))
        assert str(caught.value) == "服务器返回 HTTP 403，下载失败"
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_transient_http_errors_are_retried_finitely(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        success_server = _Server(
            [
                _Response(status=503),
                _Response(status=503),
                _Response(headers={"Content-Length": "2"}, chunks=(b"ok",)),
            ]
        )
        path = await _engine(config, success_server).download(
            _plan(config, retries=2)
        )
        assert path.read_bytes() == b"ok"
        assert len(success_server.requests) == 3

        failing_server = _Server([_Response(status=503) for _ in range(3)])
        with pytest.raises(DownloadException) as caught:
            await _engine(config, failing_server).download(
                _plan(config, file_name="failing.mp4", retries=2)
            )
        assert str(caught.value) == "服务器返回 HTTP 503，下载失败"
        assert len(failing_server.requests) == 3
        assert _names(config.temp_dir) == ["video.mp4"]

    asyncio.run(scenario())


def test_download_retries_transport_error_after_backup_or_retry(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [
                ConnectionResetError("连接被重置"),
                _Response(headers={"Content-Length": "2"}, chunks=(b"ok",)),
            ]
        )
        path = await _engine(config, server).download(_plan(config, retries=1))
        assert path.read_bytes() == b"ok"
        assert len(server.requests) == 2

    asyncio.run(scenario())


def test_download_falls_back_to_backup_url(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        backup = "https://backup.example.test/video.mp4"
        server = _Server(
            [
                _Response(status=404),
                _Response(headers={"Content-Length": "2"}, chunks=(b"ok",)),
            ]
        )
        path = await _engine(config, server).download(
            _plan(config, backup_urls=(backup,))
        )
        assert path.read_bytes() == b"ok"
        assert [request["url"] for request in server.requests] == [
            VIDEO_URL,
            backup,
        ]
        assert _names(config.temp_dir) == ["video.mp4"]

    asyncio.run(scenario())


def test_download_enforces_stall_timeout_and_cleans_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [
                _Response(
                    headers={"Content-Length": "6"},
                    chunks=(b"abc", b"def"),
                    chunk_delays=(0.0, 0.2),
                )
            ]
        )
        engine = _engine(
            config, server, request_timeout=5.0, stall_timeout=0.02
        )
        with pytest.raises(DownloadException) as caught:
            await engine.download(_plan(config))
        assert str(caught.value) == "下载超时，请稍后重试"
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_enforces_request_timeout_and_cleans_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [
                _Response(
                    headers={"Content-Length": "6"},
                    chunks=(b"abc", b"def"),
                    chunk_delays=(0.2, 0.0),
                )
            ]
        )
        engine = _engine(
            config, server, request_timeout=0.02, stall_timeout=5.0
        )
        with pytest.raises(DownloadException) as caught:
            await engine.download(_plan(config))
        assert str(caught.value) == "下载超时，请稍后重试"
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_rejects_declared_size_over_limit(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [_Response(headers={"Content-Length": "20"})]
        )
        with pytest.raises(SizeLimitException):
            await _engine(config, server).download(_plan(config, max_size=10))
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_rejects_stream_size_over_limit(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        server = _Server(
            [_Response(chunks=(b"1234", b"5678"))]
        )
        with pytest.raises(SizeLimitException):
            await _engine(config, server).download(_plan(config, max_size=5))
        assert len(server.requests) == 1
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_rejects_resumed_partial_over_limit(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        target = config.temp_dir / "video.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        _partial(target, VIDEO_URL).write_bytes(b"123456")
        server = _Server([])
        with pytest.raises(SizeLimitException):
            await _engine(config, server).download(_plan(config, max_size=5))
        assert server.requests == []
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_download_cancellation_cleans_partial(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        target = config.temp_dir / "video.mp4"
        target.parent.mkdir(parents=True, exist_ok=True)
        _partial(target, VIDEO_URL).write_bytes(b"abc")
        entered = asyncio.Event()
        server = _Server(
            [
                _Response(
                    status=206,
                    headers={
                        "Content-Range": "bytes 3-5/6",
                        "Content-Length": "3",
                    },
                    chunks=(b"def",),
                    chunk_delays=(1.0,),
                    entered=entered,
                )
            ]
        )
        engine = _engine(
            config, server, request_timeout=5.0, stall_timeout=5.0
        )
        task = asyncio.create_task(engine.download(_plan(config)))
        await asyncio.wait_for(entered.wait(), timeout=1.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert len(server.requests) == 1
        assert not target.exists()
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())


def test_http_engine_downloads_and_merges_av_plan(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path)
        downloader = AiohttpDownloader(config)
        output_path = config.temp_dir / "merged.mp4"
        plan = downloader.build_merge_plan(
            VIDEO_URL,
            AUDIO_URL,
            output_path=output_path,
            check_total_size=False,
            duration=10.0,
            max_duration=config.max_duration,
        )
        requests: list[str] = []

        def open_response(url: str, headers: dict[str, str]) -> _Response:
            requests.append(url)
            if url == VIDEO_URL:
                return _Response(
                    headers={"Content-Length": "5", "Content-Type": "video/mp4"},
                    chunks=(b"video",),
                )
            if url == AUDIO_URL:
                return _Response(
                    headers={"Content-Length": "5", "Content-Type": "audio/mp4"},
                    chunks=(b"audio",),
                )
            raise AssertionError(url)

        merged: list[tuple[bytes, bytes, Path]] = []

        async def merger(*, v_path: Path, a_path: Path, output_path: Path):
            merged.append((v_path.read_bytes(), a_path.read_bytes(), output_path))
            output_path.write_bytes(v_path.read_bytes() + a_path.read_bytes())

        engine = HttpEngine(
            config,
            open_response=open_response,
            merger=merger,
            retry_delay=0.0,
        )
        path = await engine.download(plan)
        assert path == output_path
        assert output_path.read_bytes() == b"videoaudio"
        assert sorted(requests) == sorted([VIDEO_URL, AUDIO_URL])
        assert merged == [(b"video", b"audio", output_path)]
        assert _names(config.temp_dir) == ["merged.mp4"]

    asyncio.run(scenario())


def test_merge_plan_checks_combined_size_before_download(tmp_path):
    async def scenario():
        config = make_engine_config(tmp_path, max_size=10)
        downloader = AiohttpDownloader(config)
        output_path = config.temp_dir / "merged.mp4"
        plan = downloader.build_merge_plan(
            VIDEO_URL,
            AUDIO_URL,
            output_path=output_path,
            check_total_size=True,
        )
        probes: list[tuple[str, dict[str, str]]] = []

        def open_response(url: str, headers: dict[str, str]) -> _Response:
            probes.append((url, dict(headers)))
            size = 6 if url == VIDEO_URL else 5
            return _Response(
                status=206,
                headers={
                    "Content-Range": f"bytes 0-0/{size}",
                    "Content-Length": "1",
                },
                chunks=(b"x",),
            )

        async def merger(**kwargs):
            raise AssertionError("超过合并大小上限后不应调用合并器")

        engine = HttpEngine(
            config,
            open_response=open_response,
            merger=merger,
            retry_delay=0.0,
        )
        with pytest.raises(SizeLimitException):
            await engine.download(plan)
        assert len(probes) == 2
        assert sorted(url for url, _ in probes) == sorted([VIDEO_URL, AUDIO_URL])
        assert all(headers["Range"] == "bytes=0-0" for _, headers in probes)
        assert _names(config.temp_dir) == []

    asyncio.run(scenario())
