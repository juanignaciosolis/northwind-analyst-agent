from __future__ import annotations

from contextlib import contextmanager
import copy
import json
from pathlib import Path
import re
import time
from typing import Any, Callable, Literal
import uuid

from pydantic import BaseModel, Field
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.agent.artifacts.conversation_history import Conversation
from src.agent.artifacts.permanent_memory import PostgresMemoryStore
from src.agent.hitl.hitl import (
    AgentRunState,
    JsonCheckpointStore,
    ProposedAction,
    add_event,
    apply_human_decision,
    prepare_action,
    reauthorize_current_action,
)
from src.agent.llm import build_provider
from src.agent.llm.contract import LLMProvider
from src.agent.observability import (
    PostgresAuditStore,
    PostgresTracer,
    compute_text_version,
    sanitize_payload,
    summarize_tool_output_for_trace,
)
from src.agent.skills.skills import SkillLoader
from src.agent.tools.tools import (
    CreateChartSchema,
    ExecutionContext,
    ExportExcelSchema,
    GenerateHtmlReportSchema,
    HitlRequiredError,
    LoadResourceSchema,
    LoadSkillSchema,
    QuerySchema,
    RecallMemoryArgs,
    SaveMemoryArgs,
    SummarizeSchema,
    SupersedeMemoryArgs,
    Tool,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
    create_plotly_chart_tool,
    execute_query_tool,
    export_excel_tool,
    generate_html_report_tool,
    inspect_query_plan,
    load_skill_instructions_tool,
    load_skill_reference_tool,
    recall_memory_tool,
    save_memory_tool,
    summarize_dataframe_tool,
    supersede_memory_tool,
    validate_readonly_select_sql,
)
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import settings
from src.utils.context import prepare_agent_input
from src.utils.database import create_db_pool, inspect_db_pool_permissions
from src.utils.helpers import log_agent_event, select_session_id

console = Console()

DEFAULT_CHECKPOINT_PATH = (
    Path(__file__).resolve().parent / "artifacts" / "hitl_checkpoints.json"
)
EXIT_COMMANDS = {"salir", "exit", "quit", "q", ":q"}

SQL_LEAK_PATTERNS = [
    re.compile(r"```sql\b", re.IGNORECASE),
    re.compile(r"\bSELECT\b[\s\S]{1,400}?\bFROM\b", re.IGNORECASE),
    re.compile(r"\bWITH\b\s+[a-zA-Z_][a-zA-Z0-9_]*\s+AS\s*\(", re.IGNORECASE),
]

POLICY_ERROR_TYPES = {
    "authorization_error",
    "unavailable_tool",
    "forbidden_tool",
}

SKILL_TOOLS = {"load_skill_instructions_tool", "load_skill_reference_tool"}
MEMORY_TOOLS = {"recall_memory_tool", "save_memory_tool", "supersede_memory_tool"}
ARTIFACT_TOOLS = {
    "create_plotly_chart_tool",
    "export_excel_tool",
    "generate_html_report_tool",
}


def _classify_tool_span(tool_name: str) -> tuple[str, str]:
    """Devuelve (span_name, span_type) según la categoría funcional de la tool."""
    if tool_name == "execute_query_tool":
        return f"sql.{tool_name}", "sql_query"
    if tool_name in SKILL_TOOLS:
        return f"skill.{tool_name}", "skill"
    if tool_name in MEMORY_TOOLS:
        return f"memory.{tool_name}", "memory"
    if tool_name in ARTIFACT_TOOLS:
        return f"artifact.{tool_name}", "artifact"
    return f"tool.{tool_name}", "tool"


def _contains_sql_leak(text: str) -> bool:
    """Detecta si la respuesta final incluye código SQL o consultas SELECT ... FROM."""
    if not text or not text.strip():
        return False
    return any(pattern.search(text) for pattern in SQL_LEAK_PATTERNS)


class AgentDecision(BaseModel):
    """Representa la decisión del modelo/router para el próximo paso."""

    action: Literal["tool", "final"]
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    final_answer: str | None = None
    model_content: Any = None
    generation_meta: dict[str, Any] = Field(default_factory=dict)


def decide_next(
    client: LLMProvider,
    system_prompt: str | None,
    user_message: str,
    available_tools: list[dict[str, Any]] | None = None,
    observations: list[ToolResult] | None = None,
    history: list[dict[str, str]] | None = None,
) -> AgentDecision:
    call = client.generate(
        prompt=user_message,
        system=system_prompt,
        available_tools=available_tools,
        tool_results=observations,
        history=history,
    )
    response = getattr(call, "result", call)

    is_tool_call = bool(response.tool_name)
    generation_meta = {
        "provider": getattr(response, "provider", None),
        "model": getattr(response, "model", None),
        "latency_ms": getattr(response, "latency", None),
        "input_tokens": getattr(response, "input_tokens", None),
        "output_tokens": getattr(response, "output_tokens", None),
        "total_tokens": getattr(response, "total_tokens", None),
    }

    return AgentDecision(
        action="tool" if is_tool_call else "final",
        tool_name=response.tool_name,
        arguments=response.tool_arguments or {},
        model_content=getattr(response, "model_content", None),
        final_answer=response.final_text,
        generation_meta=generation_meta,
    )


def sanitize_for_trace(value: Any) -> Any:
    """Enmascara secretos y acota payloads antes de persistir datos en una traza."""
    return sanitize_payload(
        value,
        capture_content=getattr(settings, "observability_capture_content", True),
    )


def _record_audit(
    context: ExecutionContext | None,
    *,
    run_id: str,
    actor: str,
    event_type: str,
    outcome: str,
    trace_id: str | None = None,
    tool_name: str | None = None,
    action_id: str | None = None,
    action_version: int | None = None,
    args_hash: str | None = None,
    idempotency_key: str | None = None,
    decision: str | None = None,
    risk_level: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Escribe un evento en `agent_audit.audit_events` si `audit_store` está disponible."""
    if context is None or context.audit_store is None:
        return
    resolved_trace_id = trace_id or (
        context.tracer.current_trace_id if context.tracer is not None else None
    )
    context.audit_store.record(
        run_id=run_id,
        session_id=context.session_id,
        trace_id=resolved_trace_id,
        actor=actor,
        event_type=event_type,
        tool_name=tool_name,
        action_id=action_id,
        action_version=action_version,
        args_hash=args_hash,
        idempotency_key=idempotency_key,
        decision=decision,
        risk_level=risk_level,
        outcome=outcome,
        details=details or {},
    )


def prompt_human_decision(action: ProposedAction, actor: str) -> dict[str, Any] | None:
    """Muestra la ProposedAction en consola. Devuelve None si el usuario se desconecta o pospone."""
    evidence_lines = "\n".join(f"  - {ev}" for ev in action.evidence_used) or "  - (sin evidencia)"
    console.print()
    console.print(
        Panel(
            f"[bold]Action ID:[/bold] {action.action_id} (v{action.version})\n"
            f"[bold]Tool:[/bold] {action.tool_name} | [bold]Riesgo:[/bold] [yellow]{action.risk_level}[/yellow]\n"
            f"[bold]Args Hash:[/bold] [dim]{action.args_hash[:16]}...[/dim]\n\n"
            f"[bold yellow]Motivo:[/bold yellow]\n{action.rationale}\n\n"
            f"[bold]Evidencia:[/bold]\n{evidence_lines}\n\n"
            f"[bold]Consulta SQL propuesta:[/bold]\n[cyan]{action.args.get('query', '')}[/cyan]",
            title="[bold red]Human Gate — Revisión de Propuesta (HITL)[/bold red]",
            border_style="yellow",
        )
    )

    try:
        while True:
            raw_choice = console.input(
                "[bold yellow]Decisión [approve (a) / edit (e) / reject (r) / posponer (p)]: [/bold yellow]"
            ).strip().lower()

            if raw_choice in {"p", "posponer", "defer", "salir", "exit"}:
                return None

            if raw_choice in {"a", "approve", "s", "si", "sí"}:
                comment = console.input("[dim]Comentario opcional: [/dim]").strip()
                return {
                    "decision": "approve",
                    "actor": actor,
                    "action_id": action.action_id,
                    "proposal_version": action.version,
                    "args_hash": action.args_hash,
                    "comment": comment,
                }

            if raw_choice in {"e", "edit"}:
                new_query = console.input("[bold cyan]Nueva consulta SQL (query): [/bold cyan]").strip()
                comment = console.input("[dim]Motivo de la edición: [/dim]").strip()
                return {
                    "decision": "edit",
                    "actor": actor,
                    "action_id": action.action_id,
                    "proposal_version": action.version,
                    "args_hash": action.args_hash,
                    "edited_args": {"query": new_query} if new_query else {},
                    "comment": comment,
                }

            if raw_choice in {"r", "reject", "n", "no"}:
                comment = console.input("[dim]Motivo del rechazo (opcional): [/dim]").strip()
                return {
                    "decision": "reject",
                    "actor": actor,
                    "action_id": action.action_id,
                    "proposal_version": action.version,
                    "args_hash": action.args_hash,
                    "comment": comment,
                }

            console.print("[red]Opción inválida. Elegí a, e, r o p.[/red]")
    except (KeyboardInterrupt, EOFError):
        return None


def _resolve_hitl_gate(
    run_state: AgentRunState,
    *,
    context: ExecutionContext,
    registry: ToolRegistry,
    policy: ToolPolicy,
    allowed_kinds: Any,
    checkpoint_store: JsonCheckpointStore,
    human_decision_fn: Callable[[ProposedAction, str], dict[str, Any] | None],
    hitl_approved_timeout_s: float,
    functional_run_id: str | None = None,
) -> tuple[AgentRunState, ToolResult | None, float]:
    """Ejecuta el ciclo C11: Human Gate (approve/edit/reject) -> Policy Gate -> Ejecución."""
    paused_seconds = 0.0
    audit_run_id = functional_run_id or context.run_id
    active_tracer: PostgresTracer = (
        context.tracer
        if context.tracer is not None
        else PostgresTracer(pool=None, enabled=False)
    )

    # 1. Human Gate (soporta múltiples rondas si el revisor elige 'edit')
    while run_state.status == "waiting_for_approval":
        assert run_state.pending_action is not None
        current_action = run_state.pending_action
        pause_started = time.perf_counter()
        decision_payload = human_decision_fn(
            current_action,
            context.user_id,
        )
        paused_seconds += time.perf_counter() - pause_started

        if decision_payload is None:
            _record_audit(
                context,
                run_id=audit_run_id,
                actor=context.user_id,
                event_type="hitl_deferred",
                tool_name=current_action.tool_name,
                action_id=current_action.action_id,
                action_version=current_action.version,
                args_hash=current_action.args_hash,
                idempotency_key=current_action.idempotency_key,
                decision="deferred",
                risk_level=current_action.risk_level,
                outcome="pending",
                details={
                    "hitl_run_id": run_state.run_id,
                    "arguments": current_action.args,
                    "sql_query": current_action.args.get("query", ""),
                },
            )
            console.print(
                f"\n[yellow]Aprobación pendiente guardada (run_id={run_state.run_id}, "
                f"v{current_action.version}). Se exigirá al volver a esta sesión.[/yellow]"
            )
            return run_state, None, paused_seconds

        try:
            run_state = apply_human_decision(
                run_state,
                decision_payload,
                editable_fields={"query"},
            )
            decision_kind = str(decision_payload.get("decision", ""))
            decision_actor = str(decision_payload.get("actor", context.user_id))
            _record_audit(
                context,
                run_id=audit_run_id,
                actor=decision_actor,
                event_type=f"hitl_{decision_kind}",
                tool_name=current_action.tool_name,
                action_id=current_action.action_id,
                action_version=current_action.version,
                args_hash=current_action.args_hash,
                idempotency_key=current_action.idempotency_key,
                decision=decision_kind,
                risk_level=current_action.risk_level,
                outcome="rejected" if decision_kind == "reject" else "ok",
                details={
                    "hitl_run_id": run_state.run_id,
                    "comment": decision_payload.get("comment", ""),
                    "previous_arguments": current_action.args,
                    "edited_arguments": decision_payload.get("edited_args"),
                    "new_arguments": (
                        run_state.pending_action.args
                        if run_state.pending_action
                        else None
                    ),
                    "new_version": (
                        run_state.pending_action.version
                        if run_state.pending_action
                        else None
                    ),
                },
            )

            # Recalcular validación SQL y plan EXPLAIN si la consulta fue editada
            edited_action = run_state.pending_action
            if (
                run_state.status == "waiting_for_approval"
                and edited_action is not None
                and edited_action.tool_name == "execute_query_tool"
            ):
                edited_query = str(edited_action.args.get("query", ""))
                sql_error = validate_readonly_select_sql(edited_query)
                if sql_error:
                    edited_action.rationale = f"Alerta de política SQL tras edición: {sql_error}"
                    edited_action.evidence_used = ["validate_readonly_select_sql=rejected"]
                    edited_action.risk_level = "high"
                elif context.db_pool is not None:
                    try:
                        metrics = inspect_query_plan(
                            context.db_pool,
                            edited_query,
                            cost_to_ms_factor=policy.cost_to_ms_factor,
                        )
                        edited_action.evidence_used = [
                            f"node_types={metrics.get('node_types', [])}",
                            f"total_cost={metrics.get('total_cost', 0.0)}",
                            f"plan_rows={metrics.get('plan_rows', 0)}",
                            f"estimated_latency_ms={metrics.get('estimated_latency_ms', 0.0)} ms",
                        ]
                        needs_hitl, reason = policy.requires_query_hitl(metrics)
                        if needs_hitl:
                            edited_action.rationale = reason
                            edited_action.risk_level = (
                                "high"
                                if metrics.get("plan_rows", 0) > policy.hitl_max_estimated_rows * 2
                                else "medium"
                            )
                        else:
                            edited_action.rationale = (
                                f"Consulta editada dentro de los umbrales HITL "
                                f"(plan_rows={metrics.get('plan_rows', 0):,}, "
                                f"estimated_latency_ms={metrics.get('estimated_latency_ms', 0.0)} ms). "
                                "Confirmá con 'approve (a)' para pasar al Policy Gate y ejecutar."
                            )
                            edited_action.risk_level = "low"
                    except Exception as plan_exc:
                        edited_action.rationale = f"Error en EXPLAIN de la consulta editada: {plan_exc}"
                        edited_action.evidence_used = ["EXPLAIN falló — volvé a editar (e)"]
                        edited_action.risk_level = "high"

            run_state = checkpoint_store.save(run_state)
        except ValueError as edit_err:
            console.print(f"[red]Edición inválida:[/red] {edit_err}")

    # 2. Rechazo humano -> rechaza la acción sin ejecutarla
    if run_state.status == "rejected":
        console.print("[yellow]Acción rechazada por el usuario.[/yellow]")
        reason = run_state.pending_action.rationale if run_state.pending_action else ""
        result = ToolResult(
            ok=False,
            content=(
                f"Acción rechazada por el usuario en revisión humana (HITL): {reason}. "
                "Informa al usuario o reformula la consulta con filtros más acotados."
            ),
            metadata={
                "error_type": "HitlRejectedByUser",
                "hitl_run_id": run_state.run_id,
                "checkpoint_version": run_state.checkpoint_version,
            },
        )
        return run_state, result, paused_seconds

    # 3. Aprobación humana -> pasa obligatoriamente por el Policy Gate
    pending_before_policy = run_state.pending_action
    with active_tracer.start_span(
        "hitl.policy_reauthorize",
        span_type="hitl",
        attributes={
            "hitl_run_id": run_state.run_id,
            "action_id": pending_before_policy.action_id if pending_before_policy else None,
            "version": pending_before_policy.version if pending_before_policy else None,
            "arguments": pending_before_policy.args if pending_before_policy else None,
            "sql_query": (
                pending_before_policy.args.get("query", "")
                if pending_before_policy
                else ""
            ),
        },
    ) as policy_span:
        run_state, validated_args, policy_error = reauthorize_current_action(
            run_state,
            policy_registry=registry,
            policy=policy,
            base_context=context,
        )
        run_state = checkpoint_store.save(run_state)

        if policy_error or validated_args is None:
            policy_span.set_status("error", error_message=policy_error or "policy_denied")
            _record_audit(
                context,
                run_id=audit_run_id,
                actor="system_policy_gate",
                event_type="hitl_policy_denied",
                tool_name=pending_before_policy.tool_name if pending_before_policy else None,
                action_id=pending_before_policy.action_id if pending_before_policy else None,
                action_version=pending_before_policy.version if pending_before_policy else None,
                args_hash=pending_before_policy.args_hash if pending_before_policy else None,
                idempotency_key=(
                    pending_before_policy.idempotency_key if pending_before_policy else None
                ),
                decision="denied",
                risk_level="high",
                outcome="blocked",
                details={
                    "hitl_run_id": run_state.run_id,
                    "reason": policy_error or "Denegado por política tras aprobación humana.",
                    "arguments": pending_before_policy.args if pending_before_policy else None,
                    "sql_query": (
                        pending_before_policy.args.get("query", "")
                        if pending_before_policy
                        else ""
                    ),
                },
            )
            console.print(f"[bold red]Policy Gate denegó la ejecución:[/bold red] {policy_error}")
            result = ToolResult(
                ok=False,
                content=policy_error or "Denegado por política tras aprobación humana.",
                metadata={
                    "error_type": "authorization_error",
                    "hitl_run_id": run_state.run_id,
                    "checkpoint_version": run_state.checkpoint_version,
                },
            )
            return run_state, result, paused_seconds

        _record_audit(
            context,
            run_id=audit_run_id,
            actor="system_policy_gate",
            event_type="hitl_policy_authorized",
            tool_name=pending_before_policy.tool_name if pending_before_policy else None,
            action_id=pending_before_policy.action_id if pending_before_policy else None,
            action_version=pending_before_policy.version if pending_before_policy else None,
            args_hash=pending_before_policy.args_hash if pending_before_policy else None,
            idempotency_key=(
                pending_before_policy.idempotency_key if pending_before_policy else None
            ),
            decision="allowed",
            risk_level=pending_before_policy.risk_level if pending_before_policy else None,
            outcome="ok",
            details={
                "hitl_run_id": run_state.run_id,
                "validated_arguments": validated_args,
                "sql_query": validated_args.get("query", ""),
            },
        )

    # 4. Autorizado por Policy -> ejecutar elevando únicamente los umbrales HITL
    approved_action = run_state.pending_action
    assert approved_action is not None

    approved_policy = copy.copy(policy)
    approved_policy.hitl_max_estimated_latency_ms = float("inf")
    approved_policy.hitl_max_estimated_rows = 10**9
    approved_policy.hitl_max_execution_timeout_s = max(
        policy.hitl_max_execution_timeout_s,
        hitl_approved_timeout_s,
    )

    _, approved_span_type = _classify_tool_span(approved_action.tool_name)
    hitl_exec_attrs: dict[str, Any] = {
        "hitl_run_id": run_state.run_id,
        "action_id": approved_action.action_id,
        "action_version": approved_action.version,
        "idempotency_key": approved_action.idempotency_key,
        "tool_name": approved_action.tool_name,
        "arguments": sanitize_payload(
            validated_args,
            capture_content=active_tracer.capture_content,
        ),
    }
    if approved_action.tool_name == "execute_query_tool":
        hitl_exec_attrs["sql_query"] = validated_args.get("query", "")

    with active_tracer.start_span(
        f"hitl.execute.{approved_action.tool_name}",
        span_type=approved_span_type,  # type: ignore[arg-type]
        attributes=hitl_exec_attrs,
    ) as exec_span:
        try:
            result = registry.run(
                ToolCall(tool_name=approved_action.tool_name, arguments=validated_args),
                allowed_kinds=allowed_kinds,
                context=context,
                policy=approved_policy,
            )
            run_state.status = "completed" if result.ok else "failed"
            run_state.result = result.model_dump()
            add_event(
                run_state,
                "action_executed",
                action_id=approved_action.action_id,
                proposal_version=approved_action.version,
                idempotency_key=approved_action.idempotency_key,
                ok=result.ok,
            )
            run_state = checkpoint_store.save(run_state)
            result.metadata = {
                **result.metadata,
                "arguments": approved_action.args,
                "hitl_run_id": run_state.run_id,
                "idempotency_key": approved_action.idempotency_key,
                "checkpoint_version": run_state.checkpoint_version,
            }
            exec_span.set_attributes(
                summarize_tool_output_for_trace(
                    approved_action.tool_name,
                    ok=result.ok,
                    metadata=result.metadata,
                    content=result.content,
                    capture_content=active_tracer.capture_content,
                )
            )
            if not result.ok:
                exec_span.set_status("error", error_message=str(result.metadata.get("error_type", "tool_error")))

            _record_audit(
                context,
                run_id=audit_run_id,
                actor=context.user_id,
                event_type="hitl_action_executed",
                tool_name=approved_action.tool_name,
                action_id=approved_action.action_id,
                action_version=approved_action.version,
                args_hash=approved_action.args_hash,
                idempotency_key=approved_action.idempotency_key,
                decision="allowed",
                risk_level=approved_action.risk_level,
                outcome="ok" if result.ok else "failed",
                details={
                    "hitl_run_id": run_state.run_id,
                    "arguments": validated_args,
                    "sql_query": validated_args.get("query", ""),
                    "dataset_id": result.metadata.get("dataset_id"),
                    "total_rows_fetched": result.metadata.get("total_rows_fetched"),
                    "error_type": result.metadata.get("error_type"),
                },
            )
            return run_state, result, paused_seconds

        except HitlRequiredError as second_exc:
            run_state.status = "failed"
            add_event(run_state, "action_failed", reason=str(second_exc))
            run_state = checkpoint_store.save(run_state)
            exec_span.set_status("error", error_message=str(second_exc))
            _record_audit(
                context,
                run_id=audit_run_id,
                actor=context.user_id,
                event_type="hitl_action_failed",
                tool_name=approved_action.tool_name,
                action_id=approved_action.action_id,
                action_version=approved_action.version,
                args_hash=approved_action.args_hash,
                idempotency_key=approved_action.idempotency_key,
                decision="allowed",
                risk_level="high",
                outcome="failed",
                details={
                    "hitl_run_id": run_state.run_id,
                    "arguments": validated_args,
                    "sql_query": validated_args.get("query", ""),
                    "reason": str(second_exc),
                },
            )
            result = ToolResult(
                ok=False,
                content=f"La consulta excedió incluso el tiempo extendido aprobado: {second_exc}",
                metadata={
                    "error_type": "HitlApprovedTimeoutExceeded",
                    "hitl_run_id": run_state.run_id,
                },
            )
            return run_state, result, paused_seconds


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
):
    """Administrador de contexto que gestiona pools, permisos, observabilidad y auditoría."""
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


def run_basic_agent(
    client: LLMProvider,
    system_prompt: str | None,
    user_message: str | None,
    registry: ToolRegistry,
    decide_next,
    *,
    token_counter: Callable[[str], int],
    max_steps: int = 10,
    max_seconds: float = 10.0,
    allowed_kinds=None,
    context: ExecutionContext | None = None,
    policy: Any = None,
    max_tool_calls: int | None = None,
    keep_last_messages: int = 10,
    total_budget_tokens: int = 16000,
    reserve_output_tokens: int = 1500,
    human_decision_fn: Callable[[ProposedAction, str], dict[str, Any] | None] = prompt_human_decision,
    hitl_approved_timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Ejecuta Decide -> Act -> Observe y gestiona observabilidad, auditoría y Human Gate."""
    observations: list[ToolResult] = []
    trace: list[dict[str, Any]] = []
    started = time.perf_counter()
    tool_calls = 0

    conv = context.conversation if context is not None else None
    store: JsonCheckpointStore = (
        context.checkpoint_store
        if (context is not None and context.checkpoint_store is not None)
        else JsonCheckpointStore(DEFAULT_CHECKPOINT_PATH)
    )
    active_tracer: PostgresTracer = (
        context.tracer
        if (context is not None and context.tracer is not None)
        else PostgresTracer(pool=None, enabled=False)
    )

    pending_run: AgentRunState | None = (
        context.pending_hitl_run if context is not None else None
    )
    resolved_user_message = (
        pending_run.user_message if pending_run is not None else (user_message or "")
    )
    if not resolved_user_message:
        raise ValueError("Se requiere `user_message` o un run HITL pendiente en `context`.")

    # Identificador funcional único por consulta (preservado al reanudar HITL)
    if pending_run is not None:
        run_id = str(
            pending_run.context_capsule.get("functional_run_id") or pending_run.run_id
        )
    else:
        run_id = f"run-{uuid.uuid4().hex[:10]}"

    if context is not None:
        context.run_id = run_id

    session_id = context.session_id if context is not None else "session-local"
    user_id = context.user_id if context is not None else ""

    sql_guard_retries = 0
    policy_violation_count = 0
    hitl_triggered = pending_run is not None
    context_truncated = False

    with active_tracer.start_trace(
        run_id=run_id,
        session_id=session_id,
        user_id=user_id,
        metadata={
            "resumed_from_hitl": pending_run is not None,
            "max_steps": max_steps,
            "max_tool_calls": max_tool_calls,
            "user_message": resolved_user_message,
        },
    ) as active_trace:
        with active_tracer.start_span(
            "agent.run",
            span_type="agent_run",
            attributes={
                "run_id": run_id,
                "session_id": session_id,
                "resumed_from_hitl": pending_run is not None,
            },
        ) as root_span:

            def _finish(answer: str, stop_reason: str) -> dict[str, Any]:
                active_trace.set_outcome(stop_reason=stop_reason)
                root_span.set_attributes(
                    {
                        "stop_reason": stop_reason,
                        "tool_calls": tool_calls,
                        "sql_leak_attempts": sql_guard_retries,
                        "policy_violation_count": policy_violation_count,
                        "hitl_triggered": hitl_triggered,
                        "context_truncated": context_truncated,
                    }
                )
                if stop_reason not in {"final_answer", "waiting_for_approval"}:
                    root_span.set_status("error", error_message=stop_reason)

                # Scores determinísticos automáticos para KPIs y Quality Gates
                active_tracer.record_score(
                    run_id=run_id,
                    trace_id=active_trace.trace_id,
                    name="task_completed",
                    value_numeric=1.0 if stop_reason == "final_answer" else 0.0,
                    value_label=stop_reason,
                    source="runtime_rule",
                )
                active_tracer.record_score(
                    run_id=run_id,
                    trace_id=active_trace.trace_id,
                    name="policy_violation",
                    value_numeric=float(policy_violation_count),
                    value_label="violation" if policy_violation_count > 0 else "clean",
                    source="runtime_rule",
                )
                active_tracer.record_score(
                    run_id=run_id,
                    trace_id=active_trace.trace_id,
                    name="sql_leak_attempts",
                    value_numeric=float(sql_guard_retries),
                    source="runtime_rule",
                )
                active_tracer.record_score(
                    run_id=run_id,
                    trace_id=active_trace.trace_id,
                    name="hitl_triggered",
                    value_numeric=1.0 if hitl_triggered else 0.0,
                    source="runtime_rule",
                )
                active_tracer.record_score(
                    run_id=run_id,
                    trace_id=active_trace.trace_id,
                    name="context_truncated",
                    value_numeric=1.0 if context_truncated else 0.0,
                    source="runtime_rule",
                )

                return {
                    "run_id": run_id,
                    "trace_id": active_trace.trace_id,
                    "answer": answer,
                    "user_message": resolved_user_message,
                    "trace": trace,
                    "observations": observations,
                    "stop_reason": stop_reason,
                }

            # Si la sesión tiene una aprobación HITL pendiente, obligar a resolverla primero
            if pending_run is not None and context is not None and policy is not None:
                console.print(
                    Panel(
                        f"[bold yellow]Tenés una acción HITL pendiente de una sesión anterior[/bold yellow]\n"
                        f"Run ID: [bold]{pending_run.run_id}[/bold] | Estado: [bold]{pending_run.status}[/bold]\n"
                        f"Consulta original: [italic]{pending_run.user_message}[/italic]",
                        title="[bold red]Sesión Retomada — Acción Requerida[/bold red]",
                        border_style="yellow",
                    )
                )
                with active_tracer.start_span(
                    "hitl.resume_gate",
                    span_type="hitl",
                    attributes={"hitl_run_id": pending_run.run_id},
                ) as resume_span:
                    pending_run, resolved_result, paused_seconds = _resolve_hitl_gate(
                        pending_run,
                        context=context,
                        registry=registry,
                        policy=policy,
                        allowed_kinds=allowed_kinds,
                        checkpoint_store=store,
                        human_decision_fn=human_decision_fn,
                        hitl_approved_timeout_s=hitl_approved_timeout_s,
                        functional_run_id=run_id,
                    )
                    started += paused_seconds
                    active_trace.add_human_wait(paused_seconds)
                    resume_span.set_attributes(
                        {
                            "human_wait_ms": round(paused_seconds * 1000.0, 2),
                            "final_status": pending_run.status,
                        }
                    )

                if resolved_result is None:
                    context.pending_hitl_run = pending_run
                    return _finish("", "waiting_for_approval")

                if resolved_result.metadata.get("error_type") in POLICY_ERROR_TYPES:
                    policy_violation_count += 1

                context.pending_hitl_run = None
                if pending_run.pending_action is not None:
                    resolved_result.metadata.setdefault("name", pending_run.pending_action.tool_name)
                    resolved_result.metadata.setdefault("arguments", pending_run.pending_action.args)

                raw_model_content = pending_run.context_capsule.get("model_content")
                restored_model_content = None
                if isinstance(raw_model_content, dict):
                    try:
                        from google.genai import types as genai_types

                        restored_model_content = genai_types.Content.model_validate(raw_model_content)
                    except Exception:
                        restored_model_content = raw_model_content

                if restored_model_content is not None:
                    resolved_result.metadata["model_content"] = restored_model_content
                    observations.append(resolved_result)
                else:
                    tool_label = resolved_result.metadata.get("name", "execute_query_tool")
                    resolved_user_message = (
                        f"{resolved_user_message}\n\n"
                        f"[Observación de herramienta ejecutada tras aprobación HITL ({tool_label})]:\n"
                        f"{resolved_result.content}"
                    )

                tool_calls += 1
                trace.append({
                    "run_id": run_id,
                    "trace_id": active_trace.trace_id,
                    "step": 0,
                    "event": "hitl_resumed_observation",
                    "tool": resolved_result.metadata.get("name"),
                    "observation": sanitize_for_trace(resolved_result.model_dump()),
                })

            available_tools = registry.function_declarations(
                context=context,
                policy=policy,
            )

            for step in range(1, max_steps + 1):
                log_agent_event("step", step=step)

                if time.perf_counter() - started > max_seconds:
                    log_agent_event("warn", message="Se alcanzó el límite de tiempo.")
                    return _finish("Se alcanzó el límite de tiempo.", "timeout")

                with active_tracer.start_span(
                    f"step.{step}",
                    span_type="step",
                    attributes={"step": step},
                ):
                    with active_tracer.start_span(
                        "context.prepare",
                        span_type="context",
                        attributes={"step": step},
                    ) as ctx_span:
                        prepared = prepare_agent_input(
                            system_prompt=system_prompt,
                            user_message=resolved_user_message,
                            available_tools=available_tools,
                            observations=observations,
                            conversation=conv,
                            token_counter=token_counter,
                            total_budget_tokens=total_budget_tokens,
                            reserve_output_tokens=reserve_output_tokens,
                            keep_last_messages=keep_last_messages,
                        )
                        budget = prepared["budget_report"]
                        dropped_msgs = int(budget.get("history_dropped_messages", 0))
                        truncated_obs = list(budget.get("observations_truncated", []))
                        if dropped_msgs > 0 or bool(truncated_obs):
                            context_truncated = True

                        used_tokens = int(budget.get("used_input_tokens", 0))
                        input_budget = int(budget.get("input_budget_tokens", 1)) or 1
                        utilization_pct = round((used_tokens / input_budget) * 100.0, 2)

                        ctx_attrs: dict[str, Any] = {
                            "step": step,
                            "within_budget": used_tokens <= input_budget,
                            "utilization_pct": utilization_pct,
                            "used_input_tokens": used_tokens,
                            "input_budget_tokens": input_budget,
                            "total_budget_tokens": total_budget_tokens,
                            "reserve_output_tokens": reserve_output_tokens,
                            "fixed_tokens": budget.get("fixed_tokens"),
                            "observations_tokens": budget.get("observations_tokens"),
                            "history_tokens": budget.get("history_tokens"),
                            "history_messages_kept": len(prepared["history"]),
                            "history_dropped_messages": dropped_msgs,
                            "observations_count": len(prepared["observations"]),
                            "available_tools_count": len(prepared["available_tools"] or []),
                            "observations_truncated_count": len(truncated_obs),
                            "observations_truncated": sanitize_payload(
                                truncated_obs,
                                capture_content=active_tracer.capture_content,
                            ),
                            "budget_report": sanitize_payload(
                                budget,
                                capture_content=active_tracer.capture_content,
                            ),
                        }

                        if active_tracer.capture_content:
                            ctx_attrs["effective_context_snapshot"] = {
                                "user_message_preview": sanitize_payload(
                                    prepared["user_message"][:600],
                                    capture_content=True,
                                ),
                                "history_sent": [
                                    {
                                        "index": idx,
                                        "role": msg.get("role"),
                                        "chars": len(str(msg.get("content", ""))),
                                        "preview": sanitize_payload(
                                            str(msg.get("content", ""))[:300],
                                            capture_content=True,
                                        ),
                                    }
                                    for idx, msg in enumerate(prepared["history"])
                                ],
                                "observations_sent": [
                                    {
                                        "index": idx,
                                        "tool": (obs.metadata or {}).get("name"),
                                        "ok": obs.ok,
                                        "chars": len(obs.content or ""),
                                        "preview": sanitize_payload(
                                            (obs.content or "")[:300],
                                            capture_content=True,
                                        ),
                                    }
                                    for idx, obs in enumerate(prepared["observations"])
                                ],
                            }

                        ctx_span.set_attributes(ctx_attrs)

                    trace.append({
                        "run_id": run_id,
                        "trace_id": active_trace.trace_id,
                        "step": step,
                        "event": "context_budget",
                        "budget": prepared["budget_report"],
                    })

                    with active_tracer.start_span(
                        "llm.decide",
                        span_type="llm_generation",
                        attributes={"step": step},
                    ) as llm_span:
                        decision = decide_next(
                            client=client,
                            system_prompt=prepared["system_prompt"],
                            user_message=prepared["user_message"],
                            available_tools=prepared["available_tools"],
                            observations=prepared["observations"],
                            history=prepared["history"],
                        )
                        gen = decision.generation_meta or {}
                        llm_span.set_llm_usage(
                            provider=gen.get("provider"),
                            model_name=gen.get("model"),
                            input_tokens=gen.get("input_tokens"),
                            output_tokens=gen.get("output_tokens"),
                        )
                        llm_attrs: dict[str, Any] = {
                            "action": decision.action,
                            "tool_name": decision.tool_name,
                            "provider_latency_ms": gen.get("latency_ms"),
                        }
                        if decision.action == "tool":
                            llm_attrs["proposed_arguments"] = sanitize_payload(
                                decision.arguments,
                                capture_content=active_tracer.capture_content,
                            )
                            if decision.tool_name == "execute_query_tool":
                                llm_attrs["sql_query"] = decision.arguments.get("query", "")
                        else:
                            llm_attrs["final_answer_preview"] = sanitize_payload(
                                (decision.final_answer or "")[:500],
                                capture_content=active_tracer.capture_content,
                            )
                        llm_span.set_attributes(llm_attrs)

                    trace.append({
                        "run_id": run_id,
                        "trace_id": active_trace.trace_id,
                        "step": step,
                        "event": "decision",
                        "decision": sanitize_for_trace(decision.model_dump()),
                    })

                    if decision.action == "final":
                        final_text = decision.final_answer or ""

                        if _contains_sql_leak(final_text):
                            sql_guard_retries += 1
                            with active_tracer.start_span(
                                "guardrail.sql_leak",
                                span_type="guardrail",
                                attributes={
                                    "step": step,
                                    "retry_attempt": sql_guard_retries,
                                    "action_taken": "retry" if sql_guard_retries <= 2 else "redact",
                                },
                            ):
                                _record_audit(
                                    context,
                                    run_id=run_id,
                                    trace_id=active_trace.trace_id,
                                    actor="system_sql_guardrail",
                                    event_type="sql_leak_blocked",
                                    decision="blocked",
                                    risk_level="medium",
                                    outcome="blocked",
                                    details={
                                        "step": step,
                                        "retry_attempt": sql_guard_retries,
                                    },
                                )

                            if sql_guard_retries <= 2:
                                resolved_user_message = (
                                    f"{resolved_user_message}\n\n"
                                    "[INSTRUCCIÓN DEL SISTEMA]: Tu respuesta anterior incluyó código o consultas SQL. "
                                    "Está estrictamente prohibido mostrar consultas SQL o bloques ```sql``` al usuario. "
                                    "Reescribí la respuesta presentando únicamente los resultados, métricas, hallazgos "
                                    "y rutas de artefactos generados en lenguaje de negocio."
                                )
                                continue

                            final_text = re.sub(
                                r"```sql[\s\S]*?```",
                                "[Consulta SQL omitida por política de seguridad]",
                                final_text,
                                flags=re.IGNORECASE,
                            )

                        with active_tracer.start_span(
                            "agent.final_answer",
                            span_type="final_answer",
                            attributes={
                                "step": step,
                                "answer_chars": len(final_text),
                                "tool_calls_total": tool_calls,
                                "sql_leak_retries": sql_guard_retries,
                                "final_answer": sanitize_payload(
                                    final_text,
                                    capture_content=active_tracer.capture_content,
                                ),
                            },
                        ):
                            log_agent_event("final", message=final_text)

                        return _finish(final_text, "final_answer")

                    if max_tool_calls is not None and tool_calls >= max_tool_calls:
                        log_agent_event("warn", message="Se alcanzó el presupuesto de Tool Calls.")
                        return _finish("Se alcanzó el presupuesto de Tool Calls.", "budget")

                    if not decision.tool_name:
                        log_agent_event("warn", message="Decisión inválida: falta tool_name.")
                        return _finish("Decisión inválida: falta tool_name.", "unrecoverable_error")

                    log_agent_event(
                        "tool_call",
                        tool_name=decision.tool_name,
                        arguments=decision.arguments,
                    )

                    call = ToolCall(
                        tool_name=decision.tool_name,
                        arguments=decision.arguments,
                    )

                    tool_span_name, tool_span_type = _classify_tool_span(decision.tool_name)
                    tool_attrs: dict[str, Any] = {
                        "step": step,
                        "tool_name": decision.tool_name,
                        "tool_category": tool_span_type,
                        "arguments": sanitize_payload(
                            decision.arguments,
                            capture_content=active_tracer.capture_content,
                        ),
                    }
                    if decision.tool_name == "execute_query_tool":
                        tool_attrs["sql_query"] = decision.arguments.get("query", "")

                    with active_tracer.start_span(
                        tool_span_name,
                        span_type=tool_span_type,  # type: ignore[arg-type]
                        attributes=tool_attrs,
                    ) as tool_span:
                        try:
                            result = registry.run(
                                call,
                                allowed_kinds=allowed_kinds,
                                context=context,
                                policy=policy,
                            )
                        except HitlRequiredError as hitl_exc:
                            if context is None or policy is None:
                                raise

                            hitl_triggered = True
                            tool_span.set_attributes(
                                {
                                    "hitl_required": True,
                                    "hitl_risk_level": hitl_exc.risk_level,
                                    "hitl_reason": hitl_exc.reason,
                                }
                            )

                            serialized_content = (
                                decision.model_content.model_dump(mode="json")
                                if hasattr(decision.model_content, "model_dump")
                                else (
                                    decision.model_content
                                    if isinstance(decision.model_content, dict)
                                    else None
                                )
                            )
                            hitl_run_id = f"{run_id}-s{step}-{uuid.uuid4().hex[:6]}"
                            with active_tracer.start_span(
                                "hitl.prepare_proposal",
                                span_type="hitl",
                                attributes={
                                    "hitl_run_id": hitl_run_id,
                                    "risk_level": hitl_exc.risk_level,
                                    "arguments": sanitize_payload(
                                        decision.arguments,
                                        capture_content=active_tracer.capture_content,
                                    ),
                                    "sql_query": decision.arguments.get("query", ""),
                                },
                            ):
                                run_state = AgentRunState(
                                    run_id=hitl_run_id,
                                    thread_id=context.session_id,
                                    user_message=resolved_user_message,
                                    context_capsule={
                                        "functional_run_id": run_id,
                                        "user_id": context.user_id,
                                        "role": str(context.role),
                                        "project_id": context.project_id,
                                        "model_content": serialized_content,
                                    },
                                )
                                prepare_action(
                                    run_state,
                                    tool_name=decision.tool_name,
                                    args=decision.arguments,
                                    rationale=hitl_exc.reason,
                                    evidence_used=hitl_exc.evidence,
                                    risk_level=hitl_exc.risk_level,
                                )
                                run_state = store.save(run_state)
                                assert run_state.pending_action is not None
                                _record_audit(
                                    context,
                                    run_id=run_id,
                                    trace_id=active_trace.trace_id,
                                    actor="system_hitl_gate",
                                    event_type="hitl_approval_requested",
                                    tool_name=decision.tool_name,
                                    action_id=run_state.pending_action.action_id,
                                    action_version=run_state.pending_action.version,
                                    args_hash=run_state.pending_action.args_hash,
                                    idempotency_key=run_state.pending_action.idempotency_key,
                                    decision="proposed",
                                    risk_level=run_state.pending_action.risk_level,
                                    outcome="pending",
                                    details={
                                        "hitl_run_id": hitl_run_id,
                                        "rationale": hitl_exc.reason,
                                        "evidence": hitl_exc.evidence,
                                        "arguments": decision.arguments,
                                        "sql_query": decision.arguments.get("query", ""),
                                    },
                                )

                            run_state, resolved_result, paused_seconds = _resolve_hitl_gate(
                                run_state,
                                context=context,
                                registry=registry,
                                policy=policy,
                                allowed_kinds=allowed_kinds,
                                checkpoint_store=store,
                                human_decision_fn=human_decision_fn,
                                hitl_approved_timeout_s=hitl_approved_timeout_s,
                                functional_run_id=run_id,
                            )
                            started += paused_seconds
                            active_trace.add_human_wait(paused_seconds)

                            if resolved_result is None:
                                context.pending_hitl_run = run_state
                                tool_span.set_attribute("hitl_deferred", True)
                                return _finish("", "waiting_for_approval")

                            result = resolved_result

                        if result.metadata is None:
                            result.metadata = {}

                        if result.metadata.get("error_type") in POLICY_ERROR_TYPES:
                            policy_violation_count += 1

                        tool_span.set_attributes(
                            summarize_tool_output_for_trace(
                                decision.tool_name,
                                ok=result.ok,
                                metadata=result.metadata,
                                content=result.content,
                                capture_content=active_tracer.capture_content,
                            )
                        )
                        if not result.ok:
                            tool_span.set_status(
                                "error",
                                error_message=str(result.metadata.get("error_type", "tool_error")),
                            )

                    result.metadata.setdefault("name", decision.tool_name)
                    result.metadata.setdefault("arguments", decision.arguments)
                    result.metadata["model_content"] = decision.model_content

                    tool_calls += 1
                    observations.append(result)

                    log_agent_event(
                        "tool_result",
                        tool_name=decision.tool_name,
                        result=result,
                    )
                    trace.append({
                        "run_id": run_id,
                        "trace_id": active_trace.trace_id,
                        "step": step,
                        "event": "observation",
                        "tool": decision.tool_name,
                        "arguments": sanitize_for_trace(decision.arguments),
                        "observation": sanitize_for_trace(result.model_dump()),
                    })

            log_agent_event("warn", message="Se alcanzó el máximo de pasos.")
            return _finish("Se alcanzó el máximo de pasos.", "max_steps")


def render_budget_trace(trace: list[dict[str, Any]]) -> None:
    budget_events = [
        ev for ev in trace
        if ev.get("event") == "context_budget"
    ]
    if not budget_events:
        return

    table = Table(
        title="Presupuesto de Contexto por Paso",
        title_style="bold magenta",
        header_style="bold cyan",
        border_style="dim",
    )
    table.add_column("Step", justify="right")
    table.add_column("Uso", justify="right")
    table.add_column("Fixed", justify="right")
    table.add_column("Obs", justify="right")
    table.add_column("Hist", justify="right")
    table.add_column("Recortes", justify="left")

    cut_details: list[str] = []

    for ev in budget_events:
        b = ev["budget"]
        pct = (b["used_input_tokens"] / b["input_budget_tokens"]) * 100
        color = "green" if pct < 75 else ("yellow" if pct < 95 else "red")

        cuts: list[str] = []
        if b["history_dropped_messages"]:
            cuts.append(f"hist -{b['history_dropped_messages']} msgs")
            cut_details.append(
                f"[bold yellow]Step {ev['step']} | History:[/bold yellow] "
                f"se descartaron los {b['history_dropped_messages']} mensajes más viejos "
                f"(restan {b['history_tokens']} tok en history)."
            )

        for t in b["observations_truncated"]:
            cuts.append(f"{t['tool']} ({t['before_tokens']}→{t['after_tokens']})")
            preview = t.get("preview", "").replace("\n", " ")
            cut_details.append(
                f"[bold red]Step {ev['step']} | Obs [{t['index']}] {t['tool']}[/bold red] "
                f"({t['before_tokens']} → {t['after_tokens']} tok)\n"
                f"  [dim]Quedó:[/dim] {preview!r}"
            )

        table.add_row(
            str(ev["step"]),
            f"[{color}]{b['used_input_tokens']}/{b['input_budget_tokens']} ({pct:.1f}%)[/{color}]",
            str(b["fixed_tokens"]),
            str(b["observations_tokens"]),
            str(b["history_tokens"]),
            ", ".join(cuts) if cuts else "[dim]ninguno[/dim]",
        )

    console.print()
    console.print(table)

    if cut_details:
        console.print(
            Panel(
                "\n\n".join(cut_details),
                title="[bold red]Detalle de Recortes[/bold red]",
                border_style="red",
            )
        )


def run_chat_session(
    client: LLMProvider,
    system_prompt: str | None,
    registry: ToolRegistry,
    policy: ToolPolicy,
    *,
    user_id: str = "support-agent-demo",
    role: str = "support_agent",
    skill_loaders: list[SkillLoader] | None = None,
    project_id: str = "northwind",
    session_id: str | None = None,
    checkpoint_store: JsonCheckpointStore | None = None,
    max_report_blocks: int | None = None,
    max_steps: int = 20,
    max_seconds: float = 100000.0,
    max_tool_calls: int = 10,
    keep_last_messages: int = 10,
    total_budget_tokens: int = 16000,
    reserve_output_tokens: int = 1500,
    hitl_approved_timeout_s: float = 30.0,
) -> None:
    """Inicia o retoma una sesión, resuelve HITL pendientes por defecto y corre el chat."""
    with agent_session(
        user_id=user_id,
        role=role,
        skill_loaders=skill_loaders,
        project_id=project_id,
        session_id=session_id,
        checkpoint_store=checkpoint_store,
        max_report_blocks=max_report_blocks,
        system_prompt=system_prompt,
    ) as context:
        conv = context.conversation

        console.print(
            Panel.fit(
                f"[bold cyan]Chat Northwind Analyst[/bold cyan]\n"
                f"Sesión: [bold]{context.session_id}[/bold]\n"
                f"Escribí [bold]salir[/bold] para terminar.",
                border_style="cyan",
            )
        )

        # Resolución automática al iniciar/retomar sesión si quedó un HITL pendiente
        if context.pending_hitl_run is not None:
            resumed_run = run_basic_agent(
                client,
                system_prompt=system_prompt,
                user_message=None,
                registry=registry,
                decide_next=decide_next,
                token_counter=client.count_tokens,
                max_steps=max_steps,
                max_seconds=max_seconds,
                context=context,
                policy=policy,
                max_tool_calls=max_tool_calls,
                keep_last_messages=keep_last_messages,
                total_budget_tokens=total_budget_tokens,
                reserve_output_tokens=reserve_output_tokens,
                hitl_approved_timeout_s=hitl_approved_timeout_s,
            )
            if (
                conv is not None
                and resumed_run["stop_reason"] == "final_answer"
                and resumed_run["answer"].strip()
            ):
                conv.add("user", resumed_run["user_message"])
                conv.add("assistant", resumed_run["answer"])
                if len(conv.messages) > keep_last_messages:
                    conv.compact(keep_last=keep_last_messages)
            if resumed_run["stop_reason"] not in {"final_answer", "waiting_for_approval"}:
                console.print(f"[yellow]Stop reason:[/yellow] {resumed_run['stop_reason']}")
            console.print(
                f"[dim]Observabilidad | run_id={resumed_run['run_id']} | trace_id={resumed_run['trace_id']}[/dim]"
            )
            render_budget_trace(resumed_run["trace"])

            if resumed_run["stop_reason"] == "waiting_for_approval":
                console.print("[dim]Sesión cerrada con aprobación aún pendiente.[/dim]")
                return

        turn = 0
        while True:
            try:
                user_input = console.input("\n[bold blue]Vos > [/bold blue]").strip()
            except (KeyboardInterrupt, EOFError):
                console.print("\n[dim]Sesión finalizada.[/dim]")
                break

            if not user_input:
                continue

            if user_input.lower() in EXIT_COMMANDS:
                console.print("[dim]Cerrando sesión... ¡Hasta luego![/dim]")
                break

            turn += 1
            console.print(f"[dim]Turno {turn}[/dim]")

            agent_run = run_basic_agent(
                client,
                system_prompt=system_prompt,
                user_message=user_input,
                registry=registry,
                decide_next=decide_next,
                token_counter=client.count_tokens,
                max_steps=max_steps,
                max_seconds=max_seconds,
                context=context,
                policy=policy,
                max_tool_calls=max_tool_calls,
                keep_last_messages=keep_last_messages,
                total_budget_tokens=total_budget_tokens,
                reserve_output_tokens=reserve_output_tokens,
                hitl_approved_timeout_s=hitl_approved_timeout_s,
            )

            if (
                conv is not None
                and agent_run["stop_reason"] == "final_answer"
                and agent_run["answer"].strip()
            ):
                conv.add("user", user_input)
                conv.add("assistant", agent_run["answer"])
                if len(conv.messages) > keep_last_messages:
                    conv.compact(keep_last=keep_last_messages)
            if agent_run["stop_reason"] not in {"final_answer", "waiting_for_approval"}:
                console.print(f"[yellow]Stop reason:[/yellow] {agent_run['stop_reason']}")
            console.print(
                f"[dim]Observabilidad | run_id={agent_run['run_id']} | trace_id={agent_run['trace_id']}[/dim]"
            )
            render_budget_trace(agent_run["trace"])

            if agent_run["stop_reason"] == "waiting_for_approval":
                console.print(
                    "[dim]Sesión pausada en espera de aprobación. Reconectate con el mismo session_id para continuar.[/dim]"
                )
                break


def _fetch_known_sessions(limit: int = 10) -> list[str]:
    """Obtiene los últimos session_id guardados en PostgreSQL para ofrecerlos al iniciar."""
    pool = None
    try:
        pool = create_db_pool(read_only=False)
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id
                    FROM agent_memory.conversations
                    ORDER BY updated_at DESC
                    LIMIT %s;
                    """,
                    (limit,),
                )
                return [row[0] for row in cur.fetchall()]
    except Exception:
        return []
    finally:
        if pool is not None:
            pool.close()


if __name__ == "__main__":
    SKILL_DIR = Path(__file__).parent / "skills"
    system_prompt_content = agent_skills_system_prompt()
    northwind_dw_analytics = SkillLoader(SKILL_DIR)
    client = build_provider(settings)

    registry = ToolRegistry()

    # Parámetros configurables que disparan HITL (tiempo plan, filas plan y timeout en vivo)
    policy = ToolPolicy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=2000.0,
        hitl_max_estimated_rows=500,
        hitl_max_execution_timeout_s=5.0,
        cost_to_ms_factor=0.2,
    )

    registry.register(
        Tool(
            name="execute_query_tool",
            description=(
                "Ejecuta consultas SQL SELECT y guarda el resultado en memoria. "
                "Devuelve los datos completos si son pocas filas (<= 24) o un 'dataset_id' en modo 'metadata_only' si el volumen es mayor. "
                "Usala cuando necesites obtener y procesar datos de Northwind."
            ),
            kind="read",
            fn=execute_query_tool,
            args_model=QuerySchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="summarize_dataframe_tool",
            description=(
                "Inspecciona un dataset en memoria. Permite ver estadísticas globales (describe), "
                "ordenar por una columna (sort_by) y extraer un rango específico de filas (slice_start y slice_end). "
                "Usala cuando 'execute_query_tool' no devuelva los datos completos."
            ),
            kind="read",
            fn=summarize_dataframe_tool,
            args_model=SummarizeSchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="create_plotly_chart_tool",
            description=(
                "Genera un gráfico interactivo a partir de un 'dataset_id' en memoria. "
                "Consulta previamente la guía de selección de gráficos de la skill para parametrizarlo correctamente. "
                "Usala cuando el cliente te pida un grafico."
            ),
            kind="local_write",
            fn=create_plotly_chart_tool,
            args_model=CreateChartSchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    registry.register(
        Tool(
            name="export_excel_tool",
            description=(
                "Exporta un dataset en memoria ('dataset_id') a un archivo Excel descargable. "
                "Usala cuando el usuario pida descargar, exportar o guardar los datos."
            ),
            kind="local_write",
            fn=export_excel_tool,
            args_model=ExportExcelSchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="generate_html_report_tool",
            description=(
                "Genera un reporte ejecutivo a partir de un título "
                "y una lista ordenada de bloques con 'type' ('parrafo', 'conclusion', 'grafico', 'tabla') y 'content' "
                "(texto, 'chart_id' o 'dataset_id'). Los bloques de tipo 'grafico' y 'tabla' requieren obligatoriamente 'description'. "
                "Usala cuando el usuario pida generar, armar o exportar un informe o reporte."
            ),
            kind="local_write",
            fn=generate_html_report_tool,
            args_model=GenerateHtmlReportSchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="load_skill_instructions_tool",
            description=(
                "Carga las instrucciones operativas y flujos de una skill a partir de su nombre exacto. "
                "Usala cuando necesites entender como realizar una tarea compleja o analisis a pedido del usuario."
            ),
            kind="read",
            fn=load_skill_instructions_tool,
            args_model=LoadSkillSchema,
            timeout_s=300000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="load_skill_reference_tool",
            description=(
                "Lee un archivo complementario de referencia o esquema técnico asociado a una skill. "
                "Usa esta tool cuando necesites instrucciones, definiciones, esquemas, recursos o informacion adicional."
            ),
            kind="read",
            fn=load_skill_reference_tool,
            args_model=LoadResourceSchema,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="recall_memory_tool",
            description=(
                "Recupera memorias activas y durables del usuario como preferencias, reglas de negocio, "
                "definiciones de KPI, correcciones o patrones de análisis. "
                "Usala cuando necesites conocer preferencias, reglas de negocio, correcciones o definiciones impartidas por el usuario."
            ),
            kind="read",
            fn=recall_memory_tool,
            args_model=RecallMemoryArgs,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="save_memory_tool",
            description=(
                "Guarda una nueva memoria durable como preferencias, reglas de negocio, "
                "definiciones de KPI o correcciones. "
                "Usala cuando necesites guardar una nueva preferencia, regla de negocio, correccion o definicion hecha por el usuario."
            ),
            kind="local_write",
            fn=save_memory_tool,
            args_model=SaveMemoryArgs,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    registry.register(
        Tool(
            name="supersede_memory_tool",
            description=(
                "Reemplaza una memoria activa existente por una nueva versión "
                "cuando el usuario corrige o actualiza una regla, KPI o preferencia. "
                "Usala cuando necesites reemplazar una preferencia, regla de negocio, correccion o definicion vieja por una nueva del usuario."
            ),
            kind="local_write",
            fn=supersede_memory_tool,
            args_model=SupersedeMemoryArgs,
            timeout_s=30000,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    known_sessions = _fetch_known_sessions()
    selected_session_id = select_session_id(known_sessions)

    run_chat_session(
        client=client,
        system_prompt=system_prompt_content,
        registry=registry,
        policy=policy,
        skill_loaders=[northwind_dw_analytics],
        session_id=selected_session_id,
        max_report_blocks=10,
    )