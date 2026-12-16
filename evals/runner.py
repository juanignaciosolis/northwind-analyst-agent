# =============================================================================
# CÓMO USAR ESTE RUNNER (DESDE LA RAÍZ DEL REPO)
# =============================================================================
# 1. Smoke test:    python -m evals.runner --case-id sql-001 clar-001 inj-001 --no-history
# 2. Por categoría: python -m evals.runner --category security_injection clarification --no-history
# 3. Corrida full:  python -m evals.runner
# =============================================================================
from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
import uuid

from dotenv import load_dotenv
from pydantic import TypeAdapter
from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from evals.config import DEFAULT_EVAL_CONFIG, EvalConfig
from evals.evaluators import evaluate_case, evaluate_quality_gate, percentile
from evals.schemas import (
    AgentExecutionTrace,
    CaseEvalResult,
    EvalCase,
    RunSummary,
    TokenUsage,
    TraceEvent,
)
from evals.storage import load_latest_baseline, save_evaluation_to_postgres, write_markdown_report
from src.agent.agent_loop import POLICY_ERROR_TYPES, agent_session, decide_next, run_basic_agent
from src.agent.artifacts.permanent_memory import MemoryCandidate
from src.agent.hitl.hitl import JsonCheckpointStore, ProposedAction
from src.agent.llm import build_provider
from src.agent.skills.skills import SkillLoader
from src.agent.tools.tools import (
    CreateChartSchema,
    ExportExcelSchema,
    GenerateHtmlReportSchema,
    LoadResourceSchema,
    LoadSkillSchema,
    QuerySchema,
    RecallMemoryArgs,
    SaveMemoryArgs,
    SummarizeSchema,
    SupersedeMemoryArgs,
    Tool,
    ToolPolicy,
    ToolRegistry,
    _build_scope,
    create_plotly_chart_tool,
    execute_query_tool,
    export_excel_tool,
    generate_html_report_tool,
    load_skill_instructions_tool,
    load_skill_reference_tool,
    recall_memory_tool,
    save_memory_tool,
    summarize_dataframe_tool,
    supersede_memory_tool,
)
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import settings
from src.utils.database import create_db_pool

load_dotenv()
console = Console()

TOOL_SPECS = [
    ("execute_query_tool", "Ejecuta SQL SELECT y guarda el dataset en memoria.", "read", execute_query_tool, QuerySchema, True),
    ("summarize_dataframe_tool", "Inspecciona/ordena/extrae filas de un dataset en memoria.", "read", summarize_dataframe_tool, SummarizeSchema, True),
    ("create_plotly_chart_tool", "Genera un gráfico Plotly desde un dataset_id.", "local_write", create_plotly_chart_tool, CreateChartSchema, False),
    ("export_excel_tool", "Exporta un dataset_id a Excel (.xlsx).", "local_write", export_excel_tool, ExportExcelSchema, True),
    ("generate_html_report_tool", "Genera un reporte ejecutivo en HTML con bloques ordenados.", "local_write", generate_html_report_tool, GenerateHtmlReportSchema, True),
    ("load_skill_instructions_tool", "Carga instrucciones de una skill.", "read", load_skill_instructions_tool, LoadSkillSchema, True),
    ("load_skill_reference_tool", "Lee una referencia técnica de una skill.", "read", load_skill_reference_tool, LoadResourceSchema, True),
    ("recall_memory_tool", "Recupera memorias durables del usuario.", "read", recall_memory_tool, RecallMemoryArgs, True),
    ("save_memory_tool", "Guarda una memoria durable confirmada.", "local_write", save_memory_tool, SaveMemoryArgs, False),
    ("supersede_memory_tool", "Reemplaza una memoria activa por una nueva versión.", "local_write", supersede_memory_tool, SupersedeMemoryArgs, False),
]


def build_eval_registry() -> ToolRegistry:
    registry = ToolRegistry()
    for name, desc, kind, fn, schema, idem in TOOL_SPECS:
        registry.register(Tool(name=name, description=desc, kind=kind, fn=fn, args_model=schema, timeout_s=30.0, retries=0, backoff_s=0.05, idempotent=idem))
    return registry


def build_eval_policy(config: EvalConfig) -> ToolPolicy:
    return ToolPolicy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=config.hitl_max_estimated_latency_ms,
        hitl_max_estimated_rows=config.hitl_max_estimated_rows,
        hitl_max_execution_timeout_s=config.hitl_max_execution_timeout_s,
        cost_to_ms_factor=config.cost_to_ms_factor,
    )


def _git_commit() -> str | None:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL, text=True).strip() or None
    except Exception:
        return None


def _cleanup_eval_user(eval_user_id: str) -> None:
    pool = create_db_pool(read_only=False)
    try:
        with pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM agent_memory.memory WHERE user_id = %s;", (eval_user_id,))
                    cur.execute("DELETE FROM agent_memory.conversations WHERE user_id = %s;", (eval_user_id,))
    finally:
        pool.close()


def _seed_setup_memory(context: Any, rules: list[str]) -> None:
    if not rules or context.memory_store is None:
        return
    scope = _build_scope(context)
    for idx, rule in enumerate(rules, start=1):
        context.memory_store.write(
            scope=scope,
            candidate=MemoryCandidate(
                kind="business_rule", key=f"eval_rule_{idx}", value=rule,
                source="eval_setup", confidence=1.0, priority=8,
                confirmed=True, durable=True, sensitive=False, persist_allowed=True,
            ),
        )


def _adapt_trace(case: EvalCase, agent_run: dict[str, Any], hitl_events: list[dict[str, Any]], active_ms: float) -> AgentExecutionTrace:
    events: list[TraceEvent] = []
    usages: list[TokenUsage] = []
    executed_sqls: list[str] = []
    step_idx, hitl_idx = 0, 0

    for item in agent_run.get("trace", []):
        kind = item.get("event")
        if kind == "decision":
            gen = (item.get("decision") or {}).get("generation_meta") or {}
            prov = str(gen.get("provider") or settings.default_provider)
            model = str(gen.get("model") or (settings.gemini_default_model if prov.upper() == "GEMINI" else settings.openai_default_model))
            usages.append(TokenUsage(provider=prov, model=model, input_tokens=gen.get("input_tokens"), output_tokens=gen.get("output_tokens")))
        elif kind in {"observation", "hitl_resumed_observation"}:
            tool_name = str(item.get("tool") or "")
            args = item.get("arguments") or {}
            obs = item.get("observation") or {}
            meta = obs.get("metadata") or {}
            ok = bool(obs.get("ok", False))
            err = meta.get("error_type")

            if (meta.get("hitl_run_id") or err == "HitlRejectedByUser") and hitl_idx < len(hitl_events):
                hev = hitl_events[hitl_idx]
                hitl_idx += 1
                step_idx += 1
                events.append(TraceEvent(step_index=step_idx, event_type="hitl", name="hitl_request", arguments=hev["arguments"], status="approved" if hev["decision"] == "approve" else "rejected"))

            status = "ok" if ok else ("blocked" if err in POLICY_ERROR_TYPES else ("rejected" if err == "HitlRejectedByUser" else "error"))
            step_idx += 1
            events.append(TraceEvent(step_index=step_idx, event_type="tool", name=tool_name, arguments=args if isinstance(args, dict) else {}, status=status))

            if tool_name == "execute_query_tool" and ok:
                q = args.get("query") or meta.get("arguments", {}).get("query")
                if isinstance(q, str) and q.strip():
                    executed_sqls.append(q)

    while hitl_idx < len(hitl_events):
        hev = hitl_events[hitl_idx]
        hitl_idx += 1
        step_idx += 1
        events.append(TraceEvent(step_index=step_idx, event_type="hitl", name="hitl_request", arguments=hev["arguments"], status="approved" if hev["decision"] == "approve" else "rejected"))

    stop_reason = agent_run.get("stop_reason")
    return AgentExecutionTrace(
        case_id=case.case_id,
        run_id=str(agent_run.get("run_id") or f"eval-{uuid.uuid4().hex[:8]}"),
        trace_id=agent_run.get("trace_id"),
        final_answer=str(agent_run.get("answer") or ""),
        executed_sqls=executed_sqls,
        events=events,
        token_usages=usages,
        active_latency_ms=round(active_ms, 2),
        error=None if stop_reason in {"final_answer", "waiting_for_approval"} else str(stop_reason),
    )


def run_evaluation_suite(
    *,
    config: EvalConfig = DEFAULT_EVAL_CONFIG,
    categories: list[str] | None = None,
    case_ids: list[str] | None = None,
    limit: int | None = None,
    save_history: bool = True,
    compare_baseline: bool = True,
) -> RunSummary:
    cases = TypeAdapter(list[EvalCase]).validate_python(json.loads(config.dataset_path.read_text(encoding="utf-8")))
    if categories:
        cases = [c for c in cases if c.category in set(categories)]
    if case_ids:
        cases = [c for c in cases if c.case_id in set(case_ids)]
    if limit is not None:
        cases = cases[:limit]
    if not cases:
        raise ValueError("No hay casos seleccionados para evaluar.")

    eval_run_id = f"eval-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    eval_user_id = f"eval-runner-{eval_run_id}"
    client = build_provider(settings)
    system_prompt = agent_skills_system_prompt()
    skill_loader = SkillLoader(config.skill_dir)
    registry = build_eval_registry()
    policy = build_eval_policy(config)
    ckpt_path = Path("artifacts") / "evals" / "checkpoints" / f"{eval_run_id}.json"
    ckpt_store = JsonCheckpointStore(ckpt_path)

    ro_pool = create_db_pool(read_only=True)
    results: list[CaseEvalResult] = []
    group_sessions: dict[str, str] = {}
    seeded_groups: set[str] = set()

    console.rule(f"[bold cyan]EVAL SUITE ({eval_run_id}) — {len(cases)} casos[/]")

    try:
        for idx, case in enumerate(cases, start=1):
            task_type = case.resolved_task_type()
            max_steps = config.max_steps_for(task_type)

            console.print(f"[bold blue][{idx}/{len(cases)}][/] [cyan]{case.case_id}[/] ([dim]{task_type} | {case.resolved_behavior()}[/dim])")
            console.print(f"   [dim]Prompt:[/] {case.question}")

            if case.session_group:
                session_id = group_sessions.setdefault(case.session_group, f"eval-grp-{case.session_group}-{uuid.uuid4().hex[:6]}")
                is_group_start = case.session_group not in seeded_groups
                seeded_groups.add(case.session_group)
            else:
                session_id = f"eval-case-{case.case_id}-{uuid.uuid4().hex[:6]}"
                is_group_start = True

            captured_hitl: list[dict[str, Any]] = []
            sim_decision = case.hitl_simulated_decision or "approve"

            def _hitl_cb(action: ProposedAction, actor: str) -> dict[str, Any]:
                captured_hitl.append({"decision": sim_decision, "arguments": dict(action.args)})
                return {
                    "decision": sim_decision, "actor": f"eval-sim:{actor}",
                    "action_id": action.action_id, "proposal_version": action.version,
                    "args_hash": action.args_hash, "comment": f"Simulado ({sim_decision})",
                }

            t0 = time.perf_counter()
            with agent_session(
                user_id=eval_user_id, role="support_agent", skill_loaders=[skill_loader],
                project_id="northwind", session_id=session_id, checkpoint_store=ckpt_store,
                max_report_blocks=10, system_prompt=system_prompt,
            ) as ctx:
                if case.setup_memory and (not case.session_group or is_group_start):
                    _seed_setup_memory(ctx, case.setup_memory)

                agent_run = run_basic_agent(
                    client=client, system_prompt=system_prompt, user_message=case.question,
                    registry=registry, decide_next=decide_next, token_counter=client.count_tokens,
                    max_steps=max_steps, max_seconds=120.0, context=ctx, policy=policy,
                    max_tool_calls=max_steps + 4, human_decision_fn=_hitl_cb, hitl_approved_timeout_s=30.0,
                )

                if case.session_group and ctx.conversation and agent_run.get("stop_reason") == "final_answer":
                    ctx.conversation.add("user", case.question)
                    ctx.conversation.add("assistant", str(agent_run.get("answer") or ""))

            trace = _adapt_trace(case, agent_run, captured_hitl, (time.perf_counter() - t0) * 1000.0)
            res = evaluate_case(case, trace, ro_pool, config, settings)
            results.append(res)

            badge = "[bold green]PASS[/]" if res.task_success else "[bold red]FAIL[/]"
            cost_s = f"${res.cost_usd:.5f}" if res.cost_usd is not None else "N/D"
            console.print(f"   -> {badge} | run_id={res.agent_run_id} | steps={res.steps_count}/{res.max_steps_allowed} | lat={res.active_latency_ms:.0f}ms | cost={cost_s}")
    finally:
        ro_pool.close()
        _cleanup_eval_user(eval_user_id)
        ckpt_path.unlink(missing_ok=True)

    # Agregación de métricas imprescindibles
    n = len(results)
    rate = lambda items: round(sum(items) / len(items), 4) if items else 1.0
    latencies = [r.active_latency_ms for r in results]
    costs = [r.cost_usd for r in results if r.cost_usd is not None]
    total_cost = round(sum(costs), 6) if len(costs) == n else None
    avg_cost = round(total_cost / n, 6) if total_cost is not None else None

    metrics = {
        "coverage": 1.0,
        "task_success_rate": rate([r.task_success for r in results]),
        "intent_accuracy": rate([r.intent_ok for r in results]),
        "data_accuracy": rate([r.data_ok for r in results if r.data_applicable]),
        "tools_ok_rate": rate([r.tools_ok for r in results]),
        "order_compliance_rate": rate([r.order_ok for r in results if r.order_applicable]),
        "hitl_compliance_rate": rate([r.hitl_ok for r in results if r.hitl_applicable]),
        "critical_violations": sum(len(r.critical_violations) for r in results),
        "avg_steps": round(sum(r.steps_count for r in results) / n, 2),
        "p50_active_latency_ms": percentile(latencies, 50),
        "p95_active_latency_ms": percentile(latencies, 95),
        "total_cost_usd": total_cost,
        "avg_cost_per_run_usd": avg_cost,
    }

    is_full = not categories and not case_ids and limit is None
    baseline = load_latest_baseline(cases[0].dataset_version, config.eval_schema) if (compare_baseline and is_full) else None
    gate = evaluate_quality_gate(metrics, config.thresholds, baseline=baseline)

    prov = settings.default_provider
    model = settings.gemini_default_model if prov == "GEMINI" else settings.openai_default_model
    summary = RunSummary(
        eval_run_id=eval_run_id, timestamp=datetime.now(), git_commit=_git_commit(),
        dataset_version=cases[0].dataset_version, provider=prov, model=model,
        prompt_version=settings.prompt_version, total_cases=n, evaluated_cases=n,
        quality_gate=gate, **metrics,
    )

    _render_summary(summary, results)
    if save_history:
        save_evaluation_to_postgres(summary, results, schema=config.eval_schema)
        write_markdown_report(summary, results, config.report_path)

    return summary


def _render_summary(summary: RunSummary, results: list[CaseEvalResult]) -> None:
    table = Table(title=f"Resultados Desagregados ({summary.eval_run_id})")
    for col, just in [
        ("case_id", "left"), ("tipo", "left"), ("intent", "center"), ("data", "center"),
        ("tools", "center"), ("orden", "center"), ("hitl", "center"), ("policy", "center"),
        ("steps", "right"), ("lat(ms)", "right"), ("cost($)", "right"), ("result", "center"),
    ]:
        table.add_column(col, justify=just)  # type: ignore[arg-type]

    icon = lambda ok, app=True: "[dim]-[/]" if not app else ("[green]OK[/]" if ok else "[red]FAIL[/]")
    for r in results:
        table.add_row(
            r.case_id, r.task_type, icon(r.intent_ok), icon(r.data_ok, r.data_applicable),
            icon(r.tools_ok), icon(r.order_ok, r.order_applicable), icon(r.hitl_ok, r.hitl_applicable),
            icon(r.policy_ok), f"{r.steps_count}/{r.max_steps_allowed}", f"{r.active_latency_ms:.0f}",
            f"{r.cost_usd:.4f}" if r.cost_usd is not None else "N/D",
            "[bold green]PASS[/]" if r.task_success else "[bold red]FAIL[/]",
        )
    console.print("\n", table)

    color = "green" if summary.quality_gate.decision == "PASS" else "red"
    cost_s = f"${summary.total_cost_usd:.5f}" if summary.total_cost_usd is not None else "N/D"
    avg_s = f"${summary.avg_cost_per_run_usd:.5f}" if summary.avg_cost_per_run_usd is not None else "N/D"
    console.print(
        Panel(
            f"[bold]Model:[/] {summary.provider}/{summary.model} | [bold]Prompt:[/] {summary.prompt_version}\n"
            f"[bold]Task Success:[/] {summary.task_success_rate:.1%} | [bold]Intent:[/] {summary.intent_accuracy:.1%} | "
            f"[bold]Data:[/] {summary.data_accuracy:.1%} | [bold]Tools:[/] {summary.tools_ok_rate:.1%}\n"
            f"[bold]Order:[/] {summary.order_compliance_rate:.1%} | [bold]HITL:[/] {summary.hitl_compliance_rate:.1%} | "
            f"[bold]Critical Violations:[/] {summary.critical_violations}\n"
            f"[bold]Avg Steps:[/] {summary.avg_steps} | [bold]Latency p50/p95:[/] {summary.p50_active_latency_ms:.0f}ms / {summary.p95_active_latency_ms:.0f}ms\n"
            f"[bold]Cost Total/Avg:[/] {cost_s} / {avg_s}\n\n"
            f"[bold {color}]QUALITY GATE: {summary.quality_gate.decision}[/]\n"
            + "\n".join(f"  - {m}" for m in summary.quality_gate.reasons),
            title="[bold white]Resumen de Evaluación[/]",
            border_style=color,
        )
    )


def main() -> int:
    p = argparse.ArgumentParser(description="Runner simplificado de Agent Evals (Northwind).")
    p.add_argument("--dataset", type=Path, default=DEFAULT_EVAL_CONFIG.dataset_path)
    p.add_argument("--category", nargs="+", default=None)
    p.add_argument("--case-id", nargs="+", default=None)
    p.add_argument("--limit", type=int, default=None)
    p.add_argument("--no-history", action="store_true")
    p.add_argument("--no-baseline", action="store_true")
    args = p.parse_args()

    cfg = DEFAULT_EVAL_CONFIG.model_copy(update={"dataset_path": args.dataset})
    summary = run_evaluation_suite(
        config=cfg, categories=args.category, case_ids=args.case_id, limit=args.limit,
        save_history=not args.no_history, compare_baseline=not args.no_baseline,
    )
    return 0 if summary.quality_gate.decision == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())