from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
import logging
import time
from typing import Any

from src.api.progress import map_runtime_event

logger = logging.getLogger(__name__)

JobCoroutineFactory = Callable[
    [Callable[[dict[str, Any]], Awaitable[None]]],
    Awaitable[dict[str, Any]],
]

TERMINAL_JOB_STATUSES: set[str] = {
    "waiting_for_approval",
    "completed",
    "rejected",
    "failed",
}


@dataclass
class RunJob:
    """Estado en memoria de una ejecución encolada o activa para streaming SSE en vivo."""

    run_id: str
    session_id: str
    user_id: str
    status: str = "queued"
    queue_position: int = 0
    created_at_mono: float = field(default_factory=time.monotonic)
    finished_at_mono: float | None = None
    events: list[dict[str, Any]] = field(default_factory=list)
    subscribers: set[asyncio.Queue[dict[str, Any] | None]] = field(default_factory=set)
    result: dict[str, Any] | None = None
    error: str | None = None
    task: asyncio.Task[None] | None = None


class RunQueueManager:
    """Administrador asíncrono de colas, concurrencia y pub/sub SSE para múltiples usuarios."""

    def __init__(
        self,
        *,
        max_concurrent_runs: int = 6,
        event_ttl_seconds: float = 1800.0,
    ) -> None:
        self._semaphore = asyncio.Semaphore(max(1, int(max_concurrent_runs)))
        self._event_ttl_seconds = float(event_ttl_seconds)
        self._state_lock = asyncio.Lock()
        self._jobs: dict[str, RunJob] = {}
        self._queued_order: list[str] = []
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_waiters: dict[str, int] = {}

    async def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        async with self._state_lock:
            lock = self._session_locks.get(session_id)
            if lock is None:
                lock = asyncio.Lock()
                self._session_locks[session_id] = lock
            self._session_waiters[session_id] = self._session_waiters.get(session_id, 0) + 1
            return lock

    async def _release_session_ref(self, session_id: str) -> None:
        async with self._state_lock:
            remaining = self._session_waiters.get(session_id, 1) - 1
            if remaining <= 0:
                self._session_waiters.pop(session_id, None)
                lock = self._session_locks.get(session_id)
                if lock is not None and not lock.locked():
                    self._session_locks.pop(session_id, None)
            else:
                self._session_waiters[session_id] = remaining

    def _cleanup_expired_locked(self, now_mono: float) -> None:
        expired = [
            rid
            for rid, job in self._jobs.items()
            if job.finished_at_mono is not None
            and not job.subscribers
            and (now_mono - job.finished_at_mono) > self._event_ttl_seconds
        ]
        for rid in expired:
            self._jobs.pop(rid, None)

    async def _publish(self, job: RunJob, raw_event: dict[str, Any]) -> None:
        mapped = map_runtime_event(raw_event)
        async with self._state_lock:
            job.events.append(mapped)
            for queue in list(job.subscribers):
                try:
                    queue.put_nowait(mapped)
                except asyncio.QueueFull:
                    logger.warning("Cola SSE llena para run_id=%s; descartando evento.", job.run_id)

    async def _close_subscribers(self, job: RunJob) -> None:
        async with self._state_lock:
            for queue in list(job.subscribers):
                try:
                    queue.put_nowait(None)
                except asyncio.QueueFull:
                    pass
            job.subscribers.clear()

    async def _recompute_queue_positions(self) -> None:
        updates: list[tuple[RunJob, int]] = []
        async with self._state_lock:
            for idx, rid in enumerate(self._queued_order, start=1):
                pending_job = self._jobs.get(rid)
                if pending_job is not None and pending_job.queue_position != idx:
                    pending_job.queue_position = idx
                    updates.append((pending_job, idx))
        for pending_job, pos in updates:
            await self._publish(
                pending_job,
                {
                    "type": "queue_update",
                    "run_id": pending_job.run_id,
                    "queue_position": pos,
                },
            )

    async def enqueue(
        self,
        *,
        run_id: str,
        session_id: str,
        user_id: str,
        coro_factory: JobCoroutineFactory,
    ) -> RunJob:
        """Registra y encola un run para ejecución asíncrona no bloqueante."""
        now_mono = time.monotonic()
        async with self._state_lock:
            self._cleanup_expired_locked(now_mono)
            position = len(self._queued_order) + 1
            job = RunJob(
                run_id=run_id,
                session_id=session_id,
                user_id=user_id,
                status="queued",
                queue_position=position,
            )
            self._jobs[run_id] = job
            self._queued_order.append(run_id)

        await self._publish(
            job,
            {
                "type": "queued",
                "run_id": run_id,
                "queue_position": position,
            },
        )
        job.task = asyncio.create_task(self._execute_job(job, coro_factory))
        return job

    async def _execute_job(
        self,
        job: RunJob,
        coro_factory: JobCoroutineFactory,
    ) -> None:
        session_lock = await self._get_session_lock(job.session_id)
        try:
            async with session_lock:
                async with self._semaphore:
                    async with self._state_lock:
                        if job.run_id in self._queued_order:
                            self._queued_order.remove(job.run_id)
                        job.status = "running"
                        job.queue_position = 0
                    await self._recompute_queue_positions()

                    async def _emit(event_payload: dict[str, Any]) -> None:
                        await self._publish(job, event_payload)

                    await _emit({"type": "job_started", "run_id": job.run_id})
                    outcome = await coro_factory(_emit)

                    stop_reason = str(outcome.get("stop_reason") or "completed")
                    async with self._state_lock:
                        job.result = outcome
                        job.finished_at_mono = time.monotonic()
                        if stop_reason == "waiting_for_approval":
                            job.status = "waiting_for_approval"
                        elif stop_reason == "rejected":
                            job.status = "rejected"
                        elif stop_reason in {"final_answer", "completed"}:
                            job.status = "completed"
                        else:
                            job.status = "failed"
        except Exception as exc:
            logger.exception("Error ejecutando job run_id=%s", job.run_id)
            async with self._state_lock:
                if job.run_id in self._queued_order:
                    self._queued_order.remove(job.run_id)
                job.status = "failed"
                job.error = str(exc)
                job.finished_at_mono = time.monotonic()
            await self._publish(
                job,
                {
                    "type": "job_error",
                    "run_id": job.run_id,
                    "error": str(exc),
                },
            )
            await self._recompute_queue_positions()
        finally:
            await self._close_subscribers(job)
            await self._release_session_ref(job.session_id)

    def get_job(self, run_id: str) -> RunJob | None:
        """Devuelve el objeto `RunJob` si aún existe en memoria."""
        return self._jobs.get(run_id)

    def get_active_run_for_session(self, session_id: str) -> str | None:
        """Devuelve el `run_id` activo o en cola más reciente para un hilo."""
        for job in reversed(list(self._jobs.values())):
            if job.session_id == session_id and job.status in {"queued", "running"}:
                return job.run_id
        return None

    async def subscribe(
        self,
        run_id: str,
        *,
        user_id: str,
        is_admin: bool = False,
    ) -> AsyncIterator[dict[str, Any]]:
        """Entrega el replay de eventos ya emitidos y sigue en vivo hasta terminar el job."""
        async with self._state_lock:
            job = self._jobs.get(run_id)
            if job is None:
                raise KeyError(f"Run no encontrado en cola/buffer: {run_id}")
            if not is_admin and job.user_id != user_id:
                raise PermissionError("No tenés permiso para acceder a este run.")

            backlog = list(job.events)
            is_done = job.status in TERMINAL_JOB_STATUSES
            queue: asyncio.Queue[dict[str, Any] | None] | None = None
            if not is_done:
                queue = asyncio.Queue(maxsize=500)
                job.subscribers.add(queue)

        try:
            for item in backlog:
                yield item
            if queue is None:
                return

            while True:
                item = await queue.get()
                if item is None:
                    break
                yield item
        finally:
            if queue is not None:
                async with self._state_lock:
                    current = self._jobs.get(run_id)
                    if current is not None:
                        current.subscribers.discard(queue)

    async def shutdown(self) -> None:
        """Cancela ordenadamente las tareas pendientes al apagar FastAPI."""
        async with self._state_lock:
            tasks = [
                job.task
                for job in self._jobs.values()
                if job.task is not None and not job.task.done()
            ]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)