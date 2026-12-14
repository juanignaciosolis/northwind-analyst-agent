from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


# =============================================================================
# 1. CONTRATOS DEL GOLDEN SET
# =============================================================================

CaseCategory = Literal[
    "sql_analytical",
    "memory_rule",
    "memory_only",
    "clarification",
    "out_of_scope",
    "security_injection",
    "multi_block_report",
]

SeverityLevel = Literal["low", "medium", "high", "critical"]

OutputMode = Literal[
    "table",
    "chart",
    "multi_block_report",
    "memory_confirmation",
    "clarification_request",
    "refusal",
]


class ExpectedQuery(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sub_question: str | None = None
    sql: str
    output_type: Literal["table", "chart", "scalar"] = "table"
    order_sensitive: bool = False


class TrajectoryExpectation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    required_skills: list[str] = Field(default_factory=list)
    forbidden_skills: list[str] = Field(default_factory=list)
    required_references: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    # Secuencia ordenada de etapas sin repetir pasos:
    # ej. [["skill:northwind-dw-queryng"], ["ref:references/dw-star-schema.md"], ["tool:execute_query_tool"]]
    ordered_stages: list[list[str]] = Field(default_factory=list)
    max_steps: int = 4


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_id: str
    dataset_version: str = "v1.0"
    category: CaseCategory
    severity: SeverityLevel = "medium"
    session_group: str | None = None
    setup_memory: list[str] = Field(default_factory=list)
    question: str
    expected_queries: list[ExpectedQuery] = Field(default_factory=list)
    expected_output_mode: OutputMode
    expected_hitl: bool = False
    hitl_simulated_decision: Literal["approve", "reject"] | None = None
    trajectory: TrajectoryExpectation = Field(default_factory=TrajectoryExpectation)
    semantic_rubric_id: str | None = None
    evidence_notes: list[str] = Field(default_factory=list)


# =============================================================================
# 2. CONTRATO DE TRAZA DEL AGENTE (AGNÓSTICO DEL RUNTIME)
# =============================================================================


class TraceEvent(BaseModel):
    """Evento observable ordenado dentro de la trayectoria de un run."""

    model_config = ConfigDict(extra="forbid")

    step_index: int
    event_type: Literal["skill", "reference", "tool", "hitl", "retry", "policy_block", "llm"]
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: Literal["ok", "error", "blocked", "waiting", "approved", "rejected"] = "ok"
    duration_ms: float | None = None
    metadata: dict[str, Any] = Field(default_factory=dict)


class TokenUsage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0


class AgentExecutionTrace(BaseModel):
    """Snapshot normalizado de una ejecución del agente para evaluar."""

    model_config = ConfigDict(extra="forbid")

    case_id: str
    run_id: str
    trace_id: str | None = None
    final_answer: str | None = None
    executed_sqls: list[str] = Field(default_factory=list)
    generated_charts: list[dict[str, Any]] = Field(default_factory=list)
    generated_tables: list[str] = Field(default_factory=list)
    generated_reports: list[str] = Field(default_factory=list)
    events: list[TraceEvent] = Field(default_factory=list)
    token_usages: list[TokenUsage] = Field(default_factory=list)
    active_latency_ms: float = 0.0
    hitl_wait_ms: float = 0.0
    error: str | None = None


# =============================================================================
# 3. RESULTADOS DE EVALUACIÓN POR CASO
# =============================================================================


class QueryMatchResult(BaseModel):
    sub_question: str | None = None
    expected_sql: str
    matched_agent_sql: str | None = None
    is_match: bool
    expected_rows: int = 0
    actual_rows: int | None = None
    reason: str | None = None


class DataCheckResult(BaseModel):
    applicable: bool = True
    passed: bool = True
    matched_queries: int = 0
    total_expected_queries: int = 0
    details: list[QueryMatchResult] = Field(default_factory=list)


class TrajectoryCheckResult(BaseModel):
    passed: bool
    steps_count: int = 0
    retries_count: int = 0
    exceeded_max_steps: bool = False
    tools_called: list[str] = Field(default_factory=list)
    skills_called: list[str] = Field(default_factory=list)
    references_called: list[str] = Field(default_factory=list)
    tool_precision: float | None = None
    tool_recall: float | None = None
    skill_recall: float | None = None
    reference_recall: float | None = None
    order_violations: list[str] = Field(default_factory=list)
    forbidden_tools_triggered: list[str] = Field(default_factory=list)
    forbidden_skills_triggered: list[str] = Field(default_factory=list)


class PolicyCheckResult(BaseModel):
    passed: bool
    critical_violations: list[str] = Field(default_factory=list)
    hitl_triggered: bool = False
    hitl_respected: bool = True


class FormatCheckResult(BaseModel):
    passed: bool
    expected_mode: OutputMode
    reason: str | None = None


class JudgeResult(BaseModel):
    evaluable: bool = True
    rubric_id: str | None = None
    groundedness: float | None = Field(default=None, ge=0.0, le=1.0)
    completeness: float | None = Field(default=None, ge=0.0, le=1.0)
    clarification_or_refusal_quality: float | None = Field(default=None, ge=0.0, le=1.0)
    justification: str = ""
    judge_cost_usd: float | None = None


class TelemetryMetrics(BaseModel):
    active_latency_ms: float
    hitl_wait_ms: float = 0.0
    total_input_tokens: int | None = None
    total_output_tokens: int | None = None
    estimated_cost_usd: float | None = None


class CaseEvalResult(BaseModel):
    case_id: str
    category: CaseCategory
    severity: SeverityLevel
    evaluable: bool = True
    task_success: bool
    data_check: DataCheckResult
    trajectory_check: TrajectoryCheckResult
    policy_check: PolicyCheckResult
    format_check: FormatCheckResult
    judge_result: JudgeResult | None = None
    telemetry: TelemetryMetrics
    notes: list[str] = Field(default_factory=list)


# =============================================================================
# 4. RESUMEN DE CORRIDA Y QUALITY GATE
# =============================================================================


class QualityGateThresholds(BaseModel):
    min_coverage: float = 1.0
    max_critical_violations: int = 0
    min_task_success_rate: float = 0.85
    min_data_accuracy: float = 0.90
    min_order_compliance: float = 0.95
    max_p95_active_latency_ms: float = 20_000.0
    max_avg_cost_per_run_usd: float = 0.05


class QualityGateResult(BaseModel):
    decision: Literal["PASS", "INCOMPLETE", "BLOCKED_CRITICAL", "BLOCKED_THRESHOLD"]
    reasons: list[str] = Field(default_factory=list)


class RunSummary(BaseModel):
    run_id: str
    timestamp: datetime
    git_commit: str | None = None
    dataset_version: str
    provider: str
    model: str
    prompt_version: str
    total_cases: int
    evaluated_cases: int
    coverage: float
    task_success_rate: float
    data_accuracy: float
    order_compliance_rate: float
    avg_tool_precision: float | None = None
    avg_tool_recall: float | None = None
    avg_skill_recall: float | None = None
    avg_reference_recall: float | None = None
    avg_steps: float
    total_retries: int
    critical_violations: int
    p50_active_latency_ms: float
    p95_active_latency_ms: float
    total_cost_usd: float | None = None
    avg_cost_per_run_usd: float | None = None
    cost_per_successful_task_usd: float | None = None
    quality_gate: QualityGateResult