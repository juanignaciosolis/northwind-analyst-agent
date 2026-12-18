from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.agent.hitl.state import InvalidTransitionError
from src.api.auth import get_current_user
from src.api.schemas import (
    MemoryItemOut,
    RunAcceptedResponse,
    StartRunRequest,
    ThreadCreateRequest,
    ThreadDetailResponse,
    ThreadSummary,
    ThreadUpdateRequest,
    UserProfile,
)

router = APIRouter(tags=["Threads & Memory"])


@router.get("/threads", response_model=list[ThreadSummary])
async def list_threads(
    request: Request,
    include_archived: bool = Query(default=False),
    search: str | None = Query(default=None),
    user: UserProfile = Depends(get_current_user),
) -> list[ThreadSummary]:
    """Lista los hilos de conversación del usuario autenticado."""
    rows = await asyncio.to_thread(
        request.app.state.agent_service.list_threads,
        user,
        include_archived=include_archived,
        search=search,
    )
    return [ThreadSummary.model_validate(r) for r in rows]


@router.post("/threads", response_model=ThreadSummary, status_code=status.HTTP_201_CREATED)
async def create_thread(
    payload: ThreadCreateRequest,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> ThreadSummary:
    """Crea un nuevo hilo persistido en PostgreSQL."""
    try:
        created = await asyncio.to_thread(
            request.app.state.agent_service.create_thread,
            user,
            title=payload.title,
            provider=payload.provider,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return ThreadSummary.model_validate(created)


@router.get("/threads/{session_id}", response_model=ThreadDetailResponse)
async def get_thread(
    session_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> ThreadDetailResponse:
    """Recupera mensajes, artefactos y estado HITL pendiente del hilo."""
    try:
        detail = await asyncio.to_thread(
            request.app.state.agent_service.get_thread_detail,
            session_id,
            user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return ThreadDetailResponse.model_validate(detail)


@router.patch("/threads/{session_id}", response_model=ThreadSummary)
async def update_thread(
    session_id: str,
    payload: ThreadUpdateRequest,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> ThreadSummary:
    """Renombra, cambia proveedor LLM o archiva un hilo."""
    try:
        updated = await asyncio.to_thread(
            request.app.state.agent_service.update_thread,
            session_id,
            user,
            title=payload.title,
            provider=payload.provider,
            is_archived=payload.is_archived,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return ThreadSummary.model_validate(updated)


@router.delete("/threads/{session_id}")
async def delete_thread(
    session_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> dict[str, str]:
    """Elimina un hilo del usuario y limpia su Working Memory."""
    try:
        await asyncio.to_thread(
            request.app.state.agent_service.delete_thread,
            session_id,
            user,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    return {"status": "deleted", "session_id": session_id}


@router.post(
    "/threads/{session_id}/runs",
    response_model=RunAcceptedResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_thread_run(
    session_id: str,
    payload: StartRunRequest,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> RunAcceptedResponse:
    """Encola un turno del agente y devuelve `202 Accepted` con la URL del stream SSE."""
    try:
        accepted = await request.app.state.agent_service.enqueue_run(
            session_id=session_id,
            user=user,
            message=payload.message,
            provider=payload.provider,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except InvalidTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return RunAcceptedResponse.model_validate(accepted)


@router.get("/memory", response_model=list[MemoryItemOut])
async def list_user_memory(
    request: Request,
    session_id: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=100),
    user: UserProfile = Depends(get_current_user),
) -> list[MemoryItemOut]:
    """Lista las memorias persistentes activas del usuario autenticado."""
    items = await asyncio.to_thread(
        request.app.state.agent_service.list_memories,
        user,
        session_id=session_id,
        limit=limit,
    )
    return [MemoryItemOut.model_validate(item) for item in items]


@router.delete("/memory/{memory_id}")
async def delete_user_memory(
    memory_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> dict[str, str]:
    """Desactiva lógicamente una memoria perteneciente al usuario."""
    deleted = await asyncio.to_thread(
        request.app.state.agent_service.delete_memory,
        user,
        memory_id,
    )
    if not deleted:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Memoria activa no encontrada: {memory_id}",
        )
    return {"status": "deleted", "memory_id": memory_id}