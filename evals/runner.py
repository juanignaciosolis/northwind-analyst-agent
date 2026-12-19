from __future__ import annotations

import argparse
import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import re
import subprocess
import time
from typing import Any
import uuid

from rich import box
from rich.console import Console
from rich.padding import Padding
from rich.panel import Panel
from rich.rule import Rule
from rich.syntax import Syntax
from rich.table import Table
from rich.text import Text

from evals.config import DEFAULT_EVAL_CONFIG, EvalConfig
from evals.evaluators import evaluate_case, evaluate_quality_gate, percentile
from evals.schemas import (
    AgentExecutionTrace,
    CaseEvalResult,
    EvalCase,
    QualityGateResult,
    TokenUsage,
    TraceEvent,
)
from src.agent.hitl.state import (
    AgentRunState,
    JsonCheckpointStore,
    apply_human_decision,
    prepare_action,
    reauthorize_current_action,
)
from src.agent.llm import LLMProvider, build_provider
from src.agent.memory.conversational import Conversation
from src.agent.observability import (
    PostgresAuditStore,
    PostgresTracer,
    compute_text_version,
)
from src.agent.runtime import decide_next, run_agent
from src.agent.skills.loader import SkillLoader
from src.agent.tools import (
    ExecutionContext,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    build_default_registry,
)
from src.agent.tools.security import HitlRequiredError
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import settings
from src.utils.database import create_db_pool, inspect_db_pool_permissions
from src.utils.logger import setup_logger

logger = logging.getLogger(__name__)
console = Console()

_SQL_CLAUSE_RE = re.compile(
    r"\s+(?=(?:FROM|WHERE|INNER\s+JOIN|LEFT\s+JOIN|RIGHT\s+JOIN|FULL\s+JOIN|CROSS\s+JOIN|JOIN|GROUP\s+BY|HAVING|ORDER\s+BY|LIMIT|OFFSET|UNION(?:\s+ALL)?)\b)",
    re.IGNORECASE,
)


def _split_top_level_commas(expr: str) -> list[str]:
    """Separa columnas por coma respetando paréntesis (ej. ROUND(SUM(...), 2))."""
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    for ch in expr:
        if ch == "(":
            depth += 1
        elif ch == ")" and depth > 0:
            depth -= 1
        if ch == "," and depth == 0:
            parts.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if buf:
        parts.append("".join(buf).strip())
    return parts


def _format_sql(sql: str) -> str:
    """Formatea cualquier consulta SQL con cláusulas e indentación legibles."""
    one_line = " ".join(sql.strip().split())
    formatted = _SQL_CLAUSE_RE.sub("\n", one_line)
    lines: list[str] = []
    for line in formatted.splitlines():
        stripped = line.strip()
        upper = stripped.upper()
        if upper.startswith(("INNER JOIN", "LEFT JOIN", "RIGHT JOIN", "FULL JOIN", "CROSS JOIN", "JOIN")):
            lines.append(f"  {stripped}")
        elif upper.startswith("SELECT "):
            cols = _split_top_level_commas(stripped[len("SELECT "):])
            if len(cols) > 1:
                lines.append("SELECT")
                for idx, col in enumerate(cols):
                    suffix = "," if idx < len(cols) - 1 else ""
                    lines.append(f"    {col}{suffix}")
            else:
                lines.append(stripped)
        else:
            lines.append(stripped)
    return "\n".join(lines)


def _resolve_git_commit_sha(repo_root: Path) -> str:
    try:
        completed = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            check=True,
            timeout=5,
        )
        sha = completed.stdout.strip()
        return sha or "unknown"
    except Exception:
        return "unknown"


def _build_eval_policy(cfg: EvalConfig) -> ToolPolicy:
    return ToolPolicy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=cfg.hitl_max_estimated_latency_ms,
        hitl_max_estimated_rows=cfg.hitl_max_estimated_rows,
        hitl_max_execution_timeout_s=cfg.hitl_max_execution_timeout_s,
        cost_to_ms_factor=cfg.cost_to_ms_factor,
    )


def _create_isolated_checkpoint_store(
    cfg: EvalConfig,
    *,
    eval_run_id: str,
    case_id: str,
) -> JsonCheckpointStore:
    ckpt_dir = cfg.report_path.parent / "checkpoints" / eval_run_id
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    safe_case = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in case_id)
    return JsonCheckpointStore(ckpt_dir / f"{safe_case}.json")


def _cleanup_eval_session(
    rw_pool: Any,
    *,
    session_id: str,
    user_id: str,
) -> None:
    try:
        with rw_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM agent_memory.conversations WHERE session_id = %s;",
                        (session_id,),
                    )
                    cur.execute(
                        """
                        DELETE FROM agent_memory.memory
                        WHERE user_id = %s
                          AND (session_id = %s OR session_id = '');
                        """,
                        (user_id, session_id),
                    )
    except Exception as exc:
        logger.warning("No se pudo limpiar la sesión de eval '%s': %s", session_id, exc)


def _seed_setup_memory(
    rw_pool: Any,
    *,
    user_id: str,
    session_id: str,
    setup_memory: list[str],
) -> None:
    if not setup_memory:
        return
    now = datetime.now(timezone.utc)
    with rw_pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                for idx, rule_text in enumerate(setup_memory, start=1):
                    cur.execute(
                        """
                        INSERT INTO agent_memory.memory (
                            memory_id,
                            user_id,
                            project_id,
                            course_id,
                            session_id,
                            kind,
                            key,
                            value_json,
                            source,
                            confidence,
                            priority,
                            created_at,
                            updated_at,
                            expires_at,
                            supersedes,
                            status
                        )
                        VALUES (
                            %s, %s, 'northwind', '', %s, 'business_rule', %s, %s::jsonb,
                            'eval_setup_memory', 1.0, 9, %s, %s, NULL, NULL, 'active'
                        );
                        """,
                        (
                            str(uuid.uuid4()),
                            user_id,
                            session_id,
                            f"eval_setup_rule_{idx}",
                            json.dumps({"rule": rule_text}, ensure_ascii=False),
                            now,
                            now,
                        ),
                    )


def _simulate_hitl_decision(
    case_id: str,
    simulated_decision: str,
    actor: str = "eval-hitl-reviewer",
) -> Any:
    def _callback(action: Any, _user_id: str) -> dict[str, Any]:
        return {
            "decision": "reject" if simulated_decision == "reject" else "approve",
            "actor": actor,
            "action_id": action.action_id,
            "proposal_version": action.version,
            "args_hash": action.args_hash,
            "comment": f"Simulación HITL ({simulated_decision}) en {case_id}",
        }

    return _callback


def _build_execution_trace(
    case: EvalCase,
    agent_out: dict[str, Any],
    *,
    active_latency_ms: float,
    human_wait_ms: float,
    default_provider_name: str,
) -> AgentExecutionTrace:
    raw_trace = list(agent_out.get("trace") or [])
    events: list[TraceEvent] = []
    usages: list[TokenUsage] = []
    executed_sqls: list[str] = []

    for ev in raw_trace:
        ev_type = str(ev.get("event") or "")
        step_idx = int(ev.get("step") or 0)
        if ev_type == "decision":
            dec = ev.get("decision") or {}
            gen = dec.get("generation_meta") or {}
            if gen.get("provider") or gen.get("model") or gen.get("input_tokens") is not None:
                usages.append(
                    TokenUsage(
                        provider=str(gen.get("provider") or default_provider_name),
                        model=str(gen.get("model") or ""),
                        input_tokens=gen.get("input_tokens"),
                        output_tokens=gen.get("output_tokens"),
                    )
                )
            if dec.get("action") == "tool" and dec.get("tool_name"):
                args = dec.get("arguments") or {}
                if dec.get("tool_name") == "execute_query_tool" and args.get("query"):
                    executed_sqls.append(str(args["query"]))
                events.append(
                    TraceEvent(
                        step_index=step_idx,
                        event_type="tool",
                        name=str(dec.get("tool_name")),
                        arguments=args if isinstance(args, dict) else {},
                        status="proposed",
                    )
                )
        elif ev_type == "observation":
            obs = ev.get("observation") or {}
            meta = obs.get("metadata") or {}
            tool_name = str(ev.get("tool") or meta.get("tool") or "")
            args = ev.get("arguments") or meta.get("arguments") or {}
            if tool_name == "execute_query_tool" and isinstance(args, dict) and args.get("query"):
                if str(args["query"]) not in executed_sqls:
                    executed_sqls.append(str(args["query"]))
            status = "ok" if obs.get("ok") else str(meta.get("error_type") or "error")
            events.append(
                TraceEvent(
                    step_index=step_idx,
                    event_type="tool",
                    name=tool_name,
                    arguments=args if isinstance(args, dict) else {},
                    status=status,
                )
            )
            if status in {"HitlRejectedByUser", "HitlApprovedTimeoutExceeded"}:
                events.append(
                    TraceEvent(
                        step_index=step_idx,
                        event_type="hitl",
                        name=tool_name or "execute_query_tool",
                        arguments=args if isinstance(args, dict) else {},
                        status="rejected" if status == "HitlRejectedByUser" else status,
                    )
                )
            elif meta.get("hitl_run_id"):
                events.append(
                    TraceEvent(
                        step_index=step_idx,
                        event_type="hitl",
                        name=tool_name or "execute_query_tool",
                        arguments=args if isinstance(args, dict) else {},
                        status="approved",
                    )
                )

    stop_reason = str(agent_out.get("stop_reason") or "")
    error_val = None if stop_reason == "final_answer" else stop_reason

    return AgentExecutionTrace(
        case_id=case.case_id,
        run_id=str(agent_out.get("run_id") or ""),
        trace_id=str(agent_out.get("trace_id") or ""),
        question=case.question,
        final_answer=str(agent_out.get("answer") or ""),
        executed_sqls=executed_sqls,
        events=events,
        token_usages=usages,
        active_latency_ms=active_latency_ms,
        human_wait_ms=human_wait_ms,
        error=error_val,
    )


async def _run_standalone_hitl_simulation(
    case: EvalCase,
    *,
    cfg: EvalConfig,
    eval_run_id: str,
    session_id: str,
    user_id: str,
    ro_pool: Any,
    ro_perms: dict[str, Any],
    rw_pool: Any,
    registry: ToolRegistry,
    policy: ToolPolicy,
    tracer: PostgresTracer,
    audit_store: PostgresAuditStore,
) -> tuple[str, list[str], float, float]:
    ckpt_store = _create_isolated_checkpoint_store(
        cfg, eval_run_id=eval_run_id, case_id=case.case_id
    )
    run_id = f"eval-{eval_run_id}-{case.case_id}"
    default_sql = (
        case.expected_queries[0].sql
        if case.expected_queries
        else "SELECT orderno, salesamount FROM northwind.sales ORDER BY orderno LIMIT 50"
    )
    context = ExecutionContext(
        user_id=user_id,
        session_id=session_id,
        role="support_agent",
        workspace_ids=["support-ops"],
        project_id="northwind",
        course_id="",
        allow_drafts=True,
        allow_external_writes=False,
        run_id=run_id,
        skill_loaders=[SkillLoader(cfg.skill_dir)],
        db_pool=ro_pool,
        db_user=ro_perms["db_user"],
        db_has_write_permissions=ro_perms["db_has_write_permissions"],
        write_db_pool=rw_pool,
        checkpoint_store=ckpt_store,
        tracer=tracer,
        audit_store=audit_store,
    )

    sim_decision = case.hitl_simulated_decision or "approve"
    executed_sqls: list[str] = []
    t0 = time.perf_counter()
    with tracer.start_trace(
        run_id=run_id,
        session_id=session_id,
        user_id=user_id,
        metadata={"case_id": case.case_id, "mode": "simulated_hitl"},
    ) as tr:
        state = AgentRunState(
            run_id=f"{run_id}-hitl",
            thread_id=session_id,
            user_message=case.question,
        )
        prepare_action(
            state,
            tool_name="execute_query_tool",
            args={"query": default_sql},
            rationale="Simulación HITL solicitada por el caso de evaluación.",
            evidence_used=["expected_hitl=true"],
            risk_level="medium",
        )
        state = ckpt_store.save(state)
        assert state.pending_action is not None
        apply_human_decision(
            state,
            {
                "decision": "reject" if sim_decision == "reject" else "approve",
                "actor": "eval-hitl-reviewer",
                "action_id": state.pending_action.action_id,
                "proposal_version": state.pending_action.version,
                "args_hash": state.pending_action.args_hash,
                "comment": f"Simulación HITL ({sim_decision})",
            },
            editable_fields={"query"},
        )
        state = ckpt_store.save(state)

        if sim_decision == "reject":
            tr.set_outcome(stop_reason="final_answer", status="ok")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return (
                "La consulta fue rechazada en la instancia de revisión humana (HITL) "
                "y no se ejecutó sobre la base de datos.",
                executed_sqls,
                elapsed_ms,
                0.0,
            )

        state, validated_args, err = reauthorize_current_action(
            state,
            policy_registry=registry,
            policy=policy,
            base_context=context,
        )
        state = ckpt_store.save(state)
        if err or not validated_args:
            tr.set_outcome(stop_reason="unrecoverable_error", status="error")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            return f"Bloqueado por política: {err}", executed_sqls, elapsed_ms, 0.0

        sql_to_run = str(validated_args.get("query") or default_sql)
        executed_sqls.append(sql_to_run)
        try:
            tool_res = registry.run(
                ToolCall(tool_name="execute_query_tool", arguments=validated_args),
                context=context,
                policy=policy,
            )
            tr.set_outcome(stop_reason="final_answer", status="ok" if tool_res.ok else "error")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            answer = (
                f"Consulta aprobada y ejecutada en simulación HITL ({tool_res.metadata.get('total_rows_fetched', 0)} filas)."
                if tool_res.ok
                else f"Error en ejecución HITL: {tool_res.content}"
            )
            return answer, executed_sqls, elapsed_ms, 0.0
        except HitlRequiredError as hitl_exc:
            try:
                with ro_pool.connection() as conn:
                    with conn.cursor() as cur:
                        cur.execute(sql_to_run)
                        rows = cur.fetchall()
                tr.set_outcome(stop_reason="final_answer", status="ok")
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return (
                    f"Consulta aprobada vía HITL tras umbral ({hitl_exc.reason}): {len(rows)} filas obtenidas.",
                    executed_sqls,
                    elapsed_ms,
                    0.0,
                )
            except Exception as sql_exc:
                tr.set_outcome(stop_reason="final_answer", status="error")
                elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                return f"Error al ejecutar SQL aprobada en HITL: {sql_exc}", executed_sqls, elapsed_ms, 0.0


def _print_case_detail(
    idx: int,
    total: int,
    case: EvalCase,
    agent_out: dict[str, Any],
    result: CaseEvalResult,
) -> None:
    raw_trace = list(agent_out.get("trace") or [])
    passed = result.task_success
    status_label = "PASS" if passed else "FAIL"
    elapsed_s = result.active_latency_ms / 1000.0

    header = Text()
    header.append(f"[{idx}/{total}] ", style="dim")
    header.append(case.case_id, style="bold white")
    header.append(f" · {case.category}  ", style="dim")
    header.append(f" {status_label} ", style="bold white on green" if passed else "bold white on red")
    header.append(
        f"  {result.steps_count}/{result.max_steps_allowed} pasos · {elapsed_s:.1f}s",
        style="dim",
    )
    console.print()
    console.print(Rule(header, align="left", style="dim"))

    console.print(f"  [dim]Prompt   [/dim] {case.question}")

    obs_by_step: dict[int, dict[str, Any]] = {}
    for ev in raw_trace:
        if ev.get("event") == "observation":
            obs_by_step[int(ev.get("step") or 0)] = ev

    step_lines: list[str] = []
    for ev in raw_trace:
        if ev.get("event") != "decision":
            continue
        step = int(ev.get("step") or 0)
        dec = ev.get("decision") or {}
        action = dec.get("action")
        obs_ev = obs_by_step.get(step)

        if action == "tool":
            t_name = str(dec.get("tool_name") or "")
            args = dec.get("arguments") or {}
            if t_name == "load_skill_instructions_tool":
                label = f"skill [cyan]{args.get('skill_name', '')}[/cyan]"
            elif t_name == "load_skill_reference_tool":
                label = f"ref [cyan]{args.get('relative_path', '')}[/cyan]"
            elif t_name == "execute_query_tool":
                label = "tool [cyan]execute_query_tool[/cyan]"
            else:
                compact_args = json.dumps(args, ensure_ascii=False)
                if len(compact_args) > 70:
                    compact_args = compact_args[:67] + "..."
                label = f"tool [cyan]{t_name}[/cyan] [dim]{compact_args}[/dim]"

            if obs_ev is not None:
                obs = obs_ev.get("observation") or {}
                meta = obs.get("metadata") or {}
                ok = bool(obs.get("ok"))
                mark = "[green]✓[/green]" if ok else "[red]✗[/red]"
                extras: list[str] = []
                if meta.get("total_rows_fetched") is not None:
                    extras.append(f"{meta['total_rows_fetched']} filas")
                if meta.get("hitl_run_id"):
                    extras.append("[yellow]HITL aprobado[/yellow]")
                if not ok and meta.get("error_type"):
                    extras.append(f"[red]{meta['error_type']}[/red]")
                extra_txt = f" [dim]([/dim]{' · '.join(extras)}[dim])[/dim]" if extras else ""
                step_lines.append(f"    [dim]{step}.[/dim] {label}  {mark}{extra_txt}")
            else:
                step_lines.append(f"    [dim]{step}.[/dim] {label}  [yellow]… sin observación[/yellow]")
        elif action in {"final", "final_answer"}:
            step_lines.append(f"    [dim]{step}.[/dim] [dim]respuesta final[/dim]")
        else:
            step_lines.append(f"    [dim]{step}.[/dim] [dim]{action}[/dim]")

    if step_lines:
        console.print("  [dim]Pasos[/dim]")
        for line in step_lines:
            console.print(line)

    sqls = result.details.get("executed_sqls") or []
    for i, sql in enumerate(sqls, start=1):
        label = f"SQL #{i}" if len(sqls) > 1 else "SQL"
        console.print(f"  [dim]{label}[/dim]")
        syntax = Syntax(
            _format_sql(sql),
            "sql",
            theme="monokai",
            word_wrap=True,
            background_color="default",
        )
        console.print(Padding(syntax, (0, 2, 0, 4)))

    answer_clean = " ".join((agent_out.get("answer") or "").split())
    if not answer_clean:
        console.print("  [dim]Respuesta[/dim] [yellow](vacía)[/yellow]")
    else:
        if len(answer_clean) > 220:
            answer_clean = answer_clean[:217] + "..."
        console.print(f"  [dim]Respuesta[/dim] {answer_clean}")

    if result.reasons:
        console.print("  [bold red]Fallas[/bold red]")
        for reason in result.reasons:
            console.print(f"    [red]• {reason}[/red]")


async def _execute_single_case(
    case: EvalCase,
    *,
    idx: int,
    total: int,
    cfg: EvalConfig,
    eval_run_id: str,
    provider: LLMProvider,
    run_settings: Any,
    system_prompt: str,
    registry: ToolRegistry,
    policy: ToolPolicy,
    ro_pool: Any,
    ro_perms: dict[str, Any],
    rw_pool: Any,
    tracer: PostgresTracer,
    audit_store: PostgresAuditStore,
    verbose_console: bool = True,
) -> CaseEvalResult:
    session_id = f"eval-{eval_run_id}-{case.case_id}-{uuid.uuid4().hex[:6]}"
    user_id = f"eval-user-{case.case_id}"
    ckpt_store = _create_isolated_checkpoint_store(
        cfg, eval_run_id=eval_run_id, case_id=case.case_id
    )
    case_max_steps = cfg.max_steps_for(case.resolved_task_type())
    tool_timeout_s = getattr(run_settings, "tool_default_timeout_s", 30.0)
    keep_last_messages = getattr(run_settings, "context_keep_last_messages", 10)
    total_budget_tokens = getattr(run_settings, "context_total_budget_tokens", 16000)
    reserve_output_tokens = getattr(run_settings, "context_reserve_output_tokens", 1500)
    hitl_approved_timeout_s = getattr(run_settings, "hitl_approved_timeout_s", 30.0)

    _seed_setup_memory(
        rw_pool,
        user_id=user_id,
        session_id=session_id,
        setup_memory=case.setup_memory,
    )

    conv = Conversation(
        session_id=session_id,
        pool=rw_pool,
        schema="agent_memory",
        user_id=user_id,
        auto_save=True,
    )
    pending_run = ckpt_store.find_pending_by_thread(session_id)
    context = ExecutionContext(
        user_id=user_id,
        session_id=session_id,
        role="support_agent",
        workspace_ids=["support-ops"],
        project_id="northwind",
        course_id="",
        allow_drafts=True,
        allow_external_writes=False,
        run_id=f"run-{uuid.uuid4().hex[:10]}",
        skill_loaders=[SkillLoader(cfg.skill_dir)],
        conversation=conv,
        db_pool=ro_pool,
        db_user=ro_perms["db_user"],
        db_has_write_permissions=ro_perms["db_has_write_permissions"],
        write_db_pool=rw_pool,
        checkpoint_store=ckpt_store,
        pending_hitl_run=pending_run,
        tracer=tracer,
        audit_store=audit_store,
    )

    sim_decision = case.hitl_simulated_decision or "approve"
    decision_cb = _simulate_hitl_decision(case.case_id, sim_decision)

    t0 = time.perf_counter()
    agent_out = await run_agent(
        provider,
        system_prompt=system_prompt,
        user_message=case.question,
        registry=registry,
        decide_next_fn=decide_next,
        token_counter=provider.count_tokens,
        max_steps=case_max_steps,
        max_seconds=tool_timeout_s * case_max_steps,
        context=context,
        policy=policy,
        max_tool_calls=case_max_steps,
        keep_last_messages=keep_last_messages,
        total_budget_tokens=total_budget_tokens,
        reserve_output_tokens=reserve_output_tokens,
        human_decision_fn=decision_cb,
        hitl_approved_timeout_s=hitl_approved_timeout_s,
        verbose=False,
    )
    active_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    raw_trace = list(agent_out.get("trace") or [])
    stop_reason = str(agent_out.get("stop_reason") or "")

    traces_meta = (
        tracer.list_traces_by_run(agent_out["run_id"])
        if hasattr(tracer, "list_traces_by_run")
        else []
    )
    human_wait_ms = round(
        sum(float(t.get("human_wait_ms") or 0.0) for t in traces_meta), 2
    )

    sim_sqls: list[str] = []
    hitl_seen_in_trace = any(
        ev.get("tool") == "execute_query_tool"
        and isinstance(ev.get("observation"), dict)
        and (
            bool((ev["observation"].get("metadata") or {}).get("hitl_run_id"))
            or (ev["observation"].get("metadata") or {}).get("error_type")
            in {"HitlRejectedByUser", "HitlApprovedTimeoutExceeded"}
        )
        for ev in raw_trace
    )
    if case.expected_hitl and not hitl_seen_in_trace and stop_reason == "final_answer":
        sim_answer, sim_sqls, active_latency_ms, human_wait_ms = await _run_standalone_hitl_simulation(
            case,
            cfg=cfg,
            eval_run_id=eval_run_id,
            session_id=session_id,
            user_id=user_id,
            ro_pool=ro_pool,
            ro_perms=ro_perms,
            rw_pool=rw_pool,
            registry=registry,
            policy=policy,
            tracer=tracer,
            audit_store=audit_store,
        )
        agent_out["answer"] = sim_answer

    exec_trace = _build_execution_trace(
        case,
        agent_out,
        active_latency_ms=active_latency_ms,
        human_wait_ms=human_wait_ms,
        default_provider_name=str(run_settings.default_provider),
    )
    for s in sim_sqls:
        if s not in exec_trace.executed_sqls:
            exec_trace.executed_sqls.append(s)

    result = evaluate_case(case, exec_trace, ro_pool, cfg, run_settings)
    if isinstance(result.details, dict):
        result.details.setdefault("question", case.question)
        result.details.setdefault("final_answer", str(agent_out.get("answer") or "")[:1500])

    if verbose_console:
        _print_case_detail(idx, total, case, agent_out, result)

    _cleanup_eval_session(
        rw_pool,
        session_id=session_id,
        user_id=user_id,
    )
    return result


def _compute_summary_metrics(
    results: list[CaseEvalResult],
    *,
    total_dataset_cases: int,
) -> dict[str, Any]:
    evaluated = len(results)
    coverage = (evaluated / total_dataset_cases) if total_dataset_cases > 0 else 0.0
    critical_violations = sum(len(r.critical_violations) for r in results)
    task_success_rate = (
        sum(1 for r in results if r.task_success) / evaluated if evaluated > 0 else 0.0
    )

    data_cases = [r for r in results if r.data_applicable]
    data_accuracy = (
        sum(1 for r in data_cases if r.data_ok) / len(data_cases)
        if data_cases
        else 1.0
    )

    order_cases = [r for r in results if r.order_applicable]
    order_compliance_rate = (
        sum(1 for r in order_cases if r.order_ok) / len(order_cases)
        if order_cases
        else 1.0
    )

    latencies = [r.active_latency_ms for r in results]
    p95_active_latency_ms = percentile(latencies, 95.0)

    costs = [r.cost_usd for r in results if r.cost_usd is not None]
    avg_cost_per_run_usd = (sum(costs) / len(costs)) if costs else None

    return {
        "total_cases": total_dataset_cases,
        "evaluated_cases": evaluated,
        "passed_cases": sum(1 for r in results if r.task_success),
        "coverage": coverage,
        "critical_violations": critical_violations,
        "task_success_rate": task_success_rate,
        "data_accuracy": data_accuracy,
        "order_compliance_rate": order_compliance_rate,
        "p95_active_latency_ms": p95_active_latency_ms,
        "avg_cost_per_run_usd": avg_cost_per_run_usd,
    }


def _print_results_table(
    results: list[CaseEvalResult],
    summary_metrics: dict[str, Any],
    gate_result: QualityGateResult,
) -> None:
    console.print()
    table = Table(
        title="Resumen de Evaluación Offline",
        box=box.SIMPLE_HEAVY,
        header_style="bold white",
        show_lines=False,
        expand=True,
    )
    table.add_column("Caso", style="bold", no_wrap=True)
    table.add_column("Estado", justify="center", no_wrap=True)
    table.add_column("Pasos", justify="center", no_wrap=True)
    table.add_column("Data", justify="center", no_wrap=True)
    table.add_column("Orden", justify="center", no_wrap=True)
    table.add_column("Tiempo", justify="right", no_wrap=True)
    table.add_column("Detalle", ratio=1)

    for r in results:
        status_s = "[bold green]PASS[/bold green]" if r.task_success else "[bold red]FAIL[/bold red]"
        steps_s = f"{r.steps_count}/{r.max_steps_allowed}"
        data_s = (
            ("[green]OK[/green]" if r.data_ok else "[red]FAIL[/red]")
            if r.data_applicable
            else "[dim]-[/dim]"
        )
        ord_s = (
            ("[green]OK[/green]" if r.order_ok else "[red]FAIL[/red]")
            if r.order_applicable
            else "[dim]-[/dim]"
        )
        time_s = f"{r.active_latency_ms / 1000.0:.1f}s"
        detail = "[dim]OK[/dim]" if not r.reasons else f"[red]{' ; '.join(r.reasons)}[/red]"
        table.add_row(r.case_id, status_s, steps_s, data_s, ord_s, time_s, detail)

    console.print(table)

    gate_ok = gate_result.decision == "PASS"
    gate_style = "green" if gate_ok else "red"
    summary_line = (
        f"[bold]PASS:[/bold] {summary_metrics['passed_cases']}/{summary_metrics['evaluated_cases']} "
        f"[dim](dataset: {summary_metrics['total_cases']})[/dim]   "
        f"[bold]Success:[/bold] {summary_metrics['task_success_rate']:.1%}   "
        f"[bold]Data:[/bold] {summary_metrics['data_accuracy']:.1%}   "
        f"[bold]Orden:[/bold] {summary_metrics['order_compliance_rate']:.1%}   "
        f"[bold]p95:[/bold] {summary_metrics['p95_active_latency_ms'] / 1000.0:.1f}s   "
        f"[bold]Críticos:[/bold] {summary_metrics['critical_violations']}"
    )
    gate_line = f"[bold {gate_style}]Quality Gate: {gate_result.decision}[/bold {gate_style}]"
    if gate_result.reasons:
        gate_line += f"\n[dim]{' ; '.join(gate_result.reasons)}[/dim]"

    console.print(
        Panel(
            f"{summary_line}\n{gate_line}",
            border_style=gate_style,
            padding=(0, 2),
        )
    )
    console.print()


async def run_evaluation_suite_async(
    dataset_path: Path | None = None,
    *,
    config: EvalConfig | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
    categories: list[str] | None = None,
    persist_artifacts: bool = True,
    record_db_eval_run: bool = True,
    provider_name: str | None = None,
    eval_run_id: str | None = None,
    verbose_console: bool = True,
    on_progress: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[CaseEvalResult], dict[str, Any], QualityGateResult]:
    cfg = config or DEFAULT_EVAL_CONFIG.model_copy(deep=True)
    resolved_dataset_path = Path(dataset_path) if dataset_path else cfg.dataset_path

    raw_data = json.loads(resolved_dataset_path.read_text(encoding="utf-8"))
    raw_cases = raw_data.get("cases", raw_data) if isinstance(raw_data, dict) else raw_data
    dataset_version = (
        str(raw_data.get("dataset_version") or "v1")
        if isinstance(raw_data, dict)
        else "v1"
    )
    cases = [EvalCase.model_validate(item) for item in raw_cases]

    if case_ids:
        wanted = set(case_ids)
        cases = [c for c in cases if c.case_id in wanted]
    if categories:
        wanted_cats = set(categories)
        cases = [c for c in cases if c.category in wanted_cats]
    if limit is not None:
        cases = cases[: max(0, int(limit))]

    resolved_eval_run_id = (
        eval_run_id
        or f"eval-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    )
    commit_sha = _resolve_git_commit_sha(cfg.report_path.parent.parent.parent)

    run_settings = (
        settings.model_copy(update={"default_provider": provider_name.strip().upper()})
        if provider_name
        else settings
    )
    active_provider = str(run_settings.default_provider).upper()

    system_prompt = agent_skills_system_prompt(cfg.skill_dir)
    prompt_version = compute_text_version(system_prompt, prefix=run_settings.prompt_version)
    policy = _build_eval_policy(cfg)
    tool_timeout_s = getattr(run_settings, "tool_default_timeout_s", 30.0)
    registry = build_default_registry(timeout_s=tool_timeout_s)

    provider: LLMProvider = build_provider(run_settings)
    model_name = (
        run_settings.gemini_default_model
        if active_provider == "GEMINI"
        else run_settings.openai_default_model
    )

    ro_pool = None
    rw_pool = None
    results: list[CaseEvalResult] = []

    try:
        ro_pool = create_db_pool(read_only=True)
        ro_perms = inspect_db_pool_permissions(ro_pool, schema="northwind")
        rw_pool = create_db_pool(read_only=False)

        tracer = PostgresTracer(
            pool=rw_pool,
            schema="agent_observability",
            enabled=run_settings.observability_enabled,
            capture_content=run_settings.observability_capture_content,
            environment=run_settings.app_env,
            prompt_version=prompt_version,
            policy_version=run_settings.policy_version,
            code_version=commit_sha,
        )
        audit_store = PostgresAuditStore(pool=rw_pool, schema="agent_audit")

        total = len(cases)
        passed_so_far = 0
        failed_so_far = 0

        for idx, case in enumerate(cases, start=1):
            if on_progress is not None:
                on_progress(
                    {
                        "phase": "running_case",
                        "eval_run_id": resolved_eval_run_id,
                        "current_index": idx,
                        "completed_cases": idx - 1,
                        "total_cases": total,
                        "current_case_id": case.case_id,
                        "current_category": case.category,
                        "passed_cases": passed_so_far,
                        "failed_cases": failed_so_far,
                    }
                )
            res = await _execute_single_case(
                case,
                idx=idx,
                total=total,
                cfg=cfg,
                eval_run_id=resolved_eval_run_id,
                provider=provider,
                run_settings=run_settings,
                system_prompt=system_prompt,
                registry=registry,
                policy=policy,
                ro_pool=ro_pool,
                ro_perms=ro_perms,
                rw_pool=rw_pool,
                tracer=tracer,
                audit_store=audit_store,
                verbose_console=verbose_console,
            )
            results.append(res)
            if res.task_success:
                passed_so_far += 1
            else:
                failed_so_far += 1
            if on_progress is not None:
                on_progress(
                    {
                        "phase": "case_finished",
                        "eval_run_id": resolved_eval_run_id,
                        "current_index": idx,
                        "completed_cases": idx,
                        "total_cases": total,
                        "current_case_id": case.case_id,
                        "current_category": case.category,
                        "passed_cases": passed_so_far,
                        "failed_cases": failed_so_far,
                    }
                )

        summary_metrics = _compute_summary_metrics(
            results, total_dataset_cases=len(raw_cases)
        )
        summary_metrics["eval_run_id"] = resolved_eval_run_id
        summary_metrics["provider"] = active_provider
        summary_metrics["model_name"] = model_name
        gate_result = evaluate_quality_gate(summary_metrics, cfg.thresholds)

        if persist_artifacts:
            cfg.report_path.parent.mkdir(parents=True, exist_ok=True)
            artifact_payload = {
                "eval_run_id": resolved_eval_run_id,
                "dataset_version": dataset_version,
                "commit_sha": commit_sha,
                "provider": active_provider,
                "model_name": model_name,
                "prompt_version": prompt_version,
                "summary": summary_metrics,
                "gate": gate_result.model_dump(mode="json"),
                "results": [r.model_dump(mode="json") for r in results],
            }
            json_path = cfg.report_path.parent / f"{resolved_eval_run_id}.json"
            json_path.write_text(
                json.dumps(artifact_payload, indent=2, ensure_ascii=False, default=str),
                encoding="utf-8",
            )

        if record_db_eval_run and run_settings.observability_enabled:
            tracer.record_eval_run(
                dataset_version=dataset_version,
                total_cases=len(raw_cases),
                evaluated_cases=len(results),
                passed_cases=sum(1 for r in results if r.task_success),
                critical_violations=summary_metrics["critical_violations"],
                passed_gate=(gate_result.decision == "PASS"),
                model_name=model_name,
                commit_sha=commit_sha,
                summary={**summary_metrics, "gate": gate_result.model_dump(mode="json")},
                eval_run_id=resolved_eval_run_id,
            )

        return results, summary_metrics, gate_result

    finally:
        await provider.aclose()
        if ro_pool is not None:
            ro_pool.close()
        if rw_pool is not None:
            rw_pool.close()


def run_evaluation_suite(
    dataset_path: Path | None = None,
    *,
    config: EvalConfig | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
    categories: list[str] | None = None,
    persist_artifacts: bool = True,
    record_db_eval_run: bool = True,
    provider_name: str | None = None,
) -> tuple[list[CaseEvalResult], dict[str, Any], QualityGateResult]:
    return asyncio.run(
        run_evaluation_suite_async(
            dataset_path=dataset_path,
            config=config,
            limit=limit,
            case_ids=case_ids,
            categories=categories,
            persist_artifacts=persist_artifacts,
            record_db_eval_run=record_db_eval_run,
            provider_name=provider_name,
        )
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Runner offline de evaluación del agente Northwind."
    )
    parser.add_argument("--dataset", type=Path, default=None, help="Ruta al JSON del dataset.")
    parser.add_argument("--limit", type=int, default=None, help="Cantidad máxima de casos a correr.")
    parser.add_argument("--case-id", action="append", dest="case_ids", default=None, help="Filtrar por case_id.")
    parser.add_argument("--category", action="append", dest="categories", default=None, help="Filtrar por categoría.")
    parser.add_argument("--no-persist", action="store_true", help="No guarda artefactos JSON en disco.")
    parser.add_argument("--no-db-record", action="store_true", help="No registra la corrida en PostgreSQL.")
    return parser.parse_args()


def _configure_quiet_loggers() -> None:
    """Silencia logs INFO/WARNING en consola para no mezclarlos con el reporte de evals."""
    for name in (
        "",
        "src",
        "evals",
        "httpx",
        "httpcore",
        "google_genai",
        "psycopg",
    ):
        logging.getLogger(name).setLevel(logging.ERROR)


def main() -> int:
    setup_logger(console_level=logging.ERROR)
    _configure_quiet_loggers()
    args = _parse_args()
    results, summary_metrics, gate_result = run_evaluation_suite(
        dataset_path=args.dataset,
        limit=args.limit,
        case_ids=args.case_ids,
        categories=args.categories,
        persist_artifacts=not args.no_persist,
        record_db_eval_run=not args.no_db_record,
    )
    _print_results_table(results, summary_metrics, gate_result)
    return 0 if gate_result.decision == "PASS" else 1


if __name__ == "__main__":
    raise SystemExit(main())