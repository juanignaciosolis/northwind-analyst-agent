from __future__ import annotations

import asyncio
import time
from typing import Any

from src.api.services.run_manager import RunQueueManager


async def _wait_until_terminal(
    manager: RunQueueManager,
    run_id: str,
    *,
    timeout_s: float = 5.0,
) -> Any:
    """Espera hasta que un job alcance un estado terminal sin depender de detalles internos."""
    deadline = time.monotonic() + timeout_s
    terminal = {"completed", "failed", "rejected", "waiting_for_approval"}
    while time.monotonic() < deadline:
        job = manager.get_job(run_id)
        if job is not None and str(job.status) in terminal:
            return job
        await asyncio.sleep(0.01)
    raise TimeoutError(f"El job '{run_id}' no finalizó dentro de {timeout_s}s.")


def test_same_session_runs_execute_strictly_fifo() -> None:
    """Dos mensajes en la misma conversación nunca deben solaparse; se ejecutan en orden FIFO."""

    async def _scenario() -> None:
        manager = RunQueueManager()
        timeline: list[str] = []

        async def _worker_1(emit: Any) -> dict[str, Any]:
            timeline.append("start_1")
            await emit({"type": "step", "label": "paso 1"})
            await asyncio.sleep(0.08)
            timeline.append("end_1")
            return {"stop_reason": "final_answer", "answer": "ok1"}

        async def _worker_2(emit: Any) -> dict[str, Any]:
            timeline.append("start_2")
            await emit({"type": "step", "label": "paso 2"})
            await asyncio.sleep(0.02)
            timeline.append("end_2")
            return {"stop_reason": "final_answer", "answer": "ok2"}

        await manager.enqueue(
            run_id="job-fifo-1",
            session_id="session_shared",
            user_id="usr_admin",
            coro_factory=_worker_1,
        )
        await manager.enqueue(
            run_id="job-fifo-2",
            session_id="session_shared",
            user_id="usr_admin",
            coro_factory=_worker_2,
        )

        j1 = await _wait_until_terminal(manager, "job-fifo-1")
        j2 = await _wait_until_terminal(manager, "job-fifo-2")

        assert j1.status == "completed"
        assert j2.status == "completed"
        assert timeline == ["start_1", "end_1", "start_2", "end_2"]

    asyncio.run(_scenario())


def test_different_users_and_sessions_run_in_parallel() -> None:
    """Dos usuarios distintos (`admin` y `analista`) deben ejecutarse en paralelo sin bloquearse."""

    async def _scenario() -> None:
        manager = RunQueueManager()
        both_started = asyncio.Event()
        active_count = 0
        max_parallel = 0

        async def _parallel_worker(label: str, emit: Any) -> dict[str, Any]:
            nonlocal active_count, max_parallel
            active_count += 1
            max_parallel = max(max_parallel, active_count)
            if active_count >= 2:
                both_started.set()
            await emit({"type": "step", "label": label})
            # Espera breve a que el otro usuario también esté corriendo simultáneamente
            try:
                await asyncio.wait_for(both_started.wait(), timeout=1.0)
            finally:
                active_count -= 1
            return {"stop_reason": "final_answer", "answer": label}

        t0 = time.monotonic()
        await manager.enqueue(
            run_id="job-admin",
            session_id="session_admin",
            user_id="usr_admin",
            coro_factory=lambda emit: _parallel_worker("admin", emit),
        )
        await manager.enqueue(
            run_id="job-analista",
            session_id="session_analista",
            user_id="usr_analista",
            coro_factory=lambda emit: _parallel_worker("analista", emit),
        )

        j_admin = await _wait_until_terminal(manager, "job-admin")
        j_analista = await _wait_until_terminal(manager, "job-analista")
        elapsed = time.monotonic() - t0

        assert j_admin.status == "completed"
        assert j_analista.status == "completed"
        assert max_parallel == 2, "Los dos usuarios no se ejecutaron en paralelo."
        assert elapsed < 1.0

    asyncio.run(_scenario())


def test_error_in_one_session_does_not_affect_other_users() -> None:
    """Un fallo en un run no debe contaminar ni bloquear ejecuciones de otros usuarios."""

    async def _scenario() -> None:
        manager = RunQueueManager()

        async def _failing_worker(_emit: Any) -> dict[str, Any]:
            await asyncio.sleep(0.02)
            raise RuntimeError("Fallo simulado en sesión A")

        async def _healthy_worker(emit: Any) -> dict[str, Any]:
            await asyncio.sleep(0.05)
            await emit({"type": "turn_completed", "label": "Listo"})
            return {"stop_reason": "final_answer", "answer": "todo ok"}

        await manager.enqueue(
            run_id="job-fail",
            session_id="session_a",
            user_id="usr_a",
            coro_factory=_failing_worker,
        )
        await manager.enqueue(
            run_id="job-ok",
            session_id="session_b",
            user_id="usr_b",
            coro_factory=_healthy_worker,
        )

        j_fail = await _wait_until_terminal(manager, "job-fail")
        j_ok = await _wait_until_terminal(manager, "job-ok")

        assert j_fail.status == "failed"
        assert j_ok.status == "completed"
        assert manager.get_active_run_for_session("session_a") is None
        assert manager.get_active_run_for_session("session_b") is None

    asyncio.run(_scenario())