"""视频来源复用辅助：链接归一化、插件下载索引和引用消息扫描。

本模块不导入 KiraAI/AstrBot。宿主消息历史、归档目录和允许目录由 main.py 注入；
这里只处理纯数据校验，方便单独做离线测试。
"""

from __future__ import annotations

import mimetypes
import re
import time
from collections.abc import Callable, Iterable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from .bilibili import extract_reference as extract_bili_reference
from .links import first_url
from .video_autocache import (
    VIDEO_EXTENSIONS,
    IncomingVideo,
    scan_message_videos,
)

_VIDEO_SUFFIX_RE = re.compile(r"^\.[a-z0-9]{1,8}$")
_MIME_SUFFIXES = {
    "video/mp4": ".mp4",
    "video/quicktime": ".mov",
    "video/webm": ".webm",
    "video/x-matroska": ".mkv",
    "video/x-msvideo": ".avi",
    "video/x-flv": ".flv",
    "video/mpeg": ".mpeg",
    "video/3gpp": ".3gp",
}


def normalize_url_key(value: str) -> str:
    """把 http(s) 链接归一化成可比较的键；无法识别时返回空字符串。"""
    text = str(value or "").strip()
    if not text:
        return ""
    try:
        parts = urlsplit(text)
    except ValueError:
        return ""
    scheme = parts.scheme.lower()
    host = (parts.hostname or "").lower().rstrip(".")
    if scheme not in {"http", "https"} or not host:
        return ""
    try:
        port = parts.port
    except ValueError:
        return ""
    if port is not None and not (
        (scheme == "http" and port == 80) or (scheme == "https" and port == 443)
    ):
        netloc = f"{host}:{port}"
    else:
        netloc = host
    path = parts.path or "/"
    if len(path) > 1:
        path = path.rstrip("/")
    return urlunsplit((scheme, netloc, path, parts.query, ""))


def video_reuse_keys(text: str, extra_urls: Iterable[str] = ()) -> tuple[str, ...]:
    """从输入文字、解析结果链接中提取复用键（B 站编号优先，其次 URL）。"""
    keys: list[str] = []
    seen: set[str] = set()

    def add(key: str) -> None:
        if key and key not in seen:
            seen.add(key)
            keys.append(key)

    def add_candidate(candidate: str) -> None:
        if not isinstance(candidate, str) or not candidate.strip():
            return
        try:
            reference = extract_bili_reference(candidate)
        except (TypeError, ValueError):
            reference = None
        if reference is not None:
            page = max(1, int(reference.page or 1))
            add(f"bilibili:{reference.kind}:{reference.value}:p{page}")
        url = first_url(candidate)
        if url:
            normalized = normalize_url_key(url)
            if normalized:
                add("url:" + normalized)

    add_candidate(text)
    for candidate in extra_urls:
        add_candidate(candidate)
    return tuple(keys)


@dataclass
class _ReuseEntry:
    path: Path
    expires_at: float


class VideoReuseIndex:
    """插件下载视频的按链接索引；每次命中前重新校验文件。"""

    def __init__(
        self,
        *,
        allowed_roots: Iterable[Path],
        max_bytes: int,
        ttl_sec: float = 0.0,
        max_entries: int = 200,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.roots = tuple(Path(root).expanduser().resolve() for root in allowed_roots)
        self.max_bytes = max(1, int(max_bytes))
        self.ttl_sec = max(0.0, float(ttl_sec))
        self.max_entries = max(1, int(max_entries))
        self.clock = clock
        self._entries: dict[str, _ReuseEntry] = {}

    def _validate(self, value: Path | str) -> tuple[Path, int] | None:
        try:
            raw = Path(value).expanduser()
            if not raw.is_absolute() or raw.is_symlink():
                return None
            resolved = raw.resolve(strict=True)
            if resolved.is_symlink() or not any(
                resolved.is_relative_to(root) for root in self.roots
            ):
                return None
            if not resolved.is_file():
                return None
            size = resolved.stat().st_size
        except (OSError, RuntimeError, ValueError):
            return None
        if size <= 0 or size > self.max_bytes:
            return None
        return resolved, size

    def _prune_expired(self, now: float) -> None:
        expired = [
            key for key, entry in self._entries.items() if entry.expires_at <= now
        ]
        for key in expired:
            self._entries.pop(key, None)

    def remember(self, keys: Iterable[str], path: Path | str) -> bool:
        """登记一个已下载文件；路径不合法或超出允许范围时不记录。"""
        validated = self._validate(path)
        if validated is None:
            return False
        resolved, _size = validated
        now = self.clock()
        expires_at = now + self.ttl_sec if self.ttl_sec > 0 else float("inf")
        self._prune_expired(now)
        added = False
        for key in keys:
            if not isinstance(key, str) or not key:
                continue
            self._entries.pop(key, None)
            self._entries[key] = _ReuseEntry(resolved, expires_at)
            added = True
        while len(self._entries) > self.max_entries:
            self._entries.pop(next(iter(self._entries)))
        return added

    def lookup(self, keys: Iterable[str]) -> Path | None:
        """按复用键查找文件；过期、缺失、越界或不可信时删除记录并返回空。"""
        now = self.clock()
        for key in keys:
            if not isinstance(key, str) or not key:
                continue
            entry = self._entries.get(key)
            if entry is None:
                continue
            if entry.expires_at <= now:
                self._entries.pop(key, None)
                continue
            validated = self._validate(entry.path)
            if validated is None or validated[0] != entry.path:
                self._entries.pop(key, None)
                continue
            return entry.path
        return None

    def clear(self) -> None:
        self._entries.clear()

    def __len__(self) -> int:
        return len(self._entries)


def video_file_suffix(name: Any, mime: Any, fallback: str = ".mp4") -> str:
    """从原文件名或 MIME 猜测一个安全的视频后缀。"""
    name_text = str(name or "")
    if name_text:
        clean_name = name_text.split("?", 1)[0].split("#", 1)[0]
        suffix = Path(clean_name).suffix.lower()
        if _VIDEO_SUFFIX_RE.match(suffix) and suffix in VIDEO_EXTENSIONS:
            return suffix
    mime_text = str(mime or "").split(";", 1)[0].strip().lower()
    if mime_text in _MIME_SUFFIXES:
        return _MIME_SUFFIXES[mime_text]
    if mime_text.startswith("video/"):
        guessed = (mimetypes.guess_extension(mime_text) or "").lower()
        if _VIDEO_SUFFIX_RE.match(guessed) and guessed in VIDEO_EXTENSIONS:
            return guessed
    return fallback


@dataclass(frozen=True)
class QuotedReply:
    """一条引用消息及其内层链里的视频候选。"""

    message_id: str
    sources: tuple[IncomingVideo, ...] = ()
    names: tuple[str, ...] = ()


@dataclass(frozen=True)
class LocalVideoCandidate:
    """宿主消息链里指向本地文件的视频元素。"""

    path: str
    name: str = ""
    mime: str = ""


def _walk_replies(chain: Any, depth: int, seen_ids: set[str]) -> Iterator[QuotedReply]:
    if chain is None or depth > 4:
        return
    try:
        elements = list(chain)
    except TypeError:
        return
    for element in elements:
        try:
            if type(element).__name__ == "Reply":
                message_id = str(getattr(element, "message_id", "") or "").strip()
                inner = getattr(element, "chain", None)
                scan = scan_message_videos(inner) if inner is not None else None
                if message_id and message_id not in seen_ids:
                    seen_ids.add(message_id)
                    yield QuotedReply(
                        message_id=message_id,
                        sources=tuple(scan.sources) if scan is not None else (),
                        names=tuple(scan.names) if scan is not None else (),
                    )
                if inner is not None:
                    yield from _walk_replies(inner, depth + 1, seen_ids)
            chains = getattr(element, "chains", None)
            if chains:
                for inner_chain in chains:
                    yield from _walk_replies(inner_chain, depth + 1, seen_ids)
        except (AttributeError, TypeError, ValueError):
            continue


def event_message_chains(event: Any) -> Iterator[Any]:
    """按从新到旧的顺序给出当前事件可检查的消息链。"""
    messages = getattr(event, "messages", None)
    if messages:
        for message in reversed(list(messages)):
            chain = getattr(message, "chain", None)
            if chain is not None:
                yield chain
        return
    message = getattr(event, "message", None)
    if message is not None:
        chain = getattr(message, "chain", None)
        if chain is not None:
            yield chain
        return
    chain = getattr(event, "chain", None)
    if chain is not None:
        yield chain


def collect_quoted_replies(event: Any) -> tuple[QuotedReply, ...]:
    """收集当前消息里的引用消息（不受 Reply 是否带内层链影响）。"""
    replies: list[QuotedReply] = []
    seen_ids: set[str] = set()
    for chain in event_message_chains(event):
        replies.extend(_walk_replies(chain, 0, seen_ids))
    return tuple(replies)


def local_video_candidates(chain: Any) -> tuple[LocalVideoCandidate, ...]:
    """从一条宿主消息链里取出本地视频路径（含嵌套引用/转发链）。"""
    scan = scan_message_videos(chain)
    result: list[LocalVideoCandidate] = []
    seen: set[str] = set()
    for source in scan.sources:
        if not source.local_path or source.local_path in seen:
            continue
        seen.add(source.local_path)
        result.append(
            LocalVideoCandidate(
                path=source.local_path,
                name=source.name,
                mime=source.mime,
            )
        )
    return tuple(result)


__all__ = [
    "LocalVideoCandidate",
    "QuotedReply",
    "VideoReuseIndex",
    "collect_quoted_replies",
    "event_message_chains",
    "local_video_candidates",
    "normalize_url_key",
    "video_file_suffix",
    "video_reuse_keys",
]
