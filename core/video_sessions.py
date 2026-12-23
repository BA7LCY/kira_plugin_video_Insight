"""同一视频追问会话的内存索引与插件数据目录落盘信息。

会话只保存索引；视频文件由调用方移动到插件数据目录或复用已有本地文件。
索引不跨插件重启保留，因此 initialize() 会清空遗留的会话文件。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .errors import InsightError

_SESSION_ID_PREFIX = "vs_"
_ID_ATTEMPTS = 8


@dataclass
class VideoSession:
    """A follow-up session pointing at one local video file."""

    session_id: str
    session_key: str
    source_path: Path
    source_owned: bool
    source_duration_sec: float
    created_at: float
    expires_at: float
    selection: tuple[tuple[float, float], ...] = ()
    uploaded_file_name: str = ""
    uploaded_file_uri: str = ""
    uploaded_selection: tuple[tuple[float, float], ...] = ()
    media_kind: str = "video"


class VideoSessionStore:
    """Keep follow-up sessions in memory with their local files on disk.

    source_owned means the session owns the local file and may delete it
    when the session expires; referenced user files are never removed.
    """

    def __init__(
        self,
        directory: Path,
        *,
        ttl_sec: float,
        max_count: int,
        logger: Any = None,
        clock: Any = None,
    ):
        self.directory = Path(directory)
        self.ttl_sec = max(0.0, float(ttl_sec))
        self.max_count = max(1, int(max_count))
        self.logger = logger
        self._clock = clock or time.time
        self._sessions: dict[str, VideoSession] = {}

    def _now(self) -> float:
        return float(self._clock())

    def _new_id(self) -> str:
        for _ in range(_ID_ATTEMPTS):
            session_id = _SESSION_ID_PREFIX + secrets.token_hex(6)
            if session_id not in self._sessions:
                return session_id
        raise InsightError("无法生成新的视频会话编号，请重试")

    def allocate(self) -> tuple[str, Path]:
        """Allocate a unique session id and its owned file directory."""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise InsightError(
                "无法创建视频会话目录，请检查插件数据目录的写入权限"
            ) from exc
        for _ in range(_ID_ATTEMPTS):
            session_id = self._new_id()
            directory = self.directory / session_id
            try:
                directory.mkdir(exist_ok=False)
            except FileExistsError:
                continue
            except OSError as exc:
                raise InsightError(
                    "无法创建视频会话目录，请检查插件数据目录的写入权限"
                ) from exc
            return session_id, directory
        raise InsightError("无法生成新的视频会话编号，请重试")

    def new_id(self) -> str:
        """Reserve a unique session id without creating a directory."""
        return self._new_id()

    def build(
        self,
        session_id: str,
        *,
        session_key: str,
        source_path: Path,
        source_owned: bool,
        source_duration_sec: float,
        selection: tuple[tuple[float, float], ...] = (),
        uploaded_file_name: str = "",
        uploaded_file_uri: str = "",
        uploaded_selection: tuple[tuple[float, float], ...] = (),
        media_kind: str = "video",
    ) -> VideoSession:
        """Create a session object using this store's clock and TTL."""
        now = self._now()
        return VideoSession(
            session_id=session_id,
            session_key=session_key,
            source_path=Path(source_path),
            source_owned=source_owned,
            source_duration_sec=float(source_duration_sec),
            created_at=now,
            expires_at=now + self.ttl_sec,
            selection=selection,
            uploaded_file_name=uploaded_file_name,
            uploaded_file_uri=uploaded_file_uri,
            uploaded_selection=uploaded_selection,
            media_kind=media_kind,
        )

    def register(self, session: VideoSession) -> list[VideoSession]:
        """Register a session and return expired or capacity-evicted sessions."""
        if session.session_id in self._sessions:
            raise InsightError("视频会话编号冲突，请重试")
        evicted = self.expired()
        if len(self._sessions) >= self.max_count:
            ordered = sorted(self._sessions.values(), key=lambda item: item.created_at)
            while ordered and len(self._sessions) >= self.max_count:
                victim = ordered.pop(0)
                if self._sessions.pop(victim.session_id, None) is not None:
                    evicted.append(victim)
        self._sessions[session.session_id] = session
        return evicted

    def get(self, session_id: str, session_key: str) -> VideoSession:
        """Return a session for the source chat; raise readable errors."""
        session = self._sessions.get(session_id)
        if session is None:
            raise InsightError(
                "媒体会话不存在或已过期，请重新提交视频或音频获取新的 session_id。"
            )
        if session.session_key != session_key:
            raise InsightError("这个 session_id 不属于当前聊天，不能在这里使用。")
        if self._now() >= session.expires_at:
            raise InsightError(
                "媒体会话已过期，请重新提交视频或音频获取新的 session_id。"
            )
        return session

    def expired(self, now: float | None = None) -> list[VideoSession]:
        """Remove and return sessions whose TTL has elapsed."""
        moment = self._now() if now is None else float(now)
        removed: list[VideoSession] = []
        for session_id, session in list(self._sessions.items()):
            if moment >= session.expires_at:
                self._sessions.pop(session_id, None)
                removed.append(session)
        return removed

    def clear(self) -> list[VideoSession]:
        """Forget all sessions and return them for resource cleanup."""
        sessions = list(self._sessions.values())
        self._sessions.clear()
        return sessions

    def __len__(self) -> int:
        return len(self._sessions)
