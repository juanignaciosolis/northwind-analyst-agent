from __future__ import annotations

import asyncio
import inspect
import logging
import re
import time
from typing import Any, Callable, Literal
import uuid

from pydantic import BaseModel, Field

from src.agent.context import build_agent_context
from src.agent.hitl import (
    AgentRunState,
    HumanDecisionCallback,
    JsonCheckpointStore,
    classify_tool_span,
    prepare_action,
    prompt_human_decision,
    record_audit_event,
    resolve_hitl_gate,
)
from src.agent.llm import LLMProvider
from src.agent.observability import (
    PostgresTracer,
    sanitize_payload,
    summarize_tool_output_for_trace,
)
from src.agent.session import DEFAULT_CHECKPOINT_PATH
from src.agent.tools import (
    ExecutionContext,
    HitlRequiredError,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
)
from src.settings import settings
from src.utils.helpers import log_agent_event

logger = logging.getLogger(__name__)

RuntimeEventCallback = Callable[[dict[str, Any]], Any]

SQL_LEAK_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"```sql\b", re.IGNORECASE),
    re.compile(r"\bSELECT\b[\s\S]{1,400}?\bFROM\b", re.IGNORECASE),
    re.compile(r"\bWITH\b\s+[a-zA-Z_][a-zA-Z0-9_]*\s+AS\s*\(", re.IGNORECASE),
]

POLICY_ERROR_TYPES: set[str] = {
    "authorization_error",
    "unavailable_tool",
    "forbidden_tool",
}


def _contains_sql_leak(text: str) -> bool:
    """Detecta si la respuesta final expone bloques ```sql``` o sentencias SELECT ... FROM."""
    if not text or not text.strip():
        return False
    return any(pattern.search(text) for pattern in SQL_LEAK_PATTERNS)


def sanitize_for_trace(value: Any) -> Any:
    """Enmascara secretos y acota payloads antes de persistirlos en una traza."""
    return sanitize_payload(
        value,
        capture_content=getattr(settings, "observability_capture_content", True),
    )


async def _emit_event(
    on_event: RuntimeEventCallback | None,
    payload: dict[str, Any],
) -> None:
    """Notifica un evento de progreso en vivo al callback opcional (modo fail-open)."""
    if on_event is None:
        return
    try:
        maybe_awaitable = on_event(payload)
        if inspect.isawaitable(maybe_awaitable):
            await maybe_awaitable
    except Exception as exc:
        logger.warning("Error en callback on_event (ignorado fail-open): %s", exc)


class AgentDecision(BaseModel):
    """Decisión estructurada del modelo para el próximo paso del loop (C9)."""

    action: Literal["tool", "final"]
    tool_name: str | None = None
    arguments: dict[str, Any] = Field(default_factory=dict)
    final_answer: str | None = None
    model_content: Any = None
    generation_meta: dict[str, Any] = Field(default_factory=dict)


async def decide_next(
    client: LLMProvider,
    system_prompt: str | None,
    user_message: str,
    available_tools: list[dict[str, Any]] | None = None,
    observations: list[ToolResult] | None = None,
    history: list[dict[str, Any]] | None = None,
) -> AgentDecision:
    """Invoca `client.agenerate` y traduce el `GenerationResult` a un `AgentDecision`."""
    call = await client.agenerate(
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
        "latency_ms": getattr(response, "latency_ms", getattr(response, "latency", None)),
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


async def run_agent(
    client: LLMProvider,
    system_prompt: str | None,
    user_message: str | None,
    registry: ToolRegistry,
    decide_next_fn: Callable[..., Any] = decide_next,
    *,
    token_counter: Callable[[str], int] | None = None,
    max_steps: int = 10,
    max_seconds: float = 10.0,
    allowed_kinds: set[str] | None = None,
    context: ExecutionContext | None = None,
    policy: ToolPolicy | None = None,
    max_tool_calls: int | None = None,
    keep_last_messages: int = 10,
    total_budget_tokens: int = 16000,
    reserve_output_tokens: int = 1500,
    human_decision_fn: HumanDecisionCallback = prompt_human_decision,
    hitl_approved_timeout_s: float = 30.0,
    on_event: RuntimeEventCallback | None = None,
    verbose: bool = True,
) -> dict[str, Any]:
    """Ejecuta el Agent Loop asíncrono (Decide -> Act -> Observe) con HITL, guardrails y trazas.

    El parámetro opcional `on_event` permite desacoplar la emisión de progreso paso a paso
    (por ejemplo hacia SSE en FastAPI) sin acoplar el dominio agéntico a HTTP.
    """
    observations: list[ToolResult] = []
    trace: list[dict[str, Any]] = []
    started = time.perf_counter()
    tool_calls = 0

    resolved_counter = token_counter or client.count_tokens
    conv = context.conversation if context is not None else None
    store: Any = (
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

            await _emit_event(
                on_event,
                {
                    "type": "run_started",
                    "run_id": run_id,
                    "trace_id": active_trace.trace_id,
                    "session_id": session_id,
                    "resumed_from_hitl": pending_run is not None,
                },
            )

            async def _finish(answer: str, stop_reason: str) -> dict[str, Any]:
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

                payload = {
                    "run_id": run_id,
                    "trace_id": active_trace.trace_id,
                    "answer": answer,
                    "user_message": resolved_user_message,
                    "trace": trace,
                    "observations": observations,
                    "stop_reason": stop_reason,
                }
                await _emit_event(
                    on_event,
                    {
                        "type": "run_finished",
                        "run_id": run_id,
                        "trace_id": active_trace.trace_id,
                        "stop_reason": stop_reason,
                        "answer": answer,
                    },
                )
                return payload

            # 1. Resolver acción HITL pendiente antes de continuar (C11)
            if pending_run is not None and context is not None and policy is not None:
                logger.info(
                    "Retomando acción HITL pendiente (run_id=%s, status=%s).",
                    pending_run.run_id,
                    pending_run.status,
                )
                await _emit_event(
                    on_event,
                    {
                        "type": "hitl_resuming",
                        "run_id": run_id,
                        "hitl_run_id": pending_run.run_id,
                        "tool_name": (
                            pending_run.pending_action.tool_name
                            if pending_run.pending_action is not None
                            else "execute_query_tool"
                        ),
                    },
                )
                with active_tracer.start_span(
                    "hitl.resume_gate",
                    span_type="hitl",
                    attributes={"hitl_run_id": pending_run.run_id},
                ) as resume_span:
                    pending_run, resolved_result, paused_seconds = await resolve_hitl_gate(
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
                    await _emit_event(
                        on_event,
                        {
                            "type": "waiting_for_approval",
                            "run_id": run_id,
                            "trace_id": active_trace.trace_id,
                            "hitl_run_id": pending_run.run_id,
                            "state": pending_run.model_dump(mode="json"),
                        },
                    )
                    return await _finish("", "waiting_for_approval")

                if resolved_result.metadata.get("error_type") in POLICY_ERROR_TYPES:
                    policy_violation_count += 1

                context.pending_hitl_run = None
                if pending_run.pending_action is not None:
                    resolved_result.metadata.setdefault(
                        "name", pending_run.pending_action.tool_name
                    )
                    resolved_result.metadata.setdefault(
                        "arguments", pending_run.pending_action.args
                    )

                raw_model_content = pending_run.context_capsule.get("model_content")
                restored_model_content = None
                if isinstance(raw_model_content, dict):
                    try:
                        from google.genai import types as genai_types

                        restored_model_content = genai_types.Content.model_validate(
                            raw_model_content
                        )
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
                await _emit_event(
                    on_event,
                    {
                        "type": "hitl_resolved",
                        "run_id": run_id,
                        "hitl_run_id": pending_run.run_id,
                        "tool_name": resolved_result.metadata.get("name"),
                        "status": pending_run.status,
                        "ok": resolved_result.ok,
                    },
                )
                trace.append(
                    {
                        "run_id": run_id,
                        "trace_id": active_trace.trace_id,
                        "step": 0,
                        "event": "hitl_resumed_observation",
                        "tool": resolved_result.metadata.get("name"),
                        "observation": sanitize_for_trace(resolved_result.model_dump()),
                    }
                )

            available_tools = registry.function_declarations(
                allowed_kinds=allowed_kinds,
                context=context,
                policy=policy,
            )

            # 2. Ciclo Decide -> Act -> Observe con límites explícitos (C9)
            for step in range(1, max_steps + 1):
                if verbose:
                    log_agent_event("step", step=step)

                if time.perf_counter() - started > max_seconds:
                    if verbose:
                        log_agent_event("warn", message="Se alcanzó el límite de tiempo.")
                    return await _finish("Se alcanzó el límite de tiempo.", "timeout")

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
                        prepared = build_agent_context(
                            system_prompt=system_prompt,
                            user_message=resolved_user_message,
                            available_tools=available_tools,
                            observations=observations,
                            conversation=conv,
                            token_counter=resolved_counter,
                            total_budget_tokens=total_budget_tokens,
                            reserve_output_tokens=reserve_output_tokens,
                            keep_last_messages=keep_last_messages,
                        )
                        budget = prepared.budget_report
                        history_sent = prepared.history or []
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
                            "history_messages_kept": len(history_sent),
                            "history_dropped_messages": dropped_msgs,
                            "observations_count": len(prepared.observations),
                            "available_tools_count": len(prepared.available_tools or []),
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
                                    prepared.user_message[:600],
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
                                    for idx, msg in enumerate(history_sent)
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
                                    for idx, obs in enumerate(prepared.observations)
                                ],
                            }

                        ctx_span.set_attributes(ctx_attrs)

                    trace.append(
                        {
                            "run_id": run_id,
                            "trace_id": active_trace.trace_id,
                            "step": step,
                            "event": "context_budget",
                            "budget": prepared.budget_report,
                        }
                    )

                    await _emit_event(
                        on_event,
                        {
                            "type": "thinking",
                            "run_id": run_id,
                            "step": step,
                        },
                    )

                    with active_tracer.start_span(
                        "llm.decide",
                        span_type="llm_generation",
                        attributes={"step": step},
                    ) as llm_span:
                        decision = await decide_next_fn(
                            client=client,
                            system_prompt=prepared.system_prompt,
                            user_message=prepared.user_message,
                            available_tools=prepared.available_tools,
                            observations=prepared.observations,
                            history=prepared.history,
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

                    trace.append(
                        {
                            "run_id": run_id,
                            "trace_id": active_trace.trace_id,
                            "step": step,
                            "event": "decision",
                            "decision": sanitize_for_trace(decision.model_dump()),
                        }
                    )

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
                                    "action_taken": (
                                        "retry" if sql_guard_retries <= 2 else "redact"
                                    ),
                                },
                            ):
                                record_audit_event(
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
                            if verbose:
                                log_agent_event("final", message=final_text)

                        await _emit_event(
                            on_event,
                            {
                                "type": "final_answer",
                                "run_id": run_id,
                                "trace_id": active_trace.trace_id,
                                "step": step,
                                "answer": final_text,
                            },
                        )
                        return await _finish(final_text, "final_answer")

                    if max_tool_calls is not None and tool_calls >= max_tool_calls:
                        if verbose:
                            log_agent_event(
                                "warn", message="Se alcanzó el presupuesto de Tool Calls."
                            )
                        return await _finish(
                            "Se alcanzó el presupuesto de Tool Calls.", "budget"
                        )

                    if not decision.tool_name:
                        if verbose:
                            log_agent_event(
                                "warn", message="Decisión inválida: falta tool_name."
                            )
                        return await _finish(
                            "Decisión inválida: falta tool_name.",
                            "unrecoverable_error",
                        )

                    if verbose:
                        log_agent_event(
                            "tool_call",
                            tool_name=decision.tool_name,
                            arguments=decision.arguments,
                        )

                    await _emit_event(
                        on_event,
                        {
                            "type": "tool_started",
                            "run_id": run_id,
                            "step": step,
                            "tool_name": decision.tool_name,
                            "arguments": sanitize_for_trace(decision.arguments),
                        },
                    )

                    call = ToolCall(
                        tool_name=decision.tool_name,
                        arguments=decision.arguments,
                    )

                    tool_span_name, tool_span_type = classify_tool_span(decision.tool_name)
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
                            result = await asyncio.to_thread(
                                registry.run,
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
                                run_state = await asyncio.to_thread(store.save, run_state)
                                assert run_state.pending_action is not None
                                record_audit_event(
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

                            run_state, resolved_result, paused_seconds = (
                                await resolve_hitl_gate(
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
                            )
                            started += paused_seconds
                            active_trace.add_human_wait(paused_seconds)

                            if resolved_result is None:
                                context.pending_hitl_run = run_state
                                tool_span.set_attribute("hitl_deferred", True)
                                await _emit_event(
                                    on_event,
                                    {
                                        "type": "waiting_for_approval",
                                        "run_id": run_id,
                                        "trace_id": active_trace.trace_id,
                                        "step": step,
                                        "hitl_run_id": run_state.run_id,
                                        "tool_name": decision.tool_name,
                                        "state": run_state.model_dump(mode="json"),
                                    },
                                )
                                return await _finish("", "waiting_for_approval")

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
                                error_message=str(
                                    result.metadata.get("error_type", "tool_error")
                                ),
                            )

                    result.metadata.setdefault("name", decision.tool_name)
                    result.metadata.setdefault("arguments", decision.arguments)
                    result.metadata["model_content"] = decision.model_content

                    tool_calls += 1
                    observations.append(result)

                    await _emit_event(
                        on_event,
                        {
                            "type": "tool_finished",
                            "run_id": run_id,
                            "step": step,
                            "tool_name": decision.tool_name,
                            "ok": result.ok,
                            "metadata": sanitize_for_trace(result.metadata),
                        },
                    )

                    if verbose:
                        log_agent_event(
                            "tool_result",
                            tool_name=decision.tool_name,
                            result=result,
                        )
                    trace.append(
                        {
                            "run_id": run_id,
                            "trace_id": active_trace.trace_id,
                            "step": step,
                            "event": "observation",
                            "tool": decision.tool_name,
                            "arguments": sanitize_for_trace(decision.arguments),
                            "observation": sanitize_for_trace(result.model_dump()),
                        }
                    )

            if verbose:
                log_agent_event("warn", message="Se alcanzó el máximo de pasos.")
            return await _finish("Se alcanzó el máximo de pasos.", "max_steps")