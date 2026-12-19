from __future__ import annotations

import asyncio
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status

from src.api.auth import require_admin
from src.api.schemas import (
    CleanupResponse,
    EvalJobStatusResponse,
    EvalOptionsResponse,
    EvalRunDetailResponse,
    EvalRunOut,
    ObsFilterOptionsResponse,
    ObsSummaryResponse,
    StartEvalRunRequest,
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
    limit: int | None = Query(default=None, ge=1, le=10000),
    offset: int = Query(default=0, ge=0),
    _admin: UserProfile = Depends(require_admin),
) -> TraceListResponse:
    """Lista trazas filtradas; si `limit` se omite devuelve el historial completo."""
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


@router.delete("/traces", response_model=CleanupResponse)
async def clear_all_traces(
    request: Request,
    include_audit: bool = Query(default=True),
    _admin: UserProfile = Depends(require_admin),
) -> CleanupResponse:
    """Elimina todo el historial de trazas, spans, scores y (opcionalmente) auditoría."""
    result = await asyncio.to_thread(
        request.app.state.observability_service.clear_all_traces,
        include_audit=include_audit,
    )
    return CleanupResponse.model_validate(result)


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


@router.delete("/traces/{trace_id}", response_model=CleanupResponse)
async def delete_trace(
    trace_id: str,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> CleanupResponse:
    """Elimina una traza puntual junto con sus spans, scores y eventos de auditoría."""
    try:
        result = await asyncio.to_thread(
            request.app.state.observability_service.delete_trace,
            trace_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return CleanupResponse.model_validate(result)


@router.get("/evals", response_model=list[EvalRunOut])
async def list_eval_runs(
    request: Request,
    limit: int | None = Query(default=None, ge=1, le=10000),
    _admin: UserProfile = Depends(require_admin),
) -> list[EvalRunOut]:
    """Devuelve corridas offline; si `limit` se omite devuelve el historial completo."""
    rows = await asyncio.to_thread(
        request.app.state.observability_service.list_eval_runs,
        limit=limit,
    )
    return [EvalRunOut.model_validate(r) for r in rows]


@router.delete("/evals", response_model=CleanupResponse)
async def clear_all_eval_runs(
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> CleanupResponse:
    """Elimina todas las corridas de evaluación y sus archivos JSON en disco."""
    try:
        result = await asyncio.to_thread(
            request.app.state.observability_service.clear_all_eval_runs,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return CleanupResponse.model_validate(result)


@router.get("/evals/options", response_model=EvalOptionsResponse)
async def get_eval_options(
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> EvalOptionsResponse:
    """Devuelve categorías, casos del golden dataset y proveedores habilitados para evaluar."""
    providers = request.app.state.agent_service.available_providers()
    data = await asyncio.to_thread(
        request.app.state.observability_service.get_eval_options,
        available_providers=providers,
    )
    return EvalOptionsResponse.model_validate(data)


@router.post(
    "/evals/run",
    response_model=EvalJobStatusResponse,
    status_code=status.HTTP_202_ACCEPTED,
)
async def start_eval_run(
    payload: StartEvalRunRequest,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> EvalJobStatusResponse:
    """Lanza una corrida de evaluación parametrizada en segundo plano."""
    try:
        job = await request.app.state.observability_service.start_eval_job(
            limit=payload.limit,
            categories=payload.categories,
            case_ids=payload.case_ids,
            provider=payload.provider,
        )
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    return EvalJobStatusResponse.model_validate(job)


@router.get("/evals/jobs/latest", response_model=EvalJobStatusResponse | None)
async def get_latest_eval_job(
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> EvalJobStatusResponse | None:
    """Consulta el último job de evaluación ejecutado desde la interfaz."""
    job = request.app.state.observability_service.get_latest_eval_job()
    return EvalJobStatusResponse.model_validate(job) if job is not None else None


@router.get("/evals/jobs/{job_id}", response_model=EvalJobStatusResponse)
async def get_eval_job(
    job_id: str,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> EvalJobStatusResponse:
    """Consulta el progreso en vivo de un job de evaluación por ID."""
    try:
        job = request.app.state.observability_service.get_eval_job(job_id)
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return EvalJobStatusResponse.model_validate(job)


@router.get("/evals/{eval_run_id}", response_model=EvalRunDetailResponse)
async def get_eval_run_detail(
    eval_run_id: str,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> EvalRunDetailResponse:
    """Devuelve el detalle caso por caso de una evaluación, incluyendo causas exactas de fallo."""
    try:
        detail = await asyncio.to_thread(
            request.app.state.observability_service.get_eval_run_detail,
            eval_run_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return EvalRunDetailResponse.model_validate(detail)


@router.delete("/evals/{eval_run_id}", response_model=CleanupResponse)
async def delete_eval_run(
    eval_run_id: str,
    request: Request,
    _admin: UserProfile = Depends(require_admin),
) -> CleanupResponse:
    """Elimina una corrida de evaluación puntual y su JSON en disco."""
    try:
        result = await asyncio.to_thread(
            request.app.state.observability_service.delete_eval_run,
            eval_run_id,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    return CleanupResponse.model_validate(result)