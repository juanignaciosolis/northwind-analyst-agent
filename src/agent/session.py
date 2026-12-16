from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Iterator
import uuid

from src.agent.hitl import JsonCheckpointStore
from src.agent.memory import Conversation, PostgresMemoryStore
from src.agent.observability import (
    PostgresAuditStore,
    PostgresTracer,
    compute_text_version,
)
from src.agent.skills import SkillLoader
from src.agent.tools import ExecutionContext
from src.settings import settings
from src.utils.database import create_db_pool, inspect_db_pool_permissions

DEFAULT_CHECKPOINT_PATH = (
    Path(__file__).resolve().parent / "artifacts" / "hitl_checkpoints.json"
)


@contextmanager
def agent_session(
    user_id: str,
    role: str,
    allow_drafts: bool = True,
    allow_external_writes: bool = False,
    skill_loaders: list[SkillLoader] | None = None,
    conversation: Conversation | None = None,
    session_id: str | None = None,
    project_id: str = "",
    course_id: str = "",
    checkpoint_store: JsonCheckpointStore | None = None,
    max_report_blocks: int | None = None,
    system_prompt: str | None = None,
) -> Iterator[ExecutionContext]:
    """Gestiona pools RO/RW, memoria, checkpoints HITL, tracer y auditoría por sesión."""
    ro_db_pool = None
    rw_db_pool = None

    try:
        ro_db_pool = create_db_pool(read_only=True)
        ro_perms = inspect_db_pool_permissions(ro_db_pool, schema="northwind")

        rw_db_pool = create_db_pool(read_only=False)
        memory_store = PostgresMemoryStore(pool=rw_db_pool, schema="agent_memory")

        clean_session_id = session_id.strip() if session_id and session_id.strip() else None
        resolved_session_id = (
            clean_session_id
            or (conversation.session_id if conversation else None)
            or f"session_{uuid.uuid4().hex[:8]}"
        )
        conv = conversation or Conversation(
            session_id=resolved_session_id,
            pool=rw_db_pool,
            schema="agent_memory",
            user_id=user_id,
        )

        resolved_prompt_version = (
            compute_text_version(system_prompt, prefix=settings.prompt_version)
            if system_prompt
            else settings.prompt_version
        )
        tracer = PostgresTracer(
            pool=rw_db_pool,
            schema="agent_observability",
            enabled=settings.observability_enabled,
            capture_content=settings.observability_capture_content,
            environment=settings.app_env,
            prompt_version=resolved_prompt_version,
            policy_version=settings.policy_version,
            code_version=settings.code_version,
        )
        audit_store = PostgresAuditStore(
            pool=rw_db_pool,
            schema="agent_audit",
        )

        store = checkpoint_store or JsonCheckpointStore(DEFAULT_CHECKPOINT_PATH)
        pending_run = store.find_pending_by_thread(resolved_session_id)
        resolved_max_blocks = (
            max_report_blocks
            if max_report_blocks is not None
            else getattr(settings, "report_max_blocks", None)
        )

        context = ExecutionContext(
            user_id=user_id,
            session_id=resolved_session_id,
            role=role,
            workspace_ids=["support-ops"],
            project_id=project_id,
            course_id=course_id,
            allow_drafts=allow_drafts,
            allow_external_writes=allow_external_writes,
            run_id=f"run-{uuid.uuid4().hex[:10]}",
            skill_loaders=skill_loaders or [],
            conversation=conv,
            db_pool=ro_db_pool,
            db_user=ro_perms["db_user"],
            db_has_write_permissions=ro_perms["db_has_write_permissions"],
            write_db_pool=rw_db_pool,
            memory_store=memory_store,
            checkpoint_store=store,
            pending_hitl_run=pending_run,
            tracer=tracer,
            audit_store=audit_store,
            max_report_blocks=resolved_max_blocks,
        )
        yield context

    finally:
        if ro_db_pool is not None:
            ro_db_pool.close()
        if rw_db_pool is not None:
            rw_db_pool.close()