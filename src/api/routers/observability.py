from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.api.auth import require_admin
from src.api.schemas import (
    EvalRunOut,
    ObsFilterOptionsResponse,
    ObsSummaryResponse,
    TraceDetailResponse,
    TraceListResponse,
    UserProfile,
)

router = APIRouter(prefix="/observability", tags=["Observability (Admin)"])


@router.get("/filters", response_model=ObsFilterOptionsResponse)
async def get_filter_options(
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> ObsFilterOptionsResponse:
    """Devuelve valores distintos para poblar los filtros del monitor."""
    data = await asyncio.to_thread(request.app.state.observability_service.get_filter_options)
    return ObsFilterOptionsResponse.model_validate(data)


@router.get("/summary", response_model=ObsSummaryResponse)
async def get_summary(
    request: Request,
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    user_id: str | None = Query(default=None),
    session_id: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    model_name: str | None = Query(default=None),
    prompt_version: str | None = Query(default=None),
    stop_reason: str | None = Query(default=None),
    _admin: UserProfile = Depends(require_admin),
) -> ObsSummaryResponse:
    """Devuelve KPIs agregados de éxito, p50/p95 activa, espera HITL, tokens y USD."""
    data = await asyncio.to_thread(
        request.app.state.observability_service.get_summary,
        date_from=date_from,
        date_to=date_to,
        user_id=user_id,
        session_id=session_id,
        provider=provider,
        model_name=model_name,
        prompt_version=prompt_version,
        stop_reason=stop_reason,
    )
    return ObsSummaryResponse.model_validate(data)


@router.get("/traces", response_model=TraceListResponse)
async def list_traces(
    request: Request,
    date_from: datetime | None = Query(default=None),
    date_to: datetime | None = Query(default=None),
    user_id: str | None = Query(default=None),
    session_id: str | None = Query(default=None),
    provider: str | None = Query(default=None),
    model_name: str | None = Query(default=None),
    prompt_version: str | None = Query(default=None),
    stop_reason: str | None = Query(default=None),
    search: str | None = Query(default=None),
    limit: int = Query(default=50, ge=1, le=200),
    offset: int = Query(default=0, ge=0),
    _admin: UserProfile = Depends(require_admin),
) -> TraceListResponse:
    """Lista trazas filtradas y paginadas para selección y drill-down."""
    data = await asyncio.to_thread(
        request.app.state.observability_service.list_traces,
        date_from=date_from,
        date_to=date_to,
        user_id=user_id,
        session_id=session_id,
        provider=provider,
        model_name=model_name,
        prompt_version=prompt_version,
        stop_reason=stop_reason,
        search=search,
        limit=limit,
        offset=offset,
    )
    return TraceListResponse.model_validate(data)


@router.get("/traces/{trace_id}", response_model=TraceDetailResponse)
async def get_trace_detail(
    trace_id: str,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> TraceDetailResponse:
    """Devuelve la anatomía completa de la traza: spans para Gantt, costos LLM, scores y auditoría."""
    try:
        detail = await asyncio.to_thread(
            request.app.state.observability_service.get_trace_detail,
            trace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return TraceDetailResponse.model_validate(detail)


@router.get("/evals", response_model=list[EvalRunOut])
async def list_eval_runs(
    request: Request,
    limit: int = Query(default=50, ge=1, le=200),
    _admin: UserProfile = Depends(require_admin),
) -> list[EvalRunOut]:
    """Devuelve el historial de corridas offline y su veredicto de Quality Gate."""
    rows = await asyncio.to_thread(
        request.app.state.observability_service.list_eval_runs,
        limit=limit,
    )
    return [EvalRunOut.model_validate(r) for r in rows]