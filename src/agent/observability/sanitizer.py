from __future__ import annotations

import hashlib
import re
from typing import Any

SENSITIVE_KEY_MARKERS = (
    "api_key",
    "apikey",
    "secret",
    "password",
    "passwd",
    "credential",
    "authorization",
    "bearer",
    "private_key",
    "access_token",
    "refresh_token",
    "auth_token",
    "session_token",
    "dsn",
    "connection_string",
)

SAFE_TOKEN_SUFFIXES = ("_tokens", "tokens")

SECRET_VALUE_PATTERNS = (
    # Claves tipo OpenAI / Stripe / genéricas
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}\b"),
    # Claves API de Google / Gemini
    re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"),
    # Headers Bearer
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{12,}"),
    # Credenciales en URLs de PostgreSQL / DB
    re.compile(r"(?i)(postgres(?:ql)?://[^:\s/]+:)([^@\s]+)(@)"),
)

REDACTED = "***REDACTED***"


def compute_text_version(text: str | None, *, prefix: str = "v") -> str:
    """Genera una huella SHA-256 corta (8 hex) para versionar prompts o políticas (C15)."""
    if not text:
        return f"{prefix}-empty"
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]
    return f"{prefix}-{digest}"


def _is_sensitive_key(key: str) -> bool:
    """Determina si una clave representa un secreto o credencial que debe redactarse."""
    normalized = str(key).strip().lower()
    if normalized.endswith(SAFE_TOKEN_SUFFIXES):
        return False
    if normalized == "token":
        return True
    return any(marker in normalized for marker in SENSITIVE_KEY_MARKERS)


def redact_string(text: str, *, max_len: int = 8000) -> str:
    """Enmascara patrones de secretos en texto plano y trunca si supera `max_len`."""
    cleaned = text
    for idx, pattern in enumerate(SECRET_VALUE_PATTERNS):
        if idx == 3:
            cleaned = pattern.sub(rf"\1{REDACTED}\3", cleaned)
        else:
            cleaned = pattern.sub(REDACTED, cleaned)

    if max_len > 0 and len(cleaned) > max_len:
        omitted = len(cleaned) - max_len
        return f"{cleaned[:max_len]}... [truncado {omitted} chars]"
    return cleaned


def sanitize_payload(
    value: Any,
    *,
    max_str_len: int = 8000,
    max_list_items: int = 30,
    max_depth: int = 6,
    capture_content: bool = True,
    _depth: int = 0,
) -> Any:
    """Sanea recursivamente diccionarios, listas y escalares antes de persistirlos en JSONB (C15)."""
    if _depth >= max_depth:
        return "[max_depth_reached]"

    if value is None or isinstance(value, (bool, int, float)):
        return value

    if isinstance(value, str):
        if not capture_content:
            return f"[content_omitted len={len(value)}]"
        return redact_string(value, max_len=max_str_len)

    if isinstance(value, dict):
        cleaned: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if _is_sensitive_key(key_str):
                cleaned[key_str] = REDACTED
            else:
                cleaned[key_str] = sanitize_payload(
                    v,
                    max_str_len=max_str_len,
                    max_list_items=max_list_items,
                    max_depth=max_depth,
                    capture_content=capture_content,
                    _depth=_depth + 1,
                )
        return cleaned

    if isinstance(value, (list, tuple, set)):
        items = list(value)
        trimmed = items[:max_list_items]
        result = [
            sanitize_payload(
                item,
                max_str_len=max_str_len,
                max_list_items=max_list_items,
                max_depth=max_depth,
                capture_content=capture_content,
                _depth=_depth + 1,
            )
            for item in trimmed
        ]
        if len(items) > max_list_items:
            result.append(f"... [{len(items) - max_list_items} items omitidos]")
        return result

    return redact_string(str(value), max_len=max_str_len)


def summarize_tool_output_for_trace(
    tool_name: str,
    *,
    ok: bool,
    metadata: dict[str, Any] | None = None,
    content: str = "",
    capture_content: bool = True,
) -> dict[str, Any]:
    """Construye un resumen acotado de la salida de una tool sin volcar DataFrames completos."""
    meta = dict(metadata or {})
    meta.pop("model_content", None)

    summary: dict[str, Any] = {
        "tool": tool_name,
        "ok": ok,
        "error_type": meta.get("error_type"),
        "attempt": meta.get("attempt"),
        "latency_ms": meta.get("latency_ms"),
    }

    if tool_name in {"execute_query_tool", "summarize_dataframe_tool"}:
        summary["dataset_id"] = meta.get("dataset_id")
        summary["total_rows_fetched"] = meta.get("total_rows_fetched")
        summary["columns"] = meta.get("columns")
        summary["status"] = meta.get("status")
        if not ok and capture_content:
            summary["error_preview"] = redact_string(content, max_len=400)
        return sanitize_payload(summary, capture_content=capture_content)

    for key in (
        "chart_id",
        "excel_id",
        "report_id",
        "file_path",
        "rows_exported",
        "blocks_count",
        "memory_id",
        "old_memory_id",
        "new_memory_id",
        "key",
        "count",
        "skill",
        "resource",
        "hitl_run_id",
        "idempotency_key",
    ):
        if key in meta:
            summary[key] = meta[key]

    if capture_content and content:
        summary["content_preview"] = redact_string(content, max_len=400)
    elif content:
        summary["content_length"] = len(content)

    return sanitize_payload(summary, capture_content=capture_content)