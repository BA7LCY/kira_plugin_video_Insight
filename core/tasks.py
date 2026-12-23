"""In-memory background task manager for video understanding.

The LLM tool returns immediately while the expensive work runs in an asyncio
task.  Concurrency is limited per chat session and globally; every completion
(including failures, queue timeouts and manual cancellations) is delivered
through the on_done callback unless the plugin is shutting down.
"""

from __future__ import annotations

import asyncio
import contextvars
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from .errors import InsightError, TaskRejected


def _clip_error(value: Any, max_chars: int = 1000) -> str:
    text = " ".join(str(value or "").split()) or "未知错误"
    return text if len(text) <= max_chars else text[: max_chars - 1] + "…"


@dataclass
class TaskSession:
    """Routing information needed to deliver a result back to a chat."""

    adapter_name: str
    session_type: str
    session_id: str
    session_title: str = ""
    group_name: str = ""
    self_id: str = ""

    @property
    def sid(self) -> str:
        return f"{self.adapter_name}:{self.session_type}:{self.session_id}"


@dataclass
class TaskOutcome:
    """What a worker (or the manager) reports when a task ends."""

    ok: bool
    status: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    error: str = ""
    preview_path: str | None = None


@dataclass
class TaskRecord:
    task_id: str
    session: TaskSession
    kind: str
    source: str
    question: str
    payload: dict[str, Any] = field(default_factory=dict)
    status: str = "queued"
    error: str = ""
    facts: dict[str, Any] = field(default_factory=dict)
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    preview_path: str | None = None
    task: asyncio.Task | None = field(default=None, repr=False)

    @property
    def sid(self) -> str:
        return self.session.sid


WorkFunc = Callable[[TaskRecord], Awaitable[TaskOutcome]]
DoneFunc = Callable[[TaskRecord, TaskOutcome], Awaitable[None]]


class AsyncTaskManager:
    """Submit background work and deliver each outcome via on_done."""

    def __init__(
        self,
        *,
        max_parallel_global: int = 2,
        max_parallel_per_session: int = 1,
        queue_timeout_sec: float = 300.0,
        task_timeout_sec: float = 600.0,
        task_keep_minutes: int = 30,
        on_done: DoneFunc | None = None,
        logger: Any = None,
    ):
        self.max_parallel_global = max(1, int(max_parallel_global))
        self.max_parallel_per_session = max(1, int(max_parallel_per_session))
        self.queue_timeout_sec = float(queue_timeout_sec)
        self.task_timeout_sec = float(task_timeout_sec)
        self.task_keep_minutes = max(1, int(task_keep_minutes))
        self.on_done = on_done
        self.logger = logger
        self._records: dict[str, TaskRecord] = {}
        self._session_semaphores: dict[str, asyncio.Semaphore] = {}
        self._global_semaphore = asyncio.Semaphore(self.max_parallel_global)
        self._closing = False
        self._silent_cancels: set[str] = set()

    # -- public API -------------------------------------------------------
    def get(self, task_id: str) -> TaskRecord | None:
        return self._records.get(task_id)

    def submit(
        self,
        *,
        kind: str,
        session: TaskSession,
        source: str,
        question: str,
        payload: dict[str, Any],
        work: WorkFunc,
    ) -> TaskRecord:
        """Create a background task and return its record without waiting.

        This method is intentionally synchronous: the tool handler can return
        its acknowledgement before the worker even starts.  It must be called
        from a running event loop.
        """
        if self._closing:
            raise TaskRejected("插件正在停止，暂时不能提交新任务")
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError as exc:
            raise TaskRejected("无法提交任务：当前没有运行中的事件循环") from exc
        self._prune()
        task_id = "vi_" + uuid.uuid4().hex[:12]
        while task_id in self._records:
            task_id = "vi_" + uuid.uuid4().hex[:12]
        record = TaskRecord(
            task_id=task_id,
            session=session,
            kind=kind,
            source=source,
            question=question,
            payload=dict(payload or {}),
        )
        self._records[task_id] = record
        # 后台任务使用独立的空上下文，不继承调用方（如回复守卫）的 ContextVar；
        # 否则工具调用派生的任务会在宿主回复结束后被误取消。
        record.task = loop.create_task(
            self._execute(record, work),
            name=f"video-insight-{task_id}",
            context=contextvars.Context(),
        )
        return record

    def cancel(self, task_id: str, notify: bool = True) -> bool:
        """Request cancellation of a running/queued task.  Returns True if sent."""
        record = self._records.get(task_id)
        if record is None or record.task is None or record.task.done():
            return False
        if not notify:
            self._silent_cancels.add(task_id)
        record.task.cancel()
        return True

    async def wait_for_completion(self, task_id: str, timeout: float = 30.0) -> TaskRecord | None:
        """Wait for a task without cancelling it on timeout (test/debug helper)."""
        record = self._records.get(task_id)
        if record is None:
            return None
        task = record.task
        if task is not None:
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
            except asyncio.TimeoutError:
                pass
        return record

    async def shutdown(self) -> None:
        """Stop accepting work and cancel everything without calling on_done."""
        self._closing = True
        tasks = []
        for record in list(self._records.values()):
            task = record.task
            if task is not None and not task.done():
                task.cancel()
                tasks.append(task)
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # -- internals --------------------------------------------------------
    def _log_exception(self, message: str, task_id: str, exc: BaseException) -> None:
        logger = self.logger
        if logger is None:
            return
        try:
            logger.exception("%s (task=%s, error=%s)", message, task_id, type(exc).__name__)
        except Exception:
            pass

    def _log_warning(self, message: str, task_id: str, exc: BaseException) -> None:
        logger = self.logger
        if logger is None:
            return
        try:
            logger.warning("%s (task=%s, error=%s)", message, task_id, type(exc).__name__)
        except Exception:
            pass

    def _prune(self) -> None:
        cutoff = time.time() - self.task_keep_minutes * 60.0
        for task_id, record in list(self._records.items()):
            if record.finished_at is not None and record.finished_at < cutoff:
                self._records.pop(task_id, None)
                record.task = None
        if len(self._silent_cancels) > 256:
            self._silent_cancels.clear()

    def _session_semaphore(self, sid: str) -> asyncio.Semaphore:
        semaphore = self._session_semaphores.get(sid)
        if semaphore is None:
            semaphore = asyncio.Semaphore(self.max_parallel_per_session)
            self._session_semaphores[sid] = semaphore
        return semaphore

    async def _cancel_acquire(
        self,
        acquire_task: asyncio.Task,
        acquired: dict[str, bool],
        session_semaphore: asyncio.Semaphore,
    ) -> None:
        if not acquire_task.done():
            acquire_task.cancel()
            try:
                await acquire_task
            except asyncio.CancelledError:
                pass
            except Exception:
                pass
        else:
            try:
                acquire_task.exception()
            except BaseException:
                pass
        # If the inner coroutine finished both acquisitions just as the outer
        # wait timed out or was cancelled, release the slots ourselves.
        if acquired.get("global"):
            self._global_semaphore.release()
            acquired["global"] = False
        if acquired.get("session"):
            session_semaphore.release()
            acquired["session"] = False

    async def _acquire_slots(
        self,
        session_semaphore: asyncio.Semaphore,
        acquired: dict[str, bool],
    ) -> None:
        loop = asyncio.get_running_loop()

        async def acquire() -> None:
            await session_semaphore.acquire()
            acquired["session"] = True
            try:
                await self._global_semaphore.acquire()
                acquired["global"] = True
            except BaseException:
                if acquired.get("session"):
                    session_semaphore.release()
                    acquired["session"] = False
                raise

        acquire_task = loop.create_task(acquire())
        try:
            await asyncio.wait_for(asyncio.shield(acquire_task), timeout=self.queue_timeout_sec)
        except asyncio.TimeoutError:
            await self._cancel_acquire(acquire_task, acquired, session_semaphore)
            raise
        except BaseException:
            await self._cancel_acquire(acquire_task, acquired, session_semaphore)
            raise

    def _normalize_outcome(self, value: Any) -> TaskOutcome:
        if not isinstance(value, TaskOutcome):
            raise TypeError("worker must return TaskOutcome")
        status = value.status or ("succeeded" if value.ok else "failed")
        error = _clip_error(value.error) if (not value.ok or value.error) else ""
        return TaskOutcome(
            ok=bool(value.ok),
            status=status,
            facts=dict(value.facts or {}),
            error=error,
            preview_path=value.preview_path,
        )

    async def _execute(self, record: TaskRecord, work: WorkFunc) -> None:
        session_semaphore = self._session_semaphore(record.session.sid)
        acquired = {"session": False, "global": False}
        outcome: TaskOutcome | None = None
        try:
            try:
                await self._acquire_slots(session_semaphore, acquired)
            except asyncio.TimeoutError:
                outcome = TaskOutcome(
                    ok=False,
                    status="failed",
                    error=_clip_error(
                        f"排队超时：等待并发槽位超过 {self.queue_timeout_sec:g} 秒"
                    ),
                )
            else:
                record.status = "running"
                record.started_at = time.time()
                try:
                    value = await asyncio.wait_for(work(record), timeout=self.task_timeout_sec)
                except asyncio.TimeoutError:
                    outcome = TaskOutcome(
                        ok=False,
                        status="failed",
                        error=_clip_error(
                            f"任务执行超时（超过 {self.task_timeout_sec:g} 秒）"
                        ),
                    )
                except InsightError as exc:
                    outcome = TaskOutcome(ok=False, status="failed", error=_clip_error(str(exc)))
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    self._log_exception("video-insight background task failed", record.task_id, exc)
                    outcome = TaskOutcome(
                        ok=False,
                        status="failed",
                        error=_clip_error(f"处理失败（内部错误：{type(exc).__name__}）"),
                    )
                else:
                    outcome = self._normalize_outcome(value)
        except asyncio.CancelledError:
            outcome = TaskOutcome(ok=False, status="cancelled", error="任务已取消")
        except Exception as exc:
            self._log_exception("video-insight task wrapper failed", record.task_id, exc)
            outcome = TaskOutcome(
                ok=False,
                status="failed",
                error=_clip_error(f"处理失败（内部错误：{type(exc).__name__}）"),
            )
        finally:
            if acquired.get("global"):
                self._global_semaphore.release()
                acquired["global"] = False
            if acquired.get("session"):
                session_semaphore.release()
                acquired["session"] = False
            if outcome is not None:
                record.status = outcome.status
                record.error = outcome.error
                record.facts = outcome.facts
                record.preview_path = outcome.preview_path
                record.finished_at = time.time()
            # Notify exactly once, after slots have been released.  Shutdown and
            # explicitly silent cancellations must not publish anything.
            notify = (
                outcome is not None
                and not self._closing
                and record.task_id not in self._silent_cancels
            )
            self._silent_cancels.discard(record.task_id)
            if notify and outcome is not None:
                callback = self.on_done
                if callback is not None:
                    try:
                        await callback(record, outcome)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        self._log_warning(
                            "video-insight completion callback failed", record.task_id, exc
                        )
