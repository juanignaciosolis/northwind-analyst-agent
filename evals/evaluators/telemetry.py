from __future__ import annotations

import math

from pydantic import BaseModel, ConfigDict

from evals.pricing import estimate_trace_cost_usd
from evals.schemas import AgentExecutionTrace, CaseEvalResult, TelemetryMetrics
from src.settings import Settings, settings


def compute_percentile(values: list[float], percentile: float) -> float:
    """Calcula un percentil (0-100) con interpolación lineal."""
    if not values:
        return 0.0

    ordered = sorted(values)
    if len(ordered) == 1:
        return round(ordered[0], 2)

    rank = (percentile / 100.0) * (len(ordered) - 1)
    lower = math.floor(rank)
    upper = math.ceil(rank)

    if lower == upper:
        return round(ordered[int(rank)], 2)

    weight = rank - lower
    interpolated = ordered[lower] + weight * (ordered[upper] - ordered[lower])
    return round(interpolated, 2)


class TelemetryEvaluator:
    """Extrae latencia activa, espera HITL, tokens y costo estimado de una traza."""

    def __init__(self, app_settings: Settings = settings) -> None:
        self.app_settings = app_settings

    def evaluate(self, trace: AgentExecutionTrace) -> TelemetryMetrics:
        usages = trace.token_usages

        if usages and all(u.input_tokens is not None for u in usages):
            total_input: int | None = sum(u.input_tokens or 0 for u in usages)
        else:
            total_input = None

        if usages and all(u.output_tokens is not None for u in usages):
            total_output: int | None = sum(u.output_tokens or 0 for u in usages)
        else:
            total_output = None

        estimated_cost = estimate_trace_cost_usd(
            usages,
            app_settings=self.app_settings,
        )

        return TelemetryMetrics(
            active_latency_ms=round(trace.active_latency_ms, 2),
            hitl_wait_ms=round(trace.hitl_wait_ms, 2),
            total_input_tokens=total_input,
            total_output_tokens=total_output,
            estimated_cost_usd=estimated_cost,
        )


class RunTelemetryAggregate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    p50_active_latency_ms: float
    p95_active_latency_ms: float
    avg_steps: float
    total_retries: int
    total_cost_usd: float | None = None
    avg_cost_per_run_usd: float | None = None
    cost_per_successful_task_usd: float | None = None


def aggregate_run_telemetry(results: list[CaseEvalResult]) -> RunTelemetryAggregate:
    """Consolida latencia (p50/p95), pasos, retries y costos para toda una corrida."""
    evaluable_results = [r for r in results if r.evaluable]
    if not evaluable_results:
        return RunTelemetryAggregate(
            p50_active_latency_ms=0.0,
            p95_active_latency_ms=0.0,
            avg_steps=0.0,
            total_retries=0,
        )

    latencies = [r.telemetry.active_latency_ms for r in evaluable_results]
    p50 = compute_percentile(latencies, 50.0)
    p95 = compute_percentile(latencies, 95.0)

    avg_steps = round(
        sum(r.trajectory_check.steps_count for r in evaluable_results)
        / len(evaluable_results),
        2,
    )
    total_retries = sum(r.trajectory_check.retries_count for r in evaluable_results)

    costs = [r.telemetry.estimated_cost_usd for r in evaluable_results]
    if all(c is not None for c in costs):
        known_costs = [c for c in costs if c is not None]
        total_cost = round(sum(known_costs), 6)
        avg_cost = round(total_cost / len(known_costs), 6)

        success_count = sum(1 for r in evaluable_results if r.task_success)
        cost_per_success = (
            round(total_cost / success_count, 6) if success_count > 0 else None
        )
    else:
        total_cost = None
        avg_cost = None
        cost_per_success = None

    return RunTelemetryAggregate(
        p50_active_latency_ms=p50,
        p95_active_latency_ms=p95,
        avg_steps=avg_steps,
        total_retries=total_retries,
        total_cost_usd=total_cost,
        avg_cost_per_run_usd=avg_cost,
        cost_per_successful_task_usd=cost_per_success,
    )