"""自动缓存视频的下载、内容去重、落盘和清理。

不导入 KiraAI/AstrBot。下载复用 SafeHTTP（SSRF、重定向、超时、Content-Type、
单文件大小检查都在那里完成）；本地文件是否在允许目录内由调用方先用
resolve_local_video 校验。缓存文件名是内容 SHA-256 加视频后缀，同一内容只存一份。
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
import shutil
import time
import uuid
from collections.abc import Iterable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import InsightError

_HASH_CHUNK = 1024 * 1024
_MB = 1024 * 1024
_SAFE_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,8}$")


def _format_mb(value: int) -> str:
    return f"{value / _MB:.1f} MB"


@dataclass(frozen=True)
class CachedFile:
    """一次自动缓存操作的结果。"""

    path: Path
    size_bytes: int
    created: bool = False


class AutoVideoStore:
    """管理自动缓存目录，内容寻址，按 TTL 和总量上限清理。"""

    def __init__(
        self,
        root: Path,
        *,
        http: Any = None,
        max_file_bytes: int,
        max_total_bytes: int,
        ttl_sec: float,
        logger: Any = None,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.partial_dir = self.root / ".partial"
        self.http = http
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.max_total_bytes = max(0, int(max_total_bytes))
        self.ttl_sec = max(0.0, float(ttl_sec))
        self.logger = logger
        self._lock = asyncio.Lock()

    def _debug(self, message: str, *args: Any) -> None:
        if self.logger is not None:
            # 日志失败不能影响缓存。
            with suppress(Exception):
                self.logger.debug(message, *args)

    def _warning(self, message: str, *args: Any) -> None:
        if self.logger is not None:
            with suppress(Exception):
                self.logger.warning(message, *args)

    def _ensure_dirs(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        self.partial_dir.mkdir(parents=True, exist_ok=True)

    async def clear(self) -> None:
        """清空自动缓存目录（插件启动时调用）。"""
        async with self._lock:
            try:
                if self.root.exists():
                    shutil.rmtree(self.root)
                self.root.mkdir(parents=True, exist_ok=True)
                self.partial_dir.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise InsightError("无法清理自动视频缓存目录，请检查目录权限") from exc

    async def usage(self) -> tuple[int, int]:
        """返回缓存文件数量和总字节数。"""
        async with self._lock:
            files = self._cache_files()
            return len(files), sum(size for _path, size, _mtime in files)

    async def prune(self, *, protected_paths: Iterable[Path | str] = ()) -> list[Path]:
        """按 TTL 和总量上限清理；正在会话里提到的文件不删除。"""
        protected = self._normalize_protected(protected_paths)
        removed: list[Path] = []
        async with self._lock:
            removed = self._prune_locked(protected)
        if removed:
            self._debug("Video Insight auto cache pruned %s file(s)", len(removed))
        return removed

    async def fetch_url(
        self,
        url: str,
        *,
        protected_paths: Iterable[Path | str] = (),
        trust_private_dns: bool = False,
    ) -> CachedFile:
        """下载一个视频链接到缓存目录；失败时清理临时文件并抛出 InsightError。

        trust_private_dns 只由 QQ 消息自动缓存传入，让协议端提供的下载域名
        可以解析到内网地址；用户主动提交的链接仍走严格校验。
        """
        if self.http is None:
            raise InsightError("自动视频缓存没有可用的下载客户端")
        protected = self._normalize_protected(protected_paths)
        self._ensure_dirs()
        base = self.partial_dir / uuid.uuid4().hex
        stage: Path | None = None
        try:
            download_kwargs: dict[str, Any] = {"max_bytes": self.max_file_bytes}
            if trust_private_dns:
                download_kwargs["trust_private_dns"] = True
            info = await self.http.download_file(url, base, **download_kwargs)
            stage = Path(info.path)
            try:
                size = stage.stat().st_size
            except OSError as exc:
                raise InsightError("下载的自动缓存视频文件不存在或无法读取") from exc
            if size <= 0:
                raise InsightError("下载的自动缓存视频文件为空")
            if size > self.max_file_bytes:
                raise InsightError(
                    f"视频超过自动缓存单文件上限（{_format_mb(self.max_file_bytes)}）"
                )
            digest = await asyncio.to_thread(_hash_file, stage)
            async with self._lock:
                return self._commit_locked(
                    stage, digest, _safe_suffix(stage), size, protected
                )
        finally:
            self._discard_stage(base)

    async def store_local(
        self, source: Path | str, *, protected_paths: Iterable[Path | str] = ()
    ) -> CachedFile:
        """把已校验过的本地视频复制进缓存目录，同样做内容去重。"""
        source_path = Path(source).expanduser()
        try:
            is_file = source_path.is_file()
            size_before = source_path.stat().st_size if is_file else 0
        except OSError as exc:
            raise InsightError("无法读取要自动缓存的本地视频文件") from exc
        if not is_file:
            raise InsightError("要自动缓存的本地视频文件不存在或不是普通文件")
        if size_before <= 0:
            raise InsightError("要自动缓存的本地视频文件为空")
        if size_before > self.max_file_bytes:
            raise InsightError(
                f"本地视频超过自动缓存单文件上限（{_format_mb(self.max_file_bytes)}）"
            )
        if self.max_total_bytes > 0 and size_before > self.max_total_bytes:
            raise InsightError(
                f"自动视频缓存总量上限（{_format_mb(self.max_total_bytes)}）不够存放这个视频，请调大 section_cache.max_total_mb"
            )
        protected = self._normalize_protected(protected_paths)
        self._ensure_dirs()
        base = self.partial_dir / uuid.uuid4().hex
        stage = Path(str(base) + _safe_suffix(source_path))
        try:
            try:
                await asyncio.to_thread(shutil.copyfile, source_path, stage)
            except OSError as exc:
                raise InsightError(
                    "复制本地视频到自动缓存失败，请检查插件数据目录的磁盘空间和写入权限"
                ) from exc
            try:
                size = stage.stat().st_size
            except OSError as exc:
                raise InsightError("自动缓存临时文件不存在或无法读取") from exc
            if size <= 0:
                raise InsightError("要自动缓存的本地视频文件为空")
            if size > self.max_file_bytes:
                raise InsightError(
                    f"本地视频超过自动缓存单文件上限（{_format_mb(self.max_file_bytes)}）"
                )
            digest = await asyncio.to_thread(_hash_file, stage)
            async with self._lock:
                return self._commit_locked(
                    stage, digest, _safe_suffix(stage), size, protected
                )
        finally:
            self._discard_stage(base)

    # -- internals ---------------------------------------------------------
    def _normalize_protected(self, paths: Iterable[Path | str]) -> set[Path]:
        result: set[Path] = set()
        for raw in paths:
            if not raw:
                continue
            try:
                result.add(Path(raw).expanduser().resolve(strict=False))
            except (OSError, RuntimeError, ValueError):
                continue
        return result

    def _cache_files(self) -> list[tuple[Path, int, float]]:
        files: list[tuple[Path, int, float]] = []
        if not self.root.exists():
            return files
        try:
            candidates = list(self.root.iterdir())
        except OSError:
            return files
        for path in candidates:
            if path.name == ".partial":
                continue
            try:
                if path.is_symlink() or not path.is_file():
                    continue
                stat = path.stat()
            except OSError:
                continue
            files.append((path, stat.st_size, stat.st_mtime))
        return files

    def _discard_stage(self, base: Path) -> None:
        try:
            for candidate in base.parent.glob(base.name + "*"):
                try:
                    if candidate.is_file() or candidate.is_symlink():
                        candidate.unlink()
                except OSError:
                    continue
        except OSError:
            return

    def _find_content_locked(self, digest: str) -> Path | None:
        if not self.root.exists():
            return None
        try:
            candidates = list(self.root.glob(digest + ".*"))
        except OSError:
            return None
        for path in candidates:
            try:
                if path.is_file() and not path.is_symlink():
                    return path
            except OSError:
                continue
        return None

    def _commit_locked(
        self,
        stage: Path,
        digest: str,
        suffix: str,
        size: int,
        protected: set[Path],
    ) -> CachedFile:
        existing = self._find_content_locked(digest)
        if existing is not None:
            self._remove_file(stage)
            try:
                os.utime(existing, None)
            except OSError:
                pass
            try:
                existing_size = existing.stat().st_size
            except OSError:
                existing_size = size
            self._debug(
                "Video Insight auto cache reused %s (%s)",
                existing.name,
                _format_mb(existing_size),
            )
            return CachedFile(path=existing, size_bytes=existing_size, created=False)
        self._make_room_locked(size, protected)
        target = self.root / f"{digest}{suffix}"
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            os.replace(stage, target)
        except OSError as exc:
            raise InsightError(
                "保存自动缓存视频失败，请检查插件数据目录的磁盘空间和写入权限"
            ) from exc
        self._debug(
            "Video Insight auto cache stored %s (%s)", target.name, _format_mb(size)
        )
        return CachedFile(path=target, size_bytes=size, created=True)

    def _remove_file(self, path: Path) -> None:
        try:
            if path.is_file() or path.is_symlink():
                path.unlink()
        except OSError:
            pass

    def _make_room_locked(self, required: int, protected: set[Path]) -> None:
        if self.max_total_bytes <= 0:
            return
        if required > self.max_total_bytes:
            raise InsightError(
                f"自动视频缓存总量上限（{_format_mb(self.max_total_bytes)}）不够存放这个视频（{_format_mb(required)}），请调大 section_cache.max_total_mb"
            )
        files = self._cache_files()
        total = sum(size for _path, size, _mtime in files)
        if total + required <= self.max_total_bytes:
            return
        candidates = sorted(
            (item for item in files if item[0] not in protected),
            key=lambda item: (item[2], item[0].name),
        )
        for path, size, _mtime in candidates:
            if total + required <= self.max_total_bytes:
                break
            try:
                path.unlink()
                total -= size
            except OSError as exc:
                self._warning(
                    "Video Insight auto cache could not evict %s: %s",
                    path.name,
                    type(exc).__name__,
                )
        if total + required > self.max_total_bytes:
            raise InsightError(
                f"自动视频缓存总量已达上限（{_format_mb(self.max_total_bytes)}），当前仍在使用的缓存无法删除；请调大 section_cache.max_total_mb，或等旧缓存过期后再试"
            )

    def _prune_locked(self, protected: set[Path]) -> list[Path]:
        removed: list[Path] = []
        now = time.time()
        files = self._cache_files()
        if self.ttl_sec > 0:
            deadline = now - self.ttl_sec
            for path, size, mtime in files:
                if path in protected or mtime >= deadline:
                    continue
                try:
                    path.unlink()
                    removed.append(path)
                except OSError as exc:
                    self._warning(
                        "Video Insight auto cache could not remove %s: %s",
                        path.name,
                        type(exc).__name__,
                    )
        cutoff = now - max(self.ttl_sec, 3600.0)
        if self.partial_dir.exists():
            try:
                staged = list(self.partial_dir.iterdir())
            except OSError:
                staged = []
            for path in staged:
                try:
                    if (
                        (path.is_file() or path.is_symlink())
                        and not path.is_dir()
                        and path.stat().st_mtime < cutoff
                    ):
                        path.unlink()
                        removed.append(path)
                except OSError:
                    continue
        if self.max_total_bytes > 0:
            files = self._cache_files()
            total = sum(size for _path, size, _mtime in files)
            candidates = sorted(
                (item for item in files if item[0] not in protected),
                key=lambda item: (item[2], item[0].name),
            )
            for path, size, _mtime in candidates:
                if total <= self.max_total_bytes:
                    break
                try:
                    path.unlink()
                    total -= size
                    removed.append(path)
                except OSError as exc:
                    self._warning(
                        "Video Insight auto cache could not remove %s: %s",
                        path.name,
                        type(exc).__name__,
                    )
        return removed


def _hash_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(_HASH_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _safe_suffix(path: Path) -> str:
    suffix = path.suffix.lower()
    if not _SAFE_SUFFIX_RE.fullmatch(suffix):
        return ".bin"
    return suffix


__all__ = ["AutoVideoStore", "CachedFile"]
