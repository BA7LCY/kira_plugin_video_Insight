"""按会话保留最近一次搜索候选，供跨轮选择候选编号和候选图去重使用。

候选缓存只保存在插件进程内存里，不写磁盘，不注入模型上下文，也不发送消息。
模型只有在显式调用 parse_link(candidate_index=编号) 时才会读取这里的候选链接。
"""

from __future__ import annotations

import json
import time
from collections import OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

# 最近一次有结果的搜索候选默认保留 30 分钟；最多同时保留 64 个会话，按最近访问淘汰。
CANDIDATE_CACHE_TTL_SECONDS = 30 * 60.0
CANDIDATE_CACHE_MAX_SESSIONS = 64

# 搜索卡消息编号只在内存里保留，最多同时保留 64 个会话，按最近访问淘汰。
SEARCH_CARD_MESSAGE_MAX_SESSIONS = 64

# 候选图去重判定结果。
CARD_SEND = "send"
CARD_ALREADY_SENT = "already_sent"

# 按候选编号查找链接的结果。
CANDIDATE_LOOKUP_OK = "ok"
CANDIDATE_LOOKUP_MISSING = "missing"
CANDIDATE_LOOKUP_EXPIRED = "expired"
CANDIDATE_LOOKUP_OUT_OF_RANGE = "out_of_range"
CANDIDATE_LOOKUP_NO_URL = "no_url"


def normalize_candidate_index(value: Any) -> int:
    """两个工具共用从 1 开始的编号；0 仅表示没有传编号。"""
    if value is None:
        return 0
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return 0
        if value.isascii() and value.isdigit():
            try:
                value = int(value)
            except ValueError:
                pass
    if type(value) is not int or value < 1:
        raise ValueError("参数 candidate_index 必须是大于等于 1 的整数（从 1 开始编号）。")
    return value


def _snapshot_candidates(
    candidates: Sequence[Mapping[str, Any]],
    *,
    search_key: str = "",
) -> tuple[tuple[dict[str, Any], ...], str]:
    """复制候选快照并生成可比较的签名，列表顺序和搜索页也参与比较。"""
    snapshot = tuple(dict(item) for item in candidates)
    payload: Any = snapshot
    if search_key:
        payload = {"search_key": search_key, "candidates": snapshot}
    signature = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return snapshot, signature


@dataclass
class _CandidateEntry:
    candidates: tuple[dict[str, Any], ...]
    signature: str
    card_sent: bool
    stored_at: float


@dataclass(frozen=True)
class SearchCandidateLookup:
    """按编号查找搜索候选得到的只读结果。"""

    status: str
    index: int
    total: int = 0
    url: str = ""
    candidate: Mapping[str, Any] | None = None


class SearchCandidateCache:
    """按会话保存最近一次有结果的搜索候选。

    同一个会话只保留最近一次非空搜索结果；新的非空结果会替换旧的候选。
    同一批候选图确认发送成功后，后续相同搜索返回 already_sent 并跳过重复发送；
    上次候选图没有发出去时继续允许重试。缓存过期、插件重启或容量淘汰后，
    按编号解析会返回可读的失败状态，模型可以重新搜索。
    """

    def __init__(
        self,
        *,
        ttl_sec: float = CANDIDATE_CACHE_TTL_SECONDS,
        max_sessions: int = CANDIDATE_CACHE_MAX_SESSIONS,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.ttl_sec = max(0.0, float(ttl_sec))
        self.max_sessions = max(1, int(max_sessions))
        self._clock = clock or time.monotonic
        self._entries: OrderedDict[str, _CandidateEntry] = OrderedDict()

    def clear(self) -> None:
        """清空所有会话的候选缓存。"""
        self._entries.clear()

    def _prune(self, now: float) -> None:
        if self.ttl_sec <= 0:
            self._entries.clear()
            return
        expired = [
            key
            for key, entry in self._entries.items()
            if now - entry.stored_at >= self.ttl_sec
        ]
        for key in expired:
            self._entries.pop(key, None)

    def card_decision(
        self,
        session_key: str,
        candidates: Sequence[Mapping[str, Any]],
        *,
        search_key: str = "",
    ) -> str:
        """判断这组候选图应当发送还是已经发送过。

        同一会话、同一搜索页、同一批候选且上次确认发送成功时返回 already_sent，
        并刷新保留时间；其他情况返回 send，让调用方正常发送或重试。
        """
        session = str(session_key or "").strip()
        if not session or not candidates or self.ttl_sec <= 0:
            return CARD_SEND
        _snapshot, signature = _snapshot_candidates(candidates, search_key=search_key)
        now = self._clock()
        self._prune(now)
        entry = self._entries.get(session)
        if entry is not None and entry.signature == signature and entry.card_sent:
            entry.stored_at = now
            self._entries.move_to_end(session)
            return CARD_ALREADY_SENT
        return CARD_SEND

    def record(
        self,
        session_key: str,
        candidates: Sequence[Mapping[str, Any]],
        *,
        card_sent: bool,
        search_key: str = "",
    ) -> None:
        """保存一次非空搜索结果及其候选图发送结果。"""
        session = str(session_key or "").strip()
        if not session or not candidates or self.ttl_sec <= 0:
            return
        snapshot, signature = _snapshot_candidates(candidates, search_key=search_key)
        now = self._clock()
        self._prune(now)
        existing = self._entries.get(session)
        keep_sent = bool(
            existing is not None
            and existing.signature == signature
            and existing.card_sent
        )
        if existing is not None:
            self._entries.pop(session, None)
        self._entries[session] = _CandidateEntry(
            candidates=snapshot,
            signature=signature,
            card_sent=bool(card_sent) or keep_sent,
            stored_at=now,
        )
        while len(self._entries) > self.max_sessions:
            self._entries.popitem(last=False)

    def lookup(self, session_key: str, index: int) -> SearchCandidateLookup:
        """按从 1 开始的编号查找当前会话最近一次搜索的候选链接。"""
        session = str(session_key or "").strip()
        if not session or self.ttl_sec <= 0:
            return SearchCandidateLookup(status=CANDIDATE_LOOKUP_MISSING, index=index)
        now = self._clock()
        entry = self._entries.get(session)
        if entry is None:
            return SearchCandidateLookup(status=CANDIDATE_LOOKUP_MISSING, index=index)
        if now - entry.stored_at >= self.ttl_sec:
            self._entries.pop(session, None)
            return SearchCandidateLookup(
                status=CANDIDATE_LOOKUP_EXPIRED,
                index=index,
                total=len(entry.candidates),
            )
        total = len(entry.candidates)
        if index < 1 or index > total:
            return SearchCandidateLookup(
                status=CANDIDATE_LOOKUP_OUT_OF_RANGE,
                index=index,
                total=total,
            )
        candidate = entry.candidates[index - 1]
        url = str(candidate.get("url") or "").strip()
        if not url:
            return SearchCandidateLookup(
                status=CANDIDATE_LOOKUP_NO_URL,
                index=index,
                total=total,
                candidate=dict(candidate),
            )
        self._entries.move_to_end(session)
        return SearchCandidateLookup(
            status=CANDIDATE_LOOKUP_OK,
            index=index,
            total=total,
            url=url,
            candidate=dict(candidate),
        )

    def __len__(self) -> int:
        return len(self._entries)


class SearchCardMessageCache:
    """按会话记录上一张已发送搜索卡的消息编号，用于新卡成功后撤回旧卡。

    编号只保存在插件进程内存里，不写日志、不进入工具返回和聊天消息；
    超出容量时淘汰最久未使用的会话，插件重启后清空。
    """

    def __init__(self, *, max_sessions: int = SEARCH_CARD_MESSAGE_MAX_SESSIONS) -> None:
        self.max_sessions = max(1, int(max_sessions))
        self._messages: OrderedDict[str, str] = OrderedDict()

    def clear(self) -> None:
        """清空所有会话记录的搜索卡消息编号。"""
        self._messages.clear()

    def previous_message(self, session_key: str) -> str:
        """返回该会话上一张搜索卡的消息编号，没有记录时返回空字符串。"""
        session = str(session_key or "").strip()
        if not session:
            return ""
        message_id = self._messages.get(session, "")
        if message_id:
            self._messages.move_to_end(session)
        return message_id

    def remember_message(self, session_key: str, message_id: Any) -> None:
        """记录新搜索卡的消息编号；没有编号时清除旧记录。"""
        session = str(session_key or "").strip()
        if not session:
            return
        value = str(message_id or "").strip()
        self._messages.pop(session, None)
        if not value:
            return
        self._messages[session] = value
        while len(self._messages) > self.max_sessions:
            self._messages.popitem(last=False)
