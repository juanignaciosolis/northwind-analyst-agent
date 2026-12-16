from __future__ import annotations

import asyncio
import copy
import inspect
import logging
import time
from typing import Any, Awaitable, Callable

from rich.console import Console
from rich.panel import Panel

from src.agent.hitl.state import (
    AgentRunState,
    JsonCheckpointStore,
    ProposedAction,
    add_event,
    apply_human_decision,
    reauthorize_current_action,
)
from src.agent.observability import (
    PostgresTracer,
    sanitize_payload,
    summarize_tool_output_for_trace,
)
from src.agent.tools import (
    ExecutionContext,
    HitlRequiredError,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
    inspect_query_plan,
    validate_readonly_select_sql,
)

logger = logging.getLogger(__name__)
console = Console()

HumanDecisionCallback = Callable[
    [ProposedAction, str],
    dict[str, Any] | None | Awaitable[dict[str, Any] | None],
]

SKILL_TOOLS = {"load_skill_instructions_tool", "load_skill_reference_tool"}
MEMORY_TOOLS = {"recall_memory_tool", "save_memory_tool", "supersede_memory_tool"}
ARTIFACT_TOOLS = {
    "create_plotly_chart_tool",
    "export_excel_tool",
    "generate_html_report_tool",
}


def classify_tool_span(tool_name: str) -> tuple[str, str]:
    """Devuelve `(span_name, span_type)` según la categoría funcional de la tool."""
    if tool_name == "execute_query_tool":
        return f"sql.{tool_name}", "sql_query"
    if tool_name in SKILL_TOOLS:
        return f"skill.{tool_name}", "skill"
    if tool_name in MEMORY_TOOLS:
        return f"memory.{tool_name}", "memory"
    if tool_name in ARTIFACT_TOOLS:
        return f"artifact.{tool_name}", "artifact"
    return f"tool.{tool_name}", "tool"


def record_audit_event(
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
    """Registra un evento inmutable en `agent_audit.audit_events` si el store está activo."""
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
    """Callback interactivo de consola (CLI) para aprobar, editar, rechazar o posponer."""
    evidence_lines = (
        "\n".join(f"  - {ev}" for ev in action.evidence_used) or "  - (sin evidencia)"
    )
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
            raw_choice = (
                console.input(
                    "[bold yellow]Decisión [approve (a) / edit (e) / reject (r) / posponer (p)]: [/bold yellow]"
                )
                .strip()
                .lower()
            )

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
                new_query = console.input(
                    "[bold cyan]Nueva consulta SQL (query): [/bold cyan]"
                ).strip()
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
                comment = console.input(
                    "[dim]Motivo del rechazo (opcional): [/dim]"
                ).strip()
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


async def resolve_hitl_gate(
    run_state: AgentRunState,
    *,
    context: ExecutionContext,
    registry: ToolRegistry,
    policy: ToolPolicy,
    allowed_kinds: Any,
    checkpoint_store: JsonCheckpointStore,
    human_decision_fn: HumanDecisionCallback,
    hitl_approved_timeout_s: float,
    functional_run_id: str | None = None,
) -> tuple[AgentRunState, ToolResult | None, float]:
    """Ejecuta de forma asíncrona el ciclo C11: Human Gate -> Policy Gate -> Ejecución."""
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
        raw_decision = human_decision_fn(current_action, context.user_id)
        decision_payload = (
            await raw_decision if inspect.isawaitable(raw_decision) else raw_decision
        )
        paused_seconds += time.perf_counter() - pause_started

        if decision_payload is None:
            record_audit_event(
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
            logger.info(
                "Aprobación HITL pospuesta (run_id=%s, v%d).",
                run_state.run_id,
                current_action.version,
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
            record_audit_event(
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
                    edited_action.rationale = (
                        f"Alerta de política SQL tras edición: {sql_error}"
                    )
                    edited_action.evidence_used = ["validate_readonly_select_sql=rejected"]
                    edited_action.risk_level = "high"
                elif context.db_pool is not None:
                    try:
                        metrics = await asyncio.to_thread(
                            inspect_query_plan,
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
                                if metrics.get("plan_rows", 0)
                                > policy.hitl_max_estimated_rows * 2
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
                        edited_action.rationale = (
                            f"Error en EXPLAIN de la consulta editada: {plan_exc}"
                        )
                        edited_action.evidence_used = ["EXPLAIN falló — volvé a editar (e)"]
                        edited_action.risk_level = "high"

            run_state = checkpoint_store.save(run_state)
        except ValueError as edit_err:
            logger.warning("Edición HITL inválida: %s", edit_err)

    # 2. Rechazo humano -> finaliza sin ejecutar
    if run_state.status == "rejected":
        logger.info("Acción HITL rechazada por el usuario (run_id=%s).", run_state.run_id)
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

    # 3. Aprobación humana -> pasa obligatoriamente por Policy Gate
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
            record_audit_event(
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
            logger.warning("Policy Gate denegó la ejecución HITL: %s", policy_error)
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

        record_audit_event(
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

    # 4. Autorizado por Policy -> ejecutar elevando solo los umbrales HITL
    approved_action = run_state.pending_action
    assert approved_action is not None

    approved_policy = copy.copy(policy)
    approved_policy.hitl_max_estimated_latency_ms = float("inf")
    approved_policy.hitl_max_estimated_rows = 10**9
    approved_policy.hitl_max_execution_timeout_s = max(
        policy.hitl_max_execution_timeout_s,
        hitl_approved_timeout_s,
    )

    _, approved_span_type = classify_tool_span(approved_action.tool_name)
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
            result = await asyncio.to_thread(
                registry.run,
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
                exec_span.set_status(
                    "error",
                    error_message=str(result.metadata.get("error_type", "tool_error")),
                )

            record_audit_event(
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
            record_audit_event(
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