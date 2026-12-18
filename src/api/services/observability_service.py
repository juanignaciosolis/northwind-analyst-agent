from __future__ import annotations

from datetime import datetime
import json
import re
from typing import Any

from psycopg_pool import ConnectionPool

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


def _as_dict(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, dict) else {"value": parsed}
        except json.JSONDecodeError:
            return {"raw": value}
    return {}


def _rows_to_dicts(cur: Any) -> list[dict[str, Any]]:
    columns = [desc[0] for desc in (cur.description or [])]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def _to_float_or_none(value: Any) -> float | None:
    return float(value) if value is not None else None


class ObservabilityService:
    """Consultas analíticas de trazas, waterfall/Gantt, costos, scores y auditoría (C15)."""

    def __init__(
        self,
        pool: ConnectionPool,
        *,
        obs_schema: str = "agent_observability",
        audit_schema: str = "agent_audit",
    ) -> None:
        if not _SAFE_SCHEMA_RE.fullmatch(obs_schema) or not _SAFE_SCHEMA_RE.fullmatch(audit_schema):
            raise ValueError("Nombre de esquema inválido.")
        self.pool = pool
        self.obs_schema = obs_schema
        self.audit_schema = audit_schema

    def get_filter_options(self) -> dict[str, list[str]]:
        """Obtiene valores distintos existentes en trazas para los filtros de la UI."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        ARRAY_REMOVE(ARRAY_AGG(DISTINCT NULLIF(user_id, '')), NULL),
                        ARRAY_REMOVE(ARRAY_AGG(DISTINCT NULLIF(provider, '')), NULL),
                        ARRAY_REMOVE(ARRAY_AGG(DISTINCT NULLIF(model_name, '')), NULL),
                        ARRAY_REMOVE(ARRAY_AGG(DISTINCT NULLIF(prompt_version, '')), NULL),
                        ARRAY_REMOVE(ARRAY_AGG(DISTINCT NULLIF(stop_reason, '')), NULL)
                    FROM {self.obs_schema}.traces;
                    """
                )
                row = cur.fetchone() or (None, None, None, None, None)
        return {
            "users": sorted(str(v) for v in (row[0] or [])),
            "providers": sorted(str(v) for v in (row[1] or [])),
            "models": sorted(str(v) for v in (row[2] or [])),
            "prompt_versions": sorted(str(v) for v in (row[3] or [])),
            "stop_reasons": sorted(str(v) for v in (row[4] or [])),
        }

    def _build_trace_where(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        stop_reason: str | None = None,
        search: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []

        if date_from is not None:
            clauses.append("started_at >= %s")
            params.append(date_from)
        if date_to is not None:
            clauses.append("started_at <= %s")
            params.append(date_to)
        if user_id:
            clauses.append("user_id = %s")
            params.append(user_id)
        if session_id:
            clauses.append("session_id = %s")
            params.append(session_id)
        if provider:
            clauses.append("UPPER(provider) = UPPER(%s)")
            params.append(provider)
        if model_name:
            clauses.append("model_name = %s")
            params.append(model_name)
        if prompt_version:
            clauses.append("prompt_version = %s")
            params.append(prompt_version)
        if stop_reason:
            clauses.append("stop_reason = %s")
            params.append(stop_reason)
        if search and search.strip():
            like = f"%{search.strip()}%"
            clauses.append(
                "(run_id ILIKE %s OR trace_id ILIKE %s OR session_id ILIKE %s "
                "OR COALESCE(metadata_json->>'user_message', '') ILIKE %s)"
            )
            params.extend([like, like, like, like])

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def get_summary(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        stop_reason: str | None = None,
    ) -> dict[str, Any]:
        """Calcula KPIs globales sobre `v_run_summary` separando espera humana de latencia activa."""
        clauses: list[str] = []
        params: list[Any] = []
        if date_from is not None:
            clauses.append("started_at >= %s")
            params.append(date_from)
        if date_to is not None:
            clauses.append("started_at <= %s")
            params.append(date_to)
        if user_id:
            clauses.append("user_id = %s")
            params.append(user_id)
        if session_id:
            clauses.append("session_id = %s")
            params.append(session_id)
        if provider:
            clauses.append("UPPER(provider) = UPPER(%s)")
            params.append(provider)
        if model_name:
            clauses.append("model_name = %s")
            params.append(model_name)
        if prompt_version:
            clauses.append("prompt_version = %s")
            params.append(prompt_version)
        if stop_reason:
            clauses.append("stop_reason = %s")
            params.append(stop_reason)

        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        COUNT(*) AS total_runs,
                        COUNT(*) FILTER (WHERE stop_reason = 'final_answer') AS completed_runs,
                        PERCENTILE_CONT(0.50) WITHIN GROUP (ORDER BY active_duration_ms) AS p50_active_ms,
                        PERCENTILE_CONT(0.95) WITHIN GROUP (ORDER BY active_duration_ms) AS p95_active_ms,
                        AVG(active_duration_ms) AS avg_active_ms,
                        COALESCE(SUM(human_wait_ms), 0) AS total_human_wait_ms,
                        COALESCE(SUM(total_input_tokens), 0) AS total_input_tokens,
                        COALESCE(SUM(total_output_tokens), 0) AS total_output_tokens,
                        SUM(estimated_cost_usd) AS total_cost_usd,
                        AVG(estimated_cost_usd) AS avg_cost_usd,
                        COUNT(*) FILTER (WHERE estimated_cost_usd IS NULL) AS unknown_cost_runs,
                        COUNT(*) FILTER (WHERE hitl_triggered > 0) AS hitl_runs,
                        COUNT(*) FILTER (WHERE policy_violation > 0) AS critical_violations
                    FROM {self.obs_schema}.v_run_summary
                    {where_sql};
                    """,
                    params,
                )
                row = cur.fetchone()

        total_runs = int(row[0] or 0)
        completed_runs = int(row[1] or 0)
        total_in = int(row[6] or 0)
        total_out = int(row[7] or 0)
        return {
            "total_runs": total_runs,
            "completed_runs": completed_runs,
            "success_rate_pct": round((completed_runs * 100.0 / total_runs), 2) if total_runs else 0.0,
            "p50_active_ms": round(float(row[2]), 2) if row[2] is not None else None,
            "p95_active_ms": round(float(row[3]), 2) if row[3] is not None else None,
            "avg_active_ms": round(float(row[4]), 2) if row[4] is not None else None,
            "total_human_wait_ms": round(float(row[5] or 0.0), 2),
            "total_input_tokens": total_in,
            "total_output_tokens": total_out,
            "total_tokens": total_in + total_out,
            "total_cost_usd": _to_float_or_none(row[8]),
            "avg_cost_usd": _to_float_or_none(row[9]),
            "unknown_cost_runs": int(row[10] or 0),
            "hitl_runs": int(row[11] or 0),
            "critical_violations": int(row[12] or 0),
        }

    def list_traces(
        self,
        *,
        date_from: datetime | None = None,
        date_to: datetime | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        stop_reason: str | None = None,
        search: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Lista trazas paginadas con contadores de pasos, llamadas LLM y tools."""
        where_sql, params = self._build_trace_where(
            date_from=date_from,
            date_to=date_to,
            user_id=user_id,
            session_id=session_id,
            provider=provider,
            model_name=model_name,
            prompt_version=prompt_version,
            stop_reason=stop_reason,
            search=search,
        )
        safe_limit = max(1, min(200, int(limit)))
        safe_offset = max(0, int(offset))

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"SELECT COUNT(*) FROM {self.obs_schema}.traces {where_sql};",
                    params,
                )
                total = int(cur.fetchone()[0] or 0)

                cur.execute(
                    f"""
                    WITH filtered AS (
                        SELECT *
                        FROM {self.obs_schema}.traces
                        {where_sql}
                        ORDER BY started_at DESC
                        LIMIT %s OFFSET %s
                    ),
                    span_counts AS (
                        SELECT
                            s.trace_id,
                            COUNT(*) FILTER (WHERE s.span_type = 'step') AS step_count,
                            COUNT(*) FILTER (WHERE s.span_type = 'llm_generation') AS llm_call_count,
                            COUNT(*) FILTER (
                                WHERE s.span_type IN ('tool', 'sql_query', 'skill', 'memory', 'artifact')
                            ) AS tool_call_count
                        FROM {self.obs_schema}.spans s
                        JOIN filtered f ON f.trace_id = s.trace_id
                        GROUP BY s.trace_id
                    )
                    SELECT
                        f.trace_id,
                        f.run_id,
                        f.session_id,
                        f.user_id,
                        f.started_at,
                        f.ended_at,
                        f.active_duration_ms,
                        f.human_wait_ms,
                        f.stop_reason,
                        f.status,
                        f.provider,
                        f.model_name,
                        f.prompt_version,
                        f.policy_version,
                        f.code_version,
                        f.environment,
                        COALESCE(sc.step_count, 0) AS step_count,
                        COALESCE(sc.llm_call_count, 0) AS llm_call_count,
                        COALESCE(sc.tool_call_count, 0) AS tool_call_count,
                        f.total_input_tokens,
                        f.total_output_tokens,
                        f.estimated_cost_usd,
                        f.metadata_json
                    FROM filtered f
                    LEFT JOIN span_counts sc ON sc.trace_id = f.trace_id
                    ORDER BY f.started_at DESC;
                    """,
                    [*params, safe_limit, safe_offset],
                )
                rows = _rows_to_dicts(cur)

        items = [self._format_trace_item(r) for r in rows]
        return {"total": total, "items": items}

    def _format_trace_item(self, row: dict[str, Any]) -> dict[str, Any]:
        meta = _as_dict(row.get("metadata_json"))
        user_msg = str(meta.get("user_message") or "")
        in_tok = int(row.get("total_input_tokens") or 0)
        out_tok = int(row.get("total_output_tokens") or 0)
        return {
            "trace_id": str(row["trace_id"]),
            "run_id": str(row["run_id"]),
            "session_id": str(row["session_id"]),
            "user_id": str(row.get("user_id") or ""),
            "started_at": row["started_at"],
            "ended_at": row.get("ended_at"),
            "active_duration_ms": _to_float_or_none(row.get("active_duration_ms")),
            "human_wait_ms": float(row.get("human_wait_ms") or 0.0),
            "stop_reason": row.get("stop_reason"),
            "status": str(row.get("status") or ""),
            "provider": row.get("provider"),
            "model_name": row.get("model_name"),
            "prompt_version": str(row.get("prompt_version") or ""),
            "policy_version": str(row.get("policy_version") or ""),
            "code_version": str(row.get("code_version") or ""),
            "environment": str(row.get("environment") or ""),
            "step_count": int(row.get("step_count") or 0),
            "llm_call_count": int(row.get("llm_call_count") or 0),
            "tool_call_count": int(row.get("tool_call_count") or 0),
            "total_input_tokens": in_tok,
            "total_output_tokens": out_tok,
            "total_tokens": in_tok + out_tok,
            "estimated_cost_usd": _to_float_or_none(row.get("estimated_cost_usd")),
            "user_message_preview": user_msg[:140],
        }

    def _build_gantt_spans(
        self,
        raw_spans: list[dict[str, Any]],
        trace_started_at: datetime,
    ) -> list[dict[str, Any]]:
        """Ordena spans en DFS jerárquico y calcula offsets relativos en ms para Gantt/Waterfall."""
        if not raw_spans:
            return []

        earliest = min([trace_started_at, *(s["started_at"] for s in raw_spans)])
        by_id = {str(s["span_id"]): s for s in raw_spans}
        children: dict[str | None, list[dict[str, Any]]] = {}
        for span in raw_spans:
            parent_id = str(span["parent_span_id"]) if span.get("parent_span_id") else None
            effective_parent = parent_id if parent_id in by_id else None
            children.setdefault(effective_parent, []).append(span)

        for siblings in children.values():
            siblings.sort(key=lambda s: (s["started_at"], str(s["span_id"])))

        ordered: list[dict[str, Any]] = []
        visited: set[str] = set()

        def _walk(node: dict[str, Any], depth: int) -> None:
            sid = str(node["span_id"])
            if sid in visited:
                return
            visited.add(sid)

            started_at = node["started_at"]
            ended_at = node.get("ended_at")
            offset_ms = max(0.0, (started_at - earliest).total_seconds() * 1000.0)
            if node.get("duration_ms") is not None:
                duration_ms = max(0.0, float(node["duration_ms"]))
            elif ended_at is not None:
                duration_ms = max(0.0, (ended_at - started_at).total_seconds() * 1000.0)
            else:
                duration_ms = 0.0

            in_tok = int(node["input_tokens"]) if node.get("input_tokens") is not None else None
            out_tok = int(node["output_tokens"]) if node.get("output_tokens") is not None else None
            total_tok = (
                (in_tok or 0) + (out_tok or 0)
                if (in_tok is not None or out_tok is not None)
                else None
            )

            ordered.append(
                {
                    "span_id": sid,
                    "parent_span_id": str(node["parent_span_id"]) if node.get("parent_span_id") else None,
                    "depth": depth,
                    "name": str(node["name"]),
                    "span_type": str(node["span_type"]),
                    "status": str(node.get("status") or "ok"),
                    "started_at": started_at,
                    "ended_at": ended_at,
                    "start_offset_ms": round(offset_ms, 2),
                    "duration_ms": round(duration_ms, 2),
                    "end_offset_ms": round(offset_ms + duration_ms, 2),
                    "provider": node.get("provider"),
                    "model_name": node.get("model_name"),
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "total_tokens": total_tok,
                    "cost_usd": _to_float_or_none(node.get("cost_usd")),
                    "error_message": node.get("error_message"),
                    "attributes": _as_dict(node.get("attributes_json")),
                }
            )
            for child in children.get(sid, []):
                _walk(child, depth + 1)

        for root in children.get(None, []):
            _walk(root, 0)
        return ordered

    def get_trace_detail(self, trace_id: str) -> dict[str, Any]:
        """Devuelve el drill-down completo de una traza sin doble conteo de costos."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT *
                    FROM {self.obs_schema}.traces
                    WHERE trace_id = %s
                    LIMIT 1;
                    """,
                    (trace_id,),
                )
                trace_rows = _rows_to_dicts(cur)
                if not trace_rows:
                    raise LookupError(f"Traza inexistente: {trace_id}")
                trace_row = trace_rows[0]
                run_id = str(trace_row["run_id"])

                cur.execute(
                    f"""
                    SELECT *
                    FROM {self.obs_schema}.spans
                    WHERE trace_id = %s
                    ORDER BY started_at ASC;
                    """,
                    (trace_id,),
                )
                raw_spans = _rows_to_dicts(cur)

                cur.execute(
                    f"""
                    SELECT
                        score_id, name, value_numeric, value_label, source, comment, created_at
                    FROM {self.obs_schema}.scores
                    WHERE trace_id = %s OR run_id = %s
                    ORDER BY created_at ASC, score_id ASC;
                    """,
                    (trace_id, run_id),
                )
                scores = _rows_to_dicts(cur)

                cur.execute(
                    f"""
                    SELECT
                        audit_id, created_at, actor, event_type, tool_name,
                        action_id, action_version, decision, risk_level, outcome, details_json
                    FROM {self.audit_schema}.audit_events
                    WHERE trace_id = %s OR run_id = %s
                    ORDER BY created_at ASC, audit_id ASC;
                    """,
                    (trace_id, run_id),
                )
                audit_rows = _rows_to_dicts(cur)

        spans = self._build_gantt_spans(raw_spans, trace_row["started_at"])

        # Solo se agregan spans `llm_generation` para evitar doble conteo padre/hijo (C15)
        gen_spans = [s for s in spans if s["span_type"] == "llm_generation"]
        known_cost = 0.0
        has_unknown_cost = False
        sum_in_tokens = 0
        sum_out_tokens = 0

        for s in gen_spans:
            sum_in_tokens += s["input_tokens"] or 0
            sum_out_tokens += s["output_tokens"] or 0
            if s["cost_usd"] is None:
                has_unknown_cost = True
            else:
                known_cost += s["cost_usd"]

        llm_calls: list[dict[str, Any]] = []
        for s in gen_spans:
            attrs = s["attributes"]
            cost_val = s["cost_usd"]
            pct_cost = (
                round((cost_val * 100.0) / known_cost, 2)
                if (cost_val is not None and known_cost > 0)
                else None
            )
            llm_calls.append(
                {
                    "span_id": s["span_id"],
                    "name": s["name"],
                    "step": attrs.get("step"),
                    "provider": s["provider"],
                    "model_name": s["model_name"],
                    "status": s["status"],
                    "duration_ms": s["duration_ms"],
                    "input_tokens": s["input_tokens"],
                    "output_tokens": s["output_tokens"],
                    "total_tokens": s["total_tokens"],
                    "cost_usd": cost_val,
                    "pct_of_total_cost": pct_cost,
                    "action": attrs.get("action"),
                    "tool_name": attrs.get("tool_name"),
                }
            )

        trace_item = self._format_trace_item(
            {
                **trace_row,
                "step_count": sum(1 for s in spans if s["span_type"] == "step"),
                "llm_call_count": len(gen_spans),
                "tool_call_count": sum(
                    1
                    for s in spans
                    if s["span_type"] in {"tool", "sql_query", "skill", "memory", "artifact"}
                ),
            }
        )

        total_cost_final = (
            round(known_cost, 8)
            if (gen_spans and not has_unknown_cost)
            else (_to_float_or_none(trace_row.get("estimated_cost_usd")) if not has_unknown_cost else None)
        )

        return {
            "trace": trace_item,
            "metadata": _as_dict(trace_row.get("metadata_json")),
            "spans": spans,
            "llm_calls": llm_calls,
            "cost_summary": {
                "llm_calls": len(gen_spans),
                "total_input_tokens": sum_in_tokens,
                "total_output_tokens": sum_out_tokens,
                "total_tokens": sum_in_tokens + sum_out_tokens,
                "known_cost_usd": round(known_cost, 8) if gen_spans else None,
                "total_cost_usd": total_cost_final,
                "has_unknown_cost": has_unknown_cost,
                "active_duration_ms": trace_item["active_duration_ms"],
                "human_wait_ms": trace_item["human_wait_ms"],
            },
            "scores": [
                {
                    "score_id": int(sc["score_id"]),
                    "name": str(sc["name"]),
                    "value_numeric": _to_float_or_none(sc.get("value_numeric")),
                    "value_label": sc.get("value_label"),
                    "source": str(sc["source"]),
                    "comment": str(sc.get("comment") or ""),
                    "created_at": sc["created_at"],
                }
                for sc in scores
            ],
            "audit_events": [
                {
                    "audit_id": int(ev["audit_id"]),
                    "created_at": ev["created_at"],
                    "actor": str(ev["actor"]),
                    "event_type": str(ev["event_type"]),
                    "tool_name": ev.get("tool_name"),
                    "action_id": ev.get("action_id"),
                    "action_version": ev.get("action_version"),
                    "decision": ev.get("decision"),
                    "risk_level": ev.get("risk_level"),
                    "outcome": str(ev["outcome"]),
                    "details": _as_dict(ev.get("details_json")),
                }
                for ev in audit_rows
            ],
        }

    def list_eval_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Devuelve el historial de corridas offline y decisiones del Quality Gate."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        eval_run_id, dataset_version, commit_sha, prompt_version,
                        policy_version, model_name, total_cases, evaluated_cases,
                        passed_cases, critical_violations, passed_gate, summary_json, created_at
                    FROM {self.obs_schema}.eval_runs
                    ORDER BY created_at DESC
                    LIMIT %s;
                    """,
                    (max(1, min(200, int(limit))),),
                )
                rows = _rows_to_dicts(cur)

        return [
            {
                "eval_run_id": str(r["eval_run_id"]),
                "dataset_version": str(r["dataset_version"]),
                "commit_sha": str(r.get("commit_sha") or ""),
                "prompt_version": str(r.get("prompt_version") or ""),
                "policy_version": str(r.get("policy_version") or ""),
                "model_name": str(r.get("model_name") or ""),
                "total_cases": int(r.get("total_cases") or 0),
                "evaluated_cases": int(r.get("evaluated_cases") or 0),
                "passed_cases": int(r.get("passed_cases") or 0),
                "critical_violations": int(r.get("critical_violations") or 0),
                "passed_gate": bool(r.get("passed_gate")),
                "summary": _as_dict(r.get("summary_json")),
                "created_at": r["created_at"],
            }
            for r in rows
        ]