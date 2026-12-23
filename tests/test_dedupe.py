"""Unit tests for the in-memory parse_link recent-call deduper."""

from __future__ import annotations

from video_insight_plugin.core.dedupe import (
    CLAIM_ACTIVE,
    CLAIM_ALLOWED,
    CLAIM_RECENT,
    RecentCallDeduper,
)

KEY = ("test:gm:20001", "parse", "auto|parse", "https://example.test/1")


def test_claim_blocks_active_and_success_window_until_expiry():
    now = [100.0]
    dedupe = RecentCallDeduper(300, clock=lambda: now[0])

    assert dedupe.claim(KEY) == CLAIM_ALLOWED
    assert dedupe.claim(KEY) == CLAIM_ACTIVE
    dedupe.finish(KEY, success=True)
    assert dedupe.claim(KEY) == CLAIM_RECENT

    now[0] += 299.999
    assert dedupe.claim(KEY) == CLAIM_RECENT
    now[0] += 0.001
    assert dedupe.claim(KEY) == CLAIM_ALLOWED


def test_failure_releases_the_key_without_starting_a_window():
    now = [100.0]
    dedupe = RecentCallDeduper(300, clock=lambda: now[0])

    assert dedupe.claim(KEY) == CLAIM_ALLOWED
    dedupe.finish(KEY, success=False)
    assert dedupe.claim(KEY) == CLAIM_ALLOWED
    dedupe.finish(KEY, success=True)
    assert dedupe.claim(KEY) == CLAIM_RECENT
    assert dedupe.claim(KEY) == CLAIM_RECENT


def test_disabled_window_none_key_and_unknown_finish_never_block():
    dedupe = RecentCallDeduper(0, clock=lambda: 1.0)
    for _ in range(2):
        assert dedupe.claim(KEY) == CLAIM_ALLOWED
    dedupe.finish(KEY, success=True)
    assert dedupe.claim(KEY) == CLAIM_ALLOWED

    enabled = RecentCallDeduper(300, clock=lambda: 1.0)
    assert RecentCallDeduper(-5, clock=lambda: 1.0).claim(KEY) == CLAIM_ALLOWED
    assert enabled.claim(None) == CLAIM_ALLOWED
    assert enabled.claim(None) == CLAIM_ALLOWED
    enabled.finish(None, success=True)
    assert enabled.claim(None) == CLAIM_ALLOWED
    enabled.finish(("unknown",), success=True)
    assert enabled.claim(("unknown",)) == CLAIM_ALLOWED


def test_keys_are_independent_and_clear_resets_state():
    dedupe = RecentCallDeduper(300, clock=lambda: 1.0)
    other = ("test:gm:20002", "parse", "auto|parse", KEY[3])

    assert dedupe.claim(KEY) == CLAIM_ALLOWED
    assert dedupe.claim(other) == CLAIM_ALLOWED
    assert dedupe.claim(KEY) == CLAIM_ACTIVE
    dedupe.clear()
    assert dedupe.claim(KEY) == CLAIM_ALLOWED
    assert dedupe.claim(other) == CLAIM_ALLOWED
