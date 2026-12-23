"""搜索候选缓存的纯单元测试：TTL、容量、去重判定和按编号查找。"""

from __future__ import annotations

from video_insight_plugin.core.search_history import (
    CANDIDATE_CACHE_MAX_SESSIONS,
    CANDIDATE_CACHE_TTL_SECONDS,
    CANDIDATE_LOOKUP_EXPIRED,
    CANDIDATE_LOOKUP_MISSING,
    CANDIDATE_LOOKUP_NO_URL,
    CANDIDATE_LOOKUP_OK,
    CANDIDATE_LOOKUP_OUT_OF_RANGE,
    CARD_ALREADY_SENT,
    CARD_SEND,
    SearchCandidateCache,
)

_ROWS_A = (
    {"index": 1, "title": "候选 1", "url": "https://example.test/a1"},
    {"index": 2, "title": "候选 2", "url": "https://example.test/a2"},
)
_ROWS_B = ({"index": 1, "title": "候选 3", "url": "https://example.test/b1"},)


class _Clock:
    def __init__(self) -> None:
        self.now = 0.0

    def __call__(self) -> float:
        return self.now


def test_default_settings_keep_candidates_for_30_minutes_and_64_chats():
    assert CANDIDATE_CACHE_TTL_SECONDS == 1800.0
    assert CANDIDATE_CACHE_MAX_SESSIONS == 64
    cache = SearchCandidateCache()
    assert cache.ttl_sec == 1800.0
    assert cache.max_sessions == 64
    assert len(cache) == 0


def test_same_batch_after_success_is_already_sent_only_for_that_chat():
    cache = SearchCandidateCache()
    cache.record("chat-a", _ROWS_A, card_sent=True)
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    assert cache.card_decision("chat-a", _ROWS_B) == CARD_SEND
    assert cache.card_decision("chat-a", tuple(reversed(_ROWS_A))) == CARD_SEND
    assert cache.card_decision("chat-b", _ROWS_A) == CARD_SEND


def test_failed_card_can_retry_and_later_failure_does_not_downgrade_success():
    cache = SearchCandidateCache()
    cache.record("chat-a", _ROWS_A, card_sent=False)
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_SEND
    cache.record("chat-a", _ROWS_A, card_sent=True)
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    cache.record("chat-a", _ROWS_A, card_sent=False)
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    cache.record("chat-a", _ROWS_B, card_sent=False)
    assert cache.card_decision("chat-a", _ROWS_B) == CARD_SEND
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_SEND
    found = cache.lookup("chat-a", 1)
    assert found.status == CANDIDATE_LOOKUP_OK
    assert found.url == "https://example.test/b1"


def test_card_decision_refreshes_ttl_but_lookup_does_not():
    clock = _Clock()
    cache = SearchCandidateCache(clock=clock)
    cache.record("chat-a", _ROWS_A, card_sent=True)
    clock.now = 1799.0
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    clock.now = 3598.0
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    clock.now = 5397.0
    found = cache.lookup("chat-a", 1)
    assert found.status == CANDIDATE_LOOKUP_OK
    assert found.total == 2
    clock.now = 5398.0
    expired = cache.lookup("chat-a", 1)
    assert expired.status == CANDIDATE_LOOKUP_EXPIRED
    assert expired.total == 2
    assert cache.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_MISSING
    assert len(cache) == 0


def test_lookup_reports_missing_out_of_range_and_missing_url():
    cache = SearchCandidateCache()
    assert cache.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_MISSING
    cache.record("chat-a", _ROWS_A, card_sent=True)
    too_low = cache.lookup("chat-a", 0)
    assert (too_low.status, too_low.total) == (CANDIDATE_LOOKUP_OUT_OF_RANGE, 2)
    too_high = cache.lookup("chat-a", 3)
    assert (too_high.status, too_high.total) == (CANDIDATE_LOOKUP_OUT_OF_RANGE, 2)
    rows = (
        {"index": 1, "title": "空链接", "url": "   "},
        {"index": 2, "title": "正常", "url": "https://example.test/ok"},
    )
    cache.record("chat-b", rows, card_sent=True)
    no_url = cache.lookup("chat-b", 1)
    assert no_url.status == CANDIDATE_LOOKUP_NO_URL
    assert no_url.total == 2
    assert no_url.candidate["title"] == "空链接"
    assert no_url.url == ""


def test_lru_access_keeps_recently_used_chat_when_evicting():
    cache = SearchCandidateCache(max_sessions=2)
    cache.record("chat-a", _ROWS_A, card_sent=True)
    cache.record("chat-b", _ROWS_B, card_sent=True)
    assert cache.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_OK
    cache.record("chat-c", _ROWS_B, card_sent=True)
    assert len(cache) == 2
    assert cache.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_OK
    assert cache.lookup("chat-b", 1).status == CANDIDATE_LOOKUP_MISSING
    assert cache.lookup("chat-c", 1).status == CANDIDATE_LOOKUP_OK


def test_snapshots_are_isolated_from_caller_and_lookup_mutation():
    cache = SearchCandidateCache()
    rows = [{"index": 1, "title": "候选 1", "url": "https://example.test/original"}]
    cache.record("chat-a", rows, card_sent=True)
    rows[0]["url"] = "https://example.test/changed"
    found = cache.lookup("chat-a", 1)
    assert found.url == "https://example.test/original"
    found.candidate["url"] = "https://example.test/mutated"
    assert cache.lookup("chat-a", 1).url == "https://example.test/original"


def test_empty_inputs_disabled_ttl_and_clear():
    cache = SearchCandidateCache()
    cache.record("", _ROWS_A, card_sent=True)
    cache.record("chat-a", (), card_sent=True)
    assert len(cache) == 0
    assert cache.card_decision("", _ROWS_A) == CARD_SEND
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_SEND
    assert cache.lookup("", 1).status == CANDIDATE_LOOKUP_MISSING
    assert cache.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_MISSING

    disabled = SearchCandidateCache(ttl_sec=0)
    disabled.record("chat-a", _ROWS_A, card_sent=True)
    assert len(disabled) == 0
    assert disabled.card_decision("chat-a", _ROWS_A) == CARD_SEND
    assert disabled.lookup("chat-a", 1).status == CANDIDATE_LOOKUP_MISSING

    cache.record("chat-a", _ROWS_A, card_sent=True)
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_ALREADY_SENT
    cache.clear()
    assert len(cache) == 0
    assert cache.card_decision("chat-a", _ROWS_A) == CARD_SEND
