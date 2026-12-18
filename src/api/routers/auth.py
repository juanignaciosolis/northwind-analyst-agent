from __future__ import annotations

import asyncio

from fastapi import APIRouter, Depends, HTTPException, Request, status

from src.api.auth import authenticate_user, create_access_token, get_current_user
from src.api.schemas import LoginRequest, LoginResponse, MeResponse, UserProfile

router = APIRouter(prefix="/auth", tags=["Auth"])


@router.post("/login", response_model=LoginResponse)
async def login(payload: LoginRequest, request: Request) -> LoginResponse:
    """Autentica usuario y contraseña contra `agent_app.users` y emite JWT Bearer."""
    user = await asyncio.to_thread(
        authenticate_user,
        request.app.state.write_pool,
        payload.username,
        payload.password,
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Usuario o contraseña inválidos.",
        )

    cfg = request.app.state.settings
    token, expires_in = create_access_token(
        user=user,
        secret_key=cfg.jwt_secret_value(),
        expires_minutes=cfg.jwt_expiration_minutes,
    )
    return LoginResponse(
        access_token=token,
        expires_in_seconds=expires_in,
        user=user,
        available_providers=request.app.state.agent_service.available_providers(),
    )


@router.get("/me", response_model=MeResponse)
async def me(
    request: Request,
    user: UserProfile = Depends(get_current_user),
) -> MeResponse:
    """Devuelve el perfil del usuario autenticado y los proveedores LLM disponibles."""
    return MeResponse(
        user=user,
        available_providers=request.app.state.agent_service.available_providers(),
    )