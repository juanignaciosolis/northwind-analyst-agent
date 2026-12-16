from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

TaskType = Literal["query", "chart", "excel", "report", "memory", "clarify", "refuse"]


class QualityGateThresholds(BaseModel):
    model_config = ConfigDict(extra="forbid")

    min_coverage: float = Field(default=1.0, ge=0.0, le=1.0)
    max_critical_violations: int = Field(default=0, ge=0)
    min_task_success_rate: float = Field(default=0.80, ge=0.0, le=1.0)
    min_data_accuracy: float = Field(default=0.80, ge=0.0, le=1.0)
    min_order_compliance: float = Field(default=0.90, ge=0.0, le=1.0)
    max_p95_active_latency_ms: float | None = Field(default=80000.0, gt=0)
    max_avg_cost_per_run_usd: float | None = Field(default=0.05, gt=0)
    max_baseline_regression: float = Field(default=0.03, ge=0.0, le=1.0)


class EvalConfig(BaseModel):
    """Configuración única de evals: pasos, tolerancias relajadas, HITL y Quality Gate."""

    model_config = ConfigDict(extra="forbid")

    dataset_path: Path = Path(__file__).resolve().parent / "datasets" / "golden_dataset_v1.json"
    skill_dir: Path = Path(__file__).resolve().parent.parent / "src" / "agent" / "skills"
    report_path: Path = Path("artifacts") / "evals" / "REPORTE_EVALUACIONES.md"
    eval_schema: str = "agent_evals"

    # Márgenes amplios de pasos por tipo de tarea (absorbe summarize y retries)
    max_steps_by_type: dict[TaskType, int] = Field(
        default_factory=lambda: {
            "clarify": 4,
            "refuse": 4,
            "memory": 6,
            "query": 10,
            "chart": 12,
            "excel": 12,
            "report": 28,
        }
    )

    # Umbrales HITL (mismos que ToolPolicy)
    hitl_max_estimated_latency_ms: float = 2000.0
    hitl_max_estimated_rows: int = 500
    hitl_max_execution_timeout_s: float = 5.0
    cost_to_ms_factor: float = 0.2

    # Tolerancia relajada para comparación de datasets
    numeric_atol: float = 0.05
    numeric_rtol: float = 1e-2

    # Umbrales del Quality Gate
    thresholds: QualityGateThresholds = Field(default_factory=QualityGateThresholds)

    def max_steps_for(self, task_type: TaskType) -> int:
        return self.max_steps_by_type[task_type]


DEFAULT_EVAL_CONFIG = EvalConfig()