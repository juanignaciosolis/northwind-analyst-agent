from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timezone
import logging
import re
from typing import Any
import unicodedata
import uuid

from psycopg_pool import ConnectionPool
import tiktoken

from src.agent.hitl.postgres_store import PostgresCheckpointStore
from src.agent.hitl.state import (
    AgentRunState,
    InvalidTransitionError,
    apply_human_decision,
)
from src.agent.llm import LLMProvider
from src.agent.memory.conversational import Conversation
from src.agent.memory.persistent import MemoryScope, PostgresMemoryStore
from src.agent.memory.working import InMemoryDataStore
from src.agent.observability import PostgresAuditStore, PostgresTracer
from src.agent.runtime import decide_next, run_agent
from src.agent.skills import SkillLoader
from src.agent.tools import (
    ExecutionContext,
    ToolPolicy,
    ToolRegistry,
    inspect_query_plan,
    validate_readonly_select_sql,
)
from src.api.schemas import HitlDecisionRequest, ProviderChoice, UserProfile
from src.api.services.artifact_service import ArtifactService
from src.api.services.run_manager import RunQueueManager
from src.settings import Settings

logger = logging.getLogger(__name__)

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_TIKTOKEN_ENC = tiktoken.get_encoding("cl100k_base")

_PUNCT_RE = re.compile(r"[¿?¡!.,;:_\-–—()\"']+")
_GREETING_ONLY_RE = re.compile(
    r"^(?:"
    r"hola+|buenas?(?:\s+(?:dias?|tardes?|noches?))?|buen\s+dia|hey+|hi+|hello+|saludos?"
    r"|que\s+tal|como\s+(?:andas?|estas?|va|te\s+va)|todo\s+bien"
    r")(?:\s+(?:northwind|agente|asistente|bot|che|todo\s+bien|como\s+(?:andas?|estas?|va|te\s+va)|que\s+tal|y\s+vos))*$"
)


def match_greeting_reply(message: str, display_name: str = "") -> str | None:
    """Detecta saludos puros en Python sin invocar al LLM (0 tokens, latencia mínima)."""
    raw = str(message or "").strip()
    if not raw or len(raw) > 64:
        return None

    normalized = unicodedata.normalize("NFKD", raw.lower())
    without_accents = "".join(ch for ch in normalized if not unicodedata.combining(ch))
    cleaned = " ".join(_PUNCT_RE.sub(" ", without_accents).split())
    if not cleaned or not _GREETING_ONLY_RE.fullmatch(cleaned):
        return None

    first_name = ""
    clean_name = display_name.strip()
    if clean_name and clean_name.lower() not in {"administrador", "analista northwind"}:
        first_name = f", {clean_name.split()[0]}"

    if cleaned.startswith("buen dia") or cleaned.startswith("buenos dias"):
        opener = f"¡Buen día{first_name}!"
    elif cleaned.startswith("buenas tardes"):
        opener = f"¡Buenas tardes{first_name}!"
    elif cleaned.startswith("buenas noches"):
        opener = f"¡Buenas noches{first_name}!"
    elif "como andas" in cleaned or "como estas" in cleaned or "todo bien" in cleaned or "que tal" in cleaned:
        opener = f"¡Hola{first_name}! Todo bien por acá, listo para trabajar."
    else:
        opener = f"¡Hola{first_name}!"

    return (
        f"{opener} Soy tu asistente analítico de **Northwind**.\n\n"
        "Podés pedirme consultas sobre ventas, clientes o productos, gráficos interactivos, "
        "exportaciones a Excel o reportes ejecutivos en HTML. ¿Con qué arrancamos?"
    )


def _fast_token_counter(text: str) -> int:
    """Contador local no bloqueante para presupuesto de contexto bajo concurrencia."""
    raw = str(text or "")
    if not raw:
        return 0
    try:
        return len(_TIKTOKEN_ENC.encode(raw))
    except Exception:
        return max(1, len(raw) // 4)


def _defer_hitl_decision(_action: Any, _actor: str) -> None:
    """Callback no interactivo: pausa el run en `waiting_for_approval` para revisión HTTP."""
    return None


def _resolve_project_id(user: UserProfile) -> str:
    """Resuelve el `project_id` principal del usuario de forma consistente con `memory_handlers`."""
    return str(user.workspace_ids[0]) if user.workspace_ids else ""


def _state_to_snapshot_dict(state: AgentRunState) -> dict[str, Any]:
    """Serializa un `AgentRunState` al contrato `RunSnapshotResponse`."""
    return {
        "run_id": state.run_id,
        "thread_id": state.thread_id,
        "user_message": state.user_message,
        "status": state.status,
        "checkpoint_version": state.checkpoint_version,
        "pending_action": (
            state.pending_action.model_dump(mode="json")
            if state.pending_action is not None
            else None
        ),
        "last_decision": (
            state.last_decision.model_dump(mode="json")
            if state.last_decision is not None
            else None
        ),
        "result": state.result,
        "events": list(state.events),
    }


class AgentAppService:
    """Servicio adaptador (C14) que conecta la capa HTTP con el dominio agéntico existente."""

    def __init__(
        self,
        *,
        cfg: Settings,
        ro_pool: ConnectionPool,
        rw_pool: ConnectionPool,
        ro_perms: dict[str, Any],
        providers: dict[str, LLMProvider],
        system_prompt: str,
        prompt_version: str,
        skill_loaders: list[SkillLoader],
        registry: ToolRegistry,
        policy: ToolPolicy,
        working_store: InMemoryDataStore,
        checkpoint_store: PostgresCheckpointStore,
        memory_store: PostgresMemoryStore,
        audit_store: PostgresAuditStore,
        artifact_service: ArtifactService,
        run_manager: RunQueueManager,
        app_schema: str = "agent_app",
        memory_schema: str = "agent_memory",
        max_steps: int = 20,
        max_seconds: float = 180.0,
        max_tool_calls: int = 12,
        max_report_blocks: int = 10,
    ) -> None:
        if not _SAFE_SCHEMA_RE.fullmatch(app_schema) or not _SAFE_SCHEMA_RE.fullmatch(memory_schema):
            raise ValueError("Nombre de esquema inválido.")
        self.cfg = cfg
        self.ro_pool = ro_pool
        self.rw_pool = rw_pool
        self.ro_perms = ro_perms
        self.providers = providers
        self.system_prompt = system_prompt
        self.prompt_version = prompt_version
        self.skill_loaders = skill_loaders
        self.registry = registry
        self.policy = policy
        self.working_store = working_store
        self.checkpoint_store = checkpoint_store
        self.memory_store = memory_store
        self.audit_store = audit_store
        self.artifact_service = artifact_service
        self.run_manager = run_manager
        self.app_schema = app_schema
        self.memory_schema = memory_schema
        self.max_steps = max_steps
        self.max_seconds = max_seconds
        self.max_tool_calls = max_tool_calls
        self.max_report_blocks = max_report_blocks

    def available_providers(self) -> list[ProviderChoice]:
        """Devuelve la lista ordenada de proveedores LLM habilitados en este despliegue."""
        ordered = [p for p in ("GEMINI", "OPENAI", "FAKE") if p in self.providers]
        return ordered  # type: ignore[return-value]

    def _resolve_provider(self, requested: str | None) -> tuple[str, LLMProvider]:
        target = (requested or self.cfg.default_provider).strip().upper()
        client = self.providers.get(target)
        if client is None:
            available = self.available_providers()
            raise ValueError(f"Proveedor '{target}' no disponible. Habilitados: {available}")
        return target, client

    def _row_to_thread_summary(self, row: tuple[Any, ...]) -> dict[str, Any]:
        return {
            "session_id": str(row[0]),
            "user_id": str(row[1]),
            "title": str(row[2]),
            "provider": str(row[3]),
            "is_archived": bool(row[4]),
            "created_at": row[5],
            "updated_at": row[6],
            "has_pending_hitl": bool(row[7]) if len(row) > 7 else False,
        }

    def list_threads(
        self,
        user: UserProfile,
        *,
        include_archived: bool = False,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """Lista los hilos del usuario autenticado ordenados por última actividad."""
        clauses = ["t.user_id = %s"]
        params: list[Any] = [user.user_id]
        if not include_archived:
            clauses.append("t.is_archived = FALSE")
        if search and search.strip():
            clauses.append("t.title ILIKE %s")
            params.append(f"%{search.strip()}%")

        where_sql = " AND ".join(clauses)
        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        t.session_id,
                        t.user_id,
                        t.title,
                        t.provider,
                        t.is_archived,
                        t.created_at,
                        t.updated_at,
                        EXISTS (
                            SELECT 1
                            FROM {self.app_schema}.hitl_checkpoints hc
                            WHERE hc.thread_id = t.session_id
                              AND hc.status IN ('waiting_for_approval', 'approved_pending_policy')
                        ) AS has_pending_hitl
                    FROM {self.app_schema}.threads t
                    WHERE {where_sql}
                    ORDER BY t.updated_at DESC;
                    """,
                    params,
                )
                rows = cur.fetchall()
        return [self._row_to_thread_summary(r) for r in rows]

    def create_thread(
        self,
        user: UserProfile,
        *,
        title: str = "Nueva conversación",
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Crea un hilo nuevo en `agent_app.threads` y su cabecera en `agent_memory.conversations`."""
        resolved_provider, _ = self._resolve_provider(provider)
        session_id = f"session_{uuid.uuid4().hex[:10]}"
        clean_title = title.strip() or "Nueva conversación"

        with self.rw_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO {self.app_schema}.threads (
                            session_id, user_id, title, provider
                        )
                        VALUES (%s, %s, %s, %s)
                        RETURNING
                            session_id, user_id, title, provider,
                            is_archived, created_at, updated_at;
                        """,
                        (session_id, user.user_id, clean_title, resolved_provider),
                    )
                    row = cur.fetchone()
                    cur.execute(
                        f"""
                        INSERT INTO {self.memory_schema}.conversations (
                            session_id, user_id, summary_model, summary, updated_at
                        )
                        VALUES (%s, %s, %s, '', NOW())
                        ON CONFLICT (session_id) DO NOTHING;
                        """,
                        (session_id, user.user_id, self.cfg.gemini_default_model),
                    )
        return self._row_to_thread_summary((*row, False))

    def _get_authorized_thread_row(self, session_id: str, user: UserProfile) -> dict[str, Any]:
        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        t.session_id,
                        t.user_id,
                        t.title,
                        t.provider,
                        t.is_archived,
                        t.created_at,
                        t.updated_at,
                        EXISTS (
                            SELECT 1
                            FROM {self.app_schema}.hitl_checkpoints hc
                            WHERE hc.thread_id = t.session_id
                              AND hc.status IN ('waiting_for_approval', 'approved_pending_policy')
                        ) AS has_pending_hitl
                    FROM {self.app_schema}.threads t
                    WHERE t.session_id = %s
                    LIMIT 1;
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
        if row is None:
            raise LookupError(f"Hilo inexistente: {session_id}")
        summary = self._row_to_thread_summary(row)
        if user.app_role != "admin" and summary["user_id"] != user.user_id:
            raise PermissionError("No tenés permiso para acceder a este hilo.")
        return summary

    def _anchor_artifacts_to_messages(
        self,
        messages: list[dict[str, Any]],
        artifacts: list[dict[str, Any]],
    ) -> None:
        """Asocia cada artefacto a su mensaje de asistente exacto (con fallback por timestamp)."""
        assistant_msgs = [m for m in messages if m["role"] == "assistant"]
        if not assistant_msgs or not artifacts:
            return

        by_msg_id = {
            int(m["message_id"]): m
            for m in assistant_msgs
            if m.get("message_id") is not None
        }

        for art in artifacts:
            meta = art.get("metadata") or {}
            linked_id = meta.get("assistant_message_id")
            if linked_id is not None and int(linked_id) in by_msg_id:
                by_msg_id[int(linked_id)]["artifacts"].append(art)
                continue

            art_ts = art.get("created_at")
            target_msg = None
            if art_ts is not None:
                for candidate in assistant_msgs:
                    msg_ts = candidate.get("created_at")
                    if msg_ts is not None and msg_ts >= art_ts:
                        target_msg = candidate
                        break
            if target_msg is None:
                target_msg = assistant_msgs[-1]
            target_msg["artifacts"].append(art)

    def get_thread_detail(self, session_id: str, user: UserProfile) -> dict[str, Any]:
        """Devuelve cabecera, mensajes con artefactos anclados y HITL pendiente."""
        thread = self._get_authorized_thread_row(session_id, user)
        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT message_id, role, content, created_at
                    FROM {self.memory_schema}.conversation_messages
                    WHERE session_id = %s
                    ORDER BY message_id ASC;
                    """,
                    (session_id,),
                )
                messages = [
                    {
                        "message_id": int(msg_id),
                        "role": str(role),
                        "content": str(content or ""),
                        "created_at": created_at,
                        "artifacts": [],
                    }
                    for msg_id, role, content, created_at in cur.fetchall()
                    if role in ("user", "assistant")
                ]

        artifacts = self.artifact_service.list_by_session(
            session_id,
            user_id=user.user_id,
            is_admin=user.app_role == "admin",
        )
        self._anchor_artifacts_to_messages(messages, artifacts)

        pending = self.checkpoint_store.find_pending_by_thread(session_id)
        active_job_run_id = self.run_manager.get_active_run_for_session(session_id)

        return {
            "thread": thread,
            "messages": messages,
            "artifacts": artifacts,
            "pending_hitl": _state_to_snapshot_dict(pending) if pending else None,
            "active_job_run_id": active_job_run_id,
        }

    def update_thread(
        self,
        session_id: str,
        user: UserProfile,
        *,
        title: str | None = None,
        provider: str | None = None,
        is_archived: bool | None = None,
    ) -> dict[str, Any]:
        """Actualiza título, proveedor LLM o estado de archivo de un hilo."""
        self._get_authorized_thread_row(session_id, user)
        updates: list[str] = ["updated_at = NOW()"]
        params: list[Any] = []

        if title is not None:
            updates.append("title = %s")
            params.append(title.strip() or "Sin título")
        if provider is not None:
            resolved_provider, _ = self._resolve_provider(provider)
            updates.append("provider = %s")
            params.append(resolved_provider)
        if is_archived is not None:
            updates.append("is_archived = %s")
            params.append(bool(is_archived))

        params.append(session_id)
        with self.rw_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        UPDATE {self.app_schema}.threads
                        SET {", ".join(updates)}
                        WHERE session_id = %s;
                        """,
                        params,
                    )
        return self._get_authorized_thread_row(session_id, user)

    def delete_thread(self, session_id: str, user: UserProfile) -> None:
        """Elimina completamente un hilo, sus mensajes, artefactos, HITL y Working Memory."""
        self._get_authorized_thread_row(session_id, user)
        with self.rw_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"DELETE FROM {self.app_schema}.hitl_checkpoints WHERE thread_id = %s;",
                        (session_id,),
                    )
                    cur.execute(
                        f"DELETE FROM {self.app_schema}.message_artifacts WHERE session_id = %s;",
                        (session_id,),
                    )
                    cur.execute(
                        f"DELETE FROM {self.app_schema}.threads WHERE session_id = %s;",
                        (session_id,),
                    )
                    cur.execute(
                        f"DELETE FROM {self.memory_schema}.conversation_messages WHERE session_id = %s;",
                        (session_id,),
                    )
                    cur.execute(
                        f"DELETE FROM {self.memory_schema}.conversations WHERE session_id = %s;",
                        (session_id,),
                    )
        self.working_store.clear_session(session_id)

    def _touch_thread(
        self,
        session_id: str,
        *,
        auto_title_from: str | None = None,
        provider: str | None = None,
    ) -> None:
        with self.rw_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    if auto_title_from:
                        clean = " ".join(auto_title_from.strip().split())[:60]
                        if clean:
                            cur.execute(
                                f"""
                                UPDATE {self.app_schema}.threads
                                SET title = CASE
                                        WHEN title = 'Nueva conversación' THEN %s
                                        ELSE title
                                    END,
                                    provider = COALESCE(%s, provider),
                                    updated_at = NOW()
                                WHERE session_id = %s;
                                """,
                                (clean, provider, session_id),
                            )
                            return
                    cur.execute(
                        f"""
                        UPDATE {self.app_schema}.threads
                        SET provider = COALESCE(%s, provider),
                            updated_at = NOW()
                        WHERE session_id = %s;
                        """,
                        (provider, session_id),
                    )

    def _get_latest_assistant_message_id(self, session_id: str) -> int | None:
        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT MAX(message_id)
                    FROM {self.memory_schema}.conversation_messages
                    WHERE session_id = %s
                      AND role = 'assistant';
                    """,
                    (session_id,),
                )
                row = cur.fetchone()
        return int(row[0]) if row and row[0] is not None else None

    def list_memories(
        self,
        user: UserProfile,
        *,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Lista todas las memorias permanentes activas del usuario (cross-sesión)."""
        _ = session_id
        project_id = _resolve_project_id(user)
        now = datetime.now(timezone.utc)
        clauses = [
            "user_id = %s",
            "project_id = %s",
            "status = 'active'",
            "(expires_at IS NULL OR expires_at > %s)",
        ]
        params: list[Any] = [user.user_id, project_id, now, max(1, min(100, int(limit)))]

        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        memory_id, kind, key, value_json, source,
                        confidence, priority, created_at
                    FROM {self.memory_schema}.memory
                    WHERE {" AND ".join(clauses)}
                    ORDER BY priority DESC, updated_at DESC
                    LIMIT %s;
                    """,
                    params,
                )
                rows = cur.fetchall()
        return [
            {
                "memory_id": str(r[0]),
                "kind": str(r[1]),
                "key": str(r[2]),
                "value": r[3],
                "source": str(r[4]) if r[4] is not None else None,
                "confidence": float(r[5]) if r[5] is not None else None,
                "priority": int(r[6]) if r[6] is not None else None,
                "created_at": r[7].isoformat() if r[7] is not None else None,
            }
            for r in rows
        ]

    def delete_memory(self, user: UserProfile, memory_id: str) -> bool:
        """Borra lógicamente una memoria del usuario (global o heredada de una sesión previa)."""
        project_id = _resolve_project_id(user)
        global_scope = MemoryScope(
            user_id=user.user_id,
            project_id=project_id,
            course_id="",
            session_id="",
        )
        if self.memory_store.delete(memory_id, global_scope):
            return True

        with self.rw_pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT session_id, course_id
                    FROM {self.memory_schema}.memory
                    WHERE memory_id = %s
                      AND user_id = %s
                      AND project_id = %s
                      AND status = 'active'
                    LIMIT 1;
                    """,
                    (memory_id, user.user_id, project_id),
                )
                row = cur.fetchone()
        if row is None:
            return False

        legacy_scope = MemoryScope(
            user_id=user.user_id,
            project_id=project_id,
            course_id=str(row[1] or ""),
            session_id=str(row[0] or ""),
        )
        return self.memory_store.delete(memory_id, legacy_scope)

    def _build_context(
        self,
        *,
        user: UserProfile,
        session_id: str,
        conv: Conversation,
        pending_hitl_run: AgentRunState | None = None,
    ) -> ExecutionContext:
        tracer = PostgresTracer(
            pool=self.rw_pool,
            schema="agent_observability",
            enabled=self.cfg.observability_enabled,
            capture_content=self.cfg.observability_capture_content,
            environment=self.cfg.app_env,
            prompt_version=self.prompt_version,
            policy_version=self.cfg.policy_version,
            code_version=self.cfg.code_version,
        )
        return ExecutionContext(
            user_id=user.user_id,
            session_id=session_id,
            role=user.agent_role,
            workspace_ids=list(user.workspace_ids),
            project_id=_resolve_project_id(user),
            course_id="",
            allow_drafts=user.allow_drafts,
            allow_external_writes=user.allow_external_writes,
            run_id=f"run-{uuid.uuid4().hex[:10]}",
            skill_loaders=list(self.skill_loaders),
            store=self.working_store,
            conversation=conv,
            db_pool=self.ro_pool,
            db_user=str(self.ro_perms["db_user"]),
            db_has_write_permissions=bool(self.ro_perms["db_has_write_permissions"]),
            write_db_pool=self.rw_pool,
            memory_store=self.memory_store,
            checkpoint_store=self.checkpoint_store,
            pending_hitl_run=pending_hitl_run,
            tracer=tracer,
            audit_store=self.audit_store,
            max_report_blocks=self.max_report_blocks,
        )

    async def _persist_turn_completion(
        self,
        *,
        conv: Conversation,
        session_id: str,
        user: UserProfile,
        user_message: str,
        provider_name: str,
        agent_result: dict[str, Any],
        update_auto_title: bool = True,
    ) -> list[dict[str, Any]]:
        answer = str(agent_result.get("answer") or "")
        stop_reason = str(agent_result.get("stop_reason") or "")
        assistant_message_id: int | None = None

        if stop_reason == "final_answer" and answer.strip():
            def _save_messages_and_get_id() -> int | None:
                conv.add("user", user_message)
                conv.add("assistant", answer)
                msg_id = self._get_latest_assistant_message_id(session_id)
                if (
                    len(conv.messages) > self.cfg.context_keep_last_messages
                    and self.cfg.gemini_api_key_value()
                ):
                    try:
                        conv.compact(keep_last=self.cfg.context_keep_last_messages)
                    except Exception as exc:
                        logger.warning("Compactación conversacional omitida: %s", exc)
                return msg_id

            assistant_message_id = await asyncio.to_thread(_save_messages_and_get_id)

        artifacts = await asyncio.to_thread(
            self.artifact_service.register_from_observations,
            session_id=session_id,
            user_id=user.user_id,
            run_id=str(agent_result["run_id"]),
            trace_id=agent_result.get("trace_id"),
            observations=list(agent_result.get("observations") or []),
            assistant_message_id=assistant_message_id,
        )

        await asyncio.to_thread(
            self._touch_thread,
            session_id,
            auto_title_from=user_message if update_auto_title else None,
            provider=provider_name,
        )
        return artifacts

    async def enqueue_run(
        self,
        *,
        session_id: str,
        user: UserProfile,
        message: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Encola un turno en `RunQueueManager`; saludos puros se responden sin llamar al LLM."""
        thread = await asyncio.to_thread(self._get_authorized_thread_row, session_id, user)
        pending = await asyncio.to_thread(
            self.checkpoint_store.find_pending_by_thread,
            session_id,
        )
        if pending is not None:
            raise InvalidTransitionError(
                f"El hilo tiene una aprobación HITL pendiente ({pending.run_id}). "
                "Resolvé esa propuesta antes de enviar un nuevo mensaje."
            )

        provider_name, client = self._resolve_provider(provider or thread["provider"])
        job_run_id = f"job-{uuid.uuid4().hex[:10]}"
        direct_greeting = match_greeting_reply(message, display_name=user.display_name)

        async def _worker(
            emit: Callable[[dict[str, Any]], Awaitable[None]],
        ) -> dict[str, Any]:
            conv = await asyncio.to_thread(
                Conversation,
                session_id=session_id,
                pool=self.rw_pool,
                schema=self.memory_schema,
                user_id=user.user_id,
            )

            if direct_greeting is not None:
                direct_result = {
                    "run_id": job_run_id,
                    "trace_id": None,
                    "answer": direct_greeting,
                    "user_message": message,
                    "trace": [],
                    "observations": [],
                    "stop_reason": "final_answer",
                }
                await self._persist_turn_completion(
                    conv=conv,
                    session_id=session_id,
                    user=user,
                    user_message=message,
                    provider_name=provider_name,
                    agent_result=direct_result,
                    update_auto_title=False,
                )
                await emit(
                    {
                        "type": "turn_completed",
                        "label": "Listo",
                        "run_id": job_run_id,
                        "trace_id": None,
                        "stop_reason": "final_answer",
                        "answer": direct_greeting,
                        "artifacts": [],
                        "hitl_state": None,
                    }
                )
                return {**direct_result, "artifacts": [], "hitl_state": None}

            context = self._build_context(
                user=user,
                session_id=session_id,
                conv=conv,
                pending_hitl_run=None,
            )
            agent_result = await run_agent(
                client=client,
                system_prompt=self.system_prompt,
                user_message=message,
                registry=self.registry,
                decide_next_fn=decide_next,
                token_counter=_fast_token_counter,
                max_steps=self.max_steps,
                max_seconds=self.max_seconds,
                context=context,
                policy=self.policy,
                max_tool_calls=self.max_tool_calls,
                keep_last_messages=self.cfg.context_keep_last_messages,
                total_budget_tokens=self.cfg.context_total_budget_tokens,
                reserve_output_tokens=self.cfg.context_reserve_output_tokens,
                human_decision_fn=_defer_hitl_decision,
                hitl_approved_timeout_s=self.cfg.hitl_approved_timeout_s,
                on_event=emit,
                verbose=False,
            )
            artifacts = await self._persist_turn_completion(
                conv=conv,
                session_id=session_id,
                user=user,
                user_message=message,
                provider_name=provider_name,
                agent_result=agent_result,
            )
            hitl_state = (
                _state_to_snapshot_dict(context.pending_hitl_run)
                if context.pending_hitl_run is not None
                else None
            )
            await emit(
                {
                    "type": "turn_completed",
                    "label": (
                        "Esperando tu revisión y aprobación..."
                        if agent_result["stop_reason"] == "waiting_for_approval"
                        else "Listo"
                    ),
                    "run_id": agent_result["run_id"],
                    "trace_id": agent_result.get("trace_id"),
                    "stop_reason": agent_result["stop_reason"],
                    "answer": agent_result.get("answer", ""),
                    "artifacts": artifacts,
                    "hitl_state": hitl_state,
                }
            )
            return {
                **agent_result,
                "artifacts": artifacts,
                "hitl_state": hitl_state,
            }

        job = await self.run_manager.enqueue(
            run_id=job_run_id,
            session_id=session_id,
            user_id=user.user_id,
            coro_factory=_worker,
        )
        return {
            "run_id": job.run_id,
            "session_id": session_id,
            "status": job.status,
            "queue_position": job.queue_position,
            "stream_url": f"/runs/{job.run_id}/events/stream",
        }

    def _load_authorized_hitl_state(self, hitl_run_id: str, user: UserProfile) -> AgentRunState:
        state = self.checkpoint_store.load(hitl_run_id)
        owner_id = str(state.context_capsule.get("user_id") or "")
        if user.app_role != "admin" and owner_id and owner_id != user.user_id:
            raise PermissionError("No tenés permiso para acceder a este run HITL.")
        if user.app_role != "admin" and not owner_id:
            self._get_authorized_thread_row(state.thread_id, user)
        return state

    def get_run_snapshot(self, run_id: str, user: UserProfile) -> dict[str, Any]:
        """Consulta el snapshot persistido de un run HITL sin modificarlo."""
        state = self._load_authorized_hitl_state(run_id, user)
        return _state_to_snapshot_dict(state)

    def get_run_events(self, run_id: str, user: UserProfile) -> list[dict[str, Any]]:
        """Devuelve el historial de eventos en memoria del job o del checkpoint HITL."""
        job = self.run_manager.get_job(run_id)
        if job is not None:
            if user.app_role != "admin" and job.user_id != user.user_id:
                raise PermissionError("No tenés permiso para ver los eventos de este run.")
            return list(job.events)
        state = self._load_authorized_hitl_state(run_id, user)
        return list(state.events)

    def apply_decision(
        self,
        hitl_run_id: str,
        user: UserProfile,
        req: HitlDecisionRequest,
    ) -> dict[str, Any]:
        """Aplica `approve`, `edit` o `reject` sobre la propuesta HITL vigente (C11)."""
        state = self._load_authorized_hitl_state(hitl_run_id, user)
        current_action = state.pending_action

        payload: dict[str, Any] = {
            "decision": req.decision,
            "actor": user.username,
            "action_id": req.action_id,
            "proposal_version": req.proposal_version,
            "args_hash": req.args_hash,
            "edited_args": req.edited_args,
            "comment": req.comment,
        }
        updated_state = apply_human_decision(
            state,
            payload,
            editable_fields={"query"},
        )

        edited_action = updated_state.pending_action
        if (
            updated_state.status == "waiting_for_approval"
            and edited_action is not None
            and edited_action.tool_name == "execute_query_tool"
        ):
            edited_query = str(edited_action.args.get("query", ""))
            sql_error = validate_readonly_select_sql(edited_query)
            if sql_error:
                edited_action.rationale = f"Alerta de política SQL tras edición: {sql_error}"
                edited_action.evidence_used = ["validate_readonly_select_sql=rejected"]
                edited_action.risk_level = "high"
            else:
                try:
                    metrics = inspect_query_plan(
                        self.ro_pool,
                        edited_query,
                        cost_to_ms_factor=self.policy.cost_to_ms_factor,
                    )
                    edited_action.evidence_used = [
                        f"node_types={metrics.get('node_types', [])}",
                        f"total_cost={metrics.get('total_cost', 0.0)}",
                        f"plan_rows={metrics.get('plan_rows', 0)}",
                        f"estimated_latency_ms={metrics.get('estimated_latency_ms', 0.0)} ms",
                    ]
                    needs_hitl, reason = self.policy.requires_query_hitl(metrics)
                    if needs_hitl:
                        edited_action.rationale = reason
                        edited_action.risk_level = (
                            "high"
                            if metrics.get("plan_rows", 0)
                            > self.policy.hitl_max_estimated_rows * 2
                            else "medium"
                        )
                    else:
                        edited_action.rationale = (
                            f"Consulta editada dentro de los umbrales HITL "
                            f"(plan_rows={metrics.get('plan_rows', 0):,}, "
                            f"estimated_latency_ms={metrics.get('estimated_latency_ms', 0.0)} ms). "
                            "Aprobá esta nueva versión para pasar al Policy Gate y ejecutar."
                        )
                        edited_action.risk_level = "low"
                except Exception as plan_exc:
                    edited_action.rationale = f"Error en EXPLAIN de la consulta editada: {plan_exc}"
                    edited_action.evidence_used = ["EXPLAIN falló — revisá la sintaxis y volvé a editar"]
                    edited_action.risk_level = "high"

        saved_state = self.checkpoint_store.save(updated_state)
        functional_run_id = str(
            saved_state.context_capsule.get("functional_run_id") or saved_state.run_id
        )
        self.audit_store.record(
            run_id=functional_run_id,
            session_id=saved_state.thread_id,
            trace_id=None,
            actor=user.username,
            event_type=f"hitl_{req.decision}",
            tool_name=current_action.tool_name if current_action else None,
            action_id=req.action_id,
            action_version=req.proposal_version,
            args_hash=req.args_hash,
            idempotency_key=current_action.idempotency_key if current_action else None,
            decision=req.decision,
            risk_level=current_action.risk_level if current_action else None,
            outcome="rejected" if req.decision == "reject" else "ok",
            details={
                "hitl_run_id": saved_state.run_id,
                "comment": req.comment,
                "edited_args": req.edited_args,
                "new_version": (
                    saved_state.pending_action.version
                    if saved_state.pending_action
                    else None
                ),
            },
        )
        return _state_to_snapshot_dict(saved_state)

    async def enqueue_resume(self, hitl_run_id: str, user: UserProfile) -> dict[str, Any]:
        """Reanuda de forma asíncrona una propuesta ya aprobada (`approved_pending_policy`)."""
        state = await asyncio.to_thread(self._load_authorized_hitl_state, hitl_run_id, user)
        if state.status != "approved_pending_policy":
            raise InvalidTransitionError(
                f"Solo se puede reanudar un run en 'approved_pending_policy' (actual: '{state.status}')."
            )

        thread = await asyncio.to_thread(
            self._get_authorized_thread_row,
            state.thread_id,
            user,
        )
        provider_name, client = self._resolve_provider(thread["provider"])
        job_run_id = f"resume-{uuid.uuid4().hex[:10]}"

        async def _worker(
            emit: Callable[[dict[str, Any]], Awaitable[None]],
        ) -> dict[str, Any]:
            fresh_state = await asyncio.to_thread(
                self.checkpoint_store.load,
                hitl_run_id,
            )
            conv = await asyncio.to_thread(
                Conversation,
                session_id=fresh_state.thread_id,
                pool=self.rw_pool,
                schema=self.memory_schema,
                user_id=user.user_id,
            )
            context = self._build_context(
                user=user,
                session_id=fresh_state.thread_id,
                conv=conv,
                pending_hitl_run=fresh_state,
            )
            agent_result = await run_agent(
                client=client,
                system_prompt=self.system_prompt,
                user_message=None,
                registry=self.registry,
                decide_next_fn=decide_next,
                token_counter=_fast_token_counter,
                max_steps=self.max_steps,
                max_seconds=self.max_seconds,
                context=context,
                policy=self.policy,
                max_tool_calls=self.max_tool_calls,
                keep_last_messages=self.cfg.context_keep_last_messages,
                total_budget_tokens=self.cfg.context_total_budget_tokens,
                reserve_output_tokens=self.cfg.context_reserve_output_tokens,
                human_decision_fn=_defer_hitl_decision,
                hitl_approved_timeout_s=self.cfg.hitl_approved_timeout_s,
                on_event=emit,
                verbose=False,
            )
            artifacts = await self._persist_turn_completion(
                conv=conv,
                session_id=fresh_state.thread_id,
                user=user,
                user_message=fresh_state.user_message,
                provider_name=provider_name,
                agent_result=agent_result,
            )
            hitl_state = (
                _state_to_snapshot_dict(context.pending_hitl_run)
                if context.pending_hitl_run is not None
                else None
            )
            await emit(
                {
                    "type": "turn_completed",
                    "label": (
                        "Esperando tu revisión y aprobación..."
                        if agent_result["stop_reason"] == "waiting_for_approval"
                        else "Listo"
                    ),
                    "run_id": agent_result["run_id"],
                    "trace_id": agent_result.get("trace_id"),
                    "stop_reason": agent_result["stop_reason"],
                    "answer": agent_result.get("answer", ""),
                    "artifacts": artifacts,
                    "hitl_state": hitl_state,
                }
            )
            return {
                **agent_result,
                "artifacts": artifacts,
                "hitl_state": hitl_state,
            }

        job = await self.run_manager.enqueue(
            run_id=job_run_id,
            session_id=state.thread_id,
            user_id=user.user_id,
            coro_factory=_worker,
        )
        return {
            "run_id": job.run_id,
            "session_id": state.thread_id,
            "status": job.status,
            "queue_position": job.queue_position,
            "stream_url": f"/runs/{job.run_id}/events/stream",
        }