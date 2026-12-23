"""Tests for the in-memory background task manager."""

from __future__ import annotations

import asyncio
import contextvars

import pytest

from video_insight_plugin.core.errors import InsightError, TaskRejected
from video_insight_plugin.core.tasks import (
    AsyncTaskManager,
    TaskOutcome,
    TaskSession,
)


def _session(session_id: str = "s1") -> TaskSession:
    return TaskSession(
        adapter_name="test",
        session_type="gm",
        session_id=session_id,
        session_title="测试群",
        group_name="测试群",
        self_id="10001",
    )


def _submit(mgr: AsyncTaskManager, work, *, session_id: str = "s1"):
    return mgr.submit(
        kind="test",
        session=_session(session_id),
        source="test:source",
        question="测试问题",
        payload={},
        work=work,
    )


def test_submit_returns_immediately_and_on_done_sees_final_record():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        done = []

        async def work(record):
            started.set()
            await release.wait()
            return TaskOutcome(ok=True, status="succeeded", facts={"answer": 42})

        async def on_done(record, outcome):
            done.append((record.task_id, record.status, outcome.status, dict(record.facts)))

        mgr = AsyncTaskManager(
            max_parallel_global=2,
            max_parallel_per_session=1,
            queue_timeout_sec=2.0,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
            on_done=on_done,
        )
        try:
            record = _submit(mgr, work)
            assert record.task_id.startswith("vi_")
            assert record.status == "queued"
            assert done == []
            await started.wait()
            assert record.status == "running"
            release.set()
            finished = await mgr.wait_for_completion(record.task_id, timeout=3.0)
            assert finished is record
            assert record.status == "succeeded"
            assert record.facts == {"answer": 42}
            assert done == [(record.task_id, "succeeded", "succeeded", {"answer": 42})]
        finally:
            await mgr.shutdown()

    asyncio.run(scenario())


def test_queue_timeout_reports_readable_failure_without_running_second_work():
    async def scenario():
        started = asyncio.Event()
        release = asyncio.Event()
        second_called = False

        async def blocker(record):
            started.set()
            await release.wait()
            return TaskOutcome(ok=True, status="succeeded")

        async def second(record):
            nonlocal second_called
            second_called = True
            return TaskOutcome(ok=True, status="succeeded")

        mgr = AsyncTaskManager(
            max_parallel_global=1,
            max_parallel_per_session=1,
            queue_timeout_sec=0.08,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
        )
        try:
            first = _submit(mgr, blocker, session_id="s1")
            await started.wait()
            queued = _submit(mgr, second, session_id="s2")
            await mgr.wait_for_completion(queued.task_id, timeout=3.0)
            assert queued.status == "failed"
            assert "排队超时" in queued.error
            assert second_called is False
            release.set()
            await mgr.wait_for_completion(first.task_id, timeout=3.0)
            assert first.status == "succeeded"
        finally:
            release.set()
            await mgr.shutdown()

    asyncio.run(scenario())


def test_task_timeout_cancels_work_and_reports_failure():
    async def scenario():
        async def slow(record):
            await asyncio.Event().wait()
            return TaskOutcome(ok=True, status="succeeded")

        mgr = AsyncTaskManager(
            max_parallel_global=1,
            max_parallel_per_session=1,
            queue_timeout_sec=1.0,
            task_timeout_sec=0.08,
            task_keep_minutes=5,
        )
        try:
            record = _submit(mgr, slow)
            await mgr.wait_for_completion(record.task_id, timeout=3.0)
            assert record.status == "failed"
            assert "任务执行超时" in record.error
            assert record.finished_at is not None
        finally:
            await mgr.shutdown()

    asyncio.run(scenario())


def test_worker_errors_and_bad_return_values_are_readable():
    async def scenario():
        outcomes = []

        async def on_done(record, outcome):
            outcomes.append(outcome)

        async def raises_insight(record):
            raise InsightError("视频压缩失败（测试）")

        async def raises_runtime(record):
            raise RuntimeError("内部细节不应外泄")

        async def returns_wrong_type(record):
            return "not an outcome"

        mgr = AsyncTaskManager(
            max_parallel_global=2,
            max_parallel_per_session=2,
            queue_timeout_sec=1.0,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
            on_done=on_done,
        )
        try:
            first = _submit(mgr, raises_insight, session_id="s1")
            await mgr.wait_for_completion(first.task_id, timeout=3.0)
            assert first.status == "failed"
            assert first.error == "视频压缩失败（测试）"

            second = _submit(mgr, raises_runtime, session_id="s2")
            await mgr.wait_for_completion(second.task_id, timeout=3.0)
            assert second.status == "failed"
            assert second.error == "处理失败（内部错误：RuntimeError）"
            assert "内部细节" not in second.error

            third = _submit(mgr, returns_wrong_type, session_id="s3")
            await mgr.wait_for_completion(third.task_id, timeout=3.0)
            assert third.status == "failed"
            assert "内部错误：TypeError" in third.error
            assert [outcome.status for outcome in outcomes] == ["failed", "failed", "failed"]
        finally:
            await mgr.shutdown()

    asyncio.run(scenario())


def test_cancel_notifies_but_silent_cancel_and_shutdown_do_not():
    async def scenario():
        done = []

        async def on_done(record, outcome):
            done.append(outcome.status)

        async def wait_forever(record):
            await asyncio.Event().wait()
            return TaskOutcome(ok=True, status="succeeded")

        mgr = AsyncTaskManager(
            max_parallel_global=2,
            max_parallel_per_session=1,
            queue_timeout_sec=1.0,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
            on_done=on_done,
        )
        try:
            loud = _submit(mgr, wait_forever, session_id="loud")
            while loud.status != "running":
                await asyncio.sleep(0.005)
            assert mgr.cancel(loud.task_id) is True
            assert mgr.cancel("missing-task") is False
            await mgr.wait_for_completion(loud.task_id, timeout=3.0)
            assert loud.status == "cancelled"
            assert loud.error == "任务已取消"
            assert done == ["cancelled"]
            assert mgr.cancel(loud.task_id) is False

            silent = _submit(mgr, wait_forever, session_id="silent")
            while silent.status != "running":
                await asyncio.sleep(0.005)
            assert mgr.cancel(silent.task_id, notify=False) is True
            await mgr.wait_for_completion(silent.task_id, timeout=3.0)
            assert silent.status == "cancelled"
            assert done == ["cancelled"]
        finally:
            await mgr.shutdown()

        with pytest.raises(TaskRejected):
            _submit(mgr, wait_forever, session_id="late2")

    asyncio.run(scenario())


def test_shutdown_cancels_running_work_without_calling_done():
    async def scenario():
        done = []
        started = asyncio.Event()

        async def on_done(record, outcome):
            done.append(outcome)

        async def wait_forever(record):
            started.set()
            await asyncio.Event().wait()
            return TaskOutcome(ok=True, status="succeeded")

        mgr = AsyncTaskManager(
            max_parallel_global=1,
            max_parallel_per_session=1,
            queue_timeout_sec=1.0,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
            on_done=on_done,
        )
        record = _submit(mgr, wait_forever)
        await started.wait()
        await mgr.shutdown()
        assert done == []
        assert record.status == "cancelled"
        assert record.finished_at is not None

    asyncio.run(scenario())


def test_background_tasks_ignore_caller_context_and_reply_guard():
    async def scenario():
        guard = contextvars.ContextVar("video_insight_test_reply_guard", default=None)
        guard_calls = []
        sent = []
        done_context = []
        reply_active = True

        async def check_reply_attempt():
            guard_calls.append(reply_active)
            if not reply_active:
                raise asyncio.CancelledError("reply attempt is no longer active")

        async def work(record):
            nonlocal reply_active
            callback = guard.get()
            if callback is not None:
                await callback()
            sent.append("video")
            # 模拟回复轮在发送期间结束：若继承守卫，发送后的检查会抛错。
            reply_active = False
            if callback is not None:
                await callback()
            return TaskOutcome(ok=True, status="succeeded")

        async def on_done(record, outcome):
            done_context.append(guard.get())

        mgr = AsyncTaskManager(
            max_parallel_global=1,
            max_parallel_per_session=1,
            queue_timeout_sec=1.0,
            task_timeout_sec=5.0,
            task_keep_minutes=5,
            on_done=on_done,
        )
        token = guard.set(check_reply_attempt)
        try:
            record = _submit(mgr, work)
            await mgr.wait_for_completion(record.task_id, timeout=3.0)
        finally:
            guard.reset(token)
            await mgr.shutdown()

        assert record.status == "succeeded", record.error
        assert sent == ["video"]
        assert guard_calls == []
        assert done_context == [None]

    asyncio.run(scenario())
