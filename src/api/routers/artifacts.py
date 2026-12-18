from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from fastapi.responses import FileResponse

from src.api.auth import get_current_user
from src.api.schemas import ArtifactContentResponse, UserProfile

router = APIRouter(prefix="/artifacts", tags=["Artifacts"])


@router.get("/{artifact_id}", response_model=ArtifactContentResponse)
async def get_artifact(
    artifact_id: str,
    request: Request,
    preview_rows: int = Query(default=50, ge=1, le=500),
    user: UserProfile = Depends(get_current_user),
) -> ArtifactContentResponse:
    """Devuelve el contenido embebible (HTML Plotly/Reporte o preview Excel) del artefacto."""
    try:
        content = await asyncio.to_thread(
            request.app.state.artifact_service.load_content,
            artifact_id,
            user_id=user.user_id,
            is_admin=user.app_role == "admin",
            preview_rows=preview_rows,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return ArtifactContentResponse.model_validate(content)


@router.get("/{artifact_id}/download")
async def download_artifact(
    artifact_id: str,
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> FileResponse:
    """Entrega el archivo original (`.html` o `.xlsx`) como descarga binaria autorizada."""
    try:
        safe_path, media_type, filename = await asyncio.to_thread(
            request.app.state.artifact_service.get_download_info,
            artifact_id,
            user_id=user.user_id,
            is_admin=user.app_role == "admin",
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc

    return FileResponse(
        path=str(safe_path),
        media_type=media_type,
        filename=filename,
    )