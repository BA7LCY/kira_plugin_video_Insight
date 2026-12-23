"""按 DownloadPlan 执行单连接 HTTP 下载。"""

from __future__ import annotations

import asyncio
import re
from asyncio import Lock, gather, to_thread
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import dataclass, replace
from hashlib import md5
from mimetypes import guess_type
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from tqdm.asyncio import tqdm

from ..compat import logger
from ..config import PluginConfig
from ..exception import (
    ContentUnavailableError,
    DownloadException,
    DownloadLimitException,
    HttpStatusError,
    IncompleteDownloadError,
    RangeResponseError,
    RetryableHttpError,
    SizeLimitException,
    ZeroSizeException,
)
from ..models.download_plan import DownloadPlan, DownloadTrack
from ..utils.media_files import detect_file_suffix, generate_file_name
from .common import _cache_locks, _download_failure

# 单次读取数据的最长等待时间，避免连接卡住后一直占着任务。
STREAM_STALL_TIMEOUT = 30.0
_CHUNK_SIZE = 1024 * 1024
_CONTENT_RANGE_RE = re.compile(r"bytes\s+(\d+)-(\d+)/(\d+|\*)", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """单次探测得到的文件大小与分段支持情况。"""

    size: int | None = None
    accepts_range: bool = False


@dataclass(frozen=True, slots=True)
class _ParsedRange:
    start: int
    end: int
    total: int | None


def _header(headers: Any, name: str) -> str | None:
    """读取请求或响应头，兼容普通字典和 aiohttp 的大小写不敏感实现。"""
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    return value


def _content_length(headers: Any) -> int | None:
    value = _header(headers, "Content-Length")
    if value is None:
        return None
    try:
        length = int(value)
    except (TypeError, ValueError):
        return None
    return length if length >= 0 else None


def _parse_content_range(
    value: str | None, *, require_total: bool = True
) -> _ParsedRange:
    """校验 bytes 形式的 Content-Range，格式或范围不对直接拒绝。"""
    if not value:
        raise RangeResponseError("服务器未返回分段响应范围")
    match = _CONTENT_RANGE_RE.fullmatch(value.strip())
    if match is None:
        raise RangeResponseError("服务器返回的分段响应范围格式无效")
    start = int(match.group(1))
    end = int(match.group(2))
    total = None if match.group(3) == "*" else int(match.group(3))
    if end < start:
        raise RangeResponseError("服务器返回的分段响应范围无效")
    if total is not None and end >= total:
        raise RangeResponseError("服务器返回的分段响应范围超过总大小")
    if total is None and require_total:
        raise RangeResponseError("服务器返回的分段响应缺少总大小")
    return _ParsedRange(start=start, end=end, total=total)


def infer_download_kind(name: str, default_suffix: str) -> str:
    """按文件名或默认后缀判断媒体类型。"""
    suffix = Path(name).suffix.lower() or default_suffix.lower()
    if suffix in {".mp4", ".webm", ".mov", ".mkv", ".flv", ".ts", ".m4v", ".avi"}:
        return "video"
    if suffix in {".mp3", ".m4a", ".aac", ".ogg", ".opus", ".wav", ".flac", ".amr"}:
        return "audio"
    if suffix in {
        ".jpg",
        ".jpeg",
        ".png",
        ".gif",
        ".webp",
        ".bmp",
        ".tif",
        ".tiff",
        ".avif",
        ".heic",
        ".svg",
    }:
        return "image"
    return "file"


class HttpEngine:
    """执行 HTTP 下载计划，支持探测、续传、分类重试和音视频合并。

    Args:
        config: 解析引擎配置，提供缓存目录、大小和重试设置。
        open_response: 发起 GET 请求的函数，返回异步上下文管理器；由调用方注入
            以复用带安全校验的 aiohttp 会话，测试时也可注入假响应。
        retryable_errors: 传输层可重试异常类型，超时与连接错误总会加入。
        merger: 执行 mux_av 合并的函数，参数为 v_path、a_path、output_path。
        request_timeout: 单次请求的总时限（秒）；0 表示不限制。
        stall_timeout: 读取数据时的卡顿时限（秒）；0 表示不限制。
        probe_timeout: 单次探测的时限（秒）。
        retry_delay: 重试基础等待秒数，实际等待随轮次线性增加。
    """

    def __init__(
        self,
        config: PluginConfig,
        *,
        open_response: Callable[[str, dict[str, str]], Any],
        retryable_errors: tuple[type[BaseException], ...] = (),
        merger: Callable[..., Awaitable[None]] | None = None,
        request_timeout: float | None = None,
        stall_timeout: float | None = None,
        probe_timeout: float | None = None,
        retry_delay: float = 1.0,
    ) -> None:
        self.cfg = config
        self._open = open_response
        self._retryable_errors = tuple(
            dict.fromkeys((TimeoutError, *retryable_errors))
        )
        self._probe_errors = (OSError, DownloadException, *self._retryable_errors)
        self._merger = merger
        default_request = float(config.network.download_timeout)
        self.request_timeout = (
            default_request if request_timeout is None else float(request_timeout)
        )
        self.stall_timeout = (
            min(STREAM_STALL_TIMEOUT, self.request_timeout)
            if stall_timeout is None and self.request_timeout > 0
            else (STREAM_STALL_TIMEOUT if stall_timeout is None else float(stall_timeout))
        )
        self.probe_timeout = (
            min(3.0, self.request_timeout)
            if probe_timeout is None and self.request_timeout > 0
            else (3.0 if probe_timeout is None else float(probe_timeout))
        )
        self.retry_delay = retry_delay

    def _timeout_ctx(self, seconds: float):
        return asyncio.timeout(seconds) if seconds > 0 else nullcontext()

    async def download(self, plan: DownloadPlan) -> Path:
        """执行下载计划并返回成功落盘的路径。"""
        if plan.backend != "http":
            raise ValueError(f"HttpEngine cannot execute {plan.backend} plans")
        if plan.merge == "none":
            if len(plan.tracks) != 1:
                raise ValueError("A single download plan requires one track")
            return await self._run(self._download_single(plan, plan.tracks[0]))
        if plan.merge == "mux_av":
            return await self._run(self._download_merge(plan))
        raise ValueError(f"Unsupported merge mode: {plan.merge}")

    async def _run(self, operation: Awaitable[Path]) -> Path:
        try:
            return await operation
        except (DownloadLimitException, ZeroSizeException):
            raise
        except asyncio.CancelledError:
            raise
        except BaseException as exc:
            raise _download_failure(exc) from exc

    async def probe(self, track: DownloadTrack) -> ProbeResult:
        """用一次 Range 请求探测文件大小，失败时返回空结果。"""
        headers = dict(track.headers)
        headers.pop("Range", None)
        headers.pop("If-Range", None)
        headers["Range"] = "bytes=0-0"
        headers["Accept-Encoding"] = "identity"
        try:
            async with self._timeout_ctx(self.probe_timeout):
                async with self._open(track.url, headers) as response:
                    status = int(getattr(response, "status", 0))
                    response_headers = getattr(response, "headers", {}) or {}
                    if status == 206:
                        parsed = _parse_content_range(
                            _header(response_headers, "Content-Range"),
                            require_total=False,
                        )
                        if parsed.start != 0:
                            return ProbeResult()
                        return ProbeResult(
                            size=parsed.total, accepts_range=True
                        )
                    if status == 200:
                        return ProbeResult(
                            size=_content_length(response_headers),
                            accepts_range=False,
                        )
                    return ProbeResult()
        except self._probe_errors:
            return ProbeResult()

    async def _download_single(
        self, plan: DownloadPlan, track: DownloadTrack
    ) -> Path:
        target = plan.output_path
        explicit_name = bool(track.file_name)
        infer_suffix = False
        cache_key = target
        if not explicit_name:
            mime, encoding = guess_type(target.name)
            infer_suffix = encoding is None and mime in (
                None,
                "application/octet-stream",
                "binary/octet-stream",
            )
            cache_key = target.with_suffix("")
        lock = _cache_locks.get(cache_key)
        if lock is None:
            lock = _cache_locks[cache_key] = Lock()
        max_bytes = (
            track.max_size
            if track.max_size is not None
            else (plan.max_size if plan.max_size is not None else self.cfg.max_size)
        )
        async with lock:
            cached = self._cached_path(target, cache_key, infer_suffix, track, max_bytes)
            if cached is not None:
                return cached
            target.parent.mkdir(parents=True, exist_ok=True)
            _, content_type = await self._download_with_candidates(
                track, target, max_bytes, plan.retries
            )
            final_path = target
            if infer_suffix:
                suffix = detect_file_suffix(target, content_type=content_type)
                final_path = cache_key.with_suffix(suffix or track.default_suffix)
            if final_path != target:
                try:
                    target = target.replace(final_path)
                except OSError as exc:
                    raise DownloadException("保存媒体文件失败") from exc
            return target

    def _cached_path(
        self,
        target: Path,
        cache_key: Path,
        infer_suffix: bool,
        track: DownloadTrack,
        max_bytes: int,
    ) -> Path | None:
        if target.is_file() and 0 < target.stat().st_size <= max_bytes:
            if infer_suffix:
                resolved = cache_key.with_suffix(
                    detect_file_suffix(target) or track.default_suffix
                )
                if resolved != target:
                    return target.replace(resolved)
            return target
        if infer_suffix:
            for cached in sorted(target.parent.glob(f"{cache_key.name}.*")):
                if cached.is_file() and 0 < cached.stat().st_size <= max_bytes:
                    return cached
            if cache_key.is_file() and 0 < cache_key.stat().st_size <= max_bytes:
                return cache_key
        return None

    async def _download_merge(self, plan: DownloadPlan) -> Path:
        if self._merger is None:
            raise DownloadException("缺少音视频合并器")
        video_track, audio_track = plan.tracks
        max_total = (
            plan.max_size if plan.max_size is not None else self.cfg.max_size
        )
        if plan.check_total_size:
            await self._check_total_size(plan, max_total)
        with TemporaryDirectory(dir=self.cfg.temp_dir) as directory:
            staging = Path(directory)
            video_target = staging / (
                video_track.file_name
                or f"video-{generate_file_name(video_track.url, '.mp4')}"
            )
            audio_target = staging / (
                audio_track.file_name
                or f"audio-{generate_file_name(audio_track.url, '.mp3')}"
            )
            if plan.check_total_size:
                video_path, _ = await self._download_with_candidates(
                    video_track, video_target, max_total, plan.retries
                )
                remaining = max_total - video_path.stat().st_size
                if remaining <= 0:
                    raise SizeLimitException
                audio_path, _ = await self._download_with_candidates(
                    audio_track, audio_target, remaining, plan.retries
                )
            else:
                video_task = asyncio.create_task(
                    self._download_with_candidates(
                        video_track, video_target, max_total, plan.retries
                    )
                )
                audio_task = asyncio.create_task(
                    self._download_with_candidates(
                        audio_track, audio_target, max_total, plan.retries
                    )
                )
                try:
                    video_result, audio_result = await gather(
                        video_task, audio_task
                    )
                finally:
                    for task in (video_task, audio_task):
                        if not task.done():
                            task.cancel()
                    await gather(video_task, audio_task, return_exceptions=True)
                video_path = video_result[0]
                audio_path = audio_result[0]
            await self._merger(
                v_path=video_path,
                a_path=audio_path,
                output_path=plan.output_path,
            )
        return plan.output_path

    async def _check_total_size(self, plan: DownloadPlan, max_total: int) -> None:
        video_track, audio_track = plan.tracks
        video_probe = await self.probe(video_track)
        audio_probe = await self.probe(audio_track)
        video_size = video_probe.size or 0
        audio_size = audio_probe.size or 0
        if video_size + audio_size <= max_total:
            return
        video_backups = [
            replace(video_track, url=url, backup_urls=()) for url in video_track.backup_urls
        ]
        audio_backups = [
            replace(audio_track, url=url, backup_urls=()) for url in audio_track.backup_urls
        ]
        backup_videos, backup_audios = await gather(
            gather(*(self.probe(track) for track in video_backups)),
            gather(*(self.probe(track) for track in audio_backups)),
        )
        video_sizes = [video_size, *(probe.size or 0 for probe in backup_videos)]
        audio_sizes = [audio_size, *(probe.size or 0 for probe in backup_audios)]
        if min(video_sizes) + min(audio_sizes) > max_total:
            raise SizeLimitException

    async def _download_with_candidates(
        self,
        track: DownloadTrack,
        target: Path,
        max_bytes: int,
        retries: int,
    ) -> tuple[Path, str | None]:
        candidates = tuple(dict.fromkeys((track.url, *track.backup_urls)))
        remaining = list(candidates)
        partials: dict[str, Path] = {}
        last_error: BaseException | None = None
        limit_error: DownloadLimitException | None = None
        try:
            for attempt in range(max(0, retries) + 1):
                for candidate in tuple(remaining):
                    partial = partials.get(candidate)
                    if partial is None:
                        digest = md5(candidate.encode()).hexdigest()[:8]
                        partial = target.with_name(f".{target.name}.{digest}.part")
                        partials[candidate] = partial
                    try:
                        content_type = await self._download_attempt(
                            candidate, target, partial, track, max_bytes
                        )
                    except DownloadLimitException as exc:
                        limit_error = exc
                        remaining.remove(candidate)
                        await self._remove_partial(partial)
                    except ZeroSizeException as exc:
                        last_error = exc
                        remaining.remove(candidate)
                        await self._remove_partial(partial)
                    except (ContentUnavailableError, RangeResponseError) as exc:
                        last_error = exc
                        remaining.remove(candidate)
                        await self._remove_partial(partial)
                    except RetryableHttpError as exc:
                        last_error = exc
                    except HttpStatusError as exc:
                        last_error = exc
                        remaining.remove(candidate)
                        await self._remove_partial(partial)
                    except IncompleteDownloadError as exc:
                        last_error = exc
                    except self._retryable_errors as exc:
                        last_error = exc
                    except DownloadException as exc:
                        last_error = exc
                        remaining.remove(candidate)
                        await self._remove_partial(partial)
                    else:
                        return target, content_type
                if not remaining:
                    break
                if attempt < retries and self.retry_delay > 0:
                    await asyncio.sleep(self.retry_delay * (1 + attempt))
            if limit_error is not None:
                raise limit_error
            assert last_error is not None
            raise last_error
        finally:
            for partial in partials.values():
                await self._remove_partial(partial)

    async def _remove_partial(self, partial: Path) -> None:
        try:
            await to_thread(partial.unlink, missing_ok=True)
        except OSError as exc:
            logger.warning("Failed to remove partial download %s: %s", partial.name, exc)

    async def _download_attempt(
        self,
        candidate: str,
        target: Path,
        partial: Path,
        track: DownloadTrack,
        max_bytes: int,
    ) -> str | None:
        headers = dict(track.headers)
        headers.pop("Range", None)
        headers.pop("If-Range", None)
        headers["Accept-Encoding"] = "identity"
        offset = partial.stat().st_size if partial.is_file() else 0
        if offset > max_bytes:
            raise SizeLimitException
        if offset > 0:
            headers["Range"] = f"bytes={offset}-"
        target.parent.mkdir(parents=True, exist_ok=True)
        async with self._timeout_ctx(self.request_timeout):
            async with self._open(candidate, headers) as response:
                return await self._consume_response(
                    response, target, partial, max_bytes, offset
                )

    async def _consume_response(
        self,
        response: Any,
        target: Path,
        partial: Path,
        max_bytes: int,
        offset: int,
    ) -> str | None:
        status = int(getattr(response, "status", 0))
        headers = getattr(response, "headers", {}) or {}
        content_type = _header(headers, "Content-Type")
        if status in {404, 410}:
            raise ContentUnavailableError("Media URL is unavailable")
        if status in {408, 425, 429} or 500 <= status <= 599:
            raise RetryableHttpError(status)
        if 400 <= status <= 499 or not 200 <= status < 300:
            raise HttpStatusError(status)
        encoding = (_header(headers, "Content-Encoding") or "identity").strip().lower()
        identity = encoding in {"", "identity"}
        content_length = _content_length(headers) if identity else None
        if status == 206:
            if offset == 0:
                raise RangeResponseError("服务器返回了未请求的分段响应")
            if not identity:
                raise RangeResponseError("服务器返回了压缩的分段响应")
            parsed = _parse_content_range(_header(headers, "Content-Range"))
            if parsed.start != offset:
                raise RangeResponseError("服务器返回的分段起始位置与请求不一致")
            declared = _content_length(headers)
            if declared is not None and declared != parsed.end - parsed.start + 1:
                raise RangeResponseError("服务器返回的分段长度与 Content-Range 不一致")
            assert parsed.total is not None
            if parsed.total > max_bytes:
                raise SizeLimitException
            expected_total: int | None = parsed.total
            append_offset = offset
            if not partial.is_file():
                raise RangeResponseError("续传临时文件已丢失")
        else:
            # 服务器忽略 Range 并返回 200 时，从头写入完整内容。
            append_offset = 0
            if content_length == 0:
                raise ZeroSizeException
            if content_length is not None and content_length > max_bytes:
                raise SizeLimitException
            expected_total = content_length
        if append_offset > max_bytes:
            raise SizeLimitException
        mode = "r+b" if append_offset > 0 else "wb"
        downloaded = append_offset
        try:
            # Open synchronously so task cancellation cannot leak an open file handle.
            file = open(partial, mode)
        except OSError as exc:
            raise DownloadException("保存媒体文件失败") from exc
        try:
            try:
                if append_offset > 0:
                    file.seek(append_offset)
                    file.truncate(append_offset)
            except OSError as exc:
                raise DownloadException("保存媒体文件失败") from exc
            progress = tqdm(
                total=expected_total,
                initial=append_offset,
                unit="B",
                unit_scale=True,
                unit_divisor=1024,
                dynamic_ncols=True,
                colour="green",
            )
            with progress as bar:
                iterator = response.content.iter_chunked(_CHUNK_SIZE).__aiter__()
                while True:
                    try:
                        async with self._timeout_ctx(self.stall_timeout):
                            chunk = await anext(iterator)
                    except StopAsyncIteration:
                        break
                    if not chunk:
                        continue
                    downloaded += len(chunk)
                    if downloaded > max_bytes:
                        raise SizeLimitException
                    write_future = asyncio.get_running_loop().run_in_executor(
                        None, file.write, chunk
                    )
                    try:
                        await asyncio.shield(write_future)
                    except asyncio.CancelledError:
                        # Wait for the running write so the file can be closed cleanly.
                        try:
                            await asyncio.shield(write_future)
                        except OSError:
                            pass
                        raise
                    except OSError as exc:
                        raise DownloadException("保存媒体文件失败") from exc
                    bar.update(len(chunk))
        finally:
            try:
                file.close()
            except OSError as exc:
                logger.warning(
                    "Failed to close partial download %s: %s", partial.name, exc
                )
        if expected_total is not None and downloaded < expected_total:
            raise IncompleteDownloadError(downloaded, expected_total)
        if expected_total is not None and downloaded > expected_total:
            raise RangeResponseError("服务器返回的数据超过声明长度")
        if downloaded == 0:
            raise ZeroSizeException
        try:
            partial.replace(target)
        except OSError as exc:
            raise DownloadException("保存媒体文件失败") from exc
        return content_type
