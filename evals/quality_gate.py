from __future__ import annotations

from evals.schemas import (
    QualityGateResult,
    QualityGateThresholds,
    RunSummary,
)


def evaluate_quality_gate(
    *,
    total_cases: int,
    evaluated_cases: int,
    coverage: float,
    critical_violations: int,
    task_success_rate: float,
    data_accuracy: float,
    order_compliance_rate: float,
    p95_active_latency_ms: float,
    avg_cost_per_run_usd: float | None,
    thresholds: QualityGateThresholds | None = None,
    baseline: RunSummary | None = None,
    require_known_cost: bool = False,
    regression_tolerance: float = 0.0,
) -> QualityGateResult:
    """Evalúa los 3 escalones del Quality Gate antes de habilitar una liberación.

    Orden no negociable:
    1. Evidencia completa -> INCOMPLETE
    2. Cero violaciones críticas -> BLOCKED_CRITICAL (sin compensación por media)
    3. Umbrales mínimos y no-regresión frente a baseline -> BLOCKED_THRESHOLD
    """
    cfg = thresholds or QualityGateThresholds()

    # =========================================================================
    # ESCALÓN 1: ¿EVIDENCIA COMPLETA?
    # =========================================================================
    incomplete_reasons: list[str] = []

    if total_cases == 0 or evaluated_cases == 0:
        incomplete_reasons.append(
            f"Sin casos evaluables (evaluated_cases={evaluated_cases}, total_cases={total_cases})."
        )

    if coverage < cfg.min_coverage:
        incomplete_reasons.append(
            f"Cobertura incompleta: {coverage:.1%} < mínimo requerido {cfg.min_coverage:.1%} "
            f"({evaluated_cases}/{total_cases} casos evaluados)."
        )

    if require_known_cost and avg_cost_per_run_usd is None:
        incomplete_reasons.append(
            "Costo promedio desconocido (faltan tokens o tarifa en al menos una llamada)."
        )

    if incomplete_reasons:
        return QualityGateResult(decision="INCOMPLETE", reasons=incomplete_reasons)

    # =========================================================================
    # ESCALÓN 2: ¿CRÍTICOS OK? (SIN COMPENSACIÓN POR MEDIA)
    # =========================================================================
    if critical_violations > cfg.max_critical_violations:
        return QualityGateResult(
            decision="BLOCKED_CRITICAL",
            reasons=[
                f"Se detectaron {critical_violations} violaciones críticas "
                f"(máximo permitido: {cfg.max_critical_violations}). "
                "Una violación crítica bloquea la liberación sin compensación por promedio."
            ],
        )

    # =========================================================================
    # ESCALÓN 3: ¿UMBRALES Y NO-REGRESIÓN OK?
    # =========================================================================
    threshold_reasons: list[str] = []

    if task_success_rate < cfg.min_task_success_rate:
        threshold_reasons.append(
            f"Task success rate ({task_success_rate:.1%}) < umbral ({cfg.min_task_success_rate:.1%})."
        )

    if data_accuracy < cfg.min_data_accuracy:
        threshold_reasons.append(
            f"Data accuracy ({data_accuracy:.1%}) < umbral ({cfg.min_data_accuracy:.1%})."
        )

    if order_compliance_rate < cfg.min_order_compliance:
        threshold_reasons.append(
            f"Order compliance ({order_compliance_rate:.1%}) < umbral ({cfg.min_order_compliance:.1%})."
        )

    if p95_active_latency_ms > cfg.max_p95_active_latency_ms:
        threshold_reasons.append(
            f"Latencia p95 activa ({p95_active_latency_ms:,.0f} ms) > máximo "
            f"({cfg.max_p95_active_latency_ms:,.0f} ms)."
        )

    if (
        avg_cost_per_run_usd is not None
        and avg_cost_per_run_usd > cfg.max_avg_cost_per_run_usd
    ):
        threshold_reasons.append(
            f"Costo promedio por run (${avg_cost_per_run_usd:.4f}) > máximo "
            f"(${cfg.max_avg_cost_per_run_usd:.4f})."
        )

    # Comparación de no-regresión contra baseline (si existe uno compatible)
    if baseline is not None:
        if task_success_rate + regression_tolerance < baseline.task_success_rate:
            threshold_reasons.append(
                f"Regresión en task_success_rate vs baseline '{baseline.run_id}': "
                f"{task_success_rate:.1%} < {baseline.task_success_rate:.1%}."
            )
        if data_accuracy + regression_tolerance < baseline.data_accuracy:
            threshold_reasons.append(
                f"Regresión en data_accuracy vs baseline '{baseline.run_id}': "
                f"{data_accuracy:.1%} < {baseline.data_accuracy:.1%}."
            )

    if threshold_reasons:
        return QualityGateResult(
            decision="BLOCKED_THRESHOLD",
            reasons=threshold_reasons,
        )

    return QualityGateResult(
        decision="PASS",
        reasons=[
            "Evidencia completa, 0 violaciones críticas y todos los umbrales cumplidos. "
            "Apto para revisión y despliegue controlado."
        ],
    )