from __future__ import annotations

import json
from pathlib import Path

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd
from rich.console import Console

from evals.schemas import CaseEvalResult, RunSummary

DEFAULT_EVAL_ARTIFACTS_DIR = Path("artifacts") / "evals"
HISTORY_FILENAME = "eval_history.jsonl"
CHART_FILENAME = "evals_evolucion.png"
REPORT_FILENAME = "REPORTE_EVALUACIONES.md"


def _summary_to_flat_row(summary: RunSummary) -> dict:
    """Aplana RunSummary para persistencia tabular en JSONL y Markdown."""
    return {
        "run_id": summary.run_id,
        "timestamp": summary.timestamp.isoformat(),
        "git_commit": summary.git_commit or "-",
        "dataset_version": summary.dataset_version,
        "provider": summary.provider,
        "model": summary.model,
        "prompt_version": summary.prompt_version,
        "evaluated": f"{summary.evaluated_cases}/{summary.total_cases}",
        "coverage": summary.coverage,
        "task_success_rate": summary.task_success_rate,
        "data_accuracy": summary.data_accuracy,
        "order_compliance_rate": summary.order_compliance_rate,
        "avg_steps": summary.avg_steps,
        "total_retries": summary.total_retries,
        "critical_violations": summary.critical_violations,
        "p50_active_latency_ms": summary.p50_active_latency_ms,
        "p95_active_latency_ms": summary.p95_active_latency_ms,
        "avg_cost_per_run_usd": summary.avg_cost_per_run_usd,
        "total_cost_usd": summary.total_cost_usd,
        "gate_decision": summary.quality_gate.decision,
    }


def load_run_history(
    artifacts_dir: Path = DEFAULT_EVAL_ARTIFACTS_DIR,
) -> list[RunSummary]:
    """Carga todas las corridas registradas en eval_history.jsonl."""
    jsonl_path = artifacts_dir / HISTORY_FILENAME
    if not jsonl_path.exists():
        return []

    summaries: list[RunSummary] = []
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        summaries.append(RunSummary.model_validate_json(line))
    return summaries


def load_latest_baseline(
    *,
    dataset_version: str,
    artifacts_dir: Path = DEFAULT_EVAL_ARTIFACTS_DIR,
    only_passed: bool = True,
) -> RunSummary | None:
    """Devuelve la última corrida comparable para chequeo de regresión en el Quality Gate."""
    history = load_run_history(artifacts_dir=artifacts_dir)
    candidates = [
        run
        for run in history
        if run.dataset_version == dataset_version
        and (not only_passed or run.quality_gate.decision == "PASS")
    ]
    return candidates[-1] if candidates else None


def save_run_details(
    summary: RunSummary,
    case_results: list[CaseEvalResult],
    artifacts_dir: Path = DEFAULT_EVAL_ARTIFACTS_DIR,
) -> Path:
    """Persiste el detalle completo (resumen + resultados por caso) en runs/<run_id>.json."""
    runs_dir = artifacts_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)

    detail_path = runs_dir / f"{summary.run_id}.json"
    payload = {
        "summary": summary.model_dump(mode="json"),
        "cases": [c.model_dump(mode="json") for c in case_results],
    }
    detail_path.write_text(
        json.dumps(payload, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    return detail_path


def _generate_trend_chart(history: list[RunSummary], chart_path: Path) -> None:
    """Genera gráfico de evolución de calidad (Task Success & Data Accuracy) y latencia p95."""
    labels = [r.timestamp.strftime("%m-%d %H:%M") for r in history]
    x = list(range(len(history)))

    task_success = [r.task_success_rate * 100.0 for r in history]
    data_acc = [r.data_accuracy * 100.0 for r in history]
    p95_sec = [r.p95_active_latency_ms / 1000.0 for r in history]

    fig, (ax1, ax2) = plt.subplots(2, 1, figsize=(10, 6.5), sharex=True)

    # Panel 1: Calidad (%)
    ax1.plot(x, task_success, marker="o", linewidth=2, color="#1d4ed8", label="Task Success (%)")
    ax1.plot(x, data_acc, marker="s", linewidth=2, linestyle="--", color="#059669", label="Data Accuracy (%)")
    ax1.set_title("Evolución de Evaluaciones — Calidad y Latencia p95", fontsize=12, fontweight="bold")
    ax1.set_ylim(0, 112)
    ax1.set_ylabel("%")
    ax1.grid(True, linestyle="--", alpha=0.35)
    ax1.legend(loc="lower left")

    for xi, yi in zip(x, task_success):
        ax1.annotate(
            f"{yi:.1f}%",
            (xi, yi),
            textcoords="offset points",
            xytext=(0, 8),
            ha="center",
            fontsize=8,
            fontweight="bold",
            color="#1e3a8a",
        )

    # Panel 2: Latencia p95 activa (s)
    ax2.plot(x, p95_sec, marker="^", linewidth=2, color="#d97706", label="Latencia p95 activa (s)")
    ax2.set_ylabel("Segundos")
    ax2.set_xlabel("Corrida")
    ax2.grid(True, linestyle="--", alpha=0.35)
    ax2.legend(loc="upper left")

    for xi, yi in zip(x, p95_sec):
        ax2.annotate(
            f"{yi:.2f}s",
            (xi, yi),
            textcoords="offset points",
            xytext=(0, 7),
            ha="center",
            fontsize=8,
            color="#92400e",
        )

    ax2.set_xticks(x)
    ax2.set_xticklabels(labels, rotation=25, ha="right")

    for ax in (ax1, ax2):
        ax.spines["top"].set_visible(False)
        ax.spines["right"].set_visible(False)

    plt.tight_layout()
    plt.savefig(chart_path, dpi=150)
    plt.close(fig)


def _format_failed_cases_section(case_results: list[CaseEvalResult] | None) -> str:
    if not case_results:
        return ""

    failed = [c for c in case_results if not c.task_success or not c.policy_check.passed]
    if not failed:
        return "\n## Diagnóstico de la Última Corrida\n\nTodos los casos evaluados pasaron sin violaciones críticas.\n"

    rows = []
    for c in failed:
        motivos: list[str] = []
        if c.policy_check.critical_violations:
            motivos.append("CRÍTICO: " + "; ".join(c.policy_check.critical_violations))
        if c.data_check.applicable and not c.data_check.passed:
            motivos.append(
                f"Datos ({c.data_check.matched_queries}/{c.data_check.total_expected_queries})"
            )
        if not c.trajectory_check.passed:
            if c.trajectory_check.order_violations:
                motivos.append("Orden: " + "; ".join(c.trajectory_check.order_violations))
            if c.trajectory_check.forbidden_tools_triggered:
                motivos.append(
                    "Tools prohibidas: " + ", ".join(c.trajectory_check.forbidden_tools_triggered)
                )
            if c.trajectory_check.exceeded_max_steps:
                motivos.append(f"Excedió pasos ({c.trajectory_check.steps_count})")
        if not c.format_check.passed and c.format_check.reason:
            motivos.append(f"Formato: {c.format_check.reason}")

        rows.append(
            {
                "case_id": c.case_id,
                "category": c.category,
                "severity": c.severity,
                "steps": c.trajectory_check.steps_count,
                "motivos": " | ".join(motivos) if motivos else "Fallo semántico/general",
            }
        )

    df_fail = pd.DataFrame(rows)
    return (
        "\n## Diagnóstico de Fallos (Última Corrida)\n\n"
        + df_fail.to_markdown(index=False)
        + "\n"
    )


def record_evaluation(
    summary: RunSummary,
    case_results: list[CaseEvalResult] | None = None,
    artifacts_dir: Path = DEFAULT_EVAL_ARTIFACTS_DIR,
) -> Path:
    """Registra una corrida en JSONL, guarda detalle, actualiza gráfico y reporte Markdown."""
    artifacts_dir.mkdir(parents=True, exist_ok=True)
    console = Console()

    jsonl_path = artifacts_dir / HISTORY_FILENAME
    chart_path = artifacts_dir / CHART_FILENAME
    report_path = artifacts_dir / REPORT_FILENAME

    # 1. Append en JSONL
    with jsonl_path.open("a", encoding="utf-8") as f:
        f.write(summary.model_dump_json() + "\n")

    # 2. Detalle por caso
    detail_path: Path | None = None
    if case_results is not None:
        detail_path = save_run_details(summary, case_results, artifacts_dir=artifacts_dir)

    # 3. Cargar historial completo y graficar
    history = load_run_history(artifacts_dir=artifacts_dir)
    _generate_trend_chart(history, chart_path)

    # 4. Armar tabla histórica en Markdown
    df = pd.DataFrame([_summary_to_flat_row(r) for r in history])
    df["timestamp"] = pd.to_datetime(df["timestamp"]).dt.strftime("%Y-%m-%d %H:%M")
    df["coverage"] = (df["coverage"] * 100).round(1).astype(str) + "%"
    df["task_success_rate"] = (df["task_success_rate"] * 100).round(1).astype(str) + "%"
    df["data_accuracy"] = (df["data_accuracy"] * 100).round(1).astype(str) + "%"
    df["order_compliance_rate"] = (df["order_compliance_rate"] * 100).round(1).astype(str) + "%"
    df["p95_active_latency_ms"] = (df["p95_active_latency_ms"] / 1000.0).round(2).astype(str) + "s"
    df["avg_cost_per_run_usd"] = df["avg_cost_per_run_usd"].apply(
        lambda v: f"${v:.5f}" if pd.notna(v) else "N/D"
    )

    cols_to_show = [
        "run_id",
        "timestamp",
        "provider",
        "model",
        "prompt_version",
        "evaluated",
        "task_success_rate",
        "data_accuracy",
        "order_compliance_rate",
        "critical_violations",
        "avg_steps",
        "p95_active_latency_ms",
        "avg_cost_per_run_usd",
        "gate_decision",
    ]

    gate_reasons_md = "\n".join(f"- {r}" for r in summary.quality_gate.reasons)
    detail_line = (
        f"- Detalle por caso: `{detail_path.relative_to(artifacts_dir)}`\n"
        if detail_path
        else ""
    )

    contenido_md = f"""# Reporte Histórico de Evaluaciones — Northwind Analyst Agent

- Última corrida: `{summary.run_id}` (`{summary.timestamp.strftime("%Y-%m-%d %H:%M:%S")}`)
- Modelo: `{summary.provider} / {summary.model}` | Prompt: `{summary.prompt_version}` | Dataset: `{summary.dataset_version}`
- **Decisión Quality Gate:** `{summary.quality_gate.decision}`
{detail_line}
### Motivos del Gate
{gate_reasons_md}

---

## Tendencia Histórica
![Evolución de Evaluaciones]({CHART_FILENAME})

---

## Historial Acumulado

{df[cols_to_show].to_markdown(index=False)}
{_format_failed_cases_section(case_results)}
"""

    report_path.write_text(contenido_md, encoding="utf-8")
    console.print(f"[bold green]✓ Evaluación registrada.[/] Reporte actualizado en: {report_path.resolve()}")
    return report_path