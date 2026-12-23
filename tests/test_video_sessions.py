"""追问会话索引的离线测试。"""

from __future__ import annotations

from pathlib import Path

import pytest
from video_insight_plugin.core.errors import InsightError
from video_insight_plugin.core.video_sessions import VideoSession, VideoSessionStore


def _session(
    session_id: str, *, key: str = "qq:gm:1", created: float = 0.0
) -> VideoSession:
    return VideoSession(
        session_id=session_id,
        session_key=key,
        source_path=Path("D:/tmp") / session_id / "source.mp4",
        source_owned=True,
        source_duration_sec=12.0,
        created_at=created,
        expires_at=created + 100.0,
        selection=((2.0, 5.0),),
        uploaded_file_name="files/abc",
        uploaded_file_uri="https://example.test/files/abc",
        uploaded_selection=((2.0, 5.0),),
    )


def test_register_get_and_chat_isolation(tmp_path):
    store = VideoSessionStore(
        tmp_path / "sessions", ttl_sec=100.0, max_count=2, clock=lambda: 0.0
    )
    session = _session("vs_one")
    assert store.register(session) == []
    found = store.get("vs_one", "qq:gm:1")
    assert found is session
    assert found.selection == ((2.0, 5.0),)
    assert found.uploaded_file_uri == "https://example.test/files/abc"
    with pytest.raises(InsightError, match="不属于当前聊天"):
        store.get("vs_one", "qq:gm:2")
    with pytest.raises(InsightError, match="不存在或已过期"):
        store.get("vs_missing", "qq:gm:1")


def test_expiry_removes_sessions_and_get_reports_expired(tmp_path):
    now = [0.0]
    store = VideoSessionStore(
        tmp_path / "sessions", ttl_sec=100.0, max_count=5, clock=lambda: now[0]
    )
    store.register(_session("vs_old"))
    now[0] = 50.0
    assert store.get("vs_old", "qq:gm:1").session_id == "vs_old"
    now[0] = 100.0
    with pytest.raises(InsightError, match="已过期"):
        store.get("vs_old", "qq:gm:1")
    expired = store.expired()
    assert [item.session_id for item in expired] == ["vs_old"]
    assert len(store) == 0
    with pytest.raises(InsightError, match="不存在或已过期"):
        store.get("vs_old", "qq:gm:1")


def test_register_enforces_max_count_and_clears(tmp_path):
    now = [0.0]
    store = VideoSessionStore(
        tmp_path / "sessions", ttl_sec=1000.0, max_count=2, clock=lambda: now[0]
    )
    assert store.register(_session("vs_a", created=1.0)) == []
    assert store.register(_session("vs_b", created=2.0)) == []
    evicted = store.register(_session("vs_c", created=3.0))
    assert [item.session_id for item in evicted] == ["vs_a"]
    assert len(store) == 2
    with pytest.raises(InsightError, match="不存在或已过期"):
        store.get("vs_a", "qq:gm:1")
    remaining = store.clear()
    assert {item.session_id for item in remaining} == {"vs_b", "vs_c"}
    assert len(store) == 0


def test_allocate_creates_unique_session_directories(tmp_path):
    store = VideoSessionStore(tmp_path / "sessions", ttl_sec=100.0, max_count=3)
    first_id, first_dir = store.allocate()
    second_id, second_dir = store.allocate()
    assert first_id.startswith("vs_") and second_id.startswith("vs_")
    assert first_id != second_id
    assert first_dir.is_dir() and second_dir.is_dir()
    assert first_dir.parent == tmp_path / "sessions"
    manual_id = store.new_id()
    assert manual_id.startswith("vs_") and manual_id not in {first_id, second_id}
