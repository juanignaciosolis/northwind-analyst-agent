from __future__ import annotations

from pydantic import BaseModel, ConfigDict

from evals.schemas import TokenUsage
from src.settings import Settings, settings


class ProviderRate(BaseModel):
    """Tarifas en USD por cada 1.000.000 de tokens tomadas de Settings."""

    model_config = ConfigDict(extra="forbid")

    input_per_1m: float
    output_per_1m: float


def resolve_provider_rate(
    provider: str,
    app_settings: Settings = settings,
) -> ProviderRate | None:
    """Devuelve las tarifas configuradas en Settings para GEMINI u OPENAI."""
    normalized = provider.strip().upper()

    if normalized == "GEMINI":
        return ProviderRate(
            input_per_1m=app_settings.gemini_input_usd_per_million,
            output_per_1m=app_settings.gemini_output_usd_per_million,
        )

    if normalized == "OPENAI":
        return ProviderRate(
            input_per_1m=app_settings.openai_input_usd_per_million,
            output_per_1m=app_settings.openai_output_usd_per_million,
        )

    return None


def estimate_usage_cost_usd(
    usage: TokenUsage,
    app_settings: Settings = settings,
) -> float | None:
    """Calcula el costo en USD de una llamada individual al LLM usando Settings.

    Devuelve None si faltan tokens o si el proveedor no está configurado.
    """
    if usage.input_tokens is None or usage.output_tokens is None:
        return None

    rate = resolve_provider_rate(usage.provider, app_settings=app_settings)
    if rate is None:
        return None

    # Si el proveedor reporta reasoning_tokens aparte, se tarifa a tasa de salida
    total_output = usage.output_tokens + max(0, usage.reasoning_tokens)

    cost = (
        (usage.input_tokens * rate.input_per_1m)
        + (total_output * rate.output_per_1m)
    ) / 1_000_000.0

    return round(cost, 6)


def estimate_trace_cost_usd(
    usages: list[TokenUsage],
    app_settings: Settings = settings,
) -> float | None:
    """Suma el costo de todas las llamadas LLM del run (incluyendo retries).

    Si no hay registros o alguna llamada tiene costo desconocido, devuelve None.
    """
    if not usages:
        return None

    total = 0.0
    for usage in usages:
        call_cost = estimate_usage_cost_usd(usage, app_settings=app_settings)
        if call_cost is None:
            return None
        total += call_cost

    return round(total, 6)