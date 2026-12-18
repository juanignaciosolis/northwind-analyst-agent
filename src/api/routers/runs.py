from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import StreamingResponse

from src.agent.hitl.state import (
    DecisionMismatchError,
    InvalidTransitionError,
    StaleCheckpointError,
)
from src.api.auth import get_current_user
from src.api.progress import format_sse
from src.api.schemas import (
    HitlDecisionRequest,
    RunAcceptedResponse,
    RunSnapshotResponse,
    UserProfile,
)

router = APIRouter(prefix="/runs", tags=["Runs & HITL"])


@router.get("/{run_id}", response_model=RunSnapshotResponse)
async def get_run(
    run_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> RunSnapshotResponse:
    """Consulta el snapshot actual de un run HITL persistido sin modificarlo."""
    try:
        snapshot = await asyncio.to_thread(
            request.app.state.agent_service.get_run_snapshot,
            run_id,
            user,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return RunSnapshotResponse.model_validate(snapshot)


@router.post("/{run_id}/decisions", response_model=RunSnapshotResponse)
async def decide_run(
    run_id: str,
    payload: HitlDecisionRequest,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> RunSnapshotResponse:
    """Aplica `approve`, `edit` o `reject` validando versión y `args_hash` en C11."""
    try:
        snapshot = await asyncio.to_thread(
            request.app.state.agent_service.apply_decision,
            run_id,
            user,
            payload,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except (DecisionMismatchError, InvalidTransitionError, StaleCheckpointError) as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return RunSnapshotResponse.model_validate(snapshot)


@router.post(
    "/{run_id}/resume",
    response_model=RunAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def resume_run(
    run_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> RunAcceptedResponse:
    """Encola la reanudación de un run HITL aprobado (`approved_pending_policy`)."""
    try:
        accepted = await request.app.state.agent_service.enqueue_resume(run_id, user)
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return RunAcceptedResponse.model_validate(accepted)


@router.get("/{run_id}/events")
async def get_run_events(
    run_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> list[dict[str, Any]]:
    """Devuelve el historial de eventos del run como lista JSON."""
    try:
        return await asyncio.to_thread(
            request.app.state.agent_service.get_run_events,
            run_id,
            user,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc


@router.get("/{run_id}/events/stream")
async def stream_run_events(
    run_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> StreamingResponse:
    """Transmite replay + eventos en vivo (SSE) de un job activo o replay de un run HITL."""
    run_manager = request.app.state.run_manager
    agent_service = request.app.state.agent_service
    is_admin = user.app_role == "admin"

    job = run_manager.get_job(run_id)
    if job is not None:
        if not is_admin and job.user_id != user.user_id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="No tenés permiso para suscribirte a este run.",
            )

        async def _live_generator() -> AsyncIterator[str]:
            async for ev in run_manager.subscribe(
                run_id,
                user_id=user.user_id,
                is_admin=is_admin,
            ):
                yield format_sse(str(ev.get("event") or "message"), ev)

        return StreamingResponse(
            _live_generator(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "X-Accel-Buffering": "no",
            },
        )

    try:
        persisted_events = await asyncio.to_thread(
            agent_service.get_run_events,
            run_id,
            user,
        )
    except KeyError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    async def _replay_generator() -> AsyncIterator[str]:
        for ev in persisted_events:
            yield format_sse(str(ev.get("event") or "event"), ev)

    return StreamingResponse(
        _replay_generator(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache"},
    )