"""QQ OneBot 视频直发辅助函数的单元测试。"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

pytest.importorskip("core.plugin")

from _support import FakeQQClient
from video_insight_plugin.core.qq_video_send import (
    QQ_VIDEO_FAILED,
    QQ_VIDEO_SENT,
    QQ_VIDEO_UNCONFIRMED,
    QQVideoTarget,
    resolve_qq_video_target,
    send_qq_video,
)


def _adapter(platform="QQ", client=None, *, with_getter=True):
    adapter = SimpleNamespace(info=SimpleNamespace(platform=platform))
    if with_getter:
        adapter.get_client = lambda: client
    return adapter


def test_resolve_qq_video_target_group_and_private():
    client = FakeQQClient()
    group = resolve_qq_video_target(
        _adapter(client=client), session_type="gm", session_id="20001"
    )
    assert group is not None
    assert group.client is client
    assert group.action == "send_group_msg"
    assert group.target_field == "group_id"
    assert group.target_id == 20001

    private = resolve_qq_video_target(
        _adapter(platform="qq", client=client), session_type="dm", session_id="30001"
    )
    assert private is not None
    assert private.action == "send_private_msg"
    assert private.target_field == "user_id"
    assert private.target_id == 30001


def test_resolve_qq_video_target_rejects_non_onebot_and_unusable_clients():
    client = FakeQQClient()
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ Official", client=client),
            session_type="gm",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="Telegram", client=client),
            session_type="gm",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ", client=None),
            session_type="gm",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ", client=object()),
            session_type="gm",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ", with_getter=False),
            session_type="gm",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ", client=client),
            session_type="channel",
            session_id="20001",
        )
        is None
    )
    assert (
        resolve_qq_video_target(
            _adapter(platform="QQ", client=client),
            session_type="gm",
            session_id="not-a-number",
        )
        is None
    )

    class BrokenAdapter:
        info = SimpleNamespace(platform="QQ")

        def get_client(self):
            raise RuntimeError("no client")

    assert (
        resolve_qq_video_target(BrokenAdapter(), session_type="gm", session_id="20001")
        is None
    )


def test_send_qq_video_success_uses_group_payload_and_timeout():
    async def scenario():
        client = FakeQQClient()
        target = resolve_qq_video_target(
            _adapter(client=client), session_type="gm", session_id="20001"
        )
        path = Path("clips") / "sample.mp4"
        outcome = await send_qq_video(target, path, timeout=12.5)

        assert outcome.status == QQ_VIDEO_SENT
        assert outcome.message_id == "qq-1"
        assert outcome.error_type == ""
        assert client.calls == [
            {
                "action": "send_group_msg",
                "params": {
                    "group_id": 20001,
                    "message": [
                        {
                            "type": "video",
                            "data": {"file": str(path), "name": "sample.mp4"},
                        }
                    ],
                },
                "timeout": 12.5,
            }
        ]

    asyncio.run(scenario())


def test_send_qq_video_classifies_response_errors_and_timeouts():
    async def scenario():
        def target_for(client):
            return resolve_qq_video_target(
                _adapter(client=client), session_type="gm", session_id="20001"
            )

        failed = await send_qq_video(
            target_for(
                FakeQQClient(
                    responses=[{"status": "failed", "retcode": 1200, "message": "bad"}]
                )
            ),
            Path("sample.mp4"),
            timeout=10.0,
        )
        assert failed.status == QQ_VIDEO_FAILED
        assert failed.error_type == "ResponseError"
        assert "1200" in failed.detail
        assert "bad" in failed.detail

        timed_out = await send_qq_video(
            target_for(FakeQQClient(error=TimeoutError("请求 send_group_msg 超时"))),
            Path("sample.mp4"),
            timeout=10.0,
        )
        assert timed_out.status == QQ_VIDEO_UNCONFIRMED
        assert timed_out.error_type == "TimeoutError"
        assert "超时" in timed_out.detail

        string_timeout = await send_qq_video(
            target_for(FakeQQClient(error=RuntimeError("upload timeout"))),
            Path("sample.mp4"),
            timeout=10.0,
        )
        assert string_timeout.status == QQ_VIDEO_UNCONFIRMED
        assert string_timeout.error_type == "RuntimeError"

        broken = await send_qq_video(
            target_for(FakeQQClient(error=RuntimeError("boom"))),
            Path("sample.mp4"),
            timeout=10.0,
        )
        assert broken.status == QQ_VIDEO_FAILED
        assert broken.error_type == "RuntimeError"
        assert "boom" in broken.detail

        weird = await send_qq_video(
            target_for(FakeQQClient(responses=["not-a-dict"])),
            Path("sample.mp4"),
            timeout=10.0,
        )
        assert weird.status == QQ_VIDEO_FAILED
        assert weird.error_type == "ResponseError"
        assert "not-a-dict" in weird.detail

    asyncio.run(scenario())


def test_send_qq_video_does_not_swallow_cancellation():
    class CancellingClient:
        async def send_action(self, action, params, timeout=10.0):
            raise asyncio.CancelledError

    async def scenario():
        target = QQVideoTarget(
            client=CancellingClient(),
            action="send_group_msg",
            target_field="group_id",
            target_id=1,
        )
        with pytest.raises(asyncio.CancelledError):
            await send_qq_video(target, Path("sample.mp4"), timeout=1.0)

    asyncio.run(scenario())
