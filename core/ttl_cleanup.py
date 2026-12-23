"""按保留时间清理插件下载文件和解析引擎临时缓存。

只处理插件数据目录下的 downloads 和 parser/tmp：
- 依据文件最后修改时间判断是否过期，只删除普通文件；
- 不跟随符号链接和 Windows 目录联接，清理目标必须在数据目录内；
- 删除空出来的子目录，但保留两个根目录；
- 解析、下载和视频理解使用 downloads 里的本地文件时通过 StorageActivityGate 互斥，
  避免清理正在使用的文件。
"""

from __future__ import annotations

import asyncio
import errno
import os
import stat
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_TTL_HOURS = 72
MAX_TTL_HOURS = 8760
CLEANUP_INTERVAL_SECONDS = 3600.0
DOWNLOADS_DIRNAME = "downloads"
PARSER_TMP_PARTS = ("parser", "tmp")


@dataclass(frozen=True)
class CleanupReport:
    """一次清理的结果统计，供日志和测试使用。"""

    removed_files: int = 0
    removed_directories: int = 0
    failed_files: int = 0
    failed_directories: int = 0


class StorageActivityGate:
    """解析/下载活动先行的读写门闩。

    多个解析或下载可以同时持有保护；清理需要等它们全部结束并独占门闩。
    清理期间新来的解析/下载会等待清理结束，避免删除正在写入的缓存。
    """

    def __init__(self) -> None:
        self._condition = asyncio.Condition()
        self._active = 0
        self._cleaning = False

    @asynccontextmanager
    async def protect(self) -> AsyncIterator[None]:
        async with self._condition:
            while self._cleaning:
                await self._condition.wait()
            self._active += 1
        try:
            yield
        finally:
            async with self._condition:
                self._active -= 1
                if self._active == 0:
                    self._condition.notify_all()

    @asynccontextmanager
    async def exclusive(self) -> AsyncIterator[None]:
        async with self._condition:
            while self._cleaning or self._active > 0:
                await self._condition.wait()
            self._cleaning = True
        try:
            yield
        finally:
            async with self._condition:
                self._cleaning = False
                self._condition.notify_all()


def _path_is_link_like(path: Path) -> bool:
    """符号链接或 Windows 目录联接都跳过；检查失败时按链接处理。"""
    try:
        if path.is_symlink():
            return True
        junction_check = getattr(path, "is_junction", None)
        return bool(junction_check()) if callable(junction_check) else False
    except OSError:
        return True


def _entry_is_link_like(entry: os.DirEntry) -> bool:
    try:
        if entry.is_symlink():
            return True
        junction_check = getattr(entry, "is_junction", None)
        return bool(junction_check()) if callable(junction_check) else False
    except OSError:
        return True


class StorageTtlCleaner:
    """按 TTL 清理 downloads 与 parser/tmp 的后台清理器。"""

    def __init__(
        self,
        *,
        data_dir: Path | str,
        ttl_hours: int,
        interval_seconds: float | None = None,
        logger: Any = None,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._data_dir = Path(data_dir)
        self._ttl_hours = min(max(0, int(ttl_hours)), MAX_TTL_HOURS)
        self._interval_seconds = float(
            CLEANUP_INTERVAL_SECONDS if interval_seconds is None else interval_seconds
        )
        self._logger = logger
        self._now = now
        self.gate = StorageActivityGate()
        self._downloads_root = self._data_dir / DOWNLOADS_DIRNAME
        self._parser_tmp_root = self._data_dir.joinpath(*PARSER_TMP_PARTS)

    @property
    def ttl_hours(self) -> int:
        return self._ttl_hours

    @property
    def interval_seconds(self) -> float:
        return self._interval_seconds

    @property
    def downloads_root(self) -> Path:
        return self._downloads_root

    @property
    def parser_tmp_root(self) -> Path:
        return self._parser_tmp_root

    def protect(self) -> Any:
        """进入解析/下载等会访问这些目录的活动保护区间。"""
        return self.gate.protect()

    async def run(self) -> None:
        """启动后立即清理一次，之后按固定间隔继续清理，可被取消。"""
        if self._ttl_hours <= 0:
            return
        while True:
            try:
                await self.run_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 后台清理不能把插件带崩
                self._warn(
                    f"Video Insight storage cleanup failed: {type(exc).__name__}: {exc}"
                )
            await asyncio.sleep(self._interval_seconds)

    async def run_once(self) -> CleanupReport:
        """执行一次完整清理；TTL 为 0 时直接返回空结果。"""
        if self._ttl_hours <= 0:
            return CleanupReport()
        async with self.gate.exclusive():
            cutoff = self._now() - self._ttl_hours * 3600
            try:
                expired_files, directories = await asyncio.to_thread(self._scan, cutoff)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - 扫描失败只写日志
                self._warn(
                    "Video Insight storage cleanup scan failed: "
                    f"{type(exc).__name__}: {exc}"
                )
                return CleanupReport()

            removed_files = 0
            failed_files = 0
            for path in expired_files:
                try:
                    await asyncio.to_thread(self._delete_file, path)
                except asyncio.CancelledError:
                    raise
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    failed_files += 1
                    self._warn(
                        f"Video Insight storage cleanup could not delete {path}: {exc}"
                    )
                else:
                    removed_files += 1

            removed_directories = 0
            failed_directories = 0
            # 先处理更深的空目录，再处理它的父目录。
            for directory in sorted(
                directories, key=lambda item: len(item.parts), reverse=True
            ):
                try:
                    await asyncio.to_thread(self._remove_empty_directory, directory)
                except asyncio.CancelledError:
                    raise
                except FileNotFoundError:
                    continue
                except OSError as exc:
                    if exc.errno in (errno.ENOTEMPTY, errno.EEXIST):
                        continue
                    failed_directories += 1
                    self._warn(
                        "Video Insight storage cleanup could not remove "
                        f"directory {directory}: {exc}"
                    )
                else:
                    removed_directories += 1

            report = CleanupReport(
                removed_files=removed_files,
                removed_directories=removed_directories,
                failed_files=failed_files,
                failed_directories=failed_directories,
            )
            if removed_files or removed_directories:
                self._info(
                    "Video Insight storage cleanup removed "
                    f"{removed_files} file(s) and {removed_directories} "
                    f"empty directory(ies) (ttl={self._ttl_hours}h)"
                )
            return report

    def _scan(self, cutoff: float) -> tuple[list[Path], list[Path]]:
        """在工作线程里遍历两个根目录，返回过期文件和所有子目录。"""
        expired_files: list[Path] = []
        directories: list[Path] = []
        for root in (self._downloads_root, self._parser_tmp_root):
            if not self._root_is_safe(root):
                continue
            stack = [root]
            while stack:
                current = stack.pop()
                try:
                    with os.scandir(current) as iterator:
                        entries = list(iterator)
                except OSError as exc:
                    self._warn(
                        f"Video Insight storage cleanup could not scan {current}: {exc}"
                    )
                    continue
                for entry in entries:
                    try:
                        if _entry_is_link_like(entry):
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            child = Path(entry.path)
                            directories.append(child)
                            stack.append(child)
                            continue
                        if not entry.is_file(follow_symlinks=False):
                            continue
                        info = entry.stat(follow_symlinks=False)
                        if stat.S_ISREG(info.st_mode) and info.st_mtime < cutoff:
                            expired_files.append(Path(entry.path))
                    except OSError as exc:
                        self._warn(
                            "Video Insight storage cleanup could not inspect "
                            f"{entry.path}: {exc}"
                        )
        expired_files.sort(key=lambda item: str(item))
        return expired_files, directories

    def _root_is_safe(self, root: Path) -> bool:
        """根目录及它到数据目录之间的每一层都必须是普通目录。"""
        try:
            relative = root.relative_to(self._data_dir)
        except ValueError:
            return False
        if not relative.parts:
            return False
        current = self._data_dir
        for part in relative.parts:
            current = current / part
            try:
                if _path_is_link_like(current) or not current.is_dir():
                    return False
            except OSError:
                return False
        return True

    @staticmethod
    def _delete_file(path: Path) -> None:
        path.unlink()

    @staticmethod
    def _remove_empty_directory(path: Path) -> None:
        path.rmdir()

    def _warn(self, message: str) -> None:
        self._log("warning", message)

    def _info(self, message: str) -> None:
        self._log("info", message)

    def _log(self, level: str, message: str) -> None:
        logger = self._logger
        if logger is None:
            return
        method = getattr(logger, level, None)
        if callable(method):
            method(message)
