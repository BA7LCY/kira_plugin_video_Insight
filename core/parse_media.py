"""把 parse_link 结果中的主要媒体下载到插件数据目录。

只下载内容本身（视频、音频、图片、图文配图、实况照片、文件附件），
跳过头像、封面、贴图和链接预览；这些附加媒体仍会出现在解析结果的直链里。
"""

from __future__ import annotations

import asyncio
import errno
import os
import re
import secrets
import shutil
import time
from contextlib import aclosing
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Iterator, TYPE_CHECKING

from .errors import InsightError
from .send_media import send_kind_for_media_kind
from .parser_engine.models.content import (
    AudioContent,
    Content,
    FileContent,
    GalleryContent,
    ImageContent,
    LivePhotoContent,
    PostReferenceContent,
    VideoContent,
)
from .parser_engine.models.media import MediaSource
from .parser_engine.models.post import Post

if TYPE_CHECKING:
    from .parser_engine.service import ParserService

MAX_PARSE_DOWNLOADS = 20
_MAX_BASE_NAME_CHARS = 48
_INVALID_FILENAME_CHARS = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
_WHITESPACE = re.compile(r"\s+")
_SAFE_SUFFIX = re.compile(r"^\.[A-Za-z0-9]{1,10}$")
_SAFE_FORMAT = re.compile(r"^[A-Za-z0-9]{1,10}$")
_RESERVED_NAMES = {
    "CON",
    "PRN",
    "AUX",
    "NUL",
    *(f"COM{index}" for index in range(1, 10)),
    *(f"LPT{index}" for index in range(1, 10)),
}
_DEFAULT_NAMES = {
    "video": "video",
    "image": "image",
    "audio": "audio",
    "file": "file",
    "live_photo": "live_photo",
}
_PRIMARY_KINDS: tuple[tuple[type[Any], str], ...] = (
    (VideoContent, "video"),
    (AudioContent, "audio"),
    (ImageContent, "image"),
    (FileContent, "file"),
    (LivePhotoContent, "live_photo"),
)


@dataclass(slots=True)
class ParseDownloadReport:
    """Outcome of one download_primary_media call."""

    records: list[dict[str, Any]] = field(default_factory=list)
    total: int = 0
    attempted: int = 0

    @property
    def skipped(self) -> int:
        return max(0, self.total - self.attempted)


def _iter_post_contents(post: Post, seen: set[int] | None = None) -> Iterator[Content]:
    """Yield leaf contents in reading order, expanding galleries and references."""
    if seen is None:
        seen = set()
    if id(post) in seen:
        return
    seen.add(id(post))
    for content in post.contents or ():
        if isinstance(content, GalleryContent):
            yield from content.items
        elif isinstance(content, PostReferenceContent):
            yield from _iter_post_contents(content.post, seen)
        else:
            yield content


def iter_video_contents(result: Post) -> Iterator[VideoContent]:
    """Yield video items in a post, its galleries, and its referenced posts."""
    for content in _iter_post_contents(result):
        if isinstance(content, VideoContent):
            yield content


def _content_kind(content: Any) -> str:
    for content_type, kind in _PRIMARY_KINDS:
        if isinstance(content, content_type):
            return kind
    return ""


def _clean_name(value: Any, fallback: str) -> str:
    if not isinstance(value, str):
        text = ""
    else:
        text = value.replace("\r", " ").replace("\n", " ").replace("\t", " ")
    text = _INVALID_FILENAME_CHARS.sub("_", text)
    text = _WHITESPACE.sub(" ", text).strip(" .")
    if len(text) > _MAX_BASE_NAME_CHARS:
        text = text[:_MAX_BASE_NAME_CHARS].rstrip(" .")
    if not text:
        text = fallback
    if text.upper() in _RESERVED_NAMES:
        text = f"file-{text}"
    return text


def _display_name(kind: str, content: Any) -> str:
    raw = ""
    source = getattr(content, "source", None)
    if isinstance(content, FileContent):
        if isinstance(source, MediaSource):
            raw = source.download_filename or source.filename or ""
        if not raw:
            raw = content.description
    elif isinstance(content, VideoContent):
        raw = content.title or content.description
    elif isinstance(content, AudioContent):
        raw = content.title or content.description
    elif isinstance(content, ImageContent):
        raw = content.alt or content.description
    raw = raw if isinstance(raw, str) else ""
    return raw.strip()[:200]


def _media_url(media: Any) -> str:
    if media is None:
        return ""
    try:
        url = media.url
    except Exception:
        return ""
    return url if isinstance(url, str) else ""


def _suffix_for(update_path: Path, content: Any) -> str:
    suffix = update_path.suffix
    if _SAFE_SUFFIX.match(suffix):
        return suffix.lower()
    source = getattr(content, "source", None)
    fmt = getattr(source, "format", "") if source is not None else ""
    if isinstance(fmt, str) and _SAFE_FORMAT.match(fmt):
        return f".{fmt.lower()}"
    if isinstance(content, FileContent) and isinstance(source, MediaSource):
        name = source.download_filename or source.filename
        if isinstance(name, str):
            name_suffix = Path(name).suffix
            if _SAFE_SUFFIX.match(name_suffix):
                return name_suffix.lower()
    return ".bin"


@dataclass(slots=True)
class _PrimaryMedia:
    origin: MediaSource
    content: Any
    kind: str
    display_name: str


def _collect_primary_media(result: Post) -> list[_PrimaryMedia]:
    unique: dict[int, _PrimaryMedia] = {}
    for content in _iter_post_contents(result):
        kind = _content_kind(content)
        if not kind:
            continue
        source = getattr(content, "source", None)
        if not isinstance(source, MediaSource):
            continue
        origin = source.origin
        key = id(origin)
        if key in unique:
            continue
        unique[key] = _PrimaryMedia(
            origin=origin,
            content=content,
            kind=kind,
            display_name=_display_name(kind, content),
        )
    return list(unique.values())


def select_send_media(
    result: Post, kinds: Iterable[str]
) -> tuple[list[_PrimaryMedia], list[str]]:
    """按请求的发送类型各取第一条主要媒体，返回 (选中项, 缺失类型)。"""
    wanted: list[str] = []
    for kind in kinds:
        text = str(kind or "").strip().lower()
        if text and text not in wanted:
            wanted.append(text)
    selected: list[_PrimaryMedia] = []
    found: set[str] = set()
    for item in _collect_primary_media(result):
        send_kind = send_kind_for_media_kind(item.kind)
        if not send_kind or send_kind not in wanted or send_kind in found:
            continue
        found.add(send_kind)
        selected.append(item)
    return selected, [kind for kind in wanted if kind not in found]


def _new_batch_dir(download_root: Path) -> Path:
    try:
        download_root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise InsightError("无法创建媒体下载目录，请检查插件数据目录的写入权限") from exc
    stamp = time.strftime("%Y%m%d-%H%M%S")
    for _ in range(20):
        candidate = download_root / f"{stamp}-{secrets.token_hex(3)}"
        try:
            candidate.mkdir()
            return candidate
        except FileExistsError:
            continue
        except OSError as exc:
            raise InsightError("无法创建媒体下载目录，请检查插件数据目录的写入权限") from exc
    raise InsightError("无法创建媒体下载目录：下载批次名称冲突")


def _cleanup_paths(paths: list[Path], batch_dir: Path | None) -> None:
    for path in paths:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass
    if batch_dir is not None:
        try:
            batch_dir.rmdir()
        except OSError:
            pass


async def _copy_file(source: Path, part: Path, destination: Path) -> int:
    def work() -> int:
        try:
            shutil.copyfile(source, part)
            os.replace(part, destination)
            return destination.stat().st_size
        except BaseException:
            try:
                part.unlink(missing_ok=True)
            except OSError:
                pass
            raise

    return await asyncio.to_thread(work)


def _os_error_reason(error: OSError) -> str:
    """把文件读写或磁盘相关的 OSError 转成中文原因。"""
    error_no = getattr(error, "errno", None)
    if error_no in {errno.ENOSPC, getattr(errno, "EDQUOT", -1)}:
        return "磁盘空间不足"
    if error_no in (errno.EACCES, errno.EPERM):
        return "没有写入权限"
    if error_no == errno.EROFS:
        return "磁盘为只读"
    if error_no == errno.ENOENT:
        return "文件或目录不存在"
    return str(error).strip() or type(error).__name__


def _download_error_message(error: BaseException | None) -> str:
    """把下载错误转成可读原因，优先识别超时和磁盘错误。"""
    if error is None:
        return "媒体下载失败"
    if isinstance(error, TimeoutError):
        return "下载超时，请稍后重试"
    if isinstance(error, OSError):
        return f"下载文件保存失败：{_os_error_reason(error)}"
    message = str(error).strip()
    if message:
        return message
    return f"媒体下载失败（{type(error).__name__}）"


async def _download_selected_items(
    service: "ParserService",
    selected: list[_PrimaryMedia],
    *,
    download_root: Path,
    timeout: float | None = None,
) -> list[dict[str, Any]]:
    """Download preselected primary media into a new batch directory.

    Each record has ok/kind/name/url and either path/size_bytes or error.
    If the wait is cancelled, files created by this call are removed best-effort.
    """
    if not selected:
        return []

    batch_dir = _new_batch_dir(download_root)
    created_files: list[Path] = []
    pending_parts: list[Path] = []
    mapping = {id(item.origin): item for item in selected}
    records: list[dict[str, Any]] = []
    try:
        sources = [item.origin for item in selected]
        async with aclosing(service.load_media(sources=sources, timeout=timeout)) as updates:
            async for update in updates:
                item = mapping.get(id(update.source))
                if item is None:
                    continue
                url = _media_url(update.source)
                base_record: dict[str, Any] = {
                    "kind": item.kind,
                    "name": item.display_name,
                    "url": url,
                }
                if update.error is not None or update.path is None:
                    message = _download_error_message(update.error)
                    records.append({**base_record, "ok": False, "error": message})
                    continue

                source_path = Path(update.path)
                index = len(records) + 1
                base_name = _clean_name(
                    item.display_name, _DEFAULT_NAMES.get(item.kind, item.kind)
                )
                suffix = _suffix_for(source_path, item.content)
                destination = batch_dir / f"{index:02d}-{base_name}{suffix}"
                part = destination.with_name(destination.name + ".part")
                pending_parts.append(part)
                try:
                    size = await _copy_file(source_path, part, destination)
                except Exception as exc:
                    message = str(exc).strip() or type(exc).__name__
                    records.append(
                        {
                            **base_record,
                            "ok": False,
                            "error": f"保存下载文件失败：{message}",
                        }
                    )
                    try:
                        pending_parts.remove(part)
                    except ValueError:
                        pass
                    continue
                try:
                    pending_parts.remove(part)
                except ValueError:
                    pass
                created_files.append(destination)
                records.append(
                    {
                        **base_record,
                        "ok": True,
                        "path": str(destination),
                        "size_bytes": size,
                    }
                )
    except asyncio.CancelledError:
        _cleanup_paths(created_files + pending_parts, batch_dir)
        raise
    except BaseException:
        _cleanup_paths(created_files + pending_parts, batch_dir)
        raise
    if not created_files:
        _cleanup_paths([], batch_dir)
    return records


async def download_primary_media(
    service: "ParserService",
    result: Post,
    *,
    download_root: Path,
    timeout: float | None = None,
    limit: int = MAX_PARSE_DOWNLOADS,
) -> ParseDownloadReport:
    """Download primary parsed media into a new batch directory.

    Each record has ok/kind/name/url and either path/size_bytes or error.
    At most limit unique media are attempted; the remainder are reported via
    total/attempted. If the wait is cancelled, files created by this call are
    removed best-effort.
    """
    limit = max(1, int(limit))
    primary = _collect_primary_media(result)
    selected = primary[:limit]
    report = ParseDownloadReport(
        records=[], total=len(primary), attempted=len(selected)
    )
    if not selected:
        return report
    report.records = await _download_selected_items(
        service,
        selected,
        download_root=download_root,
        timeout=timeout,
    )
    return report


async def download_send_media(
    service: "ParserService",
    result: Post,
    kinds: Iterable[str],
    *,
    download_root: Path,
    timeout: float | None = None,
) -> tuple[ParseDownloadReport, list[str]]:
    """下载请求类型各第一条主要媒体，返回 (下载报告, 缺失的发送类型)。"""
    selected, missing = select_send_media(result, kinds)
    report = ParseDownloadReport(
        records=[], total=len(selected), attempted=len(selected)
    )
    if not selected:
        return report, missing
    report.records = await _download_selected_items(
        service,
        selected,
        download_root=download_root,
        timeout=timeout,
    )
    return report, missing


__all__ = [
    "MAX_PARSE_DOWNLOADS",
    "ParseDownloadReport",
    "download_primary_media",
    "download_send_media",
    "iter_video_contents",
    "select_send_media",
]
