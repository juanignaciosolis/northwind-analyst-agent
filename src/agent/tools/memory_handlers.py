from __future__ import annotations

import json
from typing import Any

from src.agent.memory.persistent import (
    ALLOWED_MEMORY_KINDS,
    MemoryCandidate,
    MemoryScope,
    PostgresMemoryStore,
    evaluate_write,
)
from src.agent.tools.runtime import ExecutionContext, ToolResult
from src.agent.tools.schemas import (
    RecallMemoryArgs,
    SaveMemoryArgs,
    SupersedeMemoryArgs,
)


def _normalize_value(value: Any) -> Any:
    """Deserializa JSON embebido si `value` llega como string con llaves o corchetes."""
    if isinstance(value, str):
        stripped = value.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return value
    return value


def _resolve_memory_store(context: ExecutionContext) -> PostgresMemoryStore:
    """Resuelve el store de memoria persistente desde el contexto de ejecución."""
    if context.memory_store is not None:
        return context.memory_store
    if context.write_db_pool is not None:
        return PostgresMemoryStore(pool=context.write_db_pool, schema="agent_memory")
    raise ValueError("No hay `memory_store` ni `write_db_pool` configurado en el contexto.")


def _build_scope(
    context: ExecutionContext,
    *,
    include_session: bool = False,
) -> MemoryScope:
    """Construye el `MemoryScope` permanente por usuario/proyecto (cross-sesión).

    - En escritura (`include_session=False`), guarda con `session_id=""` para que la
      memoria persista entre todas las conversaciones del mismo usuario.
    - En lectura (`include_session=True`), permite recuperar tanto memorias globales
      (`session_id=""`) como cualquier memoria previa asociada al hilo actual.
    """
    project_id = context.project_id or (
        context.workspace_ids[0] if context.workspace_ids else ""
    )
    return MemoryScope(
        user_id=context.user_id,
        project_id=str(project_id),
        course_id=str(context.course_id or ""),
        session_id=str(context.session_id or "") if include_session else "",
    )


def recall_memory_tool(
    args: RecallMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Recupera memorias activas y permanentes del usuario entre sesiones (C10)."""
    tool_name = "recall_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = RecallMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        scope = _build_scope(context, include_session=True)

        normalized_kinds = (
            {k.strip() for k in params.kinds if isinstance(k, str) and k.strip()}
            if params.kinds
            else None
        )

        memories = store.retrieve(
            scope=scope,
            query=params.query,
            kinds=normalized_kinds,
            limit=params.limit,
        )

        payload: dict[str, Any] = {
            "status": "ok",
            "count": len(memories),
            "memories": memories,
        }

        # Respaldo: si un filtro restrictivo (ej. kinds sin user_preference) dio 0,
        # exponer las memorias activas globales del usuario para que no se pierdan.
        if not memories and (normalized_kinds is not None or (params.query and params.query.strip())):
            fallback_memories = store.retrieve(
                scope=scope,
                query=None,
                kinds=None,
                limit=max(params.limit, 10),
            )
            if fallback_memories:
                payload["other_active_memories"] = fallback_memories
                payload["note"] = (
                    "No hubo coincidencias exactas con el filtro aplicado, pero el usuario tiene "
                    "estas memorias activas en otras categorías (por ejemplo `user_preference`). "
                    "Aplicá las que correspondan a la consulta actual."
                )

        return ToolResult(
            ok=True,
            content=json.dumps(payload, ensure_ascii=False, default=str),
            metadata={
                "count": len(memories),
                "fallback_count": len(payload.get("other_active_memories") or []),
                "name": tool_name,
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al recuperar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )


def save_memory_tool(
    args: SaveMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Persiste una nueva memoria permanente por usuario en `agent_memory.memory` (C10)."""
    tool_name = "save_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = SaveMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        write_scope = _build_scope(context, include_session=False)
        read_scope = _build_scope(context, include_session=True)

        candidate = MemoryCandidate(
            kind=params.kind.strip(),
            key=params.key.strip(),
            value=_normalize_value(params.value),
            source=params.source.strip(),
            confidence=params.confidence,
            priority=params.priority,
            confirmed=params.confirmed,
            durable=params.durable,
            sensitive=False,
            persist_allowed=True,
        )

        decision = evaluate_write(candidate)
        if not decision.allowed:
            payload = {
                "status": "rejected",
                "reason": decision.reason,
                "allowed_kinds": sorted(ALLOWED_MEMORY_KINDS),
                "key": candidate.key,
                "kind": candidate.kind,
            }
            return ToolResult(
                ok=False,
                content=json.dumps(payload, ensure_ascii=False, default=str),
                metadata={"error_type": "MemoryPolicyRejected", "name": tool_name},
            )

        if not params.allow_duplicate_key:
            existing_memories = store.retrieve(
                scope=read_scope,
                kinds=None,
                limit=50,
            )
            matching_key = next(
                (
                    m
                    for m in existing_memories
                    if str(m.get("key", "")).strip().lower() == candidate.key.lower()
                ),
                None,
            )
            if matching_key is not None:
                payload = {
                    "status": "duplicate_active_key",
                    "reason": (
                        f"Ya existe una memoria activa con key='{candidate.key}' "
                        f"(kind='{matching_key.get('kind')}', memory_id='{matching_key.get('memory_id')}'). "
                        "Usa `supersede_memory_tool` con ese `old_memory_id` para actualizarla."
                    ),
                    "existing_memory": matching_key,
                }
                return ToolResult(
                    ok=False,
                    content=json.dumps(payload, ensure_ascii=False, default=str),
                    metadata={
                        "error_type": "DuplicateActiveMemoryKey",
                        "existing_memory_id": matching_key.get("memory_id"),
                        "name": tool_name,
                    },
                )

        saved = store.write(scope=write_scope, candidate=candidate)
        return ToolResult(
            ok=True,
            content=json.dumps({"status": "saved", "memory": saved}, ensure_ascii=False, default=str),
            metadata={
                "memory_id": saved.get("memory_id"),
                "key": saved.get("key"),
                "kind": saved.get("kind"),
                "name": tool_name,
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al guardar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )


def supersede_memory_tool(
    args: SupersedeMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Reemplaza atómicamente una memoria activa existente por una versión global (C10)."""
    tool_name = "supersede_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = SupersedeMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        scope = _build_scope(context, include_session=False)
        clean_old_id = params.old_memory_id.strip()

        candidate = MemoryCandidate(
            kind=params.kind.strip(),
            key=params.key.strip(),
            value=_normalize_value(params.value),
            source=params.source.strip(),
            confidence=params.confidence,
            priority=params.priority,
            confirmed=params.confirmed,
            durable=params.durable,
            sensitive=False,
            persist_allowed=True,
        )

        decision = evaluate_write(candidate)
        if not decision.allowed:
            payload = {
                "status": "rejected",
                "reason": decision.reason,
                "allowed_kinds": sorted(ALLOWED_MEMORY_KINDS),
                "old_memory_id": clean_old_id,
            }
            return ToolResult(
                ok=False,
                content=json.dumps(payload, ensure_ascii=False, default=str),
                metadata={"error_type": "MemoryPolicyRejected", "name": tool_name},
            )

        replaced = store.supersede(
            old_memory_id=clean_old_id,
            scope=scope,
            candidate=candidate,
        )
        payload = {
            "status": "superseded",
            "old_memory_id": clean_old_id,
            "memory": replaced,
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, ensure_ascii=False, default=str),
            metadata={
                "old_memory_id": clean_old_id,
                "new_memory_id": replaced.get("memory_id"),
                "name": tool_name,
            },
        )
    except LookupError as exc:
        return ToolResult(
            ok=False,
            content=f"No se pudo reemplazar la memoria: {exc}",
            metadata={"error_type": "MemoryNotFoundError", "name": tool_name},
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al reemplazar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )