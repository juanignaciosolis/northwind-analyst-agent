from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

AppRole = Literal["admin", "user"]
ProviderChoice = Literal["GEMINI", "OPENAI", "FAKE"]
ArtifactKind = Literal["plotly_chart", "html_report", "excel"]
DecisionKind = Literal["approve", "edit", "reject"]
JobStatus = Literal[
    "queued",
    "running",
    "waiting_for_approval",
    "completed",
    "rejected",
    "failed",
]
EvalJobStatus = Literal["queued", "running", "completed", "failed"]


# =============================================================================
# Health & Common
# =============================================================================


class HealthResponse(BaseModel):
    """Estado de vida o disponibilidad de la API."""

    status: str
    checks: dict[str, Any] = Field(default_factory=dict)


class CleanupResponse(BaseModel):
    """Resultado de una operación de limpieza de historial o registros."""

    status: str = "ok"
    deleted: dict[str, int] = Field(default_factory=dict)
    message: str = ""


# =============================================================================
# Auth
# =============================================================================


class LoginRequest(BaseModel):
    """Credenciales de ingreso a la aplicación web."""

    username: str = Field(min_length=1, max_length=100)
    password: str = Field(min_length=1, max_length=256)


class UserProfile(BaseModel):
    """Perfil del usuario autenticado y permisos hacia ExecutionContext."""

    user_id: str
    username: str
    display_name: str
    app_role: AppRole
    agent_role: str
    workspace_ids: list[str] = Field(default_factory=list)
    allow_drafts: bool = True
    allow_external_writes: bool = False


class LoginResponse(BaseModel):
    """Respuesta de autenticación con JWT Bearer y perfil."""

    access_token: str
    token_type: str = "bearer"
    expires_in_seconds: int
    user: UserProfile
    available_providers: list[ProviderChoice] = Field(default_factory=list)


class MeResponse(BaseModel):
    """Perfil vigente del usuario autenticado y proveedores habilitados."""

    user: UserProfile
    available_providers: list[ProviderChoice] = Field(default_factory=list)


# =============================================================================
# Threads, Messages & Artifacts
# =============================================================================


class ThreadCreateRequest(BaseModel):
    """Solicitud para abrir un nuevo hilo de conversación."""

    title: str = Field(default="Nueva conversación", min_length=1, max_length=120)
    provider: ProviderChoice = "GEMINI"


class ThreadUpdateRequest(BaseModel):
    """Actualización parcial de título, proveedor o archivo del hilo."""

    title: str | None = Field(default=None, min_length=1, max_length=120)
    provider: ProviderChoice | None = None
    is_archived: bool | None = None


class ThreadSummary(BaseModel):
    """Resumen de un hilo para el listado lateral."""

    session_id: str
    user_id: str
    title: str
    provider: ProviderChoice
    is_archived: bool
    has_pending_hitl: bool = False
    created_at: datetime
    updated_at: datetime


class ArtifactSummary(BaseModel):
    """Metadata de un gráfico, reporte HTML o Excel persistido."""

    artifact_id: str
    session_id: str
    run_id: str
    trace_id: str | None = None
    kind: ArtifactKind
    title: str
    file_name: str
    metadata: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class MessageOut(BaseModel):
    """Mensaje individual dentro de un hilo con sus artefactos anclados."""

    message_id: int | None = None
    role: Literal["user", "assistant"]
    content: str
    created_at: datetime | None = None
    artifacts: list[ArtifactSummary] = Field(default_factory=list)


class ExcelPreview(BaseModel):
    """Vista previa tabular de un archivo Excel generado."""

    sheet_names: list[str]
    selected_sheet: str
    columns: list[str]
    rows: list[dict[str, Any]]
    total_rows: int
    truncated: bool = False


class ArtifactContentResponse(BaseModel):
    """Contenido renderizable de un artefacto para el visor embebido en Streamlit."""

    artifact: ArtifactSummary
    html_content: str | None = None
    excel_preview: ExcelPreview | None = None


class RunSnapshotResponse(BaseModel):
    """Snapshot serializado del estado HITL (`AgentRunState`)."""

    run_id: str
    thread_id: str
    user_message: str
    status: str
    checkpoint_version: int
    pending_action: dict[str, Any] | None = None
    last_decision: dict[str, Any] | None = None
    result: dict[str, Any] | None = None
    events: list[dict[str, Any]] = Field(default_factory=list)


class ThreadDetailResponse(BaseModel):
    """Estado completo de un hilo: cabecera, mensajes con artefactos anclados y HITL pendiente."""

    thread: ThreadSummary
    messages: list[MessageOut] = Field(default_factory=list)
    artifacts: list[ArtifactSummary] = Field(default_factory=list)
    pending_hitl: RunSnapshotResponse | None = None
    active_job_run_id: str | None = None


# =============================================================================
# Memory
# =============================================================================


class MemoryItemOut(BaseModel):
    """Entrada de memoria persistente visible para el usuario dueño del scope."""

    memory_id: str
    kind: str
    key: str
    value: Any
    source: str | None = None
    confidence: float | None = None
    priority: int | None = None
    created_at: str | None = None


# =============================================================================
# Runs & HITL
# =============================================================================


class StartRunRequest(BaseModel):
    """Mensaje del usuario para iniciar un turno analítico asíncrono."""

    message: str = Field(min_length=1, max_length=8000)
    provider: ProviderChoice | None = None


class RunAcceptedResponse(BaseModel):
    """Confirmación `202 Accepted` de un turno o reanudación encolada."""

    run_id: str
    session_id: str
    status: JobStatus
    queue_position: int = 0
    stream_url: str


class HitlDecisionRequest(BaseModel):
    """Decisión humana ligada a propuesta, versión y hash exactos (C11)."""

    decision: DecisionKind
    action_id: str = Field(min_length=1)
    proposal_version: int = Field(ge=1)
    args_hash: str = Field(min_length=1)
    edited_args: dict[str, Any] | None = None
    comment: str = Field(default="", max_length=1000)


# =============================================================================
# Observability & Governance (Solo Admin)
# =============================================================================


class ObsFilterOptionsResponse(BaseModel):
    """Valores distintos disponibles para poblar los filtros del monitor."""

    users: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=list)
    models: list[str] = Field(default_factory=list)
    prompt_versions: list[str] = Field(default_factory=list)
    stop_reasons: list[str] = Field(default_factory=list)


class ObsSummaryResponse(BaseModel):
    """KPIs agregados de operación, latencia, tokens y costos."""

    total_runs: int = 0
    completed_runs: int = 0
    success_rate_pct: float = 0.0
    p50_active_ms: float | None = None
    p95_active_ms: float | None = None
    avg_active_ms: float | None = None
    total_human_wait_ms: float = 0.0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    total_cost_usd: float | None = None
    avg_cost_usd: float | None = None
    unknown_cost_runs: int = 0
    hitl_runs: int = 0
    critical_violations: int = 0


class TraceListItem(BaseModel):
    """Fila resumida para la tabla de selección de trazas."""

    trace_id: str
    run_id: str
    session_id: str
    user_id: str
    started_at: datetime
    ended_at: datetime | None = None
    active_duration_ms: float | None = None
    human_wait_ms: float = 0.0
    stop_reason: str | None = None
    status: str
    provider: str | None = None
    model_name: str | None = None
    prompt_version: str = ""
    policy_version: str = ""
    code_version: str = ""
    environment: str = ""
    step_count: int = 0
    llm_call_count: int = 0
    tool_call_count: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0
    total_tokens: int = 0
    estimated_cost_usd: float | None = None
    user_message_preview: str = ""


class TraceListResponse(BaseModel):
    """Listado de trazas con total."""

    total: int
    items: list[TraceListItem] = Field(default_factory=list)


class SpanGanttItem(BaseModel):
    """Span preparado para gráfico Gantt/Waterfall e inspección drill-down."""

    span_id: str
    parent_span_id: str | None = None
    depth: int = 0
    name: str
    span_type: str
    status: str
    started_at: datetime
    ended_at: datetime | None = None
    start_offset_ms: float = 0.0
    duration_ms: float = 0.0
    end_offset_ms: float = 0.0
    provider: str | None = None
    model_name: str | None = None
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    error_message: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class LlmCallCostItem(BaseModel):
    """Desglose de tokens, costo y latencia por llamada LLM individual."""

    span_id: str
    name: str
    step: int | None = None
    provider: str | None = None
    model_name: str | None = None
    status: str
    duration_ms: float = 0.0
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cost_usd: float | None = None
    pct_of_total_cost: float | None = None
    action: str | None = None
    tool_name: str | None = None


class ScoreOut(BaseModel):
    """Score de evaluación runtime o offline asociado a la traza/run."""

    score_id: int
    name: str
    value_numeric: float | None = None
    value_label: str | None = None
    source: str
    comment: str = ""
    created_at: datetime


class AuditEventOut(BaseModel):
    """Evento inmutable de gobierno/HITL asociado a la ejecución."""

    audit_id: int
    created_at: datetime
    actor: str
    event_type: str
    tool_name: str | None = None
    action_id: str | None = None
    action_version: int | None = None
    decision: str | None = None
    risk_level: str | None = None
    outcome: str
    details: dict[str, Any] = Field(default_factory=dict)


class TraceDetailResponse(BaseModel):
    """Vista drill-down completa de una traza: cabecera, Gantt, costos, scores y auditoría."""

    trace: TraceListItem
    metadata: dict[str, Any] = Field(default_factory=dict)
    spans: list[SpanGanttItem] = Field(default_factory=list)
    llm_calls: list[LlmCallCostItem] = Field(default_factory=list)
    cost_summary: dict[str, Any] = Field(default_factory=dict)
    scores: list[ScoreOut] = Field(default_factory=list)
    audit_events: list[AuditEventOut] = Field(default_factory=list)


class EvalRunOut(BaseModel):
    """Resumen de una ejecución offline de evaluación y su Quality Gate."""

    eval_run_id: str
    dataset_version: str
    commit_sha: str
    prompt_version: str
    policy_version: str
    model_name: str
    total_cases: int
    evaluated_cases: int
    passed_cases: int
    critical_violations: int
    passed_gate: bool
    summary: dict[str, Any] = Field(default_factory=dict)
    created_at: datetime


class EvalCaseOptionOut(BaseModel):
    """Caso disponible en el golden dataset para parametrizar evaluaciones desde la UI."""

    case_id: str
    category: str
    task_type: str = ""
    question: str = ""
    expected_behavior: str = ""


class EvalOptionsResponse(BaseModel):
    """Catálogo de parámetros disponibles para lanzar evaluaciones offline."""

    dataset_version: str
    total_cases: int
    categories: list[str] = Field(default_factory=list)
    cases: list[EvalCaseOptionOut] = Field(default_factory=list)
    available_providers: list[ProviderChoice] = Field(default_factory=list)


class EvalCaseResultOut(BaseModel):
    """Resultado individual de un caso de evaluación con causas exactas de fallo."""

    case_id: str
    category: str = ""
    task_type: str = ""
    question: str = ""
    expected_behavior: str = ""
    agent_run_id: str = ""
    trace_id: str | None = None
    task_success: bool
    intent_ok: bool | None = None
    data_applicable: bool = False
    data_ok: bool | None = None
    tools_ok: bool | None = None
    order_applicable: bool = False
    order_ok: bool | None = None
    hitl_ok: bool | None = None
    policy_ok: bool | None = None
    steps_ok: bool | None = None
    steps_count: int = 0
    max_steps_allowed: int = 0
    active_latency_ms: float = 0.0
    input_tokens: int = 0
    output_tokens: int = 0
    cost_usd: float | None = None
    critical_violations: list[str] = Field(default_factory=list)
    reasons: list[str] = Field(default_factory=list)
    details: dict[str, Any] = Field(default_factory=dict)


class EvalRunDetailResponse(BaseModel):
    """Detalle completo de una corrida de evaluación incluyendo todos sus casos."""

    eval_run: EvalRunOut
    cases: list[EvalCaseResultOut] = Field(default_factory=list)
    cases_source: str = "none"


class StartEvalRunRequest(BaseModel):
    """Parámetros para lanzar una corrida de evaluación desde el panel Admin."""

    limit: int | None = Field(default=None, ge=1, le=500)
    categories: list[str] | None = None
    case_ids: list[str] | None = None
    provider: ProviderChoice | None = None


class EvalJobStatusResponse(BaseModel):
    """Estado en vivo de una corrida de evaluación lanzada en segundo plano."""

    job_id: str
    eval_run_id: str
    status: EvalJobStatus
    started_at: datetime
    ended_at: datetime | None = None
    provider: str | None = None
    total_cases: int = 0
    completed_cases: int = 0
    passed_cases: int = 0
    failed_cases: int = 0
    current_case_id: str | None = None
    current_category: str | None = None
    gate_decision: str | None = None
    error: str | None = None