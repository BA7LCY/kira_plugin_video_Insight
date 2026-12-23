"""让 video_understand 的直链下载复用解析引擎的统一下载层。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx

from .errors import InsightError
from .parser_engine.config import NetworkConfig
from .parser_engine.downloaders.http_engine import STREAM_STALL_TIMEOUT, HttpEngine
from .parser_engine.exception import DownloadException
from .parser_engine.models.download_plan import DownloadPlan, DownloadTrack
from .security import SafeHTTP


@dataclass(frozen=True, slots=True)
class _DirectDownloadConfig:
    """HttpEngine 启动时实际读取的少量配置。"""

    network: NetworkConfig
    temp_dir: Path
    max_size: int


class _ResponseAdapter:
    """把 httpx 流式响应适配成 HttpEngine 需要的读取接口。"""

    def __init__(self, response: Any) -> None:
        self._response = response

    @property
    def status(self) -> int:
        return int(self._response.status_code)

    @property
    def headers(self) -> Any:
        return self._response.headers

    @property
    def content(self) -> _ResponseAdapter:
        return self

    async def iter_chunked(self, size: int) -> AsyncIterator[bytes]:
        async for chunk in self._response.aiter_bytes(size):
            yield chunk


@asynccontextmanager
async def _open_media_response(
    http: SafeHTTP,
    url: str,
    headers: dict[str, str],
    *,
    media: str,
    read_timeout: float,
) -> AsyncIterator[_ResponseAdapter]:
    """用 SafeHTTP 打开媒体流，并沿用其地址校验与逐跳重定向检查。"""
    try:
        response = await http._open_stream(url, headers, read_timeout)
    except InsightError as exc:
        raise DownloadException(str(exc)) from exc
    try:
        if int(response.status_code) in (200, 206):
            try:
                SafeHTTP._check_media_response(response, str(response.url), media)
            except InsightError as exc:
                raise DownloadException(str(exc)) from exc
        yield _ResponseAdapter(response)
    finally:
        await response.aclose()


async def download_direct_media(
    http: SafeHTTP,
    url: str,
    dest_without_suffix: Path,
    *,
    headers: dict[str, str] | None = None,
    max_bytes: int,
    media: str = "auto",
    download_timeout_sec: float = 300.0,
) -> Path:
    """下载视频理解使用的直链或 B 站直解媒体。

    下载由解析引擎的 HttpEngine 执行，继续使用 SafeHTTP 的地址校验和逐跳
    重定向检查，同时获得 Range 续传、有限重试、大小上限和取消清理。
    """
    if max_bytes <= 0:
        raise InsightError("下载大小上限配置无效")
    if media not in {"video", "audio", "auto"}:
        raise ValueError("media must be 'video', 'audio' or 'auto'")
    target = Path(dest_without_suffix)
    target.parent.mkdir(parents=True, exist_ok=True)
    timeout = float(download_timeout_sec)
    network = NetworkConfig(download_timeout=timeout)
    config = _DirectDownloadConfig(
        network=network,
        temp_dir=target.parent,
        max_size=int(max_bytes),
    )
    read_timeout = (
        min(STREAM_STALL_TIMEOUT, timeout) if timeout > 0 else STREAM_STALL_TIMEOUT
    )
    request_headers = SafeHTTP._merged_headers(http, headers)
    plan = DownloadPlan(
        tracks=(
            DownloadTrack(
                kind="media",
                url=url,
                headers=request_headers,
                default_suffix=SafeHTTP._media_extension("", url, media),
                max_size=int(max_bytes),
            ),
        ),
        output_path=target,
        max_size=int(max_bytes),
        retries=network.download_retry_times,
    )
    engine = HttpEngine(
        config,
        open_response=lambda candidate, merged: _open_media_response(
            http,
            candidate,
            merged,
            media=media,
            read_timeout=read_timeout,
        ),
        retryable_errors=(httpx.TransportError,),
    )
    try:
        return await engine.download(plan)
    except DownloadException as exc:
        raise InsightError(str(exc) or "媒体下载失败") from exc
