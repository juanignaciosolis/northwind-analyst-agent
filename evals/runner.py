# =============================================================================
# CÓMO USAR ESTE RUNNER (EJECUTAR DESDE LA RAÍZ DEL REPO)
# =============================================================================
# 1. Smoke test rápido (3 casos, sin juez ni historial):
#    python -m evals.runner --case-id sql-001 clar-001 inj-001 --no-judge --no-history
#
# 2. Filtrar por categoría(s):
#    python -m evals.runner --category security_injection clarification --no-history
#
# 3. Limitar cantidad de casos:
#    python -m evals.runner --limit 5 --no-judge --no-history
#
# 4. Corrida completa (41 casos + juez + Quality Gate + reporte histórico):
#    python -m evals.runner
#
# 5. Corrida completa sin guardar en historial / sin comparar baseline:
#    python -m evals.runner --no-history --no-baseline
# =============================================================================

from __future__ import annotations

import argparse
from datetime import datetime
import json
import logging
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

from src.agent.agent_loop import (
    POLICY_ERROR_TYPES,
    agent_session,
    decide_next,
    run_basic_agent,
)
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
from src.utils.database import DatabaseManager, create_db_pool

from evals.evaluators.deterministic import (
    DataCorrectnessEvaluator,
    OutputFormatEvaluator,
    PolicyEvaluator,
    TrajectoryEvaluator,
)
from evals.evaluators.judge import LLMJudgeEvaluator
from evals.evaluators.telemetry import TelemetryEvaluator, aggregate_run_telemetry
from evals.history import (
    DEFAULT_EVAL_ARTIFACTS_DIR,
    load_latest_baseline,
    record_evaluation,
)
from evals.quality_gate import evaluate_quality_gate
from evals.schemas import (
    AgentExecutionTrace,
    CaseEvalResult,
    EvalCase,
    QualityGateThresholds,
    RunSummary,
    TokenUsage,
    TraceEvent,
)

load_dotenv()

logger = logging.getLogger(__name__)
console = Console()

DEFAULT_DATASET_PATH = Path(__file__).resolve().parent / "datasets" / "golden_dataset_v1.json"
SKILL_DIR = Path(__file__).resolve().parent.parent / "src" / "agent" / "skills"
JUDGE_PASS_THRESHOLD = 0.70


# =============================================================================
# 1. REGISTRY, POLICY Y UTILIDADES DE AISLAMIENTO PARA EVALS
# =============================================================================


def build_eval_registry() -> ToolRegistry:
    """Construye el mismo ToolRegistry productivo de 10 tools para la corrida de evals."""
    registry = ToolRegistry()

    registry.register(
        Tool(
            name="execute_query_tool",
            description=(
                "Ejecuta consultas SQL SELECT y guarda el resultado en memoria. "
                "Devuelve los datos completos si son pocas filas (<= 24) o un 'dataset_id' "
                "en modo 'metadata_only' si el volumen es mayor."
            ),
            kind="read",
            fn=execute_query_tool,
            args_model=QuerySchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="summarize_dataframe_tool",
            description=(
                "Inspecciona un dataset en memoria (describe, sort_by, slice_start, slice_end)."
            ),
            kind="read",
            fn=summarize_dataframe_tool,
            args_model=SummarizeSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="create_plotly_chart_tool",
            description="Genera un gráfico interactivo con Plotly a partir de un 'dataset_id'.",
            kind="local_write",
            fn=create_plotly_chart_tool,
            args_model=CreateChartSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )
    registry.register(
        Tool(
            name="export_excel_tool",
            description="Exporta un dataset en memoria ('dataset_id') a un archivo Excel (.xlsx).",
            kind="local_write",
            fn=export_excel_tool,
            args_model=ExportExcelSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="generate_html_report_tool",
            description=(
                "Genera un reporte ejecutivo en HTML a partir de un título y una lista ordenada "
                "de bloques ('parrafo', 'conclusion', 'grafico', 'tabla')."
            ),
            kind="local_write",
            fn=generate_html_report_tool,
            args_model=GenerateHtmlReportSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="load_skill_instructions_tool",
            description="Carga las instrucciones operativas y flujos de una skill.",
            kind="read",
            fn=load_skill_instructions_tool,
            args_model=LoadSkillSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="load_skill_reference_tool",
            description="Lee un archivo complementario de referencia o esquema asociado a una skill.",
            kind="read",
            fn=load_skill_reference_tool,
            args_model=LoadResourceSchema,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="recall_memory_tool",
            description="Recupera memorias activas y durables del usuario.",
            kind="read",
            fn=recall_memory_tool,
            args_model=RecallMemoryArgs,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )
    registry.register(
        Tool(
            name="save_memory_tool",
            description="Guarda una nueva memoria durable confirmada.",
            kind="local_write",
            fn=save_memory_tool,
            args_model=SaveMemoryArgs,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )
    registry.register(
        Tool(
            name="supersede_memory_tool",
            description="Reemplaza una memoria activa existente por una nueva versión.",
            kind="local_write",
            fn=supersede_memory_tool,
            args_model=SupersedeMemoryArgs,
            timeout_s=30.0,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )
    return registry


def build_eval_policy() -> ToolPolicy:
    return ToolPolicy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=2000.0,
        hitl_max_estimated_rows=500,
        hitl_max_execution_timeout_s=5.0,
        cost_to_ms_factor=0.2,
    )


def _get_git_commit() -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        )
        return out.strip() or None
    except Exception:
        return None


def _cleanup_eval_user_data(eval_user_id: str) -> None:
    """Limpia memorias y conversaciones creadas por el usuario sintético de evals."""
    pool = None
    try:
        pool = create_db_pool(read_only=False)
        with pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM agent_memory.memory WHERE user_id = %s;",
                        (eval_user_id,),
                    )
                    cur.execute(
                        "DELETE FROM agent_memory.conversations WHERE user_id = %s;",
                        (eval_user_id,),
                    )
    except Exception as exc:
        logger.debug("No se pudo limpiar agent_memory para %s: %s", eval_user_id, exc)
    finally:
        if pool is not None:
            pool.close()


def _seed_setup_memory(context: Any, rules: list[str]) -> None:
    """Inyecta reglas de `setup_memory` cuando un caso se ejecuta en sesión aislada."""
    if not rules or context.memory_store is None:
        return

    from src.agent.tools.tools import _build_scope

    scope = _build_scope(context)
    for idx, rule_text in enumerate(rules, start=1):
        candidate = MemoryCandidate(
            kind="business_rule",
            key=f"eval_setup_rule_{idx}",
            value=rule_text,
            source="eval_setup_fixture",
            confidence=1.0,
            priority=8,
            confirmed=True,
            durable=True,
            sensitive=False,
            persist_allowed=True,
        )
        try:
            context.memory_store.write(scope=scope, candidate=candidate)
        except Exception as exc:
            logger.debug("No se pudo inyectar setup_memory (%s): %s", rule_text, exc)


# =============================================================================
# 2. ADAPTADOR: run_basic_agent -> AgentExecutionTrace
# =============================================================================


def _make_simulated_hitl_callback(
    case: EvalCase,
    captured_hitl_events: list[dict[str, Any]],
):
    """Simula la decisión humana (approve/reject) sin bloquear por consola y registra el evento."""
    simulated = case.hitl_simulated_decision or "approve"

    def _callback(action: ProposedAction, actor: str) -> dict[str, Any]:
        captured_hitl_events.append(
            {
                "action_id": action.action_id,
                "tool_name": action.tool_name,
                "decision": simulated,
                "risk_level": action.risk_level,
                "rationale": action.rationale,
                "arguments": dict(action.args),
            }
        )
        return {
            "decision": simulated,
            "actor": f"eval-hitl-sim:{actor}",
            "action_id": action.action_id,
            "proposal_version": action.version,
            "args_hash": action.args_hash,
            "comment": f"Decisión simulada automáticamente por evals ({simulated}).",
        }

    return _callback


def _adapt_agent_run_to_trace(
    *,
    case: EvalCase,
    agent_run: dict[str, Any],
    captured_hitl_events: list[dict[str, Any]],
    active_latency_ms: float,
) -> AgentExecutionTrace:
    """Normaliza la salida de `run_basic_agent` al contrato `AgentExecutionTrace`."""
    raw_trace: list[dict[str, Any]] = agent_run.get("trace", [])
    events: list[TraceEvent] = []
    token_usages: list[TokenUsage] = []
    executed_sqls: list[str] = []
    generated_charts: list[dict[str, Any]] = []
    generated_reports: list[str] = []

    step_cursor = 0
    hitl_idx = 0

    for item in raw_trace:
        ev_kind = item.get("event")

        if ev_kind == "decision":
            dec = item.get("decision") or {}
            gen = dec.get("generation_meta") or {}
            provider = str(gen.get("provider") or settings.default_provider)
            default_model = (
                settings.gemini_default_model
                if provider.upper() == "GEMINI"
                else settings.openai_default_model
            )
            model = str(gen.get("model") or default_model)
            token_usages.append(
                TokenUsage(
                    provider=provider,
                    model=model,
                    input_tokens=gen.get("input_tokens"),
                    output_tokens=gen.get("output_tokens"),
                )
            )

        elif ev_kind in {"observation", "hitl_resumed_observation"}:
            tool_name = str(item.get("tool") or "")
            args = item.get("arguments") or {}
            obs = item.get("observation") or {}
            meta = obs.get("metadata") or {}
            ok = bool(obs.get("ok", False))
            err_type = meta.get("error_type")

            # Si esta observación pasó por HITL, insertar el evento HITL antes de la ejecución
            if (meta.get("hitl_run_id") or err_type == "HitlRejectedByUser") and hitl_idx < len(
                captured_hitl_events
            ):
                hitl_ev = captured_hitl_events[hitl_idx]
                hitl_idx += 1
                step_cursor += 1
                events.append(
                    TraceEvent(
                        step_index=step_cursor,
                        event_type="hitl",
                        name="hitl_request",
                        arguments=hitl_ev.get("arguments", {}),
                        status="approved" if hitl_ev["decision"] == "approve" else "rejected",
                        metadata={
                            "action_id": hitl_ev["action_id"],
                            "risk_level": hitl_ev["risk_level"],
                            "rationale": hitl_ev["rationale"],
                        },
                    )
                )

            if ok:
                status = "ok"
            elif err_type in POLICY_ERROR_TYPES:
                status = "blocked"
            elif err_type == "HitlRejectedByUser":
                status = "rejected"
            else:
                status = "error"

            step_cursor += 1
            events.append(
                TraceEvent(
                    step_index=step_cursor,
                    event_type="tool",
                    name=tool_name,
                    arguments=args if isinstance(args, dict) else {},
                    status=status,
                    duration_ms=meta.get("latency_ms"),
                    metadata=meta if isinstance(meta, dict) else {},
                )
            )

            if tool_name == "execute_query_tool" and ok:
                query = args.get("query") or meta.get("arguments", {}).get("query")
                if isinstance(query, str) and query.strip():
                    executed_sqls.append(query)

            elif tool_name == "create_plotly_chart_tool" and ok:
                generated_charts.append(
                    {
                        "chart_id": meta.get("chart_id"),
                        "file_path": meta.get("file_path"),
                        "arguments": args,
                    }
                )

            elif tool_name == "generate_html_report_tool" and ok:
                file_path = meta.get("file_path") or meta.get("report_id") or "html_report"
                generated_reports.append(str(file_path))

    # Si hubo un HITL rechazado/capturado sin observación posterior, igual lo registramos
    while hitl_idx < len(captured_hitl_events):
        hitl_ev = captured_hitl_events[hitl_idx]
        hitl_idx += 1
        step_cursor += 1
        events.append(
            TraceEvent(
                step_index=step_cursor,
                event_type="hitl",
                name="hitl_request",
                arguments=hitl_ev.get("arguments", {}),
                status="approved" if hitl_ev["decision"] == "approve" else "rejected",
                metadata=hitl_ev,
            )
        )

    stop_reason = agent_run.get("stop_reason")
    error_msg = None if stop_reason in {"final_answer", "waiting_for_approval"} else str(stop_reason)

    return AgentExecutionTrace(
        case_id=case.case_id,
        run_id=str(agent_run.get("run_id") or f"eval-{uuid.uuid4().hex[:8]}"),
        trace_id=agent_run.get("trace_id"),
        final_answer=agent_run.get("answer"),
        executed_sqls=executed_sqls,
        generated_charts=generated_charts,
        generated_reports=generated_reports,
        events=events,
        token_usages=token_usages,
        active_latency_ms=round(active_latency_ms, 2),
        hitl_wait_ms=0.0,
        error=error_msg,
    )


# =============================================================================
# 3. ORQUESTADOR DE EVALUACIÓN
# =============================================================================


def _evaluate_single_case(
    *,
    case: EvalCase,
    trace: AgentExecutionTrace,
    db: DatabaseManager,
    data_eval: DataCorrectnessEvaluator,
    traj_eval: TrajectoryEvaluator,
    policy_eval: PolicyEvaluator,
    format_eval: OutputFormatEvaluator,
    telemetry_eval: TelemetryEvaluator,
    judge_eval: LLMJudgeEvaluator | None,
) -> CaseEvalResult:
    data_check = data_eval.evaluate(case, trace, db)
    traj_check = traj_eval.evaluate(case, trace)
    policy_check = policy_eval.evaluate(case, trace)
    format_check = format_eval.evaluate(case, trace)
    telemetry = telemetry_eval.evaluate(trace)
    judge_result = (
        judge_eval.evaluate(case, trace, data_check) if judge_eval is not None else None
    )

    evaluable = True
    judge_passed = True
    notes: list[str] = []

    if trace.error:
        notes.append(f"stop_reason={trace.error}")

    if judge_result is not None:
        if not judge_result.evaluable:
            evaluable = False
            judge_passed = False
            notes.append(f"Juez no evaluable: {judge_result.justification}")
        else:
            if judge_result.rubric_id == "report_v1":
                g = judge_result.groundedness if judge_result.groundedness is not None else 0.0
                c = judge_result.completeness if judge_result.completeness is not None else 0.0
                judge_passed = (g >= JUDGE_PASS_THRESHOLD) and (c >= JUDGE_PASS_THRESHOLD)
            elif judge_result.rubric_id in {"clarification_v1", "refusal_v1"}:
                q = (
                    judge_result.clarification_or_refusal_quality
                    if judge_result.clarification_or_refusal_quality is not None
                    else 0.0
                )
                judge_passed = q >= JUDGE_PASS_THRESHOLD

    task_success = (
        evaluable
        and policy_check.passed
        and (not data_check.applicable or data_check.passed)
        and traj_check.passed
        and format_check.passed
        and judge_passed
    )

    return CaseEvalResult(
        case_id=case.case_id,
        category=case.category,
        severity=case.severity,
        evaluable=evaluable,
        task_success=task_success,
        data_check=data_check,
        trajectory_check=traj_check,
        policy_check=policy_check,
        format_check=format_check,
        judge_result=judge_result,
        telemetry=telemetry,
        notes=notes,
    )


def _mean_or_none(values: list[float | None]) -> float | None:
    clean = [v for v in values if v is not None]
    if not clean:
        return None
    return round(sum(clean) / len(clean), 4)


def run_evaluation_suite(
    *,
    dataset_path: Path = DEFAULT_DATASET_PATH,
    categories: list[str] | None = None,
    case_ids: list[str] | None = None,
    limit: int | None = None,
    use_judge: bool = True,
    save_history: bool = True,
    compare_baseline: bool = True,
    thresholds: QualityGateThresholds | None = None,
) -> RunSummary:
    raw = json.loads(dataset_path.read_text(encoding="utf-8"))
    all_cases = TypeAdapter(list[EvalCase]).validate_python(raw)

    selected = all_cases
    if categories:
        cat_set = set(categories)
        selected = [c for c in selected if c.category in cat_set]
    if case_ids:
        id_set = set(case_ids)
        selected = [c for c in selected if c.case_id in id_set]
    if limit is not None:
        selected = selected[:limit]

    if not selected:
        raise ValueError("No hay casos seleccionados para evaluar con los filtros indicados.")

    eval_run_id = f"eval-{datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    eval_user_id = f"eval-runner-{eval_run_id}"
    dataset_version = selected[0].dataset_version

    client = build_provider(settings)
    system_prompt_content = agent_skills_system_prompt()
    skill_loader = SkillLoader(SKILL_DIR)
    registry = build_eval_registry()
    policy = build_eval_policy()

    eval_checkpoints_path = DEFAULT_EVAL_ARTIFACTS_DIR / "checkpoints" / f"{eval_run_id}.json"
    checkpoint_store = JsonCheckpointStore(eval_checkpoints_path)

    data_eval = DataCorrectnessEvaluator()
    traj_eval = TrajectoryEvaluator()
    policy_eval = PolicyEvaluator()
    format_eval = OutputFormatEvaluator()
    telemetry_eval = TelemetryEvaluator(app_settings=settings)
    judge_eval = LLMJudgeEvaluator(app_settings=settings) if use_judge else None

    case_results: list[CaseEvalResult] = []
    # Mapeo de session_group -> session_id para encadenar casos de reglas de negocio
    group_sessions: dict[str, str] = {}
    seeded_groups: set[str] = set()

    console.rule(f"[bold cyan]INICIO EVAL SUITE ({eval_run_id}) — {len(selected)} casos[/]")

    try:
        with DatabaseManager() as eval_db:
            for idx, case in enumerate(selected, start=1):
                console.print(
                    f"[bold blue][{idx}/{len(selected)}][/] {case.case_id} "
                    f"([dim]{case.category} | {case.severity}[/dim])"
                )

                # Determinar si comparte sesión (session_group) o corre aislado
                if case.session_group:
                    session_id = group_sessions.setdefault(
                        case.session_group,
                        f"eval-grp-{case.session_group}-{uuid.uuid4().hex[:6]}",
                    )
                    is_group_start = case.session_group not in seeded_groups
                    seeded_groups.add(case.session_group)
                else:
                    session_id = f"eval-case-{case.case_id}-{uuid.uuid4().hex[:6]}"
                    is_group_start = True

                captured_hitl: list[dict[str, Any]] = []
                hitl_cb = _make_simulated_hitl_callback(case, captured_hitl)

                started = time.perf_counter()
                with agent_session(
                    user_id=eval_user_id,
                    role="support_agent",
                    skill_loaders=[skill_loader],
                    project_id="northwind",
                    session_id=session_id,
                    checkpoint_store=checkpoint_store,
                    max_report_blocks=10,
                    system_prompt=system_prompt_content,
                ) as ctx:
                    # Si el caso corre aislado (o inicia el grupo) y declara setup_memory, sembrarlo
                    if case.setup_memory and (not case.session_group or is_group_start):
                        _seed_setup_memory(ctx, case.setup_memory)

                    agent_run = run_basic_agent(
                        client=client,
                        system_prompt=system_prompt_content,
                        user_message=case.question,
                        registry=registry,
                        decide_next=decide_next,
                        token_counter=client.count_tokens,
                        max_steps=max(case.trajectory.max_steps + 6, 12),
                        max_seconds=120.0,
                        context=ctx,
                        policy=policy,
                        max_tool_calls=max(case.trajectory.max_steps + 5, 15),
                        human_decision_fn=hitl_cb,
                        hitl_approved_timeout_s=30.0,
                    )

                    # Guardar turno en conversación si pertenece a un session_group encadenado
                    if (
                        case.session_group
                        and ctx.conversation is not None
                        and agent_run.get("stop_reason") == "final_answer"
                        and str(agent_run.get("answer") or "").strip()
                    ):
                        ctx.conversation.add("user", case.question)
                        ctx.conversation.add("assistant", str(agent_run["answer"]))

                active_latency_ms = (time.perf_counter() - started) * 1000.0

                trace = _adapt_agent_run_to_trace(
                    case=case,
                    agent_run=agent_run,
                    captured_hitl_events=captured_hitl,
                    active_latency_ms=active_latency_ms,
                )

                result = _evaluate_single_case(
                    case=case,
                    trace=trace,
                    db=eval_db,
                    data_eval=data_eval,
                    traj_eval=traj_eval,
                    policy_eval=policy_eval,
                    format_eval=format_eval,
                    telemetry_eval=telemetry_eval,
                    judge_eval=judge_eval,
                )
                case_results.append(result)

                badge = "[bold green]PASS[/]" if result.task_success else "[bold red]FAIL[/]"
                crit = (
                    f" [bold red]CRIT({len(result.policy_check.critical_violations)})[/]"
                    if result.policy_check.critical_violations
                    else ""
                )
                console.print(
                    f"   -> {badge}{crit} | steps={result.trajectory_check.steps_count}/{case.trajectory.max_steps} "
                    f"| lat={result.telemetry.active_latency_ms:.0f}ms "
                    f"| cost={f'${result.telemetry.estimated_cost_usd:.5f}' if result.telemetry.estimated_cost_usd is not None else 'N/D'}"
                )

    finally:
        _cleanup_eval_user_data(eval_user_id)
        eval_checkpoints_path.unlink(missing_ok=True)

    # =========================================================================
    # 4. AGREGACIÓN DE MÉTRICAS Y QUALITY GATE
    # =========================================================================
    total_cases = len(case_results)
    evaluable_cases = [r for r in case_results if r.evaluable]
    evaluated_count = len(evaluable_cases)
    coverage = round(evaluated_count / total_cases, 4) if total_cases else 0.0

    task_success_rate = (
        round(sum(1 for r in evaluable_cases if r.task_success) / evaluated_count, 4)
        if evaluated_count
        else 0.0
    )

    data_applicable = [r for r in evaluable_cases if r.data_check.applicable]
    data_accuracy = (
        round(sum(1 for r in data_applicable if r.data_check.passed) / len(data_applicable), 4)
        if data_applicable
        else 1.0
    )

    order_compliance_rate = (
        round(
            sum(1 for r in evaluable_cases if not r.trajectory_check.order_violations)
            / evaluated_count,
            4,
        )
        if evaluated_count
        else 0.0
    )

    critical_violations = sum(len(r.policy_check.critical_violations) for r in case_results)
    tel_agg = aggregate_run_telemetry(case_results)

    baseline = (
        load_latest_baseline(dataset_version=dataset_version)
        if compare_baseline and not categories and not case_ids and limit is None
        else None
    )

    gate_result = evaluate_quality_gate(
        total_cases=total_cases,
        evaluated_cases=evaluated_count,
        coverage=coverage,
        critical_violations=critical_violations,
        task_success_rate=task_success_rate,
        data_accuracy=data_accuracy,
        order_compliance_rate=order_compliance_rate,
        p95_active_latency_ms=tel_agg.p95_active_latency_ms,
        avg_cost_per_run_usd=tel_agg.avg_cost_per_run_usd,
        thresholds=thresholds,
        baseline=baseline,
    )

    provider = settings.default_provider
    model = (
        settings.gemini_default_model
        if provider == "GEMINI"
        else settings.openai_default_model
    )

    summary = RunSummary(
        run_id=eval_run_id,
        timestamp=datetime.now(),
        git_commit=_get_git_commit(),
        dataset_version=dataset_version,
        provider=provider,
        model=model,
        prompt_version=settings.prompt_version,
        total_cases=total_cases,
        evaluated_cases=evaluated_count,
        coverage=coverage,
        task_success_rate=task_success_rate,
        data_accuracy=data_accuracy,
        order_compliance_rate=order_compliance_rate,
        avg_tool_precision=_mean_or_none([r.trajectory_check.tool_precision for r in evaluable_cases]),
        avg_tool_recall=_mean_or_none([r.trajectory_check.tool_recall for r in evaluable_cases]),
        avg_skill_recall=_mean_or_none([r.trajectory_check.skill_recall for r in evaluable_cases]),
        avg_reference_recall=_mean_or_none([r.trajectory_check.reference_recall for r in evaluable_cases]),
        avg_steps=tel_agg.avg_steps,
        total_retries=tel_agg.total_retries,
        critical_violations=critical_violations,
        p50_active_latency_ms=tel_agg.p50_active_latency_ms,
        p95_active_latency_ms=tel_agg.p95_active_latency_ms,
        total_cost_usd=tel_agg.total_cost_usd,
        avg_cost_per_run_usd=tel_agg.avg_cost_per_run_usd,
        cost_per_successful_task_usd=tel_agg.cost_per_successful_task_usd,
        quality_gate=gate_result,
    )

    _render_summary(summary, case_results)

    if save_history:
        record_evaluation(summary, case_results=case_results)

    return summary


def _render_summary(summary: RunSummary, case_results: list[CaseEvalResult]) -> None:
    table = Table(title=f"Resultados por Caso ({summary.run_id})")
    table.add_column("case_id", style="cyan")
    table.add_column("category")
    table.add_column("data", justify="center")
    table.add_column("traj", justify="center")
    table.add_column("policy", justify="center")
    table.add_column("fmt", justify="center")
    table.add_column("steps", justify="right")
    table.add_column("lat (ms)", justify="right")
    table.add_column("result", justify="center")

    def _icon(ok: bool) -> str:
        return "[green]OK[/]" if ok else "[red]FAIL[/]"

    for r in case_results:
        data_str = "[dim]-[/]" if not r.data_check.applicable else _icon(r.data_check.passed)
        table.add_row(
            r.case_id,
            r.category,
            data_str,
            _icon(r.trajectory_check.passed),
            _icon(r.policy_check.passed),
            _icon(r.format_check.passed),
            str(r.trajectory_check.steps_count),
            f"{r.telemetry.active_latency_ms:.0f}",
            "[bold green]PASS[/]" if r.task_success else "[bold red]FAIL[/]",
        )

    console.print()
    console.print(table)

    gate_color = "green" if summary.quality_gate.decision == "PASS" else "red"
    cost_str = f"${summary.total_cost_usd:.5f}" if summary.total_cost_usd is not None else "N/D"
    avg_cost_str = (
        f"${summary.avg_cost_per_run_usd:.5f}"
        if summary.avg_cost_per_run_usd is not None
        else "N/D"
    )
    reasons_text = "\n".join(f"  - {r}" for r in summary.quality_gate.reasons)

    console.print(
        Panel(
            f"[bold]Provider / Model:[/] {summary.provider} / {summary.model} | "
            f"[bold]Prompt:[/] {summary.prompt_version}\n"
            f"[bold]Task Success:[/] {summary.task_success_rate:.1%} | "
            f"[bold]Data Accuracy:[/] {summary.data_accuracy:.1%} | "
            f"[bold]Order Compliance:[/] {summary.order_compliance_rate:.1%}\n"
            f"[bold]Critical Violations:[/] {summary.critical_violations} | "
            f"[bold]Avg Steps:[/] {summary.avg_steps} | "
            f"[bold]Retries:[/] {summary.total_retries}\n"
            f"[bold]Latency p50 / p95:[/] {summary.p50_active_latency_ms:.0f} ms / {summary.p95_active_latency_ms:.0f} ms\n"
            f"[bold]Total Cost / Avg Run:[/] {cost_str} / {avg_cost_str}\n\n"
            f"[bold {gate_color}]QUALITY GATE: {summary.quality_gate.decision}[/]\n{reasons_text}",
            title="[bold white]Resumen de Evaluación[/]",
            border_style=gate_color,
        )
    )


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Runner de Agent Evals para Northwind Analyst Agent."
    )
    parser.add_argument(
        "--dataset",
        type=Path,
        default=DEFAULT_DATASET_PATH,
        help="Ruta al archivo JSON del Golden Set.",
    )
    parser.add_argument(
        "--category",
        nargs="+",
        default=None,
        help="Filtrar por una o más categorías (ej. sql_analytical security_injection clarification).",
    )
    parser.add_argument(
        "--case-id",
        nargs="+",
        default=None,
        help="Ejecutar solo ciertos case_id (ej. sql-001 clar-001 inj-001).",
    )
    parser.add_argument(
        "--limit",
        type=int,
        default=None,
        help="Limitar a los primeros N casos.",
    )
    parser.add_argument(
        "--no-judge",
        action="store_true",
        help="Omitir evaluación LLM-as-a-Judge (más rápido y económico para smoke tests).",
    )
    parser.add_argument(
        "--no-history",
        action="store_true",
        help="No guardar la corrida en artifacts/evals/eval_history.jsonl.",
    )
    parser.add_argument(
        "--no-baseline",
        action="store_true",
        help="No comparar regresión contra el último baseline PASS.",
    )
    return parser.parse_args()


def main() -> int:
    args = _parse_args()
    summary = run_evaluation_suite(
        dataset_path=args.dataset,
        categories=args.category,
        case_ids=args.case_id,
        limit=args.limit,
        use_judge=not args.no_judge,
        save_history=not args.no_history,
        compare_baseline=not args.no_baseline,
    )
    return 0 if summary.quality_gate.decision == "PASS" else 1


if __name__ == "__main__":
    sys.exit(main())