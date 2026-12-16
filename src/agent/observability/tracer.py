from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
import json
import logging
import time
from typing import Any, Iterator, Literal
import uuid

from psycopg_pool import ConnectionPool

from src.agent.observability.sanitizer import sanitize_payload

logger = logging.getLogger(__name__)

SpanType = Literal[
    "agent_run",
    "step",
    "context",
    "llm_generation",
    "sql_query",
    "skill",
    "memory",
    "artifact",
    "tool",
    "guardrail",
    "hitl",
    "final_answer",
]

ScoreSource = Literal["runtime_rule", "pytest_eval", "human_feedback", "llm_judge"]

_CURRENT_TRACE: ContextVar["TraceHandle | None"] = ContextVar(
    "northwind_obs_current_trace", default=None
)
_SPAN_STACK: ContextVar[tuple[str, ...]] = ContextVar(
    "northwind_obs_span_stack", default=()
)


def _utc_now() -> datetime:
    """Devuelve el timestamp actual en UTC."""
    return datetime.now(timezone.utc)


@dataclass
class SpanHandle:
    """Referencia mutable a un span activo dentro de una traza (C15)."""

    span_id: str
    trace_id: str
    parent_span_id: str | None
    name: str
    span_type: SpanType
    started_at: datetime = field(default_factory=_utc_now)
    _perf_start: float = field(default_factory=time.perf_counter)
    status: str = "ok"
    provider: str | None = None
    model_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    cost_usd: float | None = None
    attributes: dict[str, Any] = field(default_factory=dict)
    error_message: str | None = None

    def set_attribute(self, key: str, value: Any) -> None:
        """Agrega o actualiza un atributo puntual del span."""
        self.attributes[key] = value

    def set_attributes(self, data: dict[str, Any]) -> None:
        """Agrega o actualiza múltiples atributos del span."""
        self.attributes.update(data)

    def set_llm_usage(
        self,
        *,
        provider: str | None,
        model_name: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        cost_usd: float | None = None,
    ) -> None:
        """Registra proveedor, modelo, tokens y costo en un span `llm_generation`."""
        self.provider = provider
        self.model_name = model_name
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        if cost_usd is not None:
            self.cost_usd = cost_usd

    def set_status(self, status: str, error_message: str | None = None) -> None:
        """Actualiza el estado final del span y su mensaje de error opcional."""
        self.status = status
        if error_message:
            self.error_message = error_message


@dataclass
class TraceHandle:
    """Referencia mutable a la ejecución técnica actual (`trace_id`) correlacionada con `run_id` (C15)."""

    trace_id: str
    run_id: str
    session_id: str
    user_id: str
    started_at: datetime = field(default_factory=_utc_now)
    _perf_start: float = field(default_factory=time.perf_counter)
    human_wait_ms: float = 0.0
    stop_reason: str | None = None
    status: str = "ok"
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    estimated_cost_usd: float | None = None
    _has_unknown_cost: bool = False
    provider: str | None = None
    model_name: str | None = None
    metadata: dict[str, Any] = field(default_factory=dict)

    def add_human_wait(self, seconds: float) -> None:
        """Acumula tiempo de espera humana (HITL) separado de la latencia activa."""
        if seconds > 0:
            self.human_wait_ms += round(seconds * 1000.0, 2)

    def set_outcome(self, *, stop_reason: str, status: str | None = None) -> None:
        """Fija el `stop_reason` y el estado final de la traza."""
        self.stop_reason = stop_reason
        if status is not None:
            self.status = status
        elif stop_reason in {"final_answer", "waiting_for_approval"}:
            self.status = "ok"
        else:
            self.status = "error"

    def accumulate_llm_leaf(
        self,
        *,
        provider: str | None,
        model_name: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
        cost_usd: float | None,
    ) -> None:
        """Agrega tokens y costos exclusivamente desde spans hoja `llm_generation` (sin doble conteo)."""
        if provider:
            self.provider = provider
        if model_name:
            self.model_name = model_name
        if input_tokens is not None:
            self.total_input_tokens += int(input_tokens)
        if output_tokens is not None:
            self.total_output_tokens += int(output_tokens)
        if cost_usd is not None:
            self.estimated_cost_usd = round(
                (self.estimated_cost_usd or 0.0) + cost_usd, 8
            )
        elif (input_tokens or 0) > 0 or (output_tokens or 0) > 0:
            self._has_unknown_cost = True

    @property
    def current_span_id(self) -> str | None:
        """Devuelve el `span_id` en el tope de la pila del contexto actual."""
        stack = _SPAN_STACK.get()
        return stack[-1] if stack else None


class PostgresTracer:
    """Tracer estructurado y fail-open respaldado por PostgreSQL (`agent_observability`) (C15)."""

    def __init__(
        self,
        pool: ConnectionPool | None,
        *,
        schema: str = "agent_observability",
        enabled: bool = True,
        capture_content: bool = True,
        environment: str = "development",
        prompt_version: str = "v1",
        policy_version: str = "v1",
        code_version: str = "local",
    ) -> None:
        """Inicializa el tracer con metadatos de versionado y caché local de tarifas."""
        self.pool = pool
        self.schema = schema
        self.enabled = enabled and pool is not None
        self.capture_content = capture_content
        self.environment = environment
        self.prompt_version = prompt_version
        self.policy_version = policy_version
        self.code_version = code_version
        self._pricing_cache: dict[tuple[str, str], tuple[float, float] | None] = {}

    @property
    def current_trace(self) -> TraceHandle | None:
        """Devuelve el `TraceHandle` activo en la corrutina/hilo actual."""
        return _CURRENT_TRACE.get()

    @property
    def current_trace_id(self) -> str | None:
        """Devuelve el `trace_id` activo si existe."""
        trace = _CURRENT_TRACE.get()
        return trace.trace_id if trace else None

    @property
    def current_span_id(self) -> str | None:
        """Devuelve el `span_id` activo si existe."""
        stack = _SPAN_STACK.get()
        return stack[-1] if stack else None

    def _lookup_pricing(
        self, provider: str | None, model_name: str | None
    ) -> tuple[float, float] | None:
        """Consulta la tarifa activa en `model_pricing`. Devuelve `None` si no existe (nunca 0)."""
        if not self.enabled or self.pool is None or not provider or not model_name:
            return None

        key = (provider.strip().upper(), model_name.strip().lower())
        if key in self._pricing_cache:
            return self._pricing_cache[key]

        try:
            with self.pool.connection() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT input_usd_per_million, output_usd_per_million
                        FROM {self.schema}.model_pricing
                        WHERE UPPER(provider) = %s
                          AND LOWER(model_name) = %s
                          AND active = TRUE
                        ORDER BY effective_from DESC
                        LIMIT 1;
                        """,
                        key,
                    )
                    row = cur.fetchone()
                    pricing = (float(row[0]), float(row[1])) if row else None
                    self._pricing_cache[key] = pricing
                    return pricing
        except Exception as exc:
            logger.warning("No se pudo consultar model_pricing (%s): %s", key, exc)
            return None

    def calculate_cost_usd(
        self,
        *,
        provider: str | None,
        model_name: str | None,
        input_tokens: int | None,
        output_tokens: int | None,
    ) -> float | None:
        """Calcula el costo en USD usando tarifas versionadas de `model_pricing`."""
        pricing = self._lookup_pricing(provider, model_name)
        if pricing is None:
            return None
        in_rate, out_rate = pricing
        in_cost = (int(input_tokens or 0) * in_rate) / 1_000_000.0
        out_cost = (int(output_tokens or 0) * out_rate) / 1_000_000.0
        return round(in_cost + out_cost, 8)

    def _insert_trace_start(self, trace: TraceHandle) -> None:
        """Inserta la cabecera inicial de la traza en `agent_observability.traces`."""
        if not self.enabled or self.pool is None:
            return
        safe_meta = sanitize_payload(
            trace.metadata, capture_content=self.capture_content
        )
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.traces (
                                trace_id,
                                run_id,
                                session_id,
                                user_id,
                                started_at,
                                status,
                                prompt_version,
                                policy_version,
                                code_version,
                                environment,
                                metadata_json
                            )
                            VALUES (
                                %s, %s, %s, %s, %s, 'running', %s, %s, %s, %s, %s::jsonb
                            );
                            """,
                            (
                                trace.trace_id,
                                trace.run_id,
                                trace.session_id,
                                trace.user_id,
                                trace.started_at,
                                self.prompt_version,
                                self.policy_version,
                                self.code_version,
                                self.environment,
                                json.dumps(safe_meta, ensure_ascii=False, default=str),
                            ),
                        )
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo iniciar traza '%s': %s",
                trace.trace_id,
                exc,
            )

    def _update_trace_end(
        self, trace: TraceHandle, ended_at: datetime, active_ms: float
    ) -> None:
        """Actualiza duración activa, espera HITL, tokens, costo y estado al cerrar la traza."""
        if not self.enabled or self.pool is None:
            return
        safe_meta = sanitize_payload(
            trace.metadata, capture_content=self.capture_content
        )
        final_cost = (
            None
            if (trace._has_unknown_cost and trace.estimated_cost_usd is None)
            else trace.estimated_cost_usd
        )
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            UPDATE {self.schema}.traces
                            SET ended_at = %s,
                                active_duration_ms = %s,
                                human_wait_ms = %s,
                                stop_reason = %s,
                                status = %s,
                                total_input_tokens = %s,
                                total_output_tokens = %s,
                                estimated_cost_usd = %s,
                                provider = %s,
                                model_name = %s,
                                metadata_json = %s::jsonb
                            WHERE trace_id = %s;
                            """,
                            (
                                ended_at,
                                round(max(0.0, active_ms), 2),
                                round(trace.human_wait_ms, 2),
                                trace.stop_reason,
                                trace.status,
                                trace.total_input_tokens,
                                trace.total_output_tokens,
                                final_cost,
                                trace.provider,
                                trace.model_name,
                                json.dumps(safe_meta, ensure_ascii=False, default=str),
                                trace.trace_id,
                            ),
                        )
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo cerrar traza '%s': %s",
                trace.trace_id,
                exc,
            )

    def _insert_span_start(self, span: SpanHandle) -> None:
        """Inserta el span al iniciarse para respetar la FK `parent_span_id` antes de abrir hijos."""
        if not self.enabled or self.pool is None:
            return
        safe_attrs = sanitize_payload(
            span.attributes, capture_content=self.capture_content
        )
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.spans (
                                span_id,
                                trace_id,
                                parent_span_id,
                                name,
                                span_type,
                                started_at,
                                status,
                                attributes_json
                            )
                            VALUES (
                                %s, %s, %s, %s, %s, %s, 'running', %s::jsonb
                            );
                            """,
                            (
                                span.span_id,
                                span.trace_id,
                                span.parent_span_id,
                                span.name,
                                span.span_type,
                                span.started_at,
                                json.dumps(safe_attrs, ensure_ascii=False, default=str),
                            ),
                        )
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo iniciar span '%s' (%s): %s",
                span.name,
                span.span_id,
                exc,
            )

    def _update_span_end(
        self, span: SpanHandle, ended_at: datetime, duration_ms: float
    ) -> None:
        """Actualiza métricas, estado y atributos finales del span al cerrar el bloque."""
        if not self.enabled or self.pool is None:
            return
        safe_attrs = sanitize_payload(
            span.attributes, capture_content=self.capture_content
        )
        safe_error = (
            sanitize_payload(span.error_message, max_str_len=500, capture_content=True)
            if span.error_message
            else None
        )
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            UPDATE {self.schema}.spans
                            SET ended_at = %s,
                                duration_ms = %s,
                                status = %s,
                                provider = %s,
                                model_name = %s,
                                input_tokens = %s,
                                output_tokens = %s,
                                cost_usd = %s,
                                attributes_json = %s::jsonb,
                                error_message = %s
                            WHERE span_id = %s;
                            """,
                            (
                                ended_at,
                                round(max(0.0, duration_ms), 2),
                                span.status,
                                span.provider,
                                span.model_name,
                                span.input_tokens,
                                span.output_tokens,
                                span.cost_usd,
                                json.dumps(safe_attrs, ensure_ascii=False, default=str),
                                safe_error,
                                span.span_id,
                            ),
                        )
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo cerrar span '%s' (%s): %s",
                span.name,
                span.span_id,
                exc,
            )

    @contextmanager
    def start_trace(
        self,
        *,
        run_id: str,
        session_id: str,
        user_id: str = "",
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[TraceHandle]:
        """Abre una traza raíz (`trace_id`) y garantiza su cierre fail-open."""
        trace = TraceHandle(
            trace_id=f"tr-{uuid.uuid4().hex[:12]}",
            run_id=run_id,
            session_id=session_id,
            user_id=user_id,
            metadata=dict(metadata or {}),
        )
        self._insert_trace_start(trace)
        trace_token = _CURRENT_TRACE.set(trace)
        stack_token = _SPAN_STACK.set(())

        try:
            yield trace
        except Exception as exc:
            trace.status = "error"
            if not trace.stop_reason:
                trace.stop_reason = type(exc).__name__
            trace.metadata["unhandled_error"] = str(exc)
            raise
        finally:
            ended_at = _utc_now()
            total_ms = (time.perf_counter() - trace._perf_start) * 1000.0
            active_ms = max(0.0, total_ms - trace.human_wait_ms)
            self._update_trace_end(trace, ended_at=ended_at, active_ms=active_ms)
            _SPAN_STACK.reset(stack_token)
            _CURRENT_TRACE.reset(trace_token)

    @contextmanager
    def start_span(
        self,
        name: str,
        *,
        span_type: SpanType,
        attributes: dict[str, Any] | None = None,
    ) -> Iterator[SpanHandle]:
        """Abre un span hijo del span activo, lo inserta al inicio y lo actualiza al salir."""
        trace = _CURRENT_TRACE.get()
        stack = _SPAN_STACK.get()
        parent_span_id = stack[-1] if stack else None
        trace_id = trace.trace_id if trace else "tr-orphan"

        span = SpanHandle(
            span_id=f"sp-{uuid.uuid4().hex[:12]}",
            trace_id=trace_id,
            parent_span_id=parent_span_id,
            name=name,
            span_type=span_type,
            attributes=dict(attributes or {}),
        )

        if trace is not None:
            self._insert_span_start(span)

        stack_token = _SPAN_STACK.set(stack + (span.span_id,))
        try:
            yield span
        except Exception as exc:
            span.set_status("error", error_message=str(exc))
            raise
        finally:
            ended_at = _utc_now()
            duration_ms = (time.perf_counter() - span._perf_start) * 1000.0

            if span.span_type == "llm_generation":
                if span.cost_usd is None:
                    span.cost_usd = self.calculate_cost_usd(
                        provider=span.provider,
                        model_name=span.model_name,
                        input_tokens=span.input_tokens,
                        output_tokens=span.output_tokens,
                    )
                if trace is not None:
                    trace.accumulate_llm_leaf(
                        provider=span.provider,
                        model_name=span.model_name,
                        input_tokens=span.input_tokens,
                        output_tokens=span.output_tokens,
                        cost_usd=span.cost_usd,
                    )

            if trace is not None:
                self._update_span_end(span, ended_at=ended_at, duration_ms=duration_ms)
            _SPAN_STACK.reset(stack_token)

    def record_score(
        self,
        *,
        run_id: str,
        name: str,
        value_numeric: float | None = None,
        value_label: str | None = None,
        trace_id: str | None = None,
        source: ScoreSource = "runtime_rule",
        comment: str = "",
    ) -> None:
        """Persiste un score determinístico o de evaluación en `agent_observability.scores`."""
        if not self.enabled or self.pool is None:
            return

        resolved_trace_id = trace_id or self.current_trace_id
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.scores (
                                trace_id,
                                run_id,
                                name,
                                value_numeric,
                                value_label,
                                source,
                                comment
                            )
                            VALUES (%s, %s, %s, %s, %s, %s, %s);
                            """,
                            (
                                resolved_trace_id,
                                run_id,
                                name,
                                value_numeric,
                                value_label,
                                source,
                                comment,
                            ),
                        )
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo registrar score '%s' (run_id=%s): %s",
                name,
                run_id,
                exc,
            )

    def record_eval_run(
        self,
        *,
        dataset_version: str,
        total_cases: int,
        evaluated_cases: int,
        passed_cases: int,
        critical_violations: int,
        passed_gate: bool,
        model_name: str = "",
        commit_sha: str = "",
        summary: dict[str, Any] | None = None,
        eval_run_id: str | None = None,
    ) -> str | None:
        """Registra una corrida offline de evaluación y su veredicto de Quality Gate."""
        if not self.enabled or self.pool is None:
            return None

        resolved_id = eval_run_id or f"eval-{uuid.uuid4().hex[:10]}"
        safe_summary = sanitize_payload(summary or {}, capture_content=True)
        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.eval_runs (
                                eval_run_id,
                                dataset_version,
                                commit_sha,
                                prompt_version,
                                policy_version,
                                model_name,
                                total_cases,
                                evaluated_cases,
                                passed_cases,
                                critical_violations,
                                passed_gate,
                                summary_json
                            )
                            VALUES (
                                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                            );
                            """,
                            (
                                resolved_id,
                                dataset_version,
                                commit_sha or self.code_version,
                                self.prompt_version,
                                self.policy_version,
                                model_name,
                                total_cases,
                                evaluated_cases,
                                passed_cases,
                                critical_violations,
                                passed_gate,
                                json.dumps(safe_summary, ensure_ascii=False, default=str),
                            ),
                        )
            return resolved_id
        except Exception as exc:
            logger.warning(
                "Observabilidad fail-open: no se pudo registrar eval_run '%s': %s",
                resolved_id,
                exc,
            )
            return None