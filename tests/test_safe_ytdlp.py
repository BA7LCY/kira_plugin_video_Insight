"""逐跳安全校验的 yt-dlp 请求处理器与 HLS/DASH 下载测试。"""

from __future__ import annotations

import asyncio
import gzip
import http.client
import json
import subprocess
import threading
from contextlib import contextmanager
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import requests
import urllib3
from yt_dlp.cookies import YoutubeDLCookieJar
from yt_dlp.networking import Request
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError as YtHTTPError,
    IncompleteRead,
    ProxyError as YtProxyError,
    RequestError,
    SSLError as YtSSLError,
    TransportError,
    UnsupportedRequest,
)

from _parser_support import make_engine_config
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.parser_engine.models import VideoContent
from video_insight_plugin.core.parse_fallback import parse_unmatched_link
from video_insight_plugin.core.safe_ytdlp import (
    SafeRequestsRH,
    SafeYtDlpDownloader,
    SafeYoutubeDL,
    ThreadedURLGuard,
    _SafeResponse,
)
from video_insight_plugin.core.security import SafeHTTP

_VIDEO_BYTES = b"\x00\x00\x00\x18ftypmp42" + b"0123456789abcdef"


class _YdlLogger:
    def debug(self, message: str) -> None:
        del message

    def warning(self, message: str) -> None:
        del message

    def error(self, message: str) -> None:
        del message


class _RecordingGuard:
    def __init__(self, *, max_redirects: int = 3, blocked: str = "") -> None:
        self.max_redirects = max_redirects
        self.blocked = blocked
        self.checked: list[str] = []

    def check(self, url: str) -> None:
        self.checked.append(url)
        if self.blocked and url.startswith(self.blocked):
            raise InsightError("目标地址位于内网或保留地址")


class _RouteHandler(SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        del format, args

    def guess_type(self, path: str) -> str:
        if path.endswith(".m3u8"):
            return "application/vnd.apple.mpegurl"
        if path.endswith(".mpd"):
            return "application/dash+xml"
        if path.endswith(".ts"):
            return "video/mp2t"
        if path.endswith(".m4s"):
            return "video/iso.segment"
        return super().guess_type(path)

    def _send_payload(
        self,
        status: int,
        payload: bytes = b"",
        *,
        content_type: str = "application/octet-stream",
        headers: dict[str, str] | None = None,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(payload)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(payload)

    def _echo(self) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length else b""
        payload = {
            "method": self.command,
            "body": body.decode("utf-8", "replace"),
            "content-type": self.headers.get("Content-Type", ""),
            "user-agent": self.headers.get("User-Agent", ""),
            "accept": self.headers.get("Accept", ""),
            "accept-encoding": self.headers.get("Accept-Encoding", ""),
            "x-test": self.headers.get("X-Test", ""),
        }
        self._send_payload(
            200,
            json.dumps(payload).encode("utf-8"),
            content_type="application/json",
        )

    def _redirect(self) -> bool:
        path = urlsplit(self.path).path
        redirects = {
            "/redirect": "/video.mp4",
            "/redirect-echo": "/header-echo",
            "/redirect-post": "/echo",
            "/redirect-loop": "/redirect-loop",
        }
        if path == "/redirect-307":
            status, location = 307, "/echo"
        elif path in redirects:
            status, location = 302, redirects[path]
        else:
            return False
        # Drain a request body before replying so the kept-alive connection is not
        # left with unread POST data ahead of the next request. Only redirects drain:
        # /echo and /header-echo handle POST bodies themselves.
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        self._send_payload(status, headers={"Location": location})
        return True

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/video.mp4":
            self._send_payload(200, _VIDEO_BYTES, content_type="video/mp4")
            return
        if path == "/gzip":
            self._send_payload(
                200,
                gzip.compress(_VIDEO_BYTES),
                content_type="video/mp4",
                headers={"Content-Encoding": "gzip"},
            )
            return
        if path in ("/echo", "/header-echo"):
            self._echo()
            return
        if path == "/missing":
            self._send_payload(404, b"missing", content_type="text/plain")
            return
        if self._redirect():
            return
        super().do_GET()

    def do_POST(self) -> None:
        if self._redirect():
            return
        if urlsplit(self.path).path in ("/echo", "/header-echo"):
            self._echo()
            return
        self._send_payload(404, b"missing", content_type="text/plain")


@contextmanager
def _serve_directory(root: Path):
    handler = partial(_RouteHandler, directory=str(root))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    server.daemon_threads = True
    thread = threading.Thread(
        target=server.serve_forever,
        kwargs={"poll_interval": 0.05},
        daemon=True,
    )
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_port}"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def _handler(guard: Any) -> SafeRequestsRH:
    return SafeRequestsRH(
        guard=guard,
        logger=_YdlLogger(),
        headers={},
        timeout=5.0,
    )


class _FakeRaw:
    def __init__(
        self,
        *,
        chunks: list[bytes] | None = None,
        error: BaseException | None = None,
    ) -> None:
        self.chunks = list(chunks or [])
        self.error = error
        self.calls: list[tuple[int | None, bool]] = []
        self.closed = False

    def read(self, amount: int | None = None, decode_content: bool = False) -> bytes:
        self.calls.append((amount, decode_content))
        if self.error is not None:
            raise self.error
        if self.chunks:
            return self.chunks.pop(0)
        self.closed = True
        return b""

    def close(self) -> None:
        self.closed = True


class _FakeRequestsResponse:
    def __init__(self, raw: _FakeRaw) -> None:
        self.raw = raw
        self.headers: dict[str, str] = {}
        self.url = "https://example.com/video.mp4"
        self.status_code = 200
        self.reason = "OK"


class _FailingSession:
    def __init__(self, error: BaseException) -> None:
        self.error = error
        self.cookies: Any = None
        self.closed = False

    def request(self, **kwargs: Any) -> Any:
        del kwargs
        raise self.error

    def close(self) -> None:
        self.closed = True


class _AsyncGetter:
    def __init__(self, downloader: Any) -> None:
        self.downloader = downloader

    async def __call__(self) -> Any:
        return self.downloader


class _UnmatchedService:
    async def match_platform(self, text: str) -> str:
        del text
        return ""

    async def disabled_platform_name(self, text: str) -> str:
        del text
        return ""


def _generate_stream_fixture(kind: str, ffmpeg: str, root: Path) -> Path:
    directory = root / kind
    directory.mkdir()
    command = [
        ffmpeg,
        "-y",
        "-hide_banner",
        "-loglevel",
        "error",
        "-nostdin",
        "-f",
        "lavfi",
        "-i",
        "testsrc2=duration=2:size=160x120:rate=15",
        "-f",
        "lavfi",
        "-i",
        "sine=frequency=440:duration=2",
        "-c:v",
        "libx264",
        "-preset",
        "ultrafast",
        "-pix_fmt",
        "yuv420p",
        "-c:a",
        "aac",
        "-b:a",
        "64k",
        "-shortest",
    ]
    if kind == "hls":
        output_name = "index.m3u8"
        command.extend(
            [
                "-f",
                "hls",
                "-hls_time",
                "1",
                "-hls_playlist_type",
                "vod",
                "-hls_segment_filename",
                "seg%d.ts",
                output_name,
            ]
        )
    else:
        output_name = "manifest.mpd"
        command.extend(["-f", "dash", "-seg_duration", "1", output_name])
    result = subprocess.run(
        command,
        cwd=str(directory),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    output = directory / output_name
    assert output.is_file()
    return output


def _ffprobe_stream_types(ffprobe: str, path: Path) -> set[str]:
    result = subprocess.run(
        [
            ffprobe,
            "-v",
            "error",
            "-show_entries",
            "stream=codec_type",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    streams = json.loads(result.stdout).get("streams") or []
    return {str(stream.get("codec_type") or "") for stream in streams}


def test_threaded_url_guard_checks_public_addresses_and_closes():
    http = SafeHTTP()
    guard = ThreadedURLGuard.from_safe_http(http)
    try:
        guard.check("https://93.184.216.34/video.mp4")
        with pytest.raises(InsightError, match="内网|保留"):
            guard.check("http://127.0.0.1/video.mp4")
    finally:
        guard.close()
    guard.close()
    with pytest.raises(InsightError, match="已停止"):
        guard.check("https://93.184.216.34/video.mp4")


def test_safe_response_reads_decoded_chunks():
    raw = _FakeRaw(chunks=[b"abc", b"def"])
    response = _SafeResponse(_FakeRequestsResponse(raw))
    assert response.read() == b"abcdef"
    assert raw.calls == [(1 << 20, True), (1 << 20, True), (1 << 20, True)]


def test_safe_response_maps_ssl_and_incomplete_read_errors():
    ssl_raw = _FakeRaw(error=urllib3.exceptions.SSLError("bad handshake"))
    with pytest.raises(YtSSLError):
        _SafeResponse(_FakeRequestsResponse(ssl_raw)).read()

    incomplete = http.client.IncompleteRead(b"ab", 10)
    protocol_raw = _FakeRaw(error=urllib3.exceptions.ProtocolError("short", incomplete))
    with pytest.raises(IncompleteRead) as error:
        _SafeResponse(_FakeRequestsResponse(protocol_raw)).read()
    assert error.value.partial == 2
    assert error.value.expected == 10

    broken_raw = _FakeRaw(error=urllib3.exceptions.HTTPError("broken"))
    with pytest.raises(TransportError):
        _SafeResponse(_FakeRequestsResponse(broken_raw)).read()


def test_safe_requests_handler_reads_redirect_and_accepts_supported_extensions(tmp_path):
    with _serve_directory(tmp_path) as base:
        guard = _RecordingGuard()
        handler = _handler(guard)
        try:
            request = Request(
                base + "/redirect",
                headers={"User-Agent": "safe-test"},
                extensions={
                    "cookiejar": YoutubeDLCookieJar(),
                    "timeout": 2,
                    "legacy_ssl": False,
                    "keep_header_casing": False,
                },
            )
            handler.validate(request)
            response = handler.send(request)
            try:
                assert response.status == 200
                assert response.url == base + "/video.mp4"
                assert response.read() == _VIDEO_BYTES
            finally:
                response.close()
            assert guard.checked == [base + "/redirect", base + "/video.mp4"]
        finally:
            handler.close()


def test_safe_requests_handler_preserves_headers_across_redirect(tmp_path):
    with _serve_directory(tmp_path) as base:
        handler = _handler(_RecordingGuard())
        try:
            request = Request(
                base + "/redirect-echo",
                headers={"User-Agent": "safe-test", "X-Test": "present"},
            )
            response = handler.send(request)
            try:
                payload = json.loads(response.read())
            finally:
                response.close()
        finally:
            handler.close()
    assert payload["user-agent"] == "safe-test"
    assert payload["x-test"] == "present"
    assert payload["accept"] == "*/*"
    assert payload["accept-encoding"] == "gzip, deflate"


def test_safe_requests_handler_decodes_gzip_response(tmp_path):
    with _serve_directory(tmp_path) as base:
        handler = _handler(_RecordingGuard())
        try:
            response = handler.send(Request(base + "/gzip"))
            try:
                assert response.read() == _VIDEO_BYTES
            finally:
                response.close()
        finally:
            handler.close()


def test_safe_requests_handler_downgrades_302_post_to_get(tmp_path):
    with _serve_directory(tmp_path) as base:
        handler = _handler(_RecordingGuard())
        try:
            request = Request(
                base + "/redirect-post",
                data=b"payload",
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            handler.validate(request)
            response = handler.send(request)
            try:
                payload = json.loads(response.read())
            finally:
                response.close()
        finally:
            handler.close()
    assert payload["method"] == "GET"
    assert payload["body"] == ""
    assert payload["content-type"] == ""


def test_safe_requests_handler_preserves_post_data_on_307(tmp_path):
    with _serve_directory(tmp_path) as base:
        guard = _RecordingGuard()
        handler = _handler(guard)
        try:
            request = Request(
                base + "/redirect-307",
                data=b"payload",
                headers={"Content-Type": "text/plain"},
                method="POST",
            )
            handler.validate(request)
            response = handler.send(request)
            try:
                payload = json.loads(response.read())
            finally:
                response.close()
        finally:
            handler.close()
    assert payload["method"] == "POST"
    assert payload["body"] == "payload"
    assert payload["content-type"].startswith("text/plain")
    assert guard.checked == [base + "/redirect-307", base + "/echo"]


def test_safe_requests_handler_rejects_unknown_extensions():
    handler = _handler(_RecordingGuard())
    try:
        request = Request(
            "https://93.184.216.34/video.mp4",
            extensions={"bogus_flag": True},
        )
        with pytest.raises(UnsupportedRequest, match="Unsupported extensions"):
            handler.validate(request)
    finally:
        handler.close()


def test_safe_requests_handler_enforces_redirect_limit(tmp_path):
    with _serve_directory(tmp_path) as base:
        guard = _RecordingGuard(max_redirects=1)
        handler = _handler(guard)
        try:
            with pytest.raises(RequestError, match="重定向次数超过限制"):
                handler.send(Request(base + "/redirect-loop"))
        finally:
            handler.close()
    assert guard.checked == [base + "/redirect-loop", base + "/redirect-loop"]


def test_safe_requests_handler_reports_http_error(tmp_path):
    with _serve_directory(tmp_path) as base:
        handler = _handler(_RecordingGuard())
        try:
            with pytest.raises(YtHTTPError) as error:
                handler.send(Request(base + "/missing"))
            assert error.value.status == 404
            error.value.close()
        finally:
            handler.close()


def test_safe_requests_handler_blocks_url_before_network_access():
    guard = _RecordingGuard(blocked="https://93.184.216.34/")
    handler = _handler(guard)
    try:
        with pytest.raises(RequestError, match="安全校验未通过"):
            handler.send(Request("https://93.184.216.34/video.mp4"))
    finally:
        handler.close()
    assert guard.checked == ["https://93.184.216.34/video.mp4"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (requests.exceptions.SSLError("CERTIFICATE_VERIFY_FAILED"), CertificateVerifyError),
        (requests.exceptions.SSLError("bad handshake"), YtSSLError),
        (requests.exceptions.ProxyError("proxy failed"), YtProxyError),
        (requests.exceptions.ConnectionError("connection failed"), TransportError),
        (requests.exceptions.Timeout("timed out"), TransportError),
        (requests.exceptions.RequestException("bad request"), RequestError),
    ],
    ids=["certificate", "ssl", "proxy", "connection", "timeout", "request"],
)
def test_safe_requests_handler_maps_request_exceptions(error, expected):
    handler = _handler(_RecordingGuard())
    fake = _FailingSession(error)
    handler._session = fake
    try:
        with pytest.raises(expected):
            handler.send(Request("https://93.184.216.34/video.mp4"))
    finally:
        handler.close()
    assert fake.closed is True


def test_safe_requests_handler_builds_clean_session():
    handler = _handler(_RecordingGuard())
    try:
        session = handler._get_session(YoutubeDLCookieJar())
        assert session.trust_env is False
        assert "User-Agent" not in session.headers
        assert session.headers["Accept"] == "*/*"
        assert session.headers["Accept-Encoding"] == "gzip, deflate"
        assert session.verify is True
    finally:
        handler.close()
    assert handler._session is None


def test_safe_ytdlp_downloader_loads_cookie_file_and_ignores_missing(tmp_path):
    config = make_engine_config(tmp_path)
    downloader = SafeYtDlpDownloader(config, guard=_RecordingGuard())
    cookie = tmp_path / "cookies.txt"
    cookie.write_text(
        "# Netscape HTTP Cookie File\n.example.com\tTRUE\t/\tFALSE\t0\tn\tv\n",
        encoding="utf-8",
    )
    loaded = downloader.client({"cookiefile": str(cookie), "quiet": True})
    try:
        assert isinstance(loaded, SafeYoutubeDL)
        assert loaded._url_guard is downloader._guard
        assert any(entry.name == "n" for entry in loaded.cookiejar)
    finally:
        loaded.close()

    missing = downloader.client(
        {"cookiefile": str(tmp_path / "missing-cookies.txt"), "quiet": True}
    )
    try:
        assert list(missing.cookiejar) == []
    finally:
        missing.close()


def test_safe_ytdlp_downloader_passes_configured_ffmpeg_location(tmp_path):
    config = make_engine_config(tmp_path)
    downloader = SafeYtDlpDownloader(
        config, guard=_RecordingGuard(), ffmpeg_location=" C:/tools/ffmpeg.exe "
    )
    loaded = downloader.client({"quiet": True})
    try:
        assert loaded.params.get("ffmpeg_location") == "C:/tools/ffmpeg.exe"
    finally:
        loaded.close()

    plain = SafeYtDlpDownloader(config, guard=_RecordingGuard())
    loaded = plain.client({"quiet": True})
    try:
        assert "ffmpeg_location" not in loaded.params
    finally:
        loaded.close()


@pytest.mark.parametrize(("kind", "playlist"), [("hls", "index.m3u8"), ("dash", "manifest.mpd")])
def test_parse_unmatched_link_downloads_stream_to_mp4_with_audio(
    tmp_path, ffmpeg_tools, kind, playlist
):
    _generate_stream_fixture(kind, ffmpeg_tools.ffmpeg, tmp_path)
    config = make_engine_config(tmp_path, max_size=64 * 1024 * 1024, max_duration=60)
    http = SafeHTTP(allow_private_hosts=True)
    guard = ThreadedURLGuard.from_safe_http(http)
    downloader = SafeYtDlpDownloader(config, guard=guard, proxy="")
    with _serve_directory(tmp_path) as base:
        url = f"{base}/{kind}/{playlist}"

        async def scenario() -> tuple[Any, Path]:
            try:
                result = await parse_unmatched_link(
                    _UnmatchedService(),
                    url,
                    http=http,
                    platform="",
                    ytdlp_fallback_enabled=False,
                    get_ytdlp_downloader=_AsyncGetter(downloader),
                    max_bytes=64 * 1024 * 1024,
                    max_duration_sec=60.0,
                    download_timeout_sec=30.0,
                    ffmpeg_path="",
                    temp_dir=config.temp_dir,
                )
                assert result is not None
                video = next(
                    content
                    for content in result.contents
                    if isinstance(content, VideoContent)
                )
                return result, await video.source.get_path()
            finally:
                guard.close()
                await http.aclose()

        result, path = asyncio.run(scenario())
    assert result.platform.name == "yt_dlp"
    assert path.suffix == ".mp4"
    assert path.is_file()
    assert {"video", "audio"} <= _ffprobe_stream_types(ffmpeg_tools.ffprobe, path)
