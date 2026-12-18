from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from fastapi import APIRouter, Request, Response, status

from src.agent.tools.artifact_handlers import DEFAULT_ARTIFACTS_DIR
from src.api.schemas import HealthResponse

router = APIRouter(prefix="/health", tags=["Health"])


@router.get("/live", response_model=HealthResponse)
async def health_live() -> HealthResponse:
    """Comprueba que el proceso HTTP está vivo (liveness probe)."""
    return HealthResponse(status="ok", checks={"process": "alive"})


@router.get("/ready", response_model=HealthResponse)
async def health_ready(request: Request, response: Response) -> HealthResponse:
    """Comprueba conectividad a pools RO/RW de PostgreSQL, proveedores y directorio de artefactos."""
    checks: dict[str, Any] = {}
    ready = True

    def _ping(pool: Any) -> bool:
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1;")
                return cur.fetchone() is not None

    try:
        checks["postgres_ro"] = await asyncio.to_thread(_ping, request.app.state.ro_pool)
    except Exception as exc:
        checks["postgres_ro"] = f"error: {exc}"
        ready = False

    try:
        checks["postgres_rw"] = await asyncio.to_thread(_ping, request.app.state.write_pool)
    except Exception as exc:
        checks["postgres_rw"] = f"error: {exc}"
        ready = False

    providers = list(request.app.state.agent_service.available_providers())
    checks["providers"] = providers
    if not providers:
        ready = False

    artifacts_root = Path(
        request.app.state.settings.artifacts_dir or DEFAULT_ARTIFACTS_DIR
    )
    checks["artifacts_dir_ready"] = artifacts_root.exists() and artifacts_root.is_dir()
    if not checks["artifacts_dir_ready"]:
        ready = False

    if not ready:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
        return HealthResponse(status="not_ready", checks=checks)

    return HealthResponse(status="ready", checks=checks)