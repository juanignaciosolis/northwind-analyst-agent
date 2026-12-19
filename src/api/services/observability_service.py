from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import shutil
from typing import Any
import uuid

from psycopg_pool import ConnectionPool

from evals.config import DEFAULT_EVAL_CONFIG
from evals.runner import run_evaluation_suite_async

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")
_SAFE_EVAL_ID_RE = re.compile(r"^[a-zA-Z0-9._-]+$")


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


def _as_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, list):
        return [str(v) for v in value if v is not None and str(v).strip()]
    if isinstance(value, str) and value.strip():
        try:
            parsed = json.loads(value)
            if isinstance(parsed, list):
                return [str(v) for v in parsed if v is not None and str(v).strip()]
        except json.JSONDecodeError:
            return [value.strip()]
    return []


def _rows_to_dicts(cur: Any) -> list[dict[str, Any]]:
    columns = [desc[0] for desc in (cur.description or [])]
    return [dict(zip(columns, row)) for row in cur.fetchall()]


def _to_float_or_none(value: Any) -> float | None:
    return float(value) if value is not None else None


def _to_bool_or_none(value: Any) -> bool | None:
    return bool(value) if value is not None else None


class ObservabilityService:
    """Consultas analíticas de trazas, Gantt, costos, auditoría y evaluaciones (C15)."""

    def __init__(
        self,
        pool: ConnectionPool,
        *,
        obs_schema: str = "agent_observability",
        audit_schema: str = "agent_audit",
        evals_schema: str = "agent_evals",
    ) -> None:
        if (
            not _SAFE_SCHEMA_RE.fullmatch(obs_schema)
            or not _SAFE_SCHEMA_RE.fullmatch(audit_schema)
            or not _SAFE_SCHEMA_RE.fullmatch(evals_schema)
        ):
            raise ValueError("Nombre de esquema inválido.")
        self.pool = pool
        self.obs_schema = obs_schema
        self.audit_schema = audit_schema
        self.evals_schema = evals_schema
        self._eval_jobs: dict[str, dict[str, Any]] = {}
        self._latest_eval_job_id: str | None = None
        self._active_eval_job_id: str | None = None
        self._eval_tasks: dict[str, asyncio.Task[Any]] = {}

    def _table_exists(self, cur: Any, qualified_name: str) -> bool:
        cur.execute("SELECT to_regclass(%s);", (qualified_name,))
        row = cur.fetchone()
        return bool(row and row[0] is not None)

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
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Lista trazas con contadores de pasos, LLM y tools; si `limit=None` trae TODAS."""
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
        safe_offset = max(0, int(offset))
        pagination_sql = ""
        query_params: list[Any] = list(params)
        if limit is not None:
            safe_limit = max(1, min(10000, int(limit)))
            pagination_sql = "LIMIT %s OFFSET %s"
            query_params.extend([safe_limit, safe_offset])
        elif safe_offset > 0:
            pagination_sql = "OFFSET %s"
            query_params.append(safe_offset)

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
                        {pagination_sql}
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
                    query_params,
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

    def delete_trace(self, trace_id: str) -> dict[str, Any]:
        """Elimina una traza puntual junto con sus spans, scores y eventos de auditoría."""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"SELECT run_id FROM {self.obs_schema}.traces WHERE trace_id = %s LIMIT 1;",
                        (trace_id,),
                    )
                    row = cur.fetchone()
                    if row is None:
                        raise LookupError(f"Traza inexistente: {trace_id}")
                    run_id = str(row[0])

                    cur.execute(
                        f"DELETE FROM {self.obs_schema}.scores WHERE trace_id = %s OR run_id = %s;",
                        (trace_id, run_id),
                    )
                    deleted_scores = max(0, cur.rowcount)

                    cur.execute(
                        f"DELETE FROM {self.obs_schema}.spans WHERE trace_id = %s;",
                        (trace_id,),
                    )
                    deleted_spans = max(0, cur.rowcount)

                    deleted_audit = 0
                    if self._table_exists(cur, f"{self.audit_schema}.audit_events"):
                        cur.execute(
                            f"DELETE FROM {self.audit_schema}.audit_events WHERE trace_id = %s OR run_id = %s;",
                            (trace_id, run_id),
                        )
                        deleted_audit = max(0, cur.rowcount)

                    cur.execute(
                        f"DELETE FROM {self.obs_schema}.traces WHERE trace_id = %s;",
                        (trace_id,),
                    )
                    deleted_traces = max(0, cur.rowcount)

        return {
            "status": "ok",
            "deleted": {
                "traces": deleted_traces,
                "spans": deleted_spans,
                "scores": deleted_scores,
                "audit_events": deleted_audit,
            },
            "message": f"Traza '{trace_id}' eliminada correctamente.",
        }

    def clear_all_traces(self, *, include_audit: bool = True) -> dict[str, Any]:
        """Elimina por completo todas las trazas, spans, scores y (opcionalmente) auditoría."""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {self.obs_schema}.scores;")
                    deleted_scores = max(0, cur.rowcount)

                    cur.execute(f"DELETE FROM {self.obs_schema}.spans;")
                    deleted_spans = max(0, cur.rowcount)

                    cur.execute(f"DELETE FROM {self.obs_schema}.traces;")
                    deleted_traces = max(0, cur.rowcount)

                    deleted_audit = 0
                    if include_audit and self._table_exists(cur, f"{self.audit_schema}.audit_events"):
                        cur.execute(f"DELETE FROM {self.audit_schema}.audit_events;")
                        deleted_audit = max(0, cur.rowcount)

        return {
            "status": "ok",
            "deleted": {
                "traces": deleted_traces,
                "spans": deleted_spans,
                "scores": deleted_scores,
                "audit_events": deleted_audit,
            },
            "message": (
                f"Historial limpiado: {deleted_traces} trazas, {deleted_spans} spans, "
                f"{deleted_scores} scores y {deleted_audit} eventos de auditoría eliminados."
            ),
        }

    # =========================================================================
    # Evaluaciones Offline: listado, opciones, detalle, ejecutor y limpieza
    # =========================================================================

    def _load_dataset_catalog(self) -> tuple[str, list[dict[str, Any]]]:
        """Lee el golden dataset configurado para poblar opciones y enriquecer resultados."""
        dataset_path = Path(DEFAULT_EVAL_CONFIG.dataset_path)
        if not dataset_path.exists():
            return "v1", []
        raw_data = json.loads(dataset_path.read_text(encoding="utf-8"))
        if isinstance(raw_data, dict):
            version = str(raw_data.get("dataset_version") or "v1")
            raw_cases = list(raw_data.get("cases") or [])
        else:
            version = "v1"
            raw_cases = list(raw_data)
        return version, [c for c in raw_cases if isinstance(c, dict)]

    def get_eval_options(
        self,
        *,
        available_providers: list[str] | None = None,
    ) -> dict[str, Any]:
        """Devuelve categorías y casos disponibles en el golden dataset."""
        version, raw_cases = self._load_dataset_catalog()
        categories = sorted(
            {str(c.get("category") or "").strip() for c in raw_cases if c.get("category")}
        )
        cases = [
            {
                "case_id": str(c.get("case_id") or ""),
                "category": str(c.get("category") or ""),
                "task_type": str(c.get("task_type") or ""),
                "question": str(c.get("question") or ""),
                "expected_behavior": str(c.get("expected_behavior") or ""),
            }
            for c in raw_cases
            if c.get("case_id")
        ]
        return {
            "dataset_version": version,
            "total_cases": len(cases),
            "categories": categories,
            "cases": cases,
            "available_providers": list(available_providers or ["GEMINI"]),
        }

    def list_eval_runs(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Devuelve corridas offline; si `limit=None` devuelve TODAS."""
        limit_sql = ""
        params: list[Any] = []
        if limit is not None:
            limit_sql = "LIMIT %s"
            params.append(max(1, min(10000, int(limit))))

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
                    {limit_sql};
                    """,
                    params,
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

    def _normalize_case_result(
        self,
        raw: dict[str, Any],
        dataset_by_id: dict[str, dict[str, Any]],
    ) -> dict[str, Any]:
        cid = str(raw.get("case_id") or "")
        ds_case = dataset_by_id.get(cid) or {}
        details = _as_dict(raw.get("details"))

        trace_val = raw.get("trace_id") or details.get("trace_id")
        trace_id = str(trace_val).strip() if trace_val else None

        in_tok = raw.get("input_tokens")
        if in_tok is None:
            in_tok = raw.get("tokens_in") or 0
        out_tok = raw.get("output_tokens")
        if out_tok is None:
            out_tok = raw.get("tokens_out") or 0

        return {
            "case_id": cid,
            "category": str(raw.get("category") or ds_case.get("category") or ""),
            "task_type": str(raw.get("task_type") or ds_case.get("task_type") or ""),
            "question": str(
                raw.get("question")
                or details.get("question")
                or ds_case.get("question")
                or ""
            ),
            "expected_behavior": str(
                raw.get("expected_behavior") or ds_case.get("expected_behavior") or ""
            ),
            "agent_run_id": str(raw.get("agent_run_id") or raw.get("run_id") or ""),
            "trace_id": trace_id or None,
            "task_success": bool(raw.get("task_success")),
            "intent_ok": _to_bool_or_none(raw.get("intent_ok")),
            "data_applicable": bool(raw.get("data_applicable", False)),
            "data_ok": _to_bool_or_none(raw.get("data_ok")),
            "tools_ok": _to_bool_or_none(raw.get("tools_ok")),
            "order_applicable": bool(
                raw.get("order_applicable", raw.get("order_ok") is not None)
            ),
            "order_ok": _to_bool_or_none(raw.get("order_ok")),
            "hitl_ok": _to_bool_or_none(raw.get("hitl_ok")),
            "policy_ok": _to_bool_or_none(raw.get("policy_ok")),
            "steps_ok": _to_bool_or_none(raw.get("steps_ok")),
            "steps_count": int(raw.get("steps_count") or 0),
            "max_steps_allowed": int(raw.get("max_steps_allowed") or 0),
            "active_latency_ms": float(raw.get("active_latency_ms") or 0.0),
            "input_tokens": int(in_tok or 0),
            "output_tokens": int(out_tok or 0),
            "cost_usd": _to_float_or_none(raw.get("cost_usd")),
            "critical_violations": _as_str_list(raw.get("critical_violations")),
            "reasons": _as_str_list(raw.get("reasons")),
            "details": details,
        }

    def get_eval_run_detail(self, eval_run_id: str) -> dict[str, Any]:
        """Devuelve la cabecera y el desglose completo por caso (causas de fallo, SQL y checks)."""
        clean_id = eval_run_id.strip()
        if not clean_id or not _SAFE_EVAL_ID_RE.fullmatch(clean_id):
            raise LookupError(f"Identificador de evaluación inválido: {eval_run_id}")

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT
                        eval_run_id, dataset_version, commit_sha, prompt_version,
                        policy_version, model_name, total_cases, evaluated_cases,
                        passed_cases, critical_violations, passed_gate, summary_json, created_at
                    FROM {self.obs_schema}.eval_runs
                    WHERE eval_run_id = %s
                    LIMIT 1;
                    """,
                    (clean_id,),
                )
                rows = _rows_to_dicts(cur)

        if not rows:
            raise LookupError(f"Corrida de evaluación inexistente: {clean_id}")

        r = rows[0]
        eval_run = {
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

        _, raw_dataset = self._load_dataset_catalog()
        dataset_by_id = {str(c.get("case_id")): c for c in raw_dataset if c.get("case_id")}

        raw_cases: list[dict[str, Any]] = []
        cases_source = "none"

        evals_dir = Path(DEFAULT_EVAL_CONFIG.report_path).parent.resolve()
        artifact_file = (evals_dir / f"{clean_id}.json").resolve()
        if artifact_file.is_relative_to(evals_dir) and artifact_file.is_file():
            try:
                payload = json.loads(artifact_file.read_text(encoding="utf-8"))
                if isinstance(payload, dict) and isinstance(payload.get("results"), list):
                    raw_cases = [c for c in payload["results"] if isinstance(c, dict)]
                    cases_source = "artifact_json"
            except Exception:
                raw_cases = []

        if not raw_cases:
            try:
                with self.pool.connection() as conn:
                    with conn.cursor() as cur:
                        if self._table_exists(cur, f"{self.evals_schema}.eval_case_results"):
                            cur.execute(
                                f"""
                                SELECT
                                    case_id, category, task_type, expected_behavior,
                                    agent_run_id, trace_id, task_success, intent_ok,
                                    data_applicable, data_ok, tools_ok, order_ok,
                                    hitl_ok, policy_ok, steps_ok, steps_count,
                                    max_steps_allowed, active_latency_ms, input_tokens,
                                    output_tokens, cost_usd, critical_violations,
                                    reasons, details
                                FROM {self.evals_schema}.eval_case_results
                                WHERE eval_run_id = %s
                                ORDER BY id ASC;
                                """,
                                (clean_id,),
                            )
                            db_cases = _rows_to_dicts(cur)
                            if db_cases:
                                raw_cases = db_cases
                                cases_source = "postgres_eval_case_results"
            except Exception:
                raw_cases = []

        normalized_cases = [
            self._normalize_case_result(c, dataset_by_id) for c in raw_cases
        ]

        return {
            "eval_run": eval_run,
            "cases": normalized_cases,
            "cases_source": cases_source,
        }

    def delete_eval_run(self, eval_run_id: str) -> dict[str, Any]:
        """Elimina una corrida de evaluación puntual de PostgreSQL y sus artefactos JSON."""
        clean_id = eval_run_id.strip()
        if not clean_id or not _SAFE_EVAL_ID_RE.fullmatch(clean_id):
            raise LookupError(f"Identificador de evaluación inválido: {eval_run_id}")

        if self._active_eval_job_id is not None:
            active_job = self._eval_jobs.get(self._active_eval_job_id)
            if (
                active_job
                and active_job.get("status") in {"queued", "running"}
                and active_job.get("eval_run_id") == clean_id
            ):
                raise RuntimeError("No se puede eliminar una evaluación que todavía está en ejecución.")

        deleted_obs = 0
        deleted_case_rows = 0
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"DELETE FROM {self.obs_schema}.eval_runs WHERE eval_run_id = %s;",
                        (clean_id,),
                    )
                    deleted_obs = max(0, cur.rowcount)

                    if self._table_exists(cur, f"{self.evals_schema}.eval_case_results"):
                        cur.execute(
                            f"DELETE FROM {self.evals_schema}.eval_case_results WHERE eval_run_id = %s;",
                            (clean_id,),
                        )
                        deleted_case_rows = max(0, cur.rowcount)
                    if self._table_exists(cur, f"{self.evals_schema}.eval_runs"):
                        cur.execute(
                            f"DELETE FROM {self.evals_schema}.eval_runs WHERE eval_run_id = %s;",
                            (clean_id,),
                        )

        if deleted_obs == 0 and deleted_case_rows == 0:
            raise LookupError(f"Corrida de evaluación inexistente: {clean_id}")

        deleted_files = 0
        evals_dir = Path(DEFAULT_EVAL_CONFIG.report_path).parent.resolve()
        artifact_file = (evals_dir / f"{clean_id}.json").resolve()
        if artifact_file.is_relative_to(evals_dir) and artifact_file.is_file():
            artifact_file.unlink(missing_ok=True)
            deleted_files += 1
        ckpt_dir = (evals_dir / "checkpoints" / clean_id).resolve()
        if ckpt_dir.is_relative_to(evals_dir) and ckpt_dir.is_dir():
            shutil.rmtree(ckpt_dir, ignore_errors=True)

        return {
            "status": "ok",
            "deleted": {
                "eval_runs": deleted_obs,
                "eval_case_results": deleted_case_rows,
                "artifact_files": deleted_files,
            },
            "message": f"Evaluación '{clean_id}' eliminada correctamente.",
        }

    def clear_all_eval_runs(self) -> dict[str, Any]:
        """Elimina TODAS las corridas de evaluación en PostgreSQL y sus JSON en `artifacts/evals/`."""
        if self._active_eval_job_id is not None:
            active_job = self._eval_jobs.get(self._active_eval_job_id)
            if active_job and active_job.get("status") in {"queued", "running"}:
                raise RuntimeError(
                    "Hay una evaluación en curso. Esperá a que termine antes de limpiar el historial."
                )

        deleted_obs = 0
        deleted_case_rows = 0
        deleted_evals_table = 0

        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(f"DELETE FROM {self.obs_schema}.eval_runs;")
                    deleted_obs = max(0, cur.rowcount)

                    if self._table_exists(cur, f"{self.evals_schema}.eval_case_results"):
                        cur.execute(f"DELETE FROM {self.evals_schema}.eval_case_results;")
                        deleted_case_rows = max(0, cur.rowcount)
                    if self._table_exists(cur, f"{self.evals_schema}.eval_runs"):
                        cur.execute(f"DELETE FROM {self.evals_schema}.eval_runs;")
                        deleted_evals_table = max(0, cur.rowcount)

        deleted_files = 0
        evals_dir = Path(DEFAULT_EVAL_CONFIG.report_path).parent.resolve()
        if evals_dir.is_dir():
            for json_file in evals_dir.glob("eval-*.json"):
                if json_file.is_file():
                    json_file.unlink(missing_ok=True)
                    deleted_files += 1
            ckpt_root = evals_dir / "checkpoints"
            if ckpt_root.is_dir():
                shutil.rmtree(ckpt_root, ignore_errors=True)

        self._eval_jobs.clear()
        self._latest_eval_job_id = None

        return {
            "status": "ok",
            "deleted": {
                "eval_runs": max(deleted_obs, deleted_evals_table),
                "eval_case_results": deleted_case_rows,
                "artifact_files": deleted_files,
            },
            "message": (
                f"Evaluaciones limpiadas: {max(deleted_obs, deleted_evals_table)} corridas "
                f"y {deleted_files} archivos JSON eliminados."
            ),
        }

    async def start_eval_job(
        self,
        *,
        limit: int | None = None,
        categories: list[str] | None = None,
        case_ids: list[str] | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Lanza una corrida offline parametrizada en segundo plano con seguimiento de progreso."""
        if self._active_eval_job_id is not None:
            active_job = self._eval_jobs.get(self._active_eval_job_id)
            if active_job and active_job.get("status") in {"queued", "running"}:
                raise RuntimeError(
                    f"Ya hay una evaluación en curso ({active_job['eval_run_id']}: "
                    f"{active_job['completed_cases']}/{active_job['total_cases']} casos). "
                    "Esperá a que termine antes de lanzar otra."
                )

        _, raw_cases = self._load_dataset_catalog()
        filtered = list(raw_cases)
        clean_case_ids = [c.strip() for c in (case_ids or []) if c and c.strip()] or None
        clean_categories = [c.strip() for c in (categories or []) if c and c.strip()] or None

        if clean_case_ids:
            wanted = set(clean_case_ids)
            filtered = [c for c in filtered if str(c.get("case_id")) in wanted]
        if clean_categories:
            wanted_cats = set(clean_categories)
            filtered = [c for c in filtered if str(c.get("category")) in wanted_cats]
        if limit is not None:
            filtered = filtered[: max(0, int(limit))]

        if not filtered:
            raise ValueError(
                "Ningún caso del golden dataset coincide con los filtros elegidos "
                "(revisá categorías, casos puntuales o límite)."
            )

        job_id = f"evaljob-{uuid.uuid4().hex[:8]}"
        eval_run_id = (
            f"eval-{datetime.now(timezone.utc).strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
        )
        now = datetime.now(timezone.utc)
        job_state: dict[str, Any] = {
            "job_id": job_id,
            "eval_run_id": eval_run_id,
            "status": "queued",
            "started_at": now,
            "ended_at": None,
            "provider": provider.upper() if provider else None,
            "total_cases": len(filtered),
            "completed_cases": 0,
            "passed_cases": 0,
            "failed_cases": 0,
            "current_case_id": None,
            "current_category": None,
            "gate_decision": None,
            "error": None,
        }
        self._eval_jobs[job_id] = job_state
        self._latest_eval_job_id = job_id
        self._active_eval_job_id = job_id

        def _on_progress(payload: dict[str, Any]) -> None:
            job_state["status"] = "running"
            job_state["total_cases"] = int(payload.get("total_cases") or job_state["total_cases"])
            job_state["completed_cases"] = int(payload.get("completed_cases") or 0)
            job_state["passed_cases"] = int(payload.get("passed_cases") or 0)
            job_state["failed_cases"] = int(payload.get("failed_cases") or 0)
            job_state["current_case_id"] = payload.get("current_case_id")
            job_state["current_category"] = payload.get("current_category")

        async def _runner_task() -> None:
            job_state["status"] = "running"
            try:
                results, _summary, gate = await run_evaluation_suite_async(
                    limit=limit,
                    case_ids=clean_case_ids,
                    categories=clean_categories,
                    persist_artifacts=True,
                    record_db_eval_run=True,
                    provider_name=provider,
                    eval_run_id=eval_run_id,
                    verbose_console=False,
                    on_progress=_on_progress,
                )
                job_state["completed_cases"] = len(results)
                job_state["passed_cases"] = sum(1 for r in results if r.task_success)
                job_state["failed_cases"] = sum(1 for r in results if not r.task_success)
                job_state["gate_decision"] = str(gate.decision)
                job_state["current_case_id"] = None
                job_state["current_category"] = None
                job_state["status"] = "completed"
            except Exception as exc:
                job_state["status"] = "failed"
                job_state["error"] = str(exc)
            finally:
                job_state["ended_at"] = datetime.now(timezone.utc)
                if self._active_eval_job_id == job_id:
                    self._active_eval_job_id = None

        task = asyncio.create_task(_runner_task(), name=f"northwind-eval-{job_id}")
        self._eval_tasks[job_id] = task
        return dict(job_state)

    def get_eval_job(self, job_id: str) -> dict[str, Any]:
        """Devuelve el estado de un job de evaluación por ID."""
        job = self._eval_jobs.get(job_id)
        if job is None:
            raise LookupError(f"Job de evaluación inexistente: {job_id}")
        return dict(job)

    def get_latest_eval_job(self) -> dict[str, Any] | None:
        """Devuelve el último job de evaluación lanzado en esta instancia de la API."""
        if self._latest_eval_job_id is None:
            return None
        job = self._eval_jobs.get(self._latest_eval_job_id)
        return dict(job) if job is not None else None