"""为通用 yt-dlp 兜底提供可逐跳校验 URL 的请求处理器。

yt-dlp 在后台线程里自行发出页面、清单和分片请求。本模块把同一套
SafeHTTP 校验接到 yt-dlp 的公开 RequestHandler 上，让入口地址、重定向和
每个分片都先经过校验；同时保留原有 YtDlpDownloader 的计划生成与下载流程。
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import http.client
import threading
from contextlib import suppress
import urllib3
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from functools import partial
from io import StringIO
from pathlib import Path
from typing import Any
from urllib.parse import urljoin

from yt_dlp import YoutubeDL
from yt_dlp.networking import RequestHandler, Response
from yt_dlp.networking.common import Features
from yt_dlp.networking.exceptions import (
    CertificateVerifyError,
    HTTPError,
    IncompleteRead,
    ProxyError,
    RequestError,
    SSLError,
    TransportError,
)

from .errors import InsightError
from .parser_engine.downloaders.ytdlp import YtDlpDownloader
from .security import SafeHTTP

_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_REDIRECT_METHODS_GET = frozenset({301, 302, 303})
_HOP_BY_HOP_HEADERS = frozenset({"content-length", "content-type"})


class ThreadedURLGuard:
    """在独立事件循环线程中同步执行 SafeHTTP.check_url。

    SafeHTTP 的 DNS 与 DoH 客户端绑定事件循环，不能直接在 yt-dlp 的工作
    线程里 await；这里创建一个只负责 URL 校验的循环，并提供线程安全的
    同步 check()。
    """

    def __init__(
        self,
        http_factory: Any,
        *,
        request_timeout_sec: float = 30.0,
        max_redirects: int = 3,
    ):
        self._factory = http_factory
        self._request_timeout_sec = float(request_timeout_sec)
        self._max_redirects = max(0, int(max_redirects))
        self._lock = threading.Lock()
        self._loop: asyncio.AbstractEventLoop | None = None
        self._thread: threading.Thread | None = None
        self._http: SafeHTTP | None = None
        self._closed = False

    @classmethod
    def from_safe_http(cls, http: SafeHTTP) -> "ThreadedURLGuard":
        """按已有 SafeHTTP 校验配置创建独立校验器。"""
        return cls(
            http.clone,
            request_timeout_sec=http.request_timeout_sec,
            max_redirects=http.max_redirects,
        )

    @property
    def max_redirects(self) -> int:
        return self._max_redirects

    def _ensure_loop(self) -> None:
        with self._lock:
            if self._closed:
                raise InsightError("链接安全校验已停止")
            if self._loop is not None and self._http is not None:
                return
            loop = asyncio.new_event_loop()
            started = threading.Event()
            failure: list[str] = []

            def run() -> None:
                asyncio.set_event_loop(loop)
                try:
                    http = self._factory()
                except Exception as exc:  # 配置构造失败时保留可读原因
                    failure.append(type(exc).__name__)
                    started.set()
                    return
                self._http = http
                started.set()
                try:
                    loop.run_forever()
                finally:
                    # 循环由 close() 统一关闭；线程退出前只清掉残留任务。
                    pending = asyncio.all_tasks(loop)
                    for task in pending:
                        task.cancel()
                    if pending:
                        loop.run_until_complete(
                            asyncio.gather(*pending, return_exceptions=True)
                        )

            thread = threading.Thread(
                target=run,
                name="video-insight-url-guard",
                daemon=True,
            )
            self._loop = loop
            self._thread = thread
            self._http = None
            thread.start()
            if not started.wait(10.0):
                self._loop = None
                self._thread = None
                loop.close()
                raise InsightError("链接安全校验启动超时")
            if failure:
                self._loop = None
                self._thread = None
                thread.join(timeout=2.0)
                if not thread.is_alive():
                    loop.close()
                raise InsightError("链接安全校验配置无效")

    def check(self, url: str) -> None:
        """同步校验一个 URL，失败时抛出 InsightError。"""
        self._ensure_loop()
        loop = self._loop
        http = self._http
        if loop is None or http is None or not loop.is_running():
            raise InsightError("链接安全校验不可用")
        future = asyncio.run_coroutine_threadsafe(http.check_url(url), loop)
        timeout = max(30.0, self._request_timeout_sec + 30.0)
        try:
            future.result(timeout=timeout)
        except concurrent.futures.TimeoutError as exc:
            future.cancel()
            raise InsightError("链接安全检查超时，请稍后重试") from exc
        except InsightError:
            raise
        except Exception as exc:
            raise InsightError("链接安全检查失败，已拒绝访问") from exc

    def close(self) -> None:
        """停止校验线程并关闭其 HTTP 与 DoH 客户端。"""
        with self._lock:
            if self._closed:
                return
            self._closed = True
            loop = self._loop
            thread = self._thread
            http = self._http
            self._loop = None
            self._thread = None
            self._http = None
        if loop is None:
            return

        async def close_async() -> None:
            if http is not None:
                await http.aclose()

        if loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(close_async(), loop)
                future.result(timeout=10.0)
            except Exception:
                pass
            loop.call_soon_threadsafe(loop.stop)
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=10.0)
            if not thread.is_alive():
                with suppress(RuntimeError):
                    loop.close()


class _SafeResponse(Response):
    """把 requests 的流式响应适配成 yt-dlp 的 Response。"""

    def __init__(self, response: requests.Response):
        super().__init__(
            fp=response.raw,
            headers=response.headers,
            url=response.url,
            status=response.status_code,
            reason=response.reason,
        )
        self._requests_response = response

    def _real_read(self, amount: int | None = None) -> bytes:
        if amount is None:
            read_chunk = partial(self.fp.read, 1 << 20, decode_content=True)
            return b"".join(iter(read_chunk, b""))
        return self.fp.read(amount, decode_content=True)

    def read(self, amount: int | None = None) -> bytes:
        try:
            data = self._real_read(amount)
            if self.fp.closed:
                self.close()
            return data
        except urllib3.exceptions.SSLError as exc:
            raise SSLError(cause=exc) from exc
        except urllib3.exceptions.ProtocolError as exc:
            incomplete = _find_incomplete_read(exc)
            if incomplete is not None:
                partial_size = (
                    incomplete.partial
                    if isinstance(incomplete.partial, int)
                    else len(incomplete.partial)
                )
                raise IncompleteRead(
                    partial=partial_size, expected=incomplete.expected
                ) from exc
            raise TransportError(cause=exc) from exc
        except urllib3.exceptions.HTTPError as exc:
            raise TransportError(cause=exc) from exc

    def close(self) -> None:
        if not self.fp.closed:
            self.fp.close()
        return super().close()


def _find_incomplete_read(
    error: BaseException,
) -> http.client.IncompleteRead | None:
    """在异常链里查找 urllib3 包装的不完整读取错误。"""
    pending: list[BaseException] = [error]
    seen: set[int] = set()
    while pending:
        current = pending.pop(0)
        if id(current) in seen:
            continue
        seen.add(id(current))
        if isinstance(current, http.client.IncompleteRead):
            return current
        for child in (current.__cause__, current.__context__):
            if isinstance(child, BaseException):
                pending.append(child)
        for arg in current.args:
            if isinstance(arg, BaseException):
                pending.append(arg)
    return None


class SafeRequestsRH(RequestHandler):
    """用 requests 发送请求并在每一跳先调用同步 URL 校验。"""

    _SUPPORTED_URL_SCHEMES = ("http", "https")
    _SUPPORTED_PROXY_SCHEMES = ("http", "https")
    _SUPPORTED_FEATURES = (Features.NO_PROXY, Features.ALL_PROXY)

    def __init__(self, *, guard: Any, **kwargs: Any):
        self._guard = guard
        self._session: requests.Session | None = None
        super().__init__(**kwargs)

    def _check_extensions(self, extensions: dict[str, Any]) -> None:
        super()._check_extensions(extensions)
        for key in ("cookiejar", "timeout", "legacy_ssl", "keep_header_casing"):
            extensions.pop(key, None)

    def _get_session(self, cookiejar: Any) -> requests.Session:
        if self._session is None:
            session = requests.Session()
            adapter = HTTPAdapter(max_retries=Retry(False))
            session.adapters.clear()
            session.mount("https://", adapter)
            session.mount("http://", adapter)
            session.headers.clear()
            session.headers.update(
                {
                    "Accept": "*/*",
                    "Accept-Encoding": "gzip, deflate",
                    "Connection": "keep-alive",
                }
            )
            session.trust_env = False
            session.verify = bool(self.verify)
            self._session = session
        # yt-dlp 大多数时候复用同一个 CookieJar；按请求覆盖时直接替换会话引用。
        self._session.cookies = cookiejar
        return self._session

    def _request_proxies(self, request: Any) -> dict[str, str] | None:
        proxies = self._get_proxies(request)
        result: dict[str, str] = {}
        for scheme in ("http", "https"):
            value = proxies.get(scheme)
            if value:
                result[scheme] = value
        all_proxy = proxies.get("all")
        if all_proxy:
            result.setdefault("http", all_proxy)
            result.setdefault("https", all_proxy)
        return result or None

    def _validate_url(self, url: str) -> None:
        try:
            self._guard.check(url)
        except InsightError as exc:
            raise RequestError(f"安全校验未通过：{exc}") from exc
        except Exception as exc:
            raise RequestError("安全校验未通过：链接校验失败") from exc

    def _send(self, request: Any) -> Response:
        headers = dict(self._get_headers(request))
        session = self._get_session(self._get_cookiejar(request))
        method = request.method
        current_url = request.url
        data = request.data
        timeout = self._calculate_timeout(request)
        proxies = self._request_proxies(request)
        redirects = 0
        while True:
            self._validate_url(current_url)
            try:
                response = session.request(
                    method=method,
                    url=current_url,
                    data=data,
                    headers=headers,
                    timeout=timeout,
                    proxies=proxies or {},
                    allow_redirects=False,
                    stream=True,
                )
            except requests.exceptions.SSLError as exc:
                if "CERTIFICATE_VERIFY_FAILED" in str(exc):
                    raise CertificateVerifyError(cause=exc) from exc
                raise SSLError(cause=exc) from exc
            except requests.exceptions.ProxyError as exc:
                raise ProxyError(cause=exc) from exc
            except (
                requests.exceptions.ConnectionError,
                requests.exceptions.Timeout,
            ) as exc:
                raise TransportError(cause=exc) from exc
            except urllib3.exceptions.HTTPError as exc:
                raise TransportError(cause=exc) from exc
            except requests.exceptions.RequestException as exc:
                raise RequestError(cause=exc) from exc

            status = response.status_code
            location = response.headers.get("location")
            if status not in _REDIRECT_STATUSES or not location:
                break
            response.close()
            redirects += 1
            if redirects > self._guard.max_redirects:
                raise RequestError("重定向次数超过限制")
            next_url = urljoin(current_url, location)
            if status in _REDIRECT_METHODS_GET and method != "HEAD":
                method = "GET"
                data = None
                headers = {
                    key: value
                    for key, value in headers.items()
                    if key.lower() not in _HOP_BY_HOP_HEADERS
                }
            elif data is not None:
                seek = getattr(data, "seek", None)
                if callable(seek):
                    seek(0)
            current_url = next_url

        result = _SafeResponse(response)
        if not 200 <= result.status < 300:
            raise HTTPError(result)
        return result

    def close(self) -> None:
        if self._session is not None:
            with suppress(Exception):
                self._session.close()
            self._session = None


class SafeYoutubeDL(YoutubeDL):
    """把 yt-dlp 的请求处理器替换为逐跳校验的 SafeRequestsRH。"""

    def __init__(self, params: dict[str, Any] | None = None, *, guard: Any, **kwargs: Any):
        self._url_guard = guard
        super().__init__(params, **kwargs)

    def build_request_director(self, handlers: Any, preferences: Any = None) -> Any:
        guard = self._url_guard

        class BoundSafeRH(SafeRequestsRH):
            def __init__(self, **kwargs: Any):
                super().__init__(guard=guard, **kwargs)

        return super().build_request_director([BoundSafeRH], preferences)


class SafeYtDlpDownloader(YtDlpDownloader):
    """沿用现有计划与下载流程，但所有 yt-dlp 请求都走安全校验。"""

    def __init__(
        self,
        config: Any,
        *,
        guard: Any,
        ffmpeg_location: str = "",
        **kwargs: Any,
    ):
        super().__init__(config, **kwargs)
        self._guard = guard
        # Reuse the plugin's resolved FFmpeg so HLS/DASH merging honors ffmpeg_path.
        self._ffmpeg_location = (ffmpeg_location or "").strip()

    def client(self, opts: dict[str, Any]) -> YoutubeDL:  # type: ignore[override]
        options = dict(opts)
        if cookiefile := options.get("cookiefile"):
            try:
                contents = Path(cookiefile).read_text(encoding="utf-8")
            except FileNotFoundError:
                options.pop("cookiefile", None)
            else:
                options["cookiefile"] = StringIO(contents)
        if self._ffmpeg_location:
            options.setdefault("ffmpeg_location", self._ffmpeg_location)
        return SafeYoutubeDL(options, guard=self._guard)
