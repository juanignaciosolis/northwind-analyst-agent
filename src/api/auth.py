from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from fastapi import Depends, HTTPException, Request, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from psycopg_pool import ConnectionPool

from src.api.schemas import UserProfile
from src.settings import Settings

_bearer_scheme = HTTPBearer(auto_error=False)

_SCRYPT_N = 2**14
_SCRYPT_R = 8
_SCRYPT_P = 1
_SCRYPT_DKLEN = 32


def _b64url_encode(raw: bytes) -> str:
    """Codifica bytes en Base64 URL-safe sin padding `=`."""
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _b64url_decode(data: str) -> bytes:
    """Decodifica Base64 URL-safe restaurando padding."""
    padding = "=" * (-len(data) % 4)
    return base64.urlsafe_b64decode((data + padding).encode("ascii"))


def hash_password(password: str) -> str:
    """Genera un hash seguro con `scrypt` (stdlib) y salt aleatorio de 16 bytes."""
    salt = secrets.token_bytes(16)
    derived = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt,
        n=_SCRYPT_N,
        r=_SCRYPT_R,
        p=_SCRYPT_P,
        dklen=_SCRYPT_DKLEN,
    )
    return (
        f"scrypt${_SCRYPT_N}${_SCRYPT_R}${_SCRYPT_P}"
        f"${_b64url_encode(salt)}${_b64url_encode(derived)}"
    )


def verify_password(password: str, stored_hash: str) -> bool:
    """Compara una contraseña en texto plano contra un hash `scrypt` en tiempo constante."""
    try:
        scheme, n_str, r_str, p_str, salt_b64, expected_b64 = stored_hash.split("$")
        if scheme != "scrypt":
            return False
        salt = _b64url_decode(salt_b64)
        expected = _b64url_decode(expected_b64)
        candidate = hashlib.scrypt(
            password.encode("utf-8"),
            salt=salt,
            n=int(n_str),
            r=int(r_str),
            p=int(p_str),
            dklen=len(expected),
        )
        return hmac.compare_digest(candidate, expected)
    except Exception:
        return False


def create_access_token(
    *,
    user: UserProfile,
    secret_key: str,
    expires_minutes: int = 720,
) -> tuple[str, int]:
    """Emite un JWT HS256 firmado usando únicamente la librería estándar."""
    now = int(time.time())
    expires_in = max(60, int(expires_minutes) * 60)
    header = {"alg": "HS256", "typ": "JWT"}
    payload = {
        "sub": user.user_id,
        "username": user.username,
        "app_role": user.app_role,
        "iat": now,
        "exp": now + expires_in,
    }
    header_b64 = _b64url_encode(
        json.dumps(header, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    payload_b64 = _b64url_encode(
        json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
    )
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = hmac.new(
        secret_key.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).digest()
    return f"{header_b64}.{payload_b64}.{_b64url_encode(signature)}", expires_in


def decode_access_token(token: str, *, secret_key: str) -> dict[str, Any]:
    """Verifica firma HS256 y expiración de un JWT y devuelve su payload."""
    parts = token.split(".")
    if len(parts) != 3:
        raise ValueError("Formato JWT inválido.")

    header_b64, payload_b64, signature_b64 = parts
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    expected_sig = hmac.new(
        secret_key.encode("utf-8"),
        signing_input,
        hashlib.sha256,
    ).digest()
    received_sig = _b64url_decode(signature_b64)
    if not hmac.compare_digest(received_sig, expected_sig):
        raise ValueError("Firma JWT inválida.")

    header = json.loads(_b64url_decode(header_b64).decode("utf-8"))
    if header.get("alg") != "HS256":
        raise ValueError("Algoritmo JWT no permitido.")

    payload = json.loads(_b64url_decode(payload_b64).decode("utf-8"))
    exp = payload.get("exp")
    if not isinstance(exp, int) or exp <= int(time.time()):
        raise ValueError("Token expirado.")
    if not payload.get("sub"):
        raise ValueError("Token sin sujeto (`sub`).")
    return payload


def _row_to_profile(row: tuple[Any, ...]) -> UserProfile:
    """Convierte una fila de `agent_app.users` en un `UserProfile`."""
    return UserProfile(
        user_id=str(row[0]),
        username=str(row[1]),
        display_name=str(row[2]),
        app_role=row[3],
        agent_role=str(row[4]),
        workspace_ids=list(row[5] or []),
        allow_drafts=bool(row[6]),
        allow_external_writes=bool(row[7]),
    )


def ensure_seed_users(
    pool: ConnectionPool,
    cfg: Settings,
    *,
    schema: str = "agent_app",
) -> None:
    """Crea de forma idempotente los usuarios iniciales (admin y analista demo)."""
    seed_specs = [
        (
            "usr_admin",
            cfg.seed_admin_username.strip().lower(),
            hash_password(cfg.seed_admin_password_value()),
            "Administrador",
            "admin",
            "admin",
            ["support-ops", "northwind-bi"],
            True,
            True,
        ),
        (
            "usr_analista",
            cfg.seed_demo_username.strip().lower(),
            hash_password(cfg.seed_demo_password_value()),
            "Analista Northwind",
            "user",
            "support_agent",
            ["northwind-bi"],
            True,
            False,
        ),
    ]
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                for spec in seed_specs:
                    cur.execute(
                        f"""
                        INSERT INTO {schema}.users (
                            user_id,
                            username,
                            password_hash,
                            display_name,
                            app_role,
                            agent_role,
                            workspace_ids,
                            allow_drafts,
                            allow_external_writes,
                            is_active
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, TRUE)
                        ON CONFLICT (username) DO NOTHING;
                        """,
                        spec,
                    )


def authenticate_user(
    pool: ConnectionPool,
    username: str,
    password: str,
    *,
    schema: str = "agent_app",
) -> UserProfile | None:
    """Valida credenciales contra `agent_app.users` y devuelve el perfil si son válidas."""
    clean_username = username.strip().lower()
    if not clean_username or not password:
        return None
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    user_id,
                    username,
                    display_name,
                    app_role,
                    agent_role,
                    workspace_ids,
                    allow_drafts,
                    allow_external_writes,
                    password_hash,
                    is_active
                FROM {schema}.users
                WHERE LOWER(username) = %s
                LIMIT 1;
                """,
                (clean_username,),
            )
            row = cur.fetchone()
            if row is None or not bool(row[9]):
                return None
            if not verify_password(password, str(row[8])):
                return None
            return _row_to_profile(row[:8])


def get_user_by_id(
    pool: ConnectionPool,
    user_id: str,
    *,
    schema: str = "agent_app",
) -> UserProfile | None:
    """Recupera un usuario activo por `user_id`."""
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                f"""
                SELECT
                    user_id,
                    username,
                    display_name,
                    app_role,
                    agent_role,
                    workspace_ids,
                    allow_drafts,
                    allow_external_writes
                FROM {schema}.users
                WHERE user_id = %s
                  AND is_active = TRUE
                LIMIT 1;
                """,
                (user_id,),
            )
            row = cur.fetchone()
            return _row_to_profile(row) if row else None


def get_current_user(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
) -> UserProfile:
    """Dependencia FastAPI que valida el JWT Bearer y resuelve el `UserProfile`."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Falta token Bearer de autenticación.",
        )

    cfg: Settings = request.app.state.settings
    pool: ConnectionPool = request.app.state.write_pool
    try:
        payload = decode_access_token(
            credentials.credentials,
            secret_key=cfg.jwt_secret_value(),
        )
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail=f"Sesión inválida o expirada: {exc}",
        ) from exc

    user = get_user_by_id(pool, str(payload["sub"]))
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="El usuario no existe o fue desactivado.",
        )
    return user


def require_admin(user: UserProfile = Depends(get_current_user)) -> UserProfile:
    """Dependencia FastAPI que restringe el endpoint exclusivamente a administradores."""
    if user.app_role != "admin":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Se requieren permisos de administrador para acceder a este recurso.",
        )
    return user