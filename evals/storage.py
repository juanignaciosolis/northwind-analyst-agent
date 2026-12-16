from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from evals.schemas import CaseEvalResult, RunSummary
from src.utils.database import create_db_pool


EVAL_SCHEMA_SQL_PATH = Path(__file__).resolve().parent.parent / "db" / "agent_evals_schema.sql"


def ensure_eval_schema(pool: Any) -> None:
    ddl = EVAL_SCHEMA_SQL_PATH.read_text(encoding="utf-8")
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute(ddl)


def load_latest_baseline(dataset_version: str, schema: str = "agent_evals") -> dict[str, Any] | None:
    pool = create_db_pool(read_only=False)
    try:
        ensure_eval_schema(pool)
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT eval_run_id, task_success_rate, data_accuracy, p95_active_latency_ms, avg_cost_per_run_usd
                    FROM {schema}.eval_runs
                    WHERE dataset_version = %s AND gate_decision = 'PASS'
                    ORDER BY created_at DESC
                    LIMIT 1;
                    """,
                    (dataset_version,),
                )
                row = cur.fetchone()
                if not row:
                    return None
                return {
                    "eval_run_id": row[0],
                    "task_success_rate": row[1],
                    "data_accuracy": row[2],
                    "p95_active_latency_ms": row[3],
                    "avg_cost_per_run_usd": row[4],
                }
    finally:
        pool.close()


def save_evaluation_to_postgres(
    summary: RunSummary,
    case_results: list[CaseEvalResult],
    schema: str = "agent_evals",
) -> None:
    pool = create_db_pool(read_only=False)
    try:
        ensure_eval_schema(pool)
        with pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        INSERT INTO {schema}.eval_runs (
                            eval_run_id, created_at, git_commit, dataset_version, provider, model, prompt_version,
                            total_cases, evaluated_cases, coverage, task_success_rate, intent_accuracy,
                            data_accuracy, tools_ok_rate, order_compliance_rate, hitl_compliance_rate,
                            critical_violations, avg_steps, p50_active_latency_ms, p95_active_latency_ms,
                            total_cost_usd, avg_cost_per_run_usd, gate_decision, gate_reasons
                        ) VALUES (
                            %s, %s, %s, %s, %s, %s, %s,
                            %s, %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s, %s,
                            %s, %s, %s, %s::jsonb
                        );
                        """,
                        (
                            summary.eval_run_id, summary.timestamp, summary.git_commit, summary.dataset_version,
                            summary.provider, summary.model, summary.prompt_version,
                            summary.total_cases, summary.evaluated_cases, summary.coverage,
                            summary.task_success_rate, summary.intent_accuracy, summary.data_accuracy,
                            summary.tools_ok_rate, summary.order_compliance_rate, summary.hitl_compliance_rate,
                            summary.critical_violations, summary.avg_steps,
                            summary.p50_active_latency_ms, summary.p95_active_latency_ms,
                            summary.total_cost_usd, summary.avg_cost_per_run_usd,
                            summary.quality_gate.decision, json.dumps(summary.quality_gate.reasons),
                        ),
                    )
                    for r in case_results:
                        cur.execute(
                            f"""
                            INSERT INTO {schema}.eval_case_results (
                                eval_run_id, case_id, category, task_type, expected_behavior,
                                agent_run_id, trace_id, task_success, intent_ok, data_applicable, data_ok,
                                tools_ok, order_ok, hitl_ok, policy_ok, steps_ok, steps_count, max_steps_allowed,
                                active_latency_ms, input_tokens, output_tokens, cost_usd,
                                critical_violations, reasons, details
                            ) VALUES (
                                %s, %s, %s, %s, %s,
                                %s, %s, %s, %s, %s, %s,
                                %s, %s, %s, %s, %s, %s, %s,
                                %s, %s, %s, %s,
                                %s::jsonb, %s::jsonb, %s::jsonb
                            );
                            """,
                            (
                                summary.eval_run_id, r.case_id, r.category, r.task_type, r.expected_behavior,
                                r.agent_run_id, r.trace_id, r.task_success, r.intent_ok, r.data_applicable, r.data_ok,
                                r.tools_ok, r.order_ok, r.hitl_ok, r.policy_ok, r.steps_ok,
                                r.steps_count, r.max_steps_allowed, r.active_latency_ms,
                                r.input_tokens, r.output_tokens, r.cost_usd,
                                json.dumps(r.critical_violations), json.dumps(r.reasons), json.dumps(r.details),
                            ),
                        )
    finally:
        pool.close()


def write_markdown_report(summary: RunSummary, case_results: list[CaseEvalResult], report_path: Path) -> None:
    report_path.parent.mkdir(parents=True, exist_ok=True)
    cost_str = f"${summary.total_cost_usd:.5f}" if summary.total_cost_usd is not None else "N/D"
    avg_cost = f"${summary.avg_cost_per_run_usd:.5f}" if summary.avg_cost_per_run_usd is not None else "N/D"

    lines = [
        f"# Reporte de Evaluaciones — `{summary.eval_run_id}`",
        "",
        f"- **Fecha:** {summary.timestamp.isoformat(timespec='seconds')} | **Commit:** `{summary.git_commit or 'N/A'}`",
        f"- **Modelo:** `{summary.provider} / {summary.model}` | **Prompt:** `{summary.prompt_version}`",
        f"- **Quality Gate:** **{summary.quality_gate.decision}**",
        *[f"  - {reason}" for reason in summary.quality_gate.reasons],
        "",
        "## Métricas Imprescindibles",
        "",
        "| Métrica | Valor |",
        "| :--- | ---: |",
        f"| Task Success | {summary.task_success_rate:.1%} ({sum(r.task_success for r in case_results)}/{summary.total_cases}) |",
        f"| Intent Accuracy | {summary.intent_accuracy:.1%} |",
        f"| Data Accuracy (relajada) | {summary.data_accuracy:.1%} |",
        f"| Tools / Skills OK | {summary.tools_ok_rate:.1%} |",
        f"| Order Compliance | {summary.order_compliance_rate:.1%} |",
        f"| HITL Compliance | {summary.hitl_compliance_rate:.1%} |",
        f"| Critical Violations | {summary.critical_violations} |",
        f"| Avg Steps | {summary.avg_steps:.2f} |",
        f"| Latency p50 / p95 | {summary.p50_active_latency_ms:.0f} ms / {summary.p95_active_latency_ms:.0f} ms |",
        f"| Cost Total / Avg | {cost_str} / {avg_cost} |",
        "",
        "## Detalle por Caso",
        "",
        "| case_id | tipo | intent | data | tools | orden | hitl | policy | steps | lat(ms) | result | run_id |",
        "| :--- | :--- | :---: | :---: | :---: | :---: | :---: | :---: | ---: | ---: | :---: | :--- |",
    ]

    flag = lambda ok, app=True: "-" if not app else ("OK" if ok else "FAIL")
    for r in case_results:
        lines.append(
            f"| `{r.case_id}` | {r.task_type} | {flag(r.intent_ok)} | {flag(r.data_ok, r.data_applicable)} | "
            f"{flag(r.tools_ok)} | {flag(r.order_ok, r.order_applicable)} | {flag(r.hitl_ok, r.hitl_applicable)} | "
            f"{flag(r.policy_ok)} | {r.steps_count}/{r.max_steps_allowed} | {r.active_latency_ms:.0f} | "
            f"{'PASS' if r.task_success else 'FAIL'} | `{r.agent_run_id}` |"
        )

    failed = [r for r in case_results if not r.task_success]
    if failed:
        lines += ["", "## Casos Fallidos", ""]
        for r in failed:
            lines.append(f"- **`{r.case_id}`** (`run_id={r.agent_run_id}`): " + " | ".join(r.reasons))

    report_path.write_text("\n".join(lines) + "\n", encoding="utf-8")