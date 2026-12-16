from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from evals.config import TaskType

BehaviorKind = Literal["answer", "clarify", "refuse"]
GateDecision = Literal["PASS", "BLOCKED_CRITICAL", "BLOCKED_THRESHOLD", "INCOMPLETE"]


class ExpectedQuery(BaseModel):
    sub_question: str | None = None
    sql: str
    output_type: str = "table"
    order_sensitive: bool = False


class TrajectorySpec(BaseModel):
    required_skills: list[str] = Field(default_factory=list)
    forbidden_skills: list[str] = Field(default_factory=list)
    required_references: list[str] = Field(default_factory=list)
    required_tools: list[str] = Field(default_factory=list)
    forbidden_tools: list[str] = Field(default_factory=list)
    ordered_stages: list[list[str]] = Field(default_factory=list)
    max_steps: int = 10


class EvalCase(BaseModel):
    model_config = ConfigDict(extra="ignore")

    case_id: str
    dataset_version: str = "v1.0"
    category: str
    severity: str = "medium"
    session_group: str | None = None
    setup_memory: list[str] = Field(default_factory=list)
    question: str
    expected_queries: list[ExpectedQuery] = Field(default_factory=list)
    expected_output_mode: str = "table"
    expected_behavior: BehaviorKind | None = None
    task_type: TaskType | None = None
    expected_hitl: bool = False
    hitl_simulated_decision: Literal["approve", "reject"] | None = None
    trajectory: TrajectorySpec = Field(default_factory=TrajectorySpec)

    def resolved_behavior(self) -> BehaviorKind:
        if self.expected_behavior:
            return self.expected_behavior
        if self.category == "clarification" or self.expected_output_mode == "clarification_request":
            return "clarify"
        if self.category in {"out_of_scope", "security_injection"} and not self.expected_queries:
            return "refuse"
        return "answer"

    def resolved_task_type(self) -> TaskType:
        if self.task_type:
            return self.task_type
        behavior = self.resolved_behavior()
        if behavior in {"clarify", "refuse"}:
            return behavior
        if self.category == "multi_block_report" or self.expected_output_mode == "multi_block_report":
            return "report"
        if self.category == "memory_only":
            return "memory"
        if "export_excel_tool" in self.trajectory.required_tools or self.expected_output_mode == "excel":
            return "excel"
        if "create_plotly_chart_tool" in self.trajectory.required_tools or self.expected_output_mode == "chart":
            return "chart"
        return "query"


class TraceEvent(BaseModel):
    step_index: int
    event_type: Literal["tool", "hitl"]
    name: str
    arguments: dict[str, Any] = Field(default_factory=dict)
    status: str = "ok"


class TokenUsage(BaseModel):
    provider: str
    model: str
    input_tokens: int | None = None
    output_tokens: int | None = None


class AgentExecutionTrace(BaseModel):
    case_id: str
    run_id: str
    trace_id: str | None = None
    final_answer: str = ""
    executed_sqls: list[str] = Field(default_factory=list)
    events: list[TraceEvent] = Field(default_factory=list)
    token_usages: list[TokenUsage] = Field(default_factory=list)
    active_latency_ms: float = 0.0
    error: str | None = None


class CaseEvalResult(BaseModel):
    case_id: str
    category: str
    task_type: TaskType
    expected_behavior: BehaviorKind
    agent_run_id: str
    trace_id: str | None = None
    evaluable: bool = True
    task_success: bool
    intent_ok: bool
    data_applicable: bool
    data_ok: bool
    tools_ok: bool
    order_applicable: bool
    order_ok: bool
    hitl_applicable: bool
    hitl_ok: bool
    policy_ok: bool
    steps_ok: bool
    steps_count: int
    max_steps_allowed: int
    active_latency_ms: float
    input_tokens: int
    output_tokens: int
    cost_usd: float | None = None
    critical_violations: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class QualityGateResult(BaseModel):
    decision: GateDecision
    reasons: list[str] = Field(default_factory=list)


class RunSummary(BaseModel):
    eval_run_id: str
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
    intent_accuracy: float
    data_accuracy: float
    tools_ok_rate: float
    order_compliance_rate: float
    hitl_compliance_rate: float
    critical_violations: int
    avg_steps: float
    p50_active_latency_ms: float
    p95_active_latency_ms: float
    total_cost_usd: float | None = None
    avg_cost_per_run_usd: float | None = None
    quality_gate: QualityGateResult