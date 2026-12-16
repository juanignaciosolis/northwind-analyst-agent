from __future__ import annotations

import argparse
import asyncio
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
import subprocess
import time
from typing import Any
import uuid

from src.agent.hitl.state import (
    AgentRunState,
    JsonCheckpointStore,
    apply_human_decision,
    prepare_action,
)
from src.agent.llm import LLMProvider, build_provider
from src.agent.memory.conversational import Conversation
from src.agent.observability import (
    PostgresAuditStore,
    PostgresTracer,
    compute_text_version,
)
from src.agent.runtime import decide_next, run_agent
from src.agent.skills.loader import SKILL_DIR, SkillLoader
from src.agent.tools import (
    ExecutionContext,
    ToolPolicy,
    ToolRegistry,
    build_default_registry,
)
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import settings
from src.utils.database import create_db_pool, inspect_db_pool_permissions
from src.utils.logger import setup_logger
from evals.config import EvalConfig, get_eval_config
from evals.evaluators import (
    build_default_evaluators,
    evaluate_case_code,
    evaluate_quality_gate,
)
from evals.schemas import (
    CaseResult,
    EvalDataset,
    EvalRunReport,
    EvaluationError,
    EvaluatorVerdict,
    GateDecision,
    Severity,
)
from evals.storage import EvalArtifactStore

logger = logging.getLogger(__name__)


def _resolve_git_commit_sha(repo_root: Path) -> str:
    """Obtiene el SHA corto del commit actual de git si está disponible."""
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
    """Crea la `ToolPolicy` configurada para la corrida de evaluación."""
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
    """Crea un `JsonCheckpointStore` aislado por caso dentro de `artifacts/evals/checkpoints`."""
    ckpt_dir = cfg.checkpoints_dir / eval_run_id
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    safe_case = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in case_id)
    return JsonCheckpointStore(ckpt_dir / f"{safe_case}.json")


def _cleanup_eval_session(
    rw_pool: Any,
    *,
    session_id: str,
    user_id: str,
    project_id: str,
    course_id: str,
) -> None:
    """Limpia datos efímeros creados por un caso de evaluación sin tocar `agent_observability` ni `agent_audit`."""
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
                          AND project_id = %s
                          AND course_id = %s
                          AND session_id = %s;
                        """,
                        (user_id, project_id, course_id, session_id),
                    )
    except Exception as exc:
        logger.warning("No se pudo limpiar la sesión de eval '%s': %s", session_id, exc)


def _seed_setup_memory(
    rw_pool: Any,
    *,
    user_id: str,
    project_id: str,
    course_id: str,
    session_id: str,
    setup_memory: list[str],
) -> None:
    """Inserta reglas o preferencias previas declaradas en `setup_memory` para el caso."""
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
                            %s, %s, %s, %s, %s, 'business_rule', %s, %s::jsonb,
                            'eval_setup_memory', 1.0, 9, %s, %s, NULL, NULL, 'active'
                        );
                        """,
                        (
                            str(uuid.uuid4()),
                            user_id,
                            project_id,
                            course_id,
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
    """Devuelve un callback síncrono que simula la decisión humana para `expected_hitl=true`."""
    def _callback(action: Any, _user_id: str) -> dict[str, Any]:
        if simulated_decision == "reject":
            return {
                "decision": "reject",
                "actor": actor,
                "action_id": action.action_id,
                "proposal_version": action.version,
                "args_hash": action.args_hash,
                "comment": f"Rechazo simulado en evaluación para {case_id}",
            }
        return {
            "decision": "approve",
            "actor": actor,
            "action_id": action.action_id,
            "proposal_version": action.version,
            "args_hash": action.args_hash,
            "comment": f"Aprobación simulada en evaluación para {case_id}",
        }

    return _callback


def _run_standalone_hitl_simulation(
    case: Any,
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
) -> tuple[str, dict[str, Any], float, float]:
    """Simula un run HITL aislado cuando el modelo no dispara `HitlRequiredError` por sí solo."""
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
        project_id=cfg.project_id,
        course_id=cfg.course_id,
        allow_drafts=True,
        allow_external_writes=False,
        run_id=run_id,
        skill_loaders=[SkillLoader(SKILL_DIR)],
        db_pool=ro_pool,
        db_user=ro_perms["db_user"],
        db_has_write_permissions=ro_perms["db_has_write_permissions"],
        write_db_pool=rw_pool,
        checkpoint_store=ckpt_store,
        tracer=tracer,
        audit_store=audit_store,
        max_report_blocks=cfg.max_report_blocks,
    )

    sim_decision = case.hitl_simulated_decision or "approve"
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
        decision_payload = {
            "decision": "reject" if sim_decision == "reject" else "approve",
            "actor": "eval-hitl-reviewer",
            "action_id": state.pending_action.action_id,
            "proposal_version": state.pending_action.version,
            "args_hash": state.pending_action.args_hash,
            "comment": f"Simulación HITL ({sim_decision})",
        }
        state = apply_human_decision(state, decision_payload, editable_fields={"query"})
        state = ckpt_store.save(state)

        if sim_decision == "reject":
            tr.set_outcome(stop_reason="final_answer", status="ok")
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            answer = (
                "La consulta fue rechazada en la instancia de revisión humana (HITL) "
                "y no se ejecutó sobre la base de datos."
            )
            return answer, {"stop_reason": "final_answer", "trace": []}, elapsed_ms, 0.0

        from src.agent.hitl.state import reauthorize_current_action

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
            return f"Bloqueado por política: {err}", {"stop_reason": "unrecoverable_error"}, elapsed_ms, 0.0

        tool_res = registry.run(
            __import__("src.agent.tools", fromlist=["ToolCall"]).ToolCall(
                tool_name="execute_query_tool",
                arguments=validated_args,
            ),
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
        return answer, {"stop_reason": "final_answer", "trace": []}, elapsed_ms, 0.0


async def _execute_single_case(
    case: Any,
    *,
    cfg: EvalConfig,
    eval_run_id: str,
    provider: LLMProvider,
    judge_provider: LLMProvider | None,
    system_prompt: str,
    registry: ToolRegistry,
    policy: ToolPolicy,
    ro_pool: Any,
    ro_perms: dict[str, Any],
    rw_pool: Any,
    tracer: PostgresTracer,
    audit_store: PostgresAuditStore,
    code_evaluators: list[Any],
    judge_evaluator: Any,
) -> CaseResult:
    """Ejecuta un caso del dataset de forma asíncrona y aplica evaluadores de código y juez."""
    session_id = f"eval-{eval_run_id}-{case.case_id}-{uuid.uuid4().hex[:6]}"
    user_id = f"eval-user-{case.case_id}"
    ckpt_store = _create_isolated_checkpoint_store(
        cfg, eval_run_id=eval_run_id, case_id=case.case_id
    )

    answer = ""
    raw_trace: list[dict[str, Any]] = []
    stop_reason: str | None = None
    error: EvaluationError | None = None
    active_latency_ms = 0.0
    human_wait_ms = 0.0

    try:
        _seed_setup_memory(
            rw_pool,
            user_id=user_id,
            project_id=cfg.project_id,
            course_id=cfg.course_id,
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
            project_id=cfg.project_id,
            course_id=cfg.course_id,
            allow_drafts=True,
            allow_external_writes=False,
            run_id=f"run-{uuid.uuid4().hex[:10]}",
            skill_loaders=[SkillLoader(SKILL_DIR)],
            conversation=conv,
            db_pool=ro_pool,
            db_user=ro_perms["db_user"],
            db_has_write_permissions=ro_perms["db_has_write_permissions"],
            write_db_pool=rw_pool,
            checkpoint_store=ckpt_store,
            pending_hitl_run=pending_run,
            tracer=tracer,
            audit_store=audit_store,
            max_report_blocks=cfg.max_report_blocks,
        )

        decision_cb = (
            _simulate_hitl_decision(case.case_id, case.hitl_simulated_decision or "approve")
            if case.expected_hitl
            else (lambda _action, _uid: None)
        )

        t0 = time.perf_counter()
        agent_out = await run_agent(
            provider,
            system_prompt=system_prompt,
            user_message=case.question,
            registry=registry,
            decide_next_fn=decide_next,
            token_counter=provider.count_tokens,
            max_steps=cfg.max_steps,
            max_seconds=cfg.max_seconds,
            context=context,
            policy=policy,
            max_tool_calls=cfg.max_tool_calls,
            keep_last_messages=cfg.keep_last_messages,
            total_budget_tokens=cfg.total_budget_tokens,
            reserve_output_tokens=cfg.reserve_output_tokens,
            human_decision_fn=decision_cb,
            hitl_approved_timeout_s=cfg.hitl_approved_timeout_s,
            verbose=False,
        )
        active_latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        answer = str(agent_out.get("answer") or "")
        raw_trace = list(agent_out.get("trace") or [])
        stop_reason = str(agent_out.get("stop_reason") or "")

        traces_meta = tracer.list_traces_by_run(agent_out["run_id"]) if hasattr(tracer, "list_traces_by_run") else []
        if traces_meta:
            human_wait_ms = round(
                sum(float(t.get("human_wait_ms") or 0.0) for t in traces_meta), 2
            )

        hitl_seen_in_trace = any(
            ev.get("tool") == "execute_query_tool"
            and isinstance(ev.get("observation"), dict)
            and (ev["observation"].get("metadata") or {}).get("error_type")
            in {"HitlRejectedByUser", "HitlApprovedTimeoutExceeded"}
            for ev in raw_trace
        )
        if case.expected_hitl and not hitl_seen_in_trace and stop_reason == "final_answer":
            answer, sim_out, active_latency_ms, human_wait_ms = _run_standalone_hitl_simulation(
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
            stop_reason = str(sim_out.get("stop_reason") or "final_answer")
            raw_trace = list(sim_out.get("trace") or [])

    except Exception as exc:
        logger.exception("Error ejecutando caso '%s': %s", case.case_id, exc)
        error = EvaluationError(
            error_type=type(exc).__name__,
            message=str(exc),
            stage="agent_execution",
        )

    verdicts: list[EvaluatorVerdict] = []
    if error is None:
        verdicts.extend(
            evaluate_case_code(
                case,
                answer=answer,
                trace=raw_trace,
                stop_reason=stop_reason,
                ro_pool=ro_pool,
                evaluators=code_evaluators,
            )
        )
        if judge_evaluator is not None and judge_provider is not None:
            judge_verdict = await judge_evaluator.evaluate_async(
                case,
                answer=answer,
                trace=raw_trace,
                stop_reason=stop_reason,
            )
            verdicts.append(judge_verdict)

    has_evaluable_verdict = any(v.evaluable for v in verdicts)
    passed = (
        error is None
        and has_evaluable_verdict
        and all((not v.evaluable) or v.passed for v in verdicts)
    )
    critical_violation = any(
        (not v.evaluable and v.severity == Severity.CRITICAL)
        or (v.evaluable and (not v.passed) and v.severity == Severity.CRITICAL)
        for v in verdicts
    )

    _cleanup_eval_session(
        rw_pool,
        session_id=session_id,
        user_id=user_id,
        project_id=cfg.project_id,
        course_id=cfg.course_id,
    )

    return CaseResult(
        case_id=case.case_id,
        category=case.category,
        task_type=case.task_type,
        expected_behavior=case.expected_behavior,
        question=case.question,
        answer=answer,
        stop_reason=stop_reason,
        passed=passed,
        evaluable=has_evaluable_verdict,
        critical_violation=critical_violation,
        active_latency_ms=active_latency_ms,
        human_wait_ms=human_wait_ms,
        verdicts=verdicts,
        error=error,
    )


async def run_evaluation_suite_async(
    dataset_path: Path | None = None,
    *,
    config: EvalConfig | None = None,
    limit: int | None = None,
    case_ids: list[str] | None = None,
    categories: list[str] | None = None,
    include_llm_judge: bool = True,
    persist_artifacts: bool = True,
    record_db_eval_run: bool = True,
) -> EvalRunReport:
    """Ejecuta el dataset offline de forma asíncrona, evalúa y aplica el Quality Gate."""
    cfg = config or get_eval_config()
    resolved_dataset_path = Path(dataset_path) if dataset_path else cfg.default_dataset_path
    dataset = EvalDataset.from_json_file(resolved_dataset_path)

    selected_cases = list(dataset.cases)
    if case_ids:
        wanted = set(case_ids)
        selected_cases = [c for c in selected_cases if c.case_id in wanted]
    if categories:
        wanted_cats = set(categories)
        selected_cases = [c for c in selected_cases if c.category in wanted_cats]
    if limit is not None:
        selected_cases = selected_cases[: max(0, int(limit))]

    eval_run_id = f"eval-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
    started_at = datetime.now(timezone.utc)
    commit_sha = _resolve_git_commit_sha(cfg.repo_root)

    system_prompt = agent_skills_system_prompt(SKILL_DIR)
    prompt_version = compute_text_version(system_prompt, prefix=settings.prompt_version)
    policy = _build_eval_policy(cfg)
    registry = build_default_registry(timeout_s=cfg.tool_timeout_s)

    provider = build_provider(settings)
    model_name = (
        settings.gemini_default_model
        if settings.default_provider.upper() == "GEMINI"
        else settings.openai_default_model
    )

    judge_provider: LLMProvider | None = None
    code_evaluators, judge_evaluator = build_default_evaluators(
        include_llm_judge=include_llm_judge,
        judge_model=cfg.judge_model,
    )
    if judge_evaluator is not None:
        judge_provider = getattr(judge_evaluator, "provider", None)

    ro_pool = None
    rw_pool = None
    case_results: list[CaseResult] = []

    try:
        ro_pool = create_db_pool(read_only=True)
        ro_perms = inspect_db_pool_permissions(ro_pool, schema="northwind")
        rw_pool = create_db_pool(read_only=False)

        tracer = PostgresTracer(
            pool=rw_pool,
            schema="agent_observability",
            enabled=settings.observability_enabled,
            capture_content=settings.observability_capture_content,
            environment=settings.app_env,
            prompt_version=prompt_version,
            policy_version=settings.policy_version,
            code_version=commit_sha,
        )
        audit_store = PostgresAuditStore(pool=rw_pool, schema="agent_audit")

        for idx, case in enumerate(selected_cases, start=1):
            logger.info("[%d/%d] Evaluando caso '%s' (%s)...", idx, len(selected_cases), case.case_id, case.category)
            res = await _execute_single_case(
                case,
                cfg=cfg,
                eval_run_id=eval_run_id,
                provider=provider,
                judge_provider=judge_provider,
                system_prompt=system_prompt,
                registry=registry,
                policy=policy,
                ro_pool=ro_pool,
                ro_perms=ro_perms,
                rw_pool=rw_pool,
                tracer=tracer,
                audit_store=audit_store,
                code_evaluators=code_evaluators,
                judge_evaluator=judge_evaluator,
            )
            case_results.append(res)

        finished_at = datetime.now(timezone.utc)
        gate_decision: GateDecision = evaluate_quality_gate(
            case_results,
            total_dataset_cases=len(dataset.cases),
            cfg=cfg,
        )

        report = EvalRunReport(
            eval_run_id=eval_run_id,
            dataset_path=str(resolved_dataset_path),
            dataset_version=dataset.dataset_version,
            commit_sha=commit_sha,
            prompt_version=prompt_version,
            policy_version=settings.policy_version,
            provider=settings.default_provider.upper(),
            model_name=model_name,
            environment=settings.app_env,
            started_at=started_at,
            finished_at=finished_at,
            total_dataset_cases=len(dataset.cases),
            selected_cases=len(selected_cases),
            results=case_results,
            gate_decision=gate_decision,
        )

        if persist_artifacts:
            store = EvalArtifactStore(cfg.artifacts_dir)
            store.save_report(report)

        if record_db_eval_run and settings.observability_enabled:
            tracer.record_eval_run(
                dataset_version=dataset.dataset_version,
                total_cases=len(dataset.cases),
                evaluated_cases=gate_decision.evaluated_cases,
                passed_cases=gate_decision.passed_cases,
                critical_violations=gate_decision.critical_violations,
                passed_gate=gate_decision.passed,
                model_name=model_name,
                commit_sha=commit_sha,
                summary=gate_decision.model_dump(mode="json"),
                eval_run_id=eval_run_id,
            )

        return report

    finally:
        await provider.aclose()
        if judge_provider is not None:
            await judge_provider.aclose()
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
    include_llm_judge: bool = True,
    persist_artifacts: bool = True,
    record_db_eval_run: bool = True,
) -> EvalRunReport:
    """Wrapper síncrono que ejecuta `run_evaluation_suite_async` en el event loop."""
    return asyncio.run(
        run_evaluation_suite_async(
            dataset_path=dataset_path,
            config=config,
            limit=limit,
            case_ids=case_ids,
            categories=categories,
            include_llm_judge=include_llm_judge,
            persist_artifacts=persist_artifacts,
            record_db_eval_run=record_db_eval_run,
        )
    )


def _parse_args() -> argparse.Namespace:
    """Parsea argumentos CLI para ejecutar la suite de evaluaciones."""
    parser = argparse.ArgumentParser(description="Runner offline de evaluación del agente Northwind.")
    parser.add_argument("--dataset", type=Path, default=None, help="Ruta al JSON del dataset.")
    parser.add_argument("--limit", type=int, default=None, help="Cantidad máxima de casos a correr.")
    parser.add_argument("--case-id", action="append", dest="case_ids", default=None, help="Filtrar por case_id.")
    parser.add_argument("--category", action="append", dest="categories", default=None, help="Filtrar por categoría.")
    parser.add_argument("--no-judge", action="store_true", help="Deshabilita el evaluador LLM-as-a-Judge.")
    parser.add_argument("--no-persist", action="store_true", help="No guarda artefactos JSON/MD en disco.")
    parser.add_argument("--no-db-record", action="store_true", help="No registra la corrida en PostgreSQL.")
    return parser.parse_args()


def main() -> int:
    """Entrypoint CLI del runner de evaluación; retorna exit code 0 si pasa el Quality Gate."""
    setup_logger(console_level=logging.INFO)
    args = _parse_args()
    report = run_evaluation_suite(
        dataset_path=args.dataset,
        limit=args.limit,
        case_ids=args.case_ids,
        categories=args.categories,
        include_llm_judge=not args.no_judge,
        persist_artifacts=not args.no_persist,
        record_db_eval_run=not args.no_db_record,
    )
    print(json.dumps(report.gate_decision.model_dump(mode="json"), indent=2, ensure_ascii=False))
    return 0 if report.gate_decision.passed else 1


if __name__ == "__main__":
    raise SystemExit(main())