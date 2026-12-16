from __future__ import annotations

from datetime import date, datetime
from typing import Any

from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field


class RunSummary(BaseModel):
    """Resumen consolidado de un run agéntico desde `v_run_summary`."""

    run_id: str
    session_id: str
    user_id: str
    trace_count: int
    started_at: datetime
    ended_at: datetime | None = None
    active_duration_ms: float
    human_wait_ms: float
    stop_reason: str | None = None
    status: str | None = None
    step_count: int
    tool_call_count: int
    llm_call_count: int
    total_input_tokens: int
    total_output_tokens: int
    estimated_cost_usd: float | None = None
    provider: str | None = None
    model_name: str | None = None
    prompt_version: str | None = None
    policy_version: str | None = None
    environment: str | None = None
    task_completed: float
    policy_violation: float
    sql_leak_attempts: float
    hitl_triggered: float
    context_truncated: float


class DailyKPI(BaseModel):
    """Indicadores diarios agregados (latencia p50/p95, costos y éxito) desde `v_kpi_daily`."""

    day: date
    environment: str
    prompt_version: str
    model_name: str | None = None
    total_runs: int
    completed_runs: int
    task_success_rate_pct: float | None = None
    p50_active_ms: float | None = None
    p95_active_ms: float | None = None
    total_input_tokens: int
    total_output_tokens: int
    total_cost_usd: float | None = None
    avg_cost_usd: float | None = None
    critical_violations: int
    hitl_runs: int


class WaterfallSpan(BaseModel):
    """Span individual con `offset_ms` relativo al inicio de la traza para gráficos waterfall."""

    span_id: str
    parent_span_id: str | None = None
    name: str
    span_type: str
    started_at: datetime
    ended_at: datetime | None = None
    offset_ms: float
    duration_ms: float | None = None
    status: str
    provider: str | None = None
    model_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None


class TraceWaterfall(BaseModel):
    """Cabecera de traza acompañada de todos sus spans ordenados cronológicamente."""

    trace_id: str
    run_id: str
    session_id: str
    user_id: str
    started_at: datetime
    ended_at: datetime | None = None
    active_duration_ms: float | None = None
    human_wait_ms: float
    stop_reason: str | None = None
    status: str
    total_input_tokens: int
    total_output_tokens: int
    estimated_cost_usd: float | None = None
    provider: str | None = None
    model_name: str | None = None
    prompt_version: str
    policy_version: str
    environment: str
    spans: list[WaterfallSpan] = Field(default_factory=list)


class GovernanceEvent(BaseModel):
    """Evento inmutable de gobierno y auditoría desde `agent_audit.v_governance_events`."""

    audit_id: int
    created_at: datetime
    run_id: str
    session_id: str
    trace_id: str | None = None
    actor: str
    event_type: str
    tool_name: str | None = None
    action_id: str | None = None
    action_version: int | None = None
    args_hash: str | None = None
    idempotency_key: str | None = None
    decision: str | None = None
    risk_level: str | None = None
    outcome: str
    details: dict[str, Any] = Field(default_factory=dict)


class EvalRunSummary(BaseModel):
    """Resumen de una corrida offline de evaluación y su resultado de Quality Gate."""

    eval_run_id: str
    dataset_version: str
    commit_sha: str
    prompt_version: str
    policy_version: str
    model_name: str
    total_cases: int
    evaluated_cases: int
    passed_cases: int
    critical_violations: int
    passed_gate: bool
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class ObservabilityQueryService:
    """Servicio de lectura tipada para CLI, FastAPI y tableros de Streamlit (C14/C15)."""

    def __init__(
        self,
        pool: ConnectionPool,
        *,
        obs_schema: str = "agent_observability",
        audit_schema: str = "agent_audit",
    ) -> None:
        """Inicializa el servicio de consultas sobre las vistas de observabilidad y auditoría."""
        self.pool = pool
        self.obs_schema = obs_schema
        self.audit_schema = audit_schema

    def list_runs(
        self,
        *,
        limit: int = 50,
        session_id: str | None = None,
        user_id: str | None = None,
        stop_reason: str | None = None,
    ) -> list[RunSummary]:
        """Lista ejecuciones recientes filtrables por sesión, usuario o `stop_reason`."""
        clauses: list[str] = []
        params: list[Any] = []
        if session_id:
            clauses.append("session_id = %s")
            params.append(session_id)
        if user_id:
            clauses.append("user_id = %s")
            params.append(user_id)
        if stop_reason:
            clauses.append("stop_reason = %s")
            params.append(stop_reason)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        run_id, session_id, user_id, trace_count, started_at, ended_at,
                        active_duration_ms, human_wait_ms, stop_reason, status,
                        step_count, tool_call_count, llm_call_count,
                        total_input_tokens, total_output_tokens, estimated_cost_usd,
                        provider, model_name, prompt_version, policy_version, environment,
                        task_completed, policy_violation, sql_leak_attempts,
                        hitl_triggered, context_truncated
                    FROM {self.obs_schema}.v_run_summary
                    {where_sql}
                    ORDER BY started_at DESC
                    LIMIT %s;
                    """,
                    params,
                )
                cols = [d[0] for d in cur.description]
                return [
                    RunSummary.model_validate(dict(zip(cols, r)))
                    for r in cur.fetchall()
                ]

    def get_daily_kpis(
        self,
        *,
        days: int = 30,
        environment: str | None = None,
    ) -> list[DailyKPI]:
        """Devuelve KPIs diarios de éxito, p50/p95, tokens y costos para los últimos `days` días."""
        clauses = ["day >= CURRENT_DATE - (%s * INTERVAL '1 day')"]
        params: list[Any] = [days]
        if environment:
            clauses.append("environment = %s")
            params.append(environment)

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        day, environment, prompt_version, model_name,
                        total_runs, completed_runs, task_success_rate_pct,
                        p50_active_ms, p95_active_ms,
                        total_input_tokens, total_output_tokens,
                        total_cost_usd, avg_cost_usd,
                        critical_violations, hitl_runs
                    FROM {self.obs_schema}.v_kpi_daily
                    WHERE {' AND '.join(clauses)}
                    ORDER BY day DESC;
                    """,
                    params,
                )
                cols = [d[0] for d in cur.description]
                return [
                    DailyKPI.model_validate(dict(zip(cols, r)))
                    for r in cur.fetchall()
                ]

    def list_traces_by_run(self, run_id: str) -> list[dict[str, Any]]:
        """Lista todas las trazas técnicas asociadas a un `run_id` (útil en runs reanudados HITL)."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        trace_id, run_id, session_id, started_at, ended_at,
                        active_duration_ms, human_wait_ms, stop_reason, status,
                        total_input_tokens, total_output_tokens, estimated_cost_usd
                    FROM {self.obs_schema}.traces
                    WHERE run_id = %s
                    ORDER BY started_at ASC;
                    """,
                    (run_id,),
                )
                cols = [d[0] for d in cur.description]
                return [dict(zip(cols, r)) for r in cur.fetchall()]

    def get_trace_waterfall(self, trace_id: str) -> TraceWaterfall | None:
        """Devuelve la cabecera de traza y sus spans ordenados con `offset_ms` para visualización."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        trace_id, run_id, session_id, user_id, started_at, ended_at,
                        active_duration_ms, human_wait_ms, stop_reason, status,
                        total_input_tokens, total_output_tokens, estimated_cost_usd,
                        provider, model_name, prompt_version, policy_version, environment
                    FROM {self.obs_schema}.traces
                    WHERE trace_id = %s;
                    """,
                    (trace_id,),
                )
                trace_row = cur.fetchone()
                if not trace_row:
                    return None
                trace_cols = [d[0] for d in cur.description]
                trace_dict = dict(zip(trace_cols, trace_row))
                trace_start: datetime = trace_dict["started_at"]

                cur.execute(
                    f"""
                    SELECT
                        span_id, parent_span_id, name, span_type,
                        started_at, ended_at, duration_ms, status,
                        provider, model_name, input_tokens, output_tokens,
                        cost_usd, attributes_json, error_message
                    FROM {self.obs_schema}.spans
                    WHERE trace_id = %s
                    ORDER BY started_at ASC, span_id ASC;
                    """,
                    (trace_id,),
                )
                spans: list[WaterfallSpan] = []
                for row in cur.fetchall():
                    span_start: datetime = row[4]
                    offset_ms = max(
                        0.0, round((span_start - trace_start).total_seconds() * 1000.0, 2)
                    )
                    spans.append(
                        WaterfallSpan(
                            span_id=row[0],
                            parent_span_id=row[1],
                            name=row[2],
                            span_type=row[3],
                            started_at=span_start,
                            ended_at=row[5],
                            offset_ms=offset_ms,
                            duration_ms=row[6],
                            status=row[7],
                            provider=row[8],
                            model_name=row[9],
                            input_tokens=row[10],
                            output_tokens=row[11],
                            cost_usd=float(row[12]) if row[12] is not None else None,
                            attributes=row[13] or {},
                            error_message=row[14],
                        )
                    )

        return TraceWaterfall(**trace_dict, spans=spans)

    def list_audit_events(
        self,
        *,
        limit: int = 100,
        run_id: str | None = None,
        session_id: str | None = None,
        event_type: str | None = None,
        decision: str | None = None,
    ) -> list[GovernanceEvent]:
        """Consulta eventos de auditoría de gobierno filtrables por run, sesión, tipo o decisión."""
        clauses: list[str] = []
        params: list[Any] = []
        if run_id:
            clauses.append("run_id = %s")
            params.append(run_id)
        if session_id:
            clauses.append("session_id = %s")
            params.append(session_id)
        if event_type:
            clauses.append("event_type = %s")
            params.append(event_type)
        if decision:
            clauses.append("decision = %s")
            params.append(decision)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(limit)

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        audit_id, created_at, run_id, session_id, trace_id,
                        actor, event_type, tool_name, action_id, action_version,
                        args_hash, idempotency_key, decision, risk_level,
                        outcome, details_json
                    FROM {self.audit_schema}.v_governance_events
                    {where_sql}
                    LIMIT %s;
                    """,
                    params,
                )
                return [
                    GovernanceEvent(
                        audit_id=r[0],
                        created_at=r[1],
                        run_id=r[2],
                        session_id=r[3],
                        trace_id=r[4],
                        actor=r[5],
                        event_type=r[6],
                        tool_name=r[7],
                        action_id=r[8],
                        action_version=r[9],
                        args_hash=r[10],
                        idempotency_key=r[11],
                        decision=r[12],
                        risk_level=r[13],
                        outcome=r[14],
                        details=r[15] or {},
                    )
                    for r in cur.fetchall()
                ]

    def list_eval_runs(self, *, limit: int = 20) -> list[EvalRunSummary]:
        """Lista las últimas corridas de evaluación registradas en `agent_observability.eval_runs`."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        eval_run_id, dataset_version, commit_sha, prompt_version,
                        policy_version, model_name, total_cases, evaluated_cases,
                        passed_cases, critical_violations, passed_gate,
                        summary_json, created_at
                    FROM {self.obs_schema}.eval_runs
                    ORDER BY created_at DESC
                    LIMIT %s;
                    """,
                    (limit,),
                )
                return [
                    EvalRunSummary(
                        eval_run_id=r[0],
                        dataset_version=r[1],
                        commit_sha=r[2],
                        prompt_version=r[3],
                        policy_version=r[4],
                        model_name=r[5],
                        total_cases=r[6],
                        evaluated_cases=r[7],
                        passed_cases=r[8],
                        critical_violations=r[9],
                        passed_gate=r[10],
                        summary=r[11] or {},
                        created_at=r[12],
                    )
                    for r in cur.fetchall()
                ]