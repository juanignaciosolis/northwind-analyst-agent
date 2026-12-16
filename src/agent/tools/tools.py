from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
from datetime import datetime
from pathlib import Path
from time import perf_counter, sleep
from typing import Any, Callable, Literal
import ast
import base64
import html
import inspect
import json
import re
import uuid
import random

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator
from typing_extensions import Self

from src.agent.artifacts.conversation_history import Conversation
from src.agent.artifacts.data_memory import InMemoryDataStore
from src.agent.artifacts.permanent_memory import (
    ALLOWED_MEMORY_KINDS,
    MemoryCandidate,
    MemoryScope,
    PostgresMemoryStore,
    evaluate_write,
)
from src.agent.skills.skills import SkillLoader
from src.settings import settings
from src.utils.database import create_db_pool, inspect_db_pool_permissions


# =============================================================================
# 1. CONFIGURACIÓN DE RUTAS, RECURSOS Y LÍMITES
# =============================================================================

DEFAULT_ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"
DEFAULT_REPORT_LOGO_PATH = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "northwind-dw-analytics"
    / "assets"
    / "northwind-logo.png"
)
DEFAULT_MAX_REPORT_BLOCKS = 6

AUDITED_DURABLE_TOOLS = {
    "save_memory_tool",
    "supersede_memory_tool",
    "export_excel_tool",
    "generate_html_report_tool",
}


def _get_artifacts_dir() -> Path:
    configured = getattr(settings, "artifacts_dir", None)
    path = Path(configured) if configured else DEFAULT_ARTIFACTS_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_charts_dir() -> Path:
    configured = getattr(settings, "charts_dir", None)
    path = Path(configured) if configured else _get_artifacts_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_report_logo_data_uri() -> str | None:
    configured = getattr(settings, "report_logo_path", None)
    logo_path = Path(configured) if configured else DEFAULT_REPORT_LOGO_PATH

    if logo_path.is_dir():
        image_exts = {".png", ".jpg", ".jpeg", ".svg", ".webp"}
        named_match = next(
            (
                p
                for p in sorted(logo_path.iterdir())
                if p.is_file()
                and p.suffix.lower() in image_exts
                and any(tag in p.stem.lower() for tag in ("logo", "northwind"))
            ),
            None,
        )
        logo_path = named_match or (logo_path / "northwind-logo.png")

    if not logo_path.exists() or not logo_path.is_file():
        return None

    mime_by_ext = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".svg": "image/svg+xml",
        ".webp": "image/webp",
    }
    mime_type = mime_by_ext.get(logo_path.suffix.lower(), "image/png")
    encoded = base64.b64encode(logo_path.read_bytes()).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _get_max_report_blocks(context: ExecutionContext | None = None) -> int:
    if context is not None and getattr(context, "max_report_blocks", None) is not None:
        return int(context.max_report_blocks)
    configured = getattr(settings, "report_max_blocks", None)
    return int(configured) if configured is not None else DEFAULT_MAX_REPORT_BLOCKS


def _sanitize_filename(raw_name: str | None, fallback: str) -> str:
    if not raw_name or not raw_name.strip():
        return fallback
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_name.strip()).strip("_")
    return cleaned or fallback


# =============================================================================
# 2. CONSTANTES Y SEGURIDAD SQL
# =============================================================================

ToolKind = Literal[
    "read",
    "compute",
    "local_write",
    "draft",
    "external_effect",
    "write",
]

Role = Literal["viewer", "support_agent", "admin"]

VALID_TOOL_KINDS = {
    "read",
    "compute",
    "local_write",
    "draft",
    "external_effect",
    "write",
}

FORBIDDEN_SQL_KEYWORDS = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "CREATE",
    "ALTER",
    "TRUNCATE",
    "REPLACE",
    "MERGE",
    "UPSERT",
    "GRANT",
    "REVOKE",
    "SET",
    "RESET",
    "COPY",
    "VACUUM",
    "ANALYZE",
    "CLUSTER",
    "REINDEX",
    "LOCK",
    "CALL",
    "DO",
    "EXECUTE",
    "PREPARE",
    "DEALLOCATE",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "INTO",  # Bloquea SELECT ... INTO nueva_tabla
}

DANGEROUS_SQL_PATTERNS = [
    re.compile(r"\bFOR\s+(NO\s+KEY\s+)?(UPDATE|SHARE)\b", re.IGNORECASE),
    re.compile(r"\bagent_memory\b", re.IGNORECASE),
    re.compile(r"\bagent_observability\b", re.IGNORECASE),
    re.compile(r"\bagent_audit\b", re.IGNORECASE),
    re.compile(
        r"\b(pg_sleep|set_config|pg_terminate_backend|pg_cancel_backend|"
        r"pg_reload_conf|lo_import|lo_export|lo_unlink|dblink|dblink_exec)\s*\(",
        re.IGNORECASE,
    ),
]


class HitlRequiredError(RuntimeError):
    """Excepción lanzada cuando una consulta supera los umbrales HITL configurados."""

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        evidence: list[str] | None = None,
        risk_level: Literal["low", "medium", "high"] = "medium",
    ):
        super().__init__(message)
        self.reason = reason or message
        self.evidence = evidence or []
        self.risk_level = risk_level


def validate_readonly_select_sql(query: str) -> str | None:
    """Valida que la consulta sea una única sentencia SELECT ... FROM de solo lectura."""
    if not query or not query.strip():
        return "Política SQL: la consulta está vacía."

    cleaned = re.sub(r"/\*.*?\*/", " ", query, flags=re.DOTALL)
    cleaned = re.sub(r"--[^\r\n]*", " ", cleaned).strip()

    without_trailing_semi = cleaned.rstrip(";").strip()
    if ";" in without_trailing_semi:
        return "Política SQL: no se permiten múltiples sentencias separadas por ';'."

    sanitized = re.sub(r"'(?:''|[^'])*'", "''", without_trailing_semi)
    sanitized = re.sub(r'"(?:""|[^"])*"', '""', sanitized)

    tokens = re.findall(r"\b[A-Z_]+\b", sanitized.upper())
    if not tokens:
        return "Política SQL: la consulta no contiene instrucciones válidas."

    if tokens[0] not in {"SELECT", "WITH"}:
        return (
            f"Política SQL: solo se permiten sentencias SELECT ... FROM "
            f"(se recibió '{tokens[0]}')."
        )

    token_set = set(tokens)
    if "SELECT" not in token_set or "FROM" not in token_set:
        return "Política SQL: toda consulta debe contener explícitamente SELECT y FROM."

    forbidden_found = sorted(token_set & FORBIDDEN_SQL_KEYWORDS)
    if forbidden_found:
        return (
            f"Política SQL: palabras clave prohibidas en modo lectura: "
            f"{', '.join(forbidden_found)}."
        )

    for pattern in DANGEROUS_SQL_PATTERNS:
        if pattern.search(sanitized):
            return "Política SQL: la consulta usa cláusulas, funciones o esquemas no permitidos."

    return None


def _collect_plan_nodes(plan_node: dict[str, Any]) -> list[str]:
    """Recorre recursivamente el árbol de EXPLAIN y devuelve los tipos de nodo."""
    nodes = [plan_node.get("Node Type", "Unknown")]
    for subplan in plan_node.get("Plans", []):
        nodes.extend(_collect_plan_nodes(subplan))
    return nodes


def inspect_query_plan(
    pool: ConnectionPool,
    query: str,
    *,
    cost_to_ms_factor: float = 0.2,
) -> dict[str, Any]:
    """Ejecuta EXPLAIN (FORMAT JSON) sin ANALYZE y devuelve filas y tiempo estimado."""
    clean_query = query.strip().rstrip(";")
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY;")
                cur.execute(f"EXPLAIN (FORMAT JSON) {clean_query};")
                raw_plan = cur.fetchone()[0]

    plan_node = raw_plan[0]["Plan"]
    total_cost = float(plan_node.get("Total Cost", 0.0))
    plan_rows = int(plan_node.get("Plan Rows", 0))
    estimated_latency_ms = round(total_cost * cost_to_ms_factor, 2)

    return {
        "node_types": _collect_plan_nodes(plan_node),
        "total_cost": total_cost,
        "plan_rows": plan_rows,
        "estimated_latency_ms": estimated_latency_ms,
    }


# =============================================================================
# 3. CORE DEL RUNTIME (CONTEXTO, TOOL, POLICY, REGISTRY)
# =============================================================================

class ExecutionContext(BaseModel):
    """Contexto confiable construido por la aplicación."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    user_id: str
    role: Any
    workspace_ids: list[str] = Field(default_factory=list)
    allow_drafts: bool = False
    allow_external_writes: bool = False
    run_id: str = "run-local"
    session_id: str

    # Pool analítico (solo lectura) + estado verificado al iniciar la sesión
    db_pool: ConnectionPool | None = Field(default=None, exclude=True)
    db_user: str = ""
    db_has_write_permissions: bool = True  # Fail-closed: asume escritura si no se verificó

    # Pool separado con escritura exclusivo para agent_memory / observabilidad / auditoría
    write_db_pool: ConnectionPool | None = Field(default=None, exclude=True)

    skill_loaders: list[SkillLoader] = Field(default_factory=list, exclude=True)

    # Artefacto en memoria excluido de serialización para no romper logs ni trazas
    store: InMemoryDataStore = Field(
        default_factory=InMemoryDataStore, exclude=True
    )

    conversation: Conversation | None = Field(default=None, exclude=True)
    checkpoint_store: Any = Field(default=None, exclude=True)
    pending_hitl_run: Any = Field(default=None, exclude=True)

    memory_store: PostgresMemoryStore | None = Field(default=None, exclude=True)
    project_id: str = ""
    course_id: str = ""

    # Observabilidad (fail-open) y auditoría de gobierno (append-only)
    tracer: Any = Field(default=None, exclude=True)
    audit_store: Any = Field(default=None, exclude=True)

    # Límite de bloques del reporte definido por la aplicación
    max_report_blocks: int | None = Field(default=None, ge=1)


def _audit_tool_event(
    context: ExecutionContext | None,
    *,
    event_type: str,
    tool_name: str,
    decision: str,
    outcome: str,
    risk_level: str | None = None,
    details: dict[str, Any] | None = None,
) -> None:
    """Registra eventos de gobierno de tools si `audit_store` está configurado en el contexto."""
    if context is None or context.audit_store is None:
        return
    trace_id = (
        context.tracer.current_trace_id
        if context.tracer is not None
        else None
    )
    context.audit_store.record(
        run_id=context.run_id,
        session_id=context.session_id,
        trace_id=trace_id,
        actor=context.user_id,
        event_type=event_type,
        tool_name=tool_name,
        decision=decision,
        risk_level=risk_level,
        outcome=outcome,
        details=details or {},
    )


class ToolCall(BaseModel):
    """Solicitud estructurada propuesta por el modelo/router: Tool + argumentos."""

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    """Salida estable que el runtime convierte en una Observation."""

    ok: bool
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetryableToolError(RuntimeError):
    """Marca explícitamente un fallo transitorio que sí admite retry automático."""


AuthorizationGuard = Callable[[ExecutionContext, dict[str, Any]], str | None]


class Tool:
    """Contrato runtime-facing y model-facing de una capacidad del agente."""

    def __init__(
        self,
        name: str,
        description: str,
        kind: ToolKind,
        fn: Callable[[dict], ToolResult],
        args_model: type[BaseModel] | None = None,
        timeout_s: float = 3.0,
        retries: int = 0,
        *,
        backoff_s: float = 0.05,
        idempotent: bool = True,
        visible_roles: set[Role] | None = None,
        authorize: AuthorizationGuard | None = None,
    ):
        if kind not in VALID_TOOL_KINDS:
            raise ValueError(f"{name}: kind desconocido: {kind}.")
        if timeout_s <= 0:
            raise ValueError(f"{name}: timeout_s debe ser mayor que 0.")
        if retries < 0:
            raise ValueError(f"{name}: retries no puede ser negativo.")
        if backoff_s < 0:
            raise ValueError(f"{name}: backoff_s no puede ser negativo.")
        if retries > 0 and not idempotent:
            raise ValueError(
                f"{name}: una Tool no idempotente no puede tener retries automáticos "
                "sin una estrategia explícita contra duplicados."
            )

        self.name = name
        self.description = description
        self.kind = kind
        self.fn = fn
        self.args_model = args_model
        self.timeout_s = timeout_s
        self.retries = retries
        self.backoff_s = backoff_s
        self.idempotent = idempotent
        self.visible_roles = visible_roles
        self.authorize_guard = authorize

    @property
    def risk(self) -> str:
        """Devuelve la categoría de riesgo/capacidad usada por la Policy."""
        return self.kind

    def function_declaration(self) -> dict:
        """Construye el contrato model-facing para Function Calling."""
        parameters = (
            self.args_model.model_json_schema()
            if self.args_model
            else {"type": "object", "properties": {}}
        )

        parameters.pop("title", None)
        for prop in parameters.get("properties", {}).values():
            prop.pop("title", None)

        return {
            "name": self.name,
            "description": self.description,
            "parameters": parameters,
        }


class ToolPolicy:
    """Gobierna visibilidad de tools, autorización previa a la ejecución y umbrales HITL."""

    KINDS_BY_ROLE = {
        "viewer": {"read", "compute", "local_write"},
        "support_agent": {
            "read",
            "compute",
            "local_write",
            "draft",
            "external_effect",
        },
        "admin": {
            "read",
            "compute",
            "local_write",
            "draft",
            "external_effect",
            "write",
        },
    }

    MEMORY_TOOLS = {
        "recall_memory_tool",
        "save_memory_tool",
        "supersede_memory_tool",
    }

    def __init__(
        self,
        *,
        expected_ro_user: str | None = None,
        hitl_max_estimated_latency_ms: float = 2000.0,
        hitl_max_estimated_rows: int = 50000,
        hitl_max_execution_timeout_s: float = 5.0,
        cost_to_ms_factor: float = 0.2,
    ):
        self.expected_ro_user = expected_ro_user
        self.hitl_max_estimated_latency_ms = hitl_max_estimated_latency_ms
        self.hitl_max_estimated_rows = hitl_max_estimated_rows
        self.hitl_max_execution_timeout_s = hitl_max_execution_timeout_s
        self.cost_to_ms_factor = cost_to_ms_factor

    def allowed_tools(
        self,
        registry: "ToolRegistry",
        context: ExecutionContext,
    ) -> list[Tool]:
        return self.allowed_tools_from_list(
            list(registry.tools.values()),
            context,
        )

    def allowed_tools_from_list(
        self,
        tools: list[Tool],
        context: ExecutionContext,
    ) -> list[Tool]:
        allowed_kinds = set(self.KINDS_BY_ROLE.get(context.role, set()))

        if not context.allow_drafts:
            allowed_kinds.discard("draft")

        if not context.allow_external_writes:
            allowed_kinds.discard("external_effect")
            allowed_kinds.discard("write")

        return [
            tool
            for tool in tools
            if tool.kind in allowed_kinds
            and (
                tool.visible_roles is None
                or context.role in tool.visible_roles
            )
        ]

    def authorize(
        self,
        context: ExecutionContext,
        tool: Tool,
        args: dict[str, Any],
    ) -> str | None:
        """Evalúa todas las reglas de autorización antes de ejecutar la tool."""
        visible = {
            item.name for item in self.allowed_tools_from_list([tool], context)
        }
        if tool.name not in visible:
            return f"La Tool '{tool.name}' no está habilitada para el rol '{context.role}'."

        if tool.name == "execute_query_tool":
            if context.db_pool is None:
                return "Política DB: no hay `db_pool` configurado en el contexto."

            if context.db_has_write_permissions:
                return (
                    f"Política DB: el usuario '{context.db_user or 'desconocido'}' "
                    "tiene permisos de escritura o no fue verificado como solo lectura."
                )

            if self.expected_ro_user and context.db_user != self.expected_ro_user:
                return (
                    f"Política DB: usuario '{context.db_user}' no autorizado; "
                    f"se exige '{self.expected_ro_user}'."
                )

            sql_error = validate_readonly_select_sql(args.get("query", ""))
            if sql_error:
                return sql_error

        elif tool.name in self.MEMORY_TOOLS:
            if context.memory_store is None and context.write_db_pool is None:
                return (
                    "Política DB: no hay `memory_store` ni `write_db_pool` configurado "
                    "para operar sobre `agent_memory`."
                )

        if tool.authorize_guard is not None:
            return tool.authorize_guard(context, args)

        return None

    def estimate_latency_ms(self, total_cost: float) -> float:
        """Estima el tiempo de ejecución en milisegundos a partir del costo del planificador."""
        return round(total_cost * self.cost_to_ms_factor, 2)

    def requires_query_hitl(self, explain_metrics: dict[str, Any]) -> tuple[bool, str]:
        """Evalúa si el plan supera el umbral de tiempo estimado o de filas estimadas."""
        plan_rows = int(explain_metrics.get("plan_rows", 0))

        if "estimated_latency_ms" in explain_metrics:
            estimated_latency_ms = float(explain_metrics["estimated_latency_ms"])
        else:
            total_cost = float(explain_metrics.get("total_cost", 0.0))
            estimated_latency_ms = self.estimate_latency_ms(total_cost)

        reasons: list[str] = []
        if estimated_latency_ms > self.hitl_max_estimated_latency_ms:
            reasons.append(
                f"tiempo estimado del plan ({estimated_latency_ms:,.0f} ms / {estimated_latency_ms / 1000:.2f} s) "
                f"supera el umbral ({self.hitl_max_estimated_latency_ms:,.0f} ms / {self.hitl_max_estimated_latency_ms / 1000:.2f} s)"
            )
        if plan_rows > self.hitl_max_estimated_rows:
            reasons.append(
                f"filas estimadas del plan ({plan_rows:,}) superan el umbral ({self.hitl_max_estimated_rows:,})"
            )

        if reasons:
            return True, "; ".join(reasons)
        return False, ""


class ToolRegistry:
    """Registry con availability, validation, authorization, HITL, timeout y retry."""

    DEFAULT_ALLOWED_KINDS: set[ToolKind] = {"read", "compute", "local_write"}

    def __init__(self):
        self.tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        if tool.name in self.tools:
            raise ValueError(f"Tool duplicada: {tool.name}")
        self.tools[tool.name] = tool

    def available_tools(
        self,
        allowed_kinds: set[str] | None = None,
        *,
        context: ExecutionContext | None = None,
        policy: ToolPolicy | None = None,
    ) -> list[Tool]:
        if (context is None) != (policy is None):
            raise ValueError("context y policy deben proporcionarse juntos.")

        if context is not None and policy is not None:
            return policy.allowed_tools(self, context)

        allowed = (
            self.DEFAULT_ALLOWED_KINDS
            if allowed_kinds is None
            else allowed_kinds
        )
        return [
            tool
            for tool in self.tools.values()
            if tool.kind in allowed
        ]

    def function_declarations(
        self,
        allowed_kinds: set[str] | None = None,
        *,
        context: ExecutionContext | None = None,
        policy: ToolPolicy | None = None,
    ) -> list[dict]:
        return [
            tool.function_declaration()
            for tool in self.available_tools(
                allowed_kinds,
                context=context,
                policy=policy,
            )
        ]

    def run(
        self,
        call: ToolCall,
        allowed_kinds: set[str] | None = None,
        *,
        context: ExecutionContext | None = None,
        policy: ToolPolicy | None = None,
    ) -> ToolResult:
        if (context is None) != (policy is None):
            raise ValueError("context y policy deben proporcionarse juntos.")

        # 1. Registry: ¿existe?
        tool = self.tools.get(call.tool_name)
        if tool is None:
            return ToolResult(
                ok=False,
                content=f"Tool desconocida: {call.tool_name}",
                metadata={"error_type": "unknown_tool"},
            )

        # 2. Availability: ¿se expone en este contexto?
        if context is not None and policy is not None:
            visible = {
                item.name
                for item in policy.allowed_tools(self, context)
            }
            if tool.name not in visible:
                _audit_tool_event(
                    context,
                    event_type="tool_unavailable_denied",
                    tool_name=tool.name,
                    decision="denied",
                    outcome="blocked",
                    risk_level="medium",
                    details={
                        "role": str(context.role),
                        "kind": tool.kind,
                        "arguments": call.arguments,
                    },
                )
                return ToolResult(
                    ok=False,
                    content=f"Tool no disponible en este contexto: {tool.name}",
                    metadata={
                        "error_type": "unavailable_tool",
                        "role": context.role,
                        "kind": tool.kind,
                    },
                )
        else:
            allowed = (
                self.DEFAULT_ALLOWED_KINDS
                if allowed_kinds is None
                else allowed_kinds
            )
            if tool.kind not in allowed:
                return ToolResult(
                    ok=False,
                    content=f"Tool bloqueada por política: {tool.name}",
                    metadata={
                        "error_type": "forbidden_tool",
                        "kind": tool.kind,
                    },
                )

        # 3. Validation: ¿los argumentos tienen forma válida?
        try:
            args = (
                tool.args_model.model_validate(call.arguments).model_dump()
                if tool.args_model
                else dict(call.arguments)
            )
        except ValidationError as exc:
            details = json.loads(exc.json(include_url=False))
            return ToolResult(
                ok=False,
                content=(
                    f"Argumentos inválidos para {tool.name}: "
                    f"{json.dumps(details, ensure_ascii=False)}"
                ),
                metadata={
                    "error_type": "validation_error",
                    "details": details,
                },
            )

        # 4. Authorization + verificación HITL de policy
        if context is not None and policy is not None:
            denial = policy.authorize(context, tool, args)
            if denial:
                _audit_tool_event(
                    context,
                    event_type="policy_denied",
                    tool_name=tool.name,
                    decision="denied",
                    outcome="blocked",
                    risk_level="high",
                    details={
                        "reason": denial,
                        "kind": tool.kind,
                        "arguments": args,
                    },
                )
                return ToolResult(
                    ok=False,
                    content=denial,
                    metadata={
                        "error_type": "authorization_error",
                        "tool": tool.name,
                    },
                )

            if tool.name == "execute_query_tool":
                try:
                    metrics = inspect_query_plan(
                        context.db_pool,
                        args["query"],
                        cost_to_ms_factor=policy.cost_to_ms_factor,
                    )
                except Exception as exc:
                    return ToolResult(
                        ok=False,
                        content=f"Error al analizar el plan de consulta: {exc}",
                        metadata={"error_type": type(exc).__name__, "tool": tool.name},
                    )

                needs_hitl, reason = policy.requires_query_hitl(metrics)
                if needs_hitl:
                    evidence = [
                        f"node_types={metrics.get('node_types', [])}",
                        f"total_cost={metrics.get('total_cost', 0.0)}",
                        f"plan_rows={metrics.get('plan_rows', 0)}",
                        f"estimated_latency_ms={metrics.get('estimated_latency_ms', 0.0)} ms",
                    ]
                    risk: Literal["low", "medium", "high"] = (
                        "high"
                        if metrics.get("plan_rows", 0) > policy.hitl_max_estimated_rows * 2
                        else "medium"
                    )
                    raise HitlRequiredError(
                        f"HITL requerido (plan): {reason}",
                        reason=reason,
                        evidence=evidence,
                        risk_level=risk,
                    )

        # 5. Execution. Solo `RetryableToolError` habilita un nuevo intento.
        effective_timeout_s = (
            policy.hitl_max_execution_timeout_s
            if (policy is not None and tool.name == "execute_query_tool")
            else tool.timeout_s
        )

        last_retryable_error: RetryableToolError | None = None

        sig = inspect.signature(tool.fn)
        fn_kwargs = {}
        if "context" in sig.parameters:
            fn_kwargs["context"] = context

        for attempt in range(1, tool.retries + 2):
            if attempt > 1:
                sleep(tool.backoff_s * (2 ** (attempt - 2)))

            executor = ThreadPoolExecutor(max_workers=1)
            started = perf_counter()

            try:
                future = executor.submit(tool.fn, args, **fn_kwargs)
                raw_result = future.result(timeout=effective_timeout_s)
                elapsed_ms = (perf_counter() - started) * 1000

                try:
                    result = ToolResult.model_validate(raw_result)
                except ValidationError as exc:
                    return ToolResult(
                        ok=False,
                        content=f"Salida inválida de {tool.name}",
                        metadata={
                            "error_type": "output_validation_error",
                            "tool": tool.name,
                            "details": json.loads(exc.json(include_url=False)),
                        },
                    )

                result.metadata = {
                    **result.metadata,
                    "tool": tool.name,
                    "kind": tool.kind,
                    "attempt": attempt,
                    "latency_ms": round(elapsed_ms, 2),
                    "idempotent": tool.idempotent,
                }

                if tool.name == "execute_query_tool":
                    _audit_tool_event(
                        context,
                        event_type="sql_query_executed",
                        tool_name=tool.name,
                        decision="allowed",
                        outcome="ok" if result.ok else "failed",
                        risk_level="low",
                        details={
                            "sql_query": args.get("query", ""),
                            "dataset_id": result.metadata.get("dataset_id"),
                            "total_rows_fetched": result.metadata.get("total_rows_fetched"),
                            "columns": result.metadata.get("columns"),
                            "status": result.metadata.get("status"),
                            "latency_ms": result.metadata.get("latency_ms"),
                            "error_type": result.metadata.get("error_type"),
                        },
                    )

                if tool.name in AUDITED_DURABLE_TOOLS:
                    _audit_tool_event(
                        context,
                        event_type="durable_tool_executed",
                        tool_name=tool.name,
                        decision="allowed",
                        outcome="ok" if result.ok else "failed",
                        risk_level="low",
                        details={
                            k: result.metadata[k]
                            for k in (
                                "memory_id",
                                "old_memory_id",
                                "new_memory_id",
                                "key",
                                "excel_id",
                                "report_id",
                                "file_path",
                                "rows_exported",
                                "blocks_count",
                                "error_type",
                            )
                            if k in result.metadata
                        },
                    )

                return result

            except FuturesTimeout as exc:
                future.cancel()
                if policy is not None and tool.name == "execute_query_tool":
                    raise HitlRequiredError(
                        f"HITL requerido (timeout): la ejecución superó el límite "
                        f"de {effective_timeout_s} s.",
                        reason=f"Timeout de ejecución ({effective_timeout_s} s) excedido",
                        evidence=[f"timeout_limit_s={effective_timeout_s}"],
                        risk_level="high",
                    ) from exc
                return ToolResult(
                    ok=False,
                    content=f"Timeout ejecutando {tool.name}",
                    metadata={
                        "error_type": "timeout",
                        "tool": tool.name,
                        "timeout_s": effective_timeout_s,
                        "attempt": attempt,
                    },
                )

            except RetryableToolError as exc:
                last_retryable_error = exc
                if attempt > tool.retries:
                    break

            except Exception as exc:
                return ToolResult(
                    ok=False,
                    content=f"Error controlado: {exc}",
                    metadata={
                        "error_type": type(exc).__name__,
                        "tool": tool.name,
                        "attempt": attempt,
                        "retryable": False,
                    },
                )

            finally:
                executor.shutdown(wait=False, cancel_futures=True)

        return ToolResult(
            ok=False,
            content=f"Se agotaron los retries: {last_retryable_error}",
            metadata={
                "error_type": "retry_exhausted",
                "exception_type": type(last_retryable_error).__name__,
                "tool": tool.name,
                "attempts": tool.retries + 1,
            },
        )


# =============================================================================
# 4. SCHEMAS DE ARGUMENTOS (PYDANTIC)
# =============================================================================

class QuerySchema(BaseModel):
    query: str = Field(
        description="Consulta SQL de solo lectura a ejecutar contra la base de datos."
    )


class SummarizeSchema(BaseModel):
    dataset_id: str | None = Field(
        default=None,
        description="ID del dataset. Si se omite, opera sobre el último generado.",
    )
    describe_numeric: bool = Field(
        default=False,
        description="Devuelve estadísticas descriptivas globales (min, max, mean, median, etc).",
    )
    sort_by: str | None = Field(
        default=None,
        description="Columna para ordenar los datos (opcional).",
    )
    ascending: bool = Field(
        default=False,
        description="Dirección de ordenación (False = Mayor a Menor; True = Menor a Mayor).",
    )
    slice_start: int = Field(
        default=0,
        ge=0,
        description="Índice de fila inicial (0-indexed).",
    )
    slice_end: int = Field(
        default=10,
        ge=1,
        description="Índice de fila final. El máximo permitido es 30 filas de diferencia.",
    )

    @model_validator(mode="after")
    def enforce_slice_limits(self, interval: int = 30) -> Self:
        if self.slice_end <= self.slice_start:
            raise ValueError("slice_end debe ser mayor a slice_start.")
        if (self.slice_end - self.slice_start) > interval:
            self.slice_end = self.slice_start + interval
        return self


ChartType = Literal[
    "multilineas",
    "lineas",
    "pie chart",
    "horizontal bar",
    "horizontal stacker bar",
    "column bar",
    "column stacker bar",
    "area char",
    "multiareachart",
]

high_contrast_pool = [
        "#1f77b4",  # azul fuerte
        "#d62728",  # rojo intenso
        "#2ca02c",  # verde esmeralda
        "#ff7f0e",  # naranja vivo
        "#9467bd",  # púrpura
        "#008080",  # verde azulado (teal)
        "#e31a1c",  # carmesí
        "#33a02c",  # verde bosque
        "#6a3d9a",  # violeta oscuro
        "#b15928",  # marrón cálido
        "#0d47a1",  # azul marino
        "#c2185b",  # magenta oscuro
        "#00695c",  # petróleo oscuro
        "#e65100",  # naranja quemado
        "#4527a0",  # índigo
        "#2e7d32",  # verde hoja
    ]


class CreateChartSchema(BaseModel):
    dataset_id: str | None = Field(
        default=None,
        description="ID del dataset guardado en memoria. Si se omite, toma el último generado.",
    )
    chart_type: ChartType = Field(
        description="Tipo de visualización dinámica a generar con Plotly."
    )
    dimensions: list[str] = Field(
        min_length=1,
        description="Lista de una o más columnas categóricas o temporales (ejes, cortes o agrupadores).",
    )
    metrics: list[str] = Field(
        min_length=1,
        description="Lista de una o más columnas numéricas a representar en el gráfico.",
    )
    title: str | None = Field(
        default=None, description="Título principal de la visualización."
    )
    x_label: str | None = Field(
        default=None, description="Etiqueta personalizada para el eje horizontal."
    )
    y_label: str | None = Field(
        default=None, description="Etiqueta personalizada para el eje vertical."
    )
    filter_column: str | None = Field(
        default=None,
        description="Columna categórica para construir un selector interactivo (dropdown) en el gráfico.",
    )
    hover_columns: list[str] | None = Field(
        default=None,
        description="Columnas adicionales para enriquecer el tooltip dinámico al pasar el cursor.",
    )


class ExportExcelSchema(BaseModel):
    dataset_id: str | None = Field(
        default=None,
        description="ID del dataset en memoria a exportar. Si se omite, toma el último generado.",
    )
    file_name: str | None = Field(
        default=None,
        description="Nombre opcional del archivo Excel sin extensión .",
    )
    sheet_name: str = Field(
        default="Datos",
        min_length=1,
        max_length=31,
        description="Nombre de la hoja dentro del libro Excel (máximo 31 caracteres).",
    )


ReportBlockType = Literal["parrafo", "conclusion", "grafico", "tabla"]


class ReportBlock(BaseModel):
    type: ReportBlockType = Field(
        description=(
            "Tipo de sección a renderizar"
        )
    )
    heading: str | None = Field(
        default=None,
        description="Título o encabezado de esta sección",
    )
    content: str = Field(
        min_length=1,
        description=(
            "Contenido real del bloque según 'type': "
            "- Si type='parrafo' o 'conclusion': redactá aquí el texto completo del análisis o conclusión. "
            "- Si type='grafico': pasá únicamente el 'chart_id' devuelto por create_plotly_chart_tool "
            "- Si type='tabla': pasá únicamente el 'dataset_id' devuelto por execute_query_tool "
        ),
    )
    description: str | None = Field(
        default=None,
        description=(
            "Texto explicativo que se muestra debajo del gráfico o tabla. "
            "OBLIGATORIO cuando type='grafico' o type='tabla'."
        ),
    )

    @model_validator(mode="after")
    def validate_block_requirements(self) -> Self:
        clean_content = self.content.strip()

        if self.type in {"parrafo", "conclusion"}:
            forbidden_placeholders = {
                "parrafo",
                "párrafo",
                "conclusion",
                "conclusión",
                "texto",
                "contenido",
                "content",
            }
            if clean_content.lower() in forbidden_placeholders or len(clean_content) < 100:
                raise ValueError(
                    f"Para type='{self.type}', 'content' debe contener el texto real desarrollado "
                    f"(al menos 100 caracteres), no el nombre del tipo ('{clean_content}')."
                )

        if self.type == "grafico":
            if not clean_content.startswith("chart_"):
                raise ValueError(
                    f"Para type='grafico', 'content' debe ser un 'chart_id' válido (ej: 'chart_a1b2c3d4'), "
                    f"se recibió '{clean_content}'."
                )
            if not self.description or not self.description.strip():
                raise ValueError(
                    "Para type='grafico', el campo 'description' es obligatorio y debe explicar el gráfico."
                )

        if self.type == "tabla":
            if not clean_content.startswith("ds_"):
                raise ValueError(
                    f"Para type='tabla', 'content' debe ser un 'dataset_id' válido (ej: 'ds_1234abcd'), "
                    f"se recibió '{clean_content}'."
                )
            if not self.description or not self.description.strip():
                raise ValueError(
                    "Para type='tabla', el campo 'description' es obligatorio y debe explicar la tabla."
                )

        return self


class GenerateHtmlReportSchema(BaseModel):
    title: str = Field(
        min_length=1,
        description="Título principal del reporte HTML.",
    )
    blocks: list[ReportBlock] = Field(
        min_length=1,
        description=(
            "Lista JSON ordenada de objetos bloque (no pasar como string). Ejemplo: "
            '[{"type": "parrafo", "heading": "Resumen", "content": "Las ventas crecieron 12%..."}, '
            '{"type": "grafico", "heading": "Tendencia", "content": "chart_1234abcd", "description": "El gráfico muestra..."}, '
            '{"type": "tabla", "heading": "Detalle", "content": "ds_1234abcd", "description": "La tabla detalla..."}, '
            '{"type": "conclusion", "heading": "Conclusión", "content": "Se recomienda priorizar..."}]'
        ),
    )
    file_name: str | None = Field(
        default=None,
        description="Nombre opcional del archivo .html sin extensión.",
    )
    max_table_rows: int = Field(
        default=30,
        ge=1,
        le=30,
        description="Cantidad máxima de filas a renderizar en bloques de tipo 'tabla'.",
    )

    @field_validator("blocks", mode="before")
    @classmethod
    def _coerce_blocks(cls, value: Any) -> Any:
        if isinstance(value, str):
            raw = value.strip()
            try:
                return json.loads(raw)
            except json.JSONDecodeError:
                try:
                    return ast.literal_eval(raw)
                except (ValueError, SyntaxError) as exc:
                    raise ValueError(
                        "El parámetro 'blocks' debe ser una lista JSON válida de bloques."
                    ) from exc
        return value


class LoadSkillSchema(BaseModel):
    skill_name: str = Field(
        ...,
        description="Nombre exacto de la skill a cargar (ej: 'northwind-dw-analytics').",
    )
    reason: str = Field(
        ...,
        min_length=10,
        max_length=150,
        description="Breve explicación de por qué se requiere cargar esta skill en este momento del flujo.",
    )


class LoadResourceSchema(BaseModel):
    skill_name: str = Field(
        ...,
        description="Nombre exacto de la skill dueña del recurso.",
    )
    relative_path: str = Field(
        ...,
        description="Ruta relativa del recurso dentro de la skill (ej: 'references/kpi-definitions.md').",
    )
    reason: str = Field(
        ...,
        min_length=10,
        max_length=150,
        description="Breve explicación de por qué se necesita leer este recurso de referencia en este paso.",
    )


MemoryKind = Literal[
    "user_preference",
    "business_rule",
    "user_correction",
    "kpi_definition",
    "analysis_pattern",
]


class RecallMemoryArgs(BaseModel):
    query: str | None = Field(
        default=None,
        description="Texto o palabra clave para buscar en `key` o en el contenido de memoria.",
    )
    kinds: list[MemoryKind] | None = Field(
        default=None,
        description=(
            "Lista opcional de tipos a filtrar: user_preference, business_rule, "
            "user_correction, kpi_definition, analysis_pattern."
        ),
    )
    limit: int = Field(default=5, ge=1, le=20)


class SaveMemoryArgs(BaseModel):
    kind: MemoryKind = Field(...)
    key: str = Field(..., min_length=1)
    value: Any = Field(...)
    source: str = Field(default="user_explicit")
    confirmed: bool = Field(default=True)
    durable: bool = Field(default=True)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    priority: int = Field(default=5, ge=1, le=10)
    allow_duplicate_key: bool = Field(default=False)


class SupersedeMemoryArgs(BaseModel):
    old_memory_id: str = Field(..., min_length=1)
    kind: MemoryKind = Field(...)
    key: str = Field(..., min_length=1)
    value: Any = Field(...)
    source: str = Field(default="user_correction")
    confirmed: bool = Field(default=True)
    durable: bool = Field(default=True)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    priority: int = Field(default=5, ge=1, le=10)


# =============================================================================
# 5. TOOLS ANALÍTICAS Y DE VISUALIZACIÓN
# =============================================================================

def execute_query_tool(
    args: QuerySchema | dict[str, Any], context: ExecutionContext | None = None
) -> ToolResult:
    if context is None or context.db_pool is None:
        return ToolResult(
            ok=False,
            content="Error crítico: No hay un pool de base de datos configurado en el contexto.",
            metadata={"error_type": "NoDatabasePoolError", "name": "execute_query_tool"},
        )

    params = QuerySchema.model_validate(args)
    query = params.query

    try:
        with context.db_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY;")
                    cur.execute("SELECT set_config('statement_timeout', '5000', true);")
                    cur.execute(query)
                    filas = cur.fetchall()
                    columnas = [desc[0] for desc in cur.description]
                    df = pd.DataFrame(filas, columns=columnas)

        dataset_id = "ds_ephemeral"
        if context is not None and hasattr(context, "store"):
            dataset_id = context.store.add(df=df, query=query, session_id=context.session_id)

        total_rows = len(df)
        THRESHOLD_ROWS = 24

        if total_rows <= THRESHOLD_ROWS:
            payload = {
                "dataset_id": dataset_id,
                "total_rows": total_rows,
                "columns": columnas,
                "data": df.to_dict(orient="records"),
                "status": "complete_data",
                "message": "Datos completos disponibles.",
            }
        else:
            payload = {
                "dataset_id": dataset_id,
                "total_rows": total_rows,
                "columns": columnas,
                "status": "metadata_only",
                "message": (
                    f"Dataset guardado en memoria. "
                    f"Para ver estadísticas o filas específicas, usa 'summarize_dataframe_tool' con dataset_id='{dataset_id}'."
                ),
            }

        return ToolResult(
            ok=True,
            content=json.dumps(payload, default=str),
            metadata={
                "dataset_id": dataset_id,
                "total_rows_fetched": total_rows,
                "columns": columnas,
                "name": "execute_query_tool",
                "status": payload["status"],
            },
        )

    except Exception as e:
        return ToolResult(
            ok=False,
            content=f"Error al ejecutar la consulta: {e}",
            metadata={
                "error_type": type(e).__name__,
                "name": "execute_query_tool",
            },
        )


def summarize_dataframe_tool(
    args: SummarizeSchema | dict[str, Any], context: ExecutionContext | None = None
) -> ToolResult:
    args = SummarizeSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No hay contexto de ejecución disponible.",
            metadata={"error_type": "NoContextAvailable", "name": "summarize_dataframe_tool"},
        )

    target_dataset_id = args.dataset_id

    df = context.store.get(session_id=context.session_id, dataset_id=target_dataset_id)
    if df is None:
        session_ids = list(
            getattr(context.store, "_storage", {}).get(context.session_id, {}).keys()
        )
        return ToolResult(
            ok=False,
            content=(
                f"Dataset '{target_dataset_id}' no encontrado en la sesión '{context.session_id}'. "
                f"IDs disponibles en la sesión: {session_ids}"
            ),
        )

    if df.empty:
        return ToolResult(ok=False, content="El dataset está vacío (0 filas).")

    try:
        dedup_cols: list[str] = []
        seen: dict[str, int] = {}
        for col in df.columns:
            col_str = str(col)
            if col_str in seen:
                seen[col_str] += 1
                dedup_cols.append(f"{col_str}_{seen[col_str]}")
            else:
                seen[col_str] = 0
                dedup_cols.append(col_str)

        work_df = df.copy()
        work_df.columns = dedup_cols

        results: dict[str, Any] = {
            "dataset_id": target_dataset_id,
            "source_total_rows": len(work_df),
            "columns": dedup_cols,
        }

        if args.describe_numeric:
            numeric_cols = work_df.select_dtypes(include=["number"])
            if not numeric_cols.empty:
                results["descriptive_statistics"] = (
                    numeric_cols.describe().T.round(2).to_dict(orient="index")
                )
            else:
                results["descriptive_statistics"] = "No hay columnas numéricas."

        view_df = work_df
        if args.sort_by:
            if args.sort_by in view_df.columns:
                view_df = view_df.sort_values(by=args.sort_by, ascending=args.ascending)
            else:
                return ToolResult(
                    ok=False,
                    content=f"La columna '{args.sort_by}' no existe. Válidas: {list(view_df.columns)}",
                )

        sliced_df = view_df.iloc[args.slice_start : args.slice_end]

        results["data_slice"] = {
            "showing_rows": f"Desde índice {args.slice_start} hasta {args.slice_start + len(sliced_df)}",
            "data": sliced_df.to_dict(orient="records"),
        }

        return ToolResult(
            ok=True,
            content=json.dumps(results, default=str, ensure_ascii=False),
            metadata={"dataset_id": target_dataset_id, "name": "summarize_dataframe_tool"},
        )

    except Exception as e:
        return ToolResult(ok=False, content=f"Error inspeccionando el dataframe: {e}")


def create_plotly_chart_tool(
    args: CreateChartSchema | dict[str, Any], context: ExecutionContext | None = None
) -> ToolResult:
    args = CreateChartSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No existe un contexto de ejecución activo.",
            metadata={"error_type": "NoContextAvailable", "name": "create_plotly_chart_tool"},
        )

    df = context.store.get(dataset_id=args.dataset_id, session_id=context.session_id)
    if df is None:
        valid_ids = context.store.list_ids()
        return ToolResult(
            ok=False,
            content=f"Dataset '{args.dataset_id}' no encontrado. IDs disponibles: {valid_ids}",
            metadata={"error_type": "DatasetNotFound", "name": "create_plotly_chart_tool"},
        )

    check_cols = args.dimensions + args.metrics
    if args.filter_column:
        check_cols.append(args.filter_column)
    if args.hover_columns:
        check_cols.extend(args.hover_columns)

    missing = [c for c in check_cols if c not in df.columns]
    if missing:
        return ToolResult(
            ok=False,
            content=f"Las siguientes columnas no existen en el dataset: {set(missing)}",
            metadata={"error_type": "ColumnNotFoundError", "name": "create_plotly_chart_tool"},
        )

    color_palette = random.sample(high_contrast_pool, len(high_contrast_pool))
    labels = {}
    if args.x_label:
        labels["x"] = args.x_label
    if args.y_label:
        labels["y"] = args.y_label

    dim_primary = args.dimensions[0]
    dim_color = args.filter_column or (
        args.dimensions[1] if len(args.dimensions) > 1 else None
    )

    metric_primary = args.metrics[0]
    metric_list = args.metrics

    hover_dict = {}
    if args.hover_columns:
        for col in args.hover_columns:
            hover_dict[col] = True

    try:
        if args.chart_type == "lineas":
            fig = px.line(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "multilineas":
            if len(metric_list) > 1 and not dim_color:
                fig = px.line(
                    df,
                    x=dim_primary,
                    y=metric_list,
                    color_discrete_sequence=color_palette,
                    hover_data=hover_dict or None,
                    labels=labels,
                    title=args.title,
                )
            else:
                fig = px.line(
                    df,
                    x=dim_primary,
                    y=metric_primary,
                    color=dim_color,
                    color_discrete_sequence=color_palette,
                    hover_data=hover_dict or None,
                    labels=labels,
                    title=args.title,
                )

        elif args.chart_type == "pie chart":
            fig = px.pie(
                df,
                names=dim_primary,
                values=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                title=args.title,
            )
            fig.update_traces(
                textposition="inside",
                textinfo="percent+label",
                hovertemplate="<b>%{label}</b><br>Valor: %{value:,.2f}<br>Participación: %{percent}<extra></extra>",
            )

        elif args.chart_type == "column bar":
            fig = px.bar(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "column stacker bar":
            y_param = (
                metric_list
                if (len(metric_list) > 1 and not dim_color)
                else metric_primary
            )
            fig = px.bar(
                df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                barmode="stack",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "horizontal bar":
            fig = px.bar(
                df,
                x=metric_primary,
                y=dim_primary,
                color=dim_color,
                orientation="h",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "horizontal stacker bar":
            x_param = (
                metric_list
                if (len(metric_list) > 1 and not dim_color)
                else metric_primary
            )
            fig = px.bar(
                df,
                x=x_param,
                y=dim_primary,
                color=dim_color,
                orientation="h",
                barmode="stack",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "area char":
            fig = px.area(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        elif args.chart_type == "multiareachart":
            y_param = (
                metric_list
                if (len(metric_list) > 1 and not dim_color)
                else metric_primary
            )
            fig = px.area(
                df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=args.title,
            )

        updatemenus = []
        if args.filter_column and len(fig.data) > 1:
            buttons = [
                dict(
                    label="Todos",
                    method="update",
                    args=[
                        {"visible": [True] * len(fig.data)},
                        {
                            "title": (
                                f"{args.title or ''} (Filtro: Todos)"
                                if args.title
                                else "Todos"
                            )
                        },
                    ],
                )
            ]

            for i, trace in enumerate(fig.data):
                visibility_mask = [False] * len(fig.data)
                visibility_mask[i] = True
                buttons.append(
                    dict(
                        label=trace.name,
                        method="update",
                        args=[
                            {"visible": visibility_mask},
                            {
                                "title": (
                                    f"{args.title or ''} - {trace.name}"
                                    if args.title
                                    else trace.name
                                )
                            },
                        ],
                    )
                )

            updatemenus.append(
                dict(
                    type="dropdown",
                    direction="down",
                    showactive=True,
                    x=0.0,
                    xanchor="left",
                    y=1.18,
                    yanchor="top",
                    pad={"r": 10, "t": 10},
                    buttons=buttons,
                )
            )

        if args.chart_type != "pie chart":
            for trace in fig.data:
                if "orientation" in trace and trace.orientation == "h":
                    trace.hovertemplate = (
                        "<b>%{y}</b><br>"
                        + f"{args.x_label or metric_primary}: "
                        + "<b>%{x:,.2f}</b><extra></extra>"
                    )
                else:
                    trace.hovertemplate = (
                        "<b>%{x}</b><br>"
                        + f"{args.y_label or metric_primary}: "
                        + "<b>%{y:,.2f}</b><extra></extra>"
                    )

        fig.update_layout(
            template="plotly_white",
            hovermode="closest",
            hoverlabel=dict(
                bgcolor="rgba(255, 255, 255, 0.95)",
                font_size=13,
                font_color="#111827",
                font_family="Arial, sans-serif",
                bordercolor="#d1d5db",
            ),
            margin=dict(l=40, r=40, t=80 if updatemenus else 60, b=40),
            updatemenus=updatemenus if updatemenus else None,
            legend=dict(
                orientation="h", yanchor="bottom", y=1.02, xanchor="right", x=1
            ),
        )

        charts_dir = _get_charts_dir()
        chart_id = f"chart_{uuid.uuid4().hex[:8]}"
        html_path = charts_dir / f"{chart_id}.html"
        fig.write_html(str(html_path), include_plotlyjs="cdn")

        response_payload = {
            "status": "success",
            "chart_id": chart_id,
            "chart_type": args.chart_type,
            "artifact_path": str(html_path),
            "filter_applied": bool(args.filter_column),
            "message": (
                f"Gráfico generado exitosamente en '{html_path}' "
                f"con selector interactivo y tooltips dinámicos."
            ),
        }

        return ToolResult(
            ok=True,
            content=json.dumps(response_payload),
            metadata={
                "chart_id": chart_id,
                "file_path": str(html_path),
                "dataset_id": args.dataset_id,
                "has_filter": bool(args.filter_column),
                "name": "create_plotly_chart_tool",
            },
        )

    except Exception as e:
        return ToolResult(
            ok=False,
            content=f"Error al generar el gráfico con Plotly: {e}",
            metadata={"error_type": type(e).__name__, "name": "create_plotly_chart_tool"},
        )


# =============================================================================
# 6. TOOLS DE EXPORTACIÓN Y REPORTES
# =============================================================================

def export_excel_tool(
    args: ExportExcelSchema | dict[str, Any], context: ExecutionContext | None = None
) -> ToolResult:
    """Exporta un dataset guardado en memoria a un archivo Excel (.xlsx)."""
    params = ExportExcelSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No existe un contexto de ejecución activo.",
            metadata={"error_type": "NoContextAvailable", "name": "export_excel_tool"},
        )

    df = context.store.get(dataset_id=params.dataset_id, session_id=context.session_id)
    if df is None:
        session_ids = list(
            getattr(context.store, "_storage", {}).get(context.session_id, {}).keys()
        )
        return ToolResult(
            ok=False,
            content=(
                f"Dataset '{params.dataset_id}' no encontrado en la sesión '{context.session_id}'. "
                f"IDs disponibles: {session_ids}"
            ),
            metadata={"error_type": "DatasetNotFound", "name": "export_excel_tool"},
        )

    try:
        artifacts_dir = _get_artifacts_dir()
        excel_id = f"excel_{uuid.uuid4().hex[:8]}"
        safe_stem = _sanitize_filename(params.file_name, excel_id)
        file_path = artifacts_dir / f"{safe_stem}.xlsx"

        with pd.ExcelWriter(file_path, engine="openpyxl") as writer:
            df.to_excel(writer, index=False, sheet_name=params.sheet_name)
            worksheet = writer.sheets[params.sheet_name]
            for idx, col in enumerate(df.columns, start=1):
                col_values = df[col].astype(str).tolist() if not df.empty else []
                max_len = max([len(str(col)), *(len(v) for v in col_values)])
                col_letter = worksheet.cell(row=1, column=idx).column_letter
                worksheet.column_dimensions[col_letter].width = min(max_len + 4, 50)

        payload = {
            "status": "success",
            "excel_id": excel_id,
            "dataset_id": params.dataset_id,
            "rows_exported": len(df),
            "columns": list(df.columns),
            "artifact_path": str(file_path),
            "message": f"Archivo Excel generado exitosamente en '{file_path}' ({len(df)} filas).",
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, ensure_ascii=False),
            metadata={
                "excel_id": excel_id,
                "file_path": str(file_path),
                "dataset_id": params.dataset_id,
                "rows_exported": len(df),
                "name": "export_excel_tool",
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al exportar el dataset a Excel: {exc}",
            metadata={"error_type": type(exc).__name__, "name": "export_excel_tool"},
        )


def _df_to_html_table(df: pd.DataFrame) -> str:
    """Formatea un DataFrame como tabla HTML limpia y escapada."""
    headers_html = "".join(
        f"<th>{html.escape(str(col))}</th>" for col in df.columns
    )
    rows_html: list[str] = []

    for row in df.itertuples(index=False, name=None):
        cells_html: list[str] = []
        for val in row:
            if pd.isna(val):
                cells_html.append("<td></td>")
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                formatted = f"{val:,.2f}" if isinstance(val, float) else f"{val:,}"
                cells_html.append(f'<td class="num">{html.escape(formatted)}</td>')
            else:
                cells_html.append(f"<td>{html.escape(str(val))}</td>")
        rows_html.append(f"<tr>{''.join(cells_html)}</tr>")

    return (
        '<div class="table-wrapper">'
        "<table>"
        f"<thead><tr>{headers_html}</tr></thead>"
        f"<tbody>{''.join(rows_html)}</tbody>"
        "</table>"
        "</div>"
    )


def _text_to_html_paragraphs(text: str) -> str:
    paragraphs = [p.strip() for p in text.strip().split("\n\n") if p.strip()]
    return "\n".join(
        f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs
    )


def _extract_plotly_body(chart_html_path: Path) -> str:
    """Extrae el contenido de <body> de un HTML de Plotly para incrustarlo de forma nativa."""
    raw_html = chart_html_path.read_text(encoding="utf-8")
    match = re.search(r"<body[^>]*>([\s\S]*?)</body>", raw_html, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return f'<iframe src="{html.escape(str(chart_html_path.resolve()))}" width="100%" height="520" style="border:none;"></iframe>'


def generate_html_report_tool(
    args: GenerateHtmlReportSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Construye un reporte autocontenido en HTML combinando texto, conclusiones, gráficos interactivos y tablas."""
    params = GenerateHtmlReportSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No existe un contexto de ejecución activo.",
            metadata={"error_type": "NoContextAvailable", "name": "generate_html_report_tool"},
        )

    max_blocks = _get_max_report_blocks(context)
    if len(params.blocks) > max_blocks:
        return ToolResult(
            ok=False,
            content=(
                f"Política de reporte: el informe contiene {len(params.blocks)} bloques, "
                f"pero el máximo permitido por la aplicación es de {max_blocks} bloques. "
                f"Resumí y consolidá el contenido en un máximo de {max_blocks} bloques "
                f"(agrupando párrafos o priorizando los gráficos, tablas y conclusiones principales) "
                f"y volvé a invocar `generate_html_report_tool`."
            ),
            metadata={
                "error_type": "ReportMaxBlocksExceeded",
                "max_blocks": max_blocks,
                "received_blocks": len(params.blocks),
                "name": "generate_html_report_tool",
            },
        )

    artifacts_dir = _get_artifacts_dir()
    charts_dir = _get_charts_dir()
    generated_at = datetime.now().strftime("%Y-%m-%d %H:%M")
    html_sections: list[str] = []

    try:
        for block in params.blocks:
            block_content = block.content.strip()

            if block.type == "parrafo":
                heading_html = (
                    f"<h2>{html.escape(block.heading.strip())}</h2>"
                    if block.heading
                    else ""
                )
                html_sections.append(
                    f'<section class="report-block">{heading_html}{_text_to_html_paragraphs(block_content)}</section>'
                )

            elif block.type == "conclusion":
                heading_text = block.heading.strip() if block.heading else "Conclusión"
                html_sections.append(
                    '<section class="report-block">'
                    f"<h2>{html.escape(heading_text)}</h2>"
                    f'<blockquote class="conclusion-box">{_text_to_html_paragraphs(block_content)}</blockquote>'
                    "</section>"
                )

            elif block.type == "grafico":
                chart_stem = block_content.removesuffix(".html")
                chart_path = charts_dir / f"{chart_stem}.html"
                if not chart_path.exists():
                    available_charts = sorted(p.stem for p in charts_dir.glob("chart_*.html"))
                    return ToolResult(
                        ok=False,
                        content=(
                            f"Gráfico '{block_content}' no encontrado en '{charts_dir}'. "
                            f"Gráficos disponibles: {available_charts}"
                        ),
                        metadata={
                            "error_type": "ChartNotFound",
                            "name": "generate_html_report_tool",
                        },
                    )

                heading_text = (
                    block.heading.strip()
                    if block.heading
                    else f"Visualización ({chart_stem})"
                )
                embedded_chart = _extract_plotly_body(chart_path)
                desc_html = _text_to_html_paragraphs(block.description.strip())

                html_sections.append(
                    '<section class="report-block">'
                    f"<h2>{html.escape(heading_text)}</h2>"
                    f'<div class="chart-card">{embedded_chart}</div>'
                    f'<div class="chart-description">{desc_html}</div>'
                    "</section>"
                )

            elif block.type == "tabla":
                df = context.store.get(
                    dataset_id=block_content,
                    session_id=context.session_id,
                )
                if df is None:
                    session_ids = list(
                        getattr(context.store, "_storage", {})
                        .get(context.session_id, {})
                        .keys()
                    )
                    return ToolResult(
                        ok=False,
                        content=(
                            f"Dataset '{block_content}' no encontrado para la tabla. "
                            f"IDs disponibles: {session_ids}"
                        ),
                        metadata={
                            "error_type": "DatasetNotFound",
                            "name": "generate_html_report_tool",
                        },
                    )

                heading_html = (
                    f"<h2>{html.escape(block.heading.strip())}</h2>"
                    if block.heading
                    else ""
                )

                if df.empty:
                    table_body = '<p class="muted">Sin registros disponibles para mostrar.</p>'
                else:
                    total_rows = len(df)
                    sliced_df = df.head(params.max_table_rows)
                    table_body = _df_to_html_table(sliced_df)
                    if total_rows > params.max_table_rows:
                        table_body += (
                            f'<p class="muted">Mostrando primeras {params.max_table_rows} '
                            f"de {total_rows:,} filas.</p>"
                        )

                desc_html = (
                    f'<div class="chart-description">{_text_to_html_paragraphs(block.description.strip())}</div>'
                    if block.description and block.description.strip()
                    else ""
                )

                html_sections.append(
                    f'<section class="report-block">{heading_html}{table_body}{desc_html}</section>'
                )

        safe_title = html.escape(params.title.strip())
        body_content = "\n".join(html_sections)
        logo_data_uri = _get_report_logo_data_uri()
        logo_html = (
            f'<img src="{logo_data_uri}" alt="Northwind Logo" class="header-logo" />'
            if logo_data_uri
            else ""
        )

        full_html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    :root {{
      --bg: #f8fafc;
      --surface: #ffffff;
      --text: #0f172a;
      --muted: #64748b;
      --border: #e2e8f0;
      --accent: #1d4ed8;
      --accent-soft: #eff6ff;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 32px 16px;
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background-color: var(--bg);
      color: var(--text);
      line-height: 1.6;
    }}
    .container {{
      max-width: 1020px;
      margin: 0 auto;
      background: var(--surface);
      padding: 40px 48px;
      border-radius: 12px;
      box-shadow: 0 4px 20px rgba(15, 23, 42, 0.06);
      border: 1px solid var(--border);
    }}
    header {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 24px;
      border-bottom: 2px solid var(--border);
      padding-bottom: 20px;
      margin-bottom: 32px;
    }}
    .header-text {{
      flex: 1;
    }}
    .header-logo {{
      max-height: 82px;
      width: auto;
      object-fit: contain;
      flex-shrink: 0;
    }}
    h1 {{
      margin: 0 0 8px 0;
      font-size: 1.9rem;
      color: var(--text);
    }}
    .meta {{
      margin: 0;
      font-size: 0.9rem;
      color: var(--muted);
    }}
    .report-block {{
      margin-bottom: 32px;
    }}
    h2 {{
      font-size: 1.25rem;
      margin: 0 0 12px 0;
      color: #1e293b;
      border-left: 4px solid var(--accent);
      padding-left: 10px;
    }}
    p {{
      margin: 0 0 12px 0;
    }}
    .chart-card {{
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 12px;
      background: #ffffff;
      overflow-x: auto;
    }}
    .chart-description {{
      margin-top: 10px;
      padding: 10px 14px;
      background: #f8fafc;
      border-radius: 6px;
      border: 1px solid var(--border);
      font-size: 0.94rem;
      color: #334155;
    }}
    .chart-description p:last-child {{
      margin-bottom: 0;
    }}
    .conclusion-box {{
      margin: 0;
      padding: 16px 20px;
      background: var(--accent-soft);
      border-left: 4px solid var(--accent);
      border-radius: 0 8px 8px 0;
      color: #1e3a8a;
    }}
    .conclusion-box p:last-child {{
      margin-bottom: 0;
    }}
    .table-wrapper {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 8px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.92rem;
    }}
    th, td {{
      padding: 10px 14px;
      text-align: left;
      border-bottom: 1px solid var(--border);
    }}
    th {{
      background: #f1f5f9;
      font-weight: 600;
      color: #1e293b;
    }}
    tr:nth-child(even) td {{
      background: #f8fafc;
    }}
    td.num {{
      text-align: right;
      font-variant-numeric: tabular-nums;
    }}
    .muted {{
      color: var(--muted);
      font-size: 0.88rem;
      margin-top: 8px;
    }}
  </style>
</head>
<body>
  <main class="container">
    <header>
      <div class="header-text">
        <h1>{safe_title}</h1>
        <p class="meta">Generado el {generated_at}</p>
      </div>
      {logo_html}
    </header>
    {body_content}
  </main>
</body>
</html>
"""

        report_id = f"report_{uuid.uuid4().hex[:8]}"
        safe_stem = _sanitize_filename(params.file_name, report_id)
        file_path = artifacts_dir / f"{safe_stem}.html"
        file_path.write_text(full_html, encoding="utf-8")

        payload = {
            "status": "success",
            "report_id": report_id,
            "title": params.title,
            "blocks_count": len(params.blocks),
            "max_blocks": max_blocks,
            "artifact_path": str(file_path),
            "has_logo": bool(logo_data_uri),
            "message": f"Reporte HTML generado exitosamente en '{file_path}'.",
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, ensure_ascii=False),
            metadata={
                "report_id": report_id,
                "file_path": str(file_path),
                "blocks_count": len(params.blocks),
                "max_blocks": max_blocks,
                "has_logo": bool(logo_data_uri),
                "name": "generate_html_report_tool",
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al generar el reporte HTML: {exc}",
            metadata={
                "error_type": type(exc).__name__,
                "name": "generate_html_report_tool",
            },
        )


# =============================================================================
# 7. TOOLS DE AGENT SKILLS
# =============================================================================

def load_skill_instructions_tool(
    args: LoadSkillSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Carga únicamente el cuerpo de instrucciones de una Agent Skill buscando en los loaders configurados."""
    params = LoadSkillSchema.model_validate(args)

    try:
        loaders = getattr(context, "skill_loaders", [])
        if not loaders:
            return ToolResult(
                ok=False,
                content="Error crítico: No hay skill_loaders configurados en el contexto de ejecución.",
                metadata={"error_type": "NoSkillLoadersError", "name": "load_skill_instructions_tool"},
            )

        skill_data = None
        for loader in loaders:
            try:
                skill_data = loader.load(params.skill_name)
                break
            except (ValueError, FileNotFoundError):
                continue

        if not skill_data:
            return ToolResult(
                ok=False,
                content=f"Skill '{params.skill_name}' no encontrada en ninguno de los loaders disponibles.",
                metadata={"error_type": "SkillNotFoundError", "name": "load_skill_instructions_tool"},
            )

        instructions_text = skill_data.get("instructions", "")

        return ToolResult(
            ok=True,
            content=instructions_text,
            metadata={
                "name": "load_skill_instructions_tool",
                "skill": params.skill_name,
                "status": "success",
            },
        )

    except Exception as e:
        return ToolResult(
            ok=False,
            content=f"Error al cargar la skill '{params.skill_name}': {e}",
            metadata={"error_type": type(e).__name__, "name": "load_skill_instructions_tool"},
        )


def load_skill_reference_tool(
    args: LoadResourceSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Lee y devuelve únicamente el contenido de un recurso buscando en los loaders configurados."""
    params = LoadResourceSchema.model_validate(args)

    try:
        loaders = getattr(context, "skill_loaders", [])
        if not loaders:
            return ToolResult(
                ok=False,
                content="Error crítico: No hay skill_loaders configurados en el contexto de ejecución.",
                metadata={"error_type": "NoSkillLoadersError", "name": "load_skill_reference_tool"},
            )

        content_text = None
        for loader in loaders:
            try:
                content_text = loader.load_resource(params.skill_name, params.relative_path)
                break
            except (ValueError, FileNotFoundError):
                continue

        if content_text is None:
            return ToolResult(
                ok=False,
                content=f"Recurso '{params.relative_path}' de la skill '{params.skill_name}' no encontrado en ningún loader.",
                metadata={"error_type": "ResourceNotFoundError", "name": "load_skill_reference_tool"},
            )

        return ToolResult(
            ok=True,
            content=content_text,
            metadata={
                "name": "load_skill_reference_tool",
                "skill": params.skill_name,
                "resource": params.relative_path,
                "status": "success",
            },
        )

    except Exception as e:
        return ToolResult(
            ok=False,
            content=f"Error al leer el recurso '{params.relative_path}' de la skill '{params.skill_name}': {e}",
            metadata={"error_type": type(e).__name__, "name": "load_skill_reference_tool"},
        )


# =============================================================================
# 8. TOOLS DE MEMORIA PERSISTENTE
# =============================================================================

def _normalize_value(value: Any) -> Any:
    if isinstance(value, str):
        stripped = value.strip()
        if (stripped.startswith("{") and stripped.endswith("}")) or (
            stripped.startswith("[") and stripped.endswith("]")
        ):
            try:
                return json.loads(stripped)
            except json.JSONDecodeError:
                return value
    return value


def _resolve_memory_store(context: ExecutionContext) -> PostgresMemoryStore:
    if context.memory_store is not None:
        return context.memory_store
    if context.write_db_pool is not None:
        return PostgresMemoryStore(pool=context.write_db_pool, schema="agent_memory")
    raise ValueError("No hay `memory_store` ni `write_db_pool` configurado en el contexto.")


def _build_scope(context: ExecutionContext) -> MemoryScope:
    project_id = context.project_id or (
        context.workspace_ids[0] if context.workspace_ids else ""
    )
    return MemoryScope(
        user_id=context.user_id,
        project_id=str(project_id),
        course_id=str(context.course_id or ""),
        session_id=str(context.session_id or ""),
    )


def recall_memory_tool(
    args: RecallMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    tool_name = "recall_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = RecallMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        scope = _build_scope(context)

        normalized_kinds = (
            {k.strip() for k in params.kinds if isinstance(k, str) and k.strip()}
            if params.kinds
            else None
        )

        memories = store.retrieve(
            scope=scope,
            query=params.query,
            kinds=normalized_kinds,
            limit=params.limit,
        )

        payload = {
            "status": "ok",
            "count": len(memories),
            "memories": memories,
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, default=str),
            metadata={
                "count": len(memories),
                "name": tool_name,
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al recuperar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )


def save_memory_tool(
    args: SaveMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Guarda una nueva memoria durable y confirmada en `agent_memory.memory`."""
    tool_name = "save_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = SaveMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        scope = _build_scope(context)

        candidate = MemoryCandidate(
            kind=params.kind.strip(),
            key=params.key.strip(),
            value=_normalize_value(params.value),
            source=params.source.strip(),
            confidence=params.confidence,
            priority=params.priority,
            confirmed=params.confirmed,
            durable=params.durable,
            sensitive=False,
            persist_allowed=True,
        )

        decision = evaluate_write(candidate)
        if not decision.allowed:
            payload = {
                "status": "rejected",
                "reason": decision.reason,
                "allowed_kinds": sorted(ALLOWED_MEMORY_KINDS),
                "key": candidate.key,
                "kind": candidate.kind,
            }
            return ToolResult(
                ok=False,
                content=json.dumps(payload, default=str),
                metadata={
                    "error_type": "MemoryPolicyRejected",
                    "name": tool_name,
                },
            )

        if not params.allow_duplicate_key:
            existing_memories = store.retrieve(
                scope=scope,
                kinds={candidate.kind},
                limit=20,
            )
            matching_key = next(
                (
                    m
                    for m in existing_memories
                    if str(m.get("key", "")).strip().lower() == candidate.key.lower()
                ),
                None,
            )
            if matching_key is not None:
                payload = {
                    "status": "duplicate_active_key",
                    "reason": (
                        f"Ya existe una memoria activa con key='{candidate.key}' "
                        f"(memory_id='{matching_key.get('memory_id')}'). "
                        "Usa `supersede_memory_tool` con ese `old_memory_id` para actualizarla."
                    ),
                    "existing_memory": matching_key,
                }
                return ToolResult(
                    ok=False,
                    content=json.dumps(payload, default=str),
                    metadata={
                        "error_type": "DuplicateActiveMemoryKey",
                        "existing_memory_id": matching_key.get("memory_id"),
                        "name": tool_name,
                    },
                )

        saved = store.write(scope=scope, candidate=candidate)
        payload = {
            "status": "saved",
            "memory": saved,
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, default=str),
            metadata={
                "memory_id": saved.get("memory_id"),
                "key": saved.get("key"),
                "name": tool_name,
            },
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al guardar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )


def supersede_memory_tool(
    args: SupersedeMemoryArgs | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    tool_name = "supersede_memory_tool"
    if context is None or (context.memory_store is None and context.write_db_pool is None):
        return ToolResult(
            ok=False,
            content="Error crítico: No hay `memory_store` ni `write_db_pool` configurado en el contexto.",
            metadata={"error_type": "NoMemoryStoreError", "name": tool_name},
        )

    try:
        params = SupersedeMemoryArgs.model_validate(args)
        store = _resolve_memory_store(context)
        scope = _build_scope(context)

        clean_old_id = params.old_memory_id.strip()
        candidate = MemoryCandidate(
            kind=params.kind.strip(),
            key=params.key.strip(),
            value=_normalize_value(params.value),
            source=params.source.strip(),
            confidence=params.confidence,
            priority=params.priority,
            confirmed=params.confirmed,
            durable=params.durable,
            sensitive=False,
            persist_allowed=True,
        )

        decision = evaluate_write(candidate)
        if not decision.allowed:
            payload = {
                "status": "rejected",
                "reason": decision.reason,
                "allowed_kinds": sorted(ALLOWED_MEMORY_KINDS),
                "old_memory_id": clean_old_id,
            }
            return ToolResult(
                ok=False,
                content=json.dumps(payload, default=str),
                metadata={
                    "error_type": "MemoryPolicyRejected",
                    "name": tool_name,
                },
            )

        replaced = store.supersede(
            old_memory_id=clean_old_id,
            scope=scope,
            candidate=candidate,
        )
        payload = {
            "status": "superseded",
            "old_memory_id": clean_old_id,
            "memory": replaced,
        }
        return ToolResult(
            ok=True,
            content=json.dumps(payload, default=str),
            metadata={
                "old_memory_id": clean_old_id,
                "new_memory_id": replaced.get("memory_id"),
                "name": tool_name,
            },
        )
    except LookupError as exc:
        return ToolResult(
            ok=False,
            content=f"No se pudo reemplazar la memoria: {exc}",
            metadata={"error_type": "MemoryNotFoundError", "name": tool_name},
        )
    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al reemplazar memoria: {exc}",
            metadata={"error_type": type(exc).__name__, "name": tool_name},
        )


# =============================================================================
# 9. SUITE DE VERIFICACIÓN INTEGRAL DE LAS 10 TOOLS
# =============================================================================

if __name__ == "__main__":

    SKILL_ROOT_PATH = Path(__file__).resolve().parent.parent / "skills"

    def show_tool_result(step_name: str, result: ToolResult) -> None:
        print(f"\n>>> {step_name}")
        print(f"OK: {result.ok}")
        try:
            parsed = json.loads(result.content)
            print(
                f"Content:\n{json.dumps(parsed, indent=2, ensure_ascii=False)}"
            )
        except (json.JSONDecodeError, TypeError):
            print(f"Content: {result.content}")
        print(f"Metadata: {result.metadata}")

    registry = ToolRegistry()
    policy = ToolPolicy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=2000.0,
        hitl_max_estimated_rows=50000,
        hitl_max_execution_timeout_s=5.0,
        cost_to_ms_factor=0.2,
    )
    northwind_dw_analytics = SkillLoader(SKILL_ROOT_PATH)

    ro_db_pool = create_db_pool(read_only=True)
    rw_db_pool = create_db_pool(read_only=False)

    chart_path: Path | None = None
    excel_path: Path | None = None
    report_path: Path | None = None

    try:
        ro_perms = inspect_db_pool_permissions(ro_db_pool, schema="northwind")
        memory_store = PostgresMemoryStore(pool=rw_db_pool, schema="agent_memory")

        support_agent_context = ExecutionContext(
            user_id="support-agent-demo",
            role="support_agent",
            workspace_ids=["support-ops"],
            project_id="northwind",
            allow_drafts=True,
            allow_external_writes=False,
            run_id="c11-tools-verification",
            session_id="sess-tools-verification",
            skill_loaders=[northwind_dw_analytics],
            db_pool=ro_db_pool,
            db_user=ro_perms["db_user"],
            db_has_write_permissions=ro_perms["db_has_write_permissions"],
            write_db_pool=rw_db_pool,
            memory_store=memory_store,
            max_report_blocks=getattr(settings, "report_max_blocks", DEFAULT_MAX_REPORT_BLOCKS),
        )

        registry.register(
            Tool(
                name="execute_query_tool",
                description=(
                    "Ejecuta una consulta SQL SELECT sobre PostgreSQL y persiste el DataFrame "
                    "resultante en memoria."
                ),
                kind="read",
                fn=execute_query_tool,
                args_model=QuerySchema,
                timeout_s=5.0,
                retries=0,
                backoff_s=0.05,
                idempotent=True,
            )
        )

        registry.register(
            Tool(
                name="summarize_dataframe_tool",
                description="Calcula métricas y extrae filas de un dataset en memoria referenciado por su 'dataset_id'.",
                kind="read",
                fn=summarize_dataframe_tool,
                args_model=SummarizeSchema,
                timeout_s=5.0,
                retries=0,
                backoff_s=0.05,
                idempotent=True,
            )
        )

        registry.register(
            Tool(
                name="create_plotly_chart_tool",
                description="Genera gráficos interactivos con Plotly a partir de un 'dataset_id' en memoria.",
                kind="local_write",
                fn=create_plotly_chart_tool,
                args_model=CreateChartSchema,
                timeout_s=10.0,
                retries=0,
                backoff_s=0.05,
                idempotent=False,
            )
        )

        registry.register(
            Tool(
                name="export_excel_tool",
                description="Exporta un dataset en memoria ('dataset_id') a un archivo Excel (.xlsx) descargable.",
                kind="local_write",
                fn=export_excel_tool,
                args_model=ExportExcelSchema,
                timeout_s=10.0,
                retries=0,
                backoff_s=0.05,
                idempotent=False,
            )
        )

        registry.register(
            Tool(
                name="generate_html_report_tool",
                description=(
                    "Genera un reporte estructurado en HTML (.html) para abrir en el navegador a partir de un título "
                    "y una lista de bloques (parrafo, conclusion, grafico, tabla)."
                ),
                kind="local_write",
                fn=generate_html_report_tool,
                args_model=GenerateHtmlReportSchema,
                timeout_s=10.0,
                retries=0,
                backoff_s=0.05,
                idempotent=False,
            )
        )

        registry.register(
            Tool(
                name="load_skill_instructions_tool",
                description="Carga las instrucciones operativas y flujos de una Agent Skill a partir de su nombre exacto.",
                kind="read",
                fn=load_skill_instructions_tool,
                args_model=LoadSkillSchema,
                timeout_s=10.0,
                retries=0,
                backoff_s=0.05,
                idempotent=True,
            )
        )

        registry.register(
            Tool(
                name="load_skill_reference_tool",
                description="Lee un archivo complementario de referencia o esquema técnico asociado a una skill.",
                kind="read",
                fn=load_skill_reference_tool,
                args_model=LoadResourceSchema,
                timeout_s=10.0,
                retries=0,
                backoff_s=0.05,
                idempotent=True,
            )
        )

        registry.register(
            Tool(
                name="recall_memory_tool",
                description="Recupera memorias activas y durables del usuario para el contexto actual.",
                kind="read",
                fn=recall_memory_tool,
                args_model=RecallMemoryArgs,
                timeout_s=5.0,
                retries=0,
                backoff_s=0.05,
                idempotent=True,
            )
        )

        registry.register(
            Tool(
                name="save_memory_tool",
                description="Guarda una preferencia, regla de negocio, definición de KPI o corrección durable confirmada.",
                kind="local_write",
                fn=save_memory_tool,
                args_model=SaveMemoryArgs,
                timeout_s=5.0,
                retries=0,
                backoff_s=0.05,
                idempotent=False,
            )
        )

        registry.register(
            Tool(
                name="supersede_memory_tool",
                description="Reemplaza atómicamente una memoria activa existente por una nueva versión.",
                kind="local_write",
                fn=supersede_memory_tool,
                args_model=SupersedeMemoryArgs,
                timeout_s=5.0,
                retries=0,
                backoff_s=0.05,
                idempotent=False,
            )
        )

        # =====================================================================
        # 1. POLÍTICAS DE SEGURIDAD SQL Y PERMISOS DE DB
        # =====================================================================
        blocked_dml = registry.run(
            ToolCall(
                tool_name="execute_query_tool",
                arguments={"query": "UPDATE sales SET salesamount = 0"},
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert not blocked_dml.ok and blocked_dml.metadata["error_type"] == "authorization_error"
        show_tool_result("[P1a] Bloqueo DML en ToolPolicy", blocked_dml)

        blocked_schema = registry.run(
            ToolCall(
                tool_name="execute_query_tool",
                arguments={"query": "SELECT * FROM agent_memory.memory LIMIT 1"},
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert not blocked_schema.ok and blocked_schema.metadata["error_type"] == "authorization_error"
        show_tool_result("[P1b] Bloqueo acceso a agent_memory desde SQL analítico", blocked_schema)

        unsafe_context = support_agent_context.model_copy(
            update={"db_user": settings.db_user, "db_has_write_permissions": True}
        )
        blocked_write_user = registry.run(
            ToolCall(
                tool_name="execute_query_tool",
                arguments={"query": "SELECT COUNT(*) AS total FROM sales"},
            ),
            context=unsafe_context,
            policy=policy,
        )
        assert not blocked_write_user.ok and blocked_write_user.metadata["error_type"] == "authorization_error"
        show_tool_result("[P2] Bloqueo de usuario con permisos de escritura", blocked_write_user)

        # =====================================================================
        # 2. LOS 3 DISPARADORES HITL + execute_query_tool
        # =====================================================================
        heavy_sql = (
            "SELECT COUNT(*) AS total "
            "FROM sales CROSS JOIN generate_series(1, 2000000)"
        )
        rows_sql = "SELECT * FROM sales"

        # 2a. Plan supera umbral de tiempo estimado
        strict_time_policy = ToolPolicy(
            expected_ro_user=settings.db_ro_user,
            hitl_max_estimated_latency_ms=1000.0,
            hitl_max_estimated_rows=10_000_000,
            hitl_max_execution_timeout_s=5.0,
        )
        try:
            registry.run(
                ToolCall(tool_name="execute_query_tool", arguments={"query": heavy_sql}),
                context=support_agent_context,
                policy=strict_time_policy,
            )
            raise AssertionError("Se esperaba HitlRequiredError por tiempo estimado del plan")
        except HitlRequiredError as exc:
            assert "tiempo estimado" in exc.reason
            print(f"\n>>> [P3a] HitlRequiredError (tiempo plan) -> {exc}")

        # 2b. Plan supera umbral de filas estimadas
        strict_rows_policy = ToolPolicy(
            expected_ro_user=settings.db_ro_user,
            hitl_max_estimated_latency_ms=60_000.0,
            hitl_max_estimated_rows=100,
            hitl_max_execution_timeout_s=5.0,
        )
        try:
            registry.run(
                ToolCall(tool_name="execute_query_tool", arguments={"query": rows_sql}),
                context=support_agent_context,
                policy=strict_rows_policy,
            )
            raise AssertionError("Se esperaba HitlRequiredError por filas estimadas del plan")
        except HitlRequiredError as exc:
            assert "filas estimadas" in exc.reason
            print(f"\n>>> [P3b] HitlRequiredError (filas plan) -> {exc}")

        # 2c. Ejecución en vivo supera hitl_max_execution_timeout_s
        live_timeout_sql = (
            "SELECT COUNT(*) AS total "
            "FROM sales CROSS JOIN generate_series(1, 15000)"
        )
        strict_exec_timeout_policy = ToolPolicy(
            expected_ro_user=settings.db_ro_user,
            hitl_max_estimated_latency_ms=float("inf"),
            hitl_max_estimated_rows=10_000_000,
            hitl_max_execution_timeout_s=0.001,
        )
        try:
            registry.run(
                ToolCall(tool_name="execute_query_tool", arguments={"query": live_timeout_sql}),
                context=support_agent_context,
                policy=strict_exec_timeout_policy,
            )
            raise AssertionError("Se esperaba HitlRequiredError por timeout en vivo")
        except HitlRequiredError as exc:
            assert "Timeout" in exc.reason
            print(f"\n>>> [P3c] HitlRequiredError (timeout en vivo) -> {exc}")

        # 2d. Consulta SELECT autorizada dentro de los umbrales
        test_sql = (
            "SELECT 'Grupo ' || (row_number() OVER () % 3) AS grupo, salesamount "
            "FROM sales LIMIT 15"
        )
        valid_query = registry.run(
            ToolCall(
                tool_name="execute_query_tool",
                arguments={"query": test_sql},
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert valid_query.ok
        dataset_id = valid_query.metadata["dataset_id"]
        show_tool_result("[P3d] execute_query_tool (SELECT autorizado)", valid_query)

        # =====================================================================
        # 3. RESUMEN Y ORDENAMIENTO EN MEMORIA (summarize_dataframe_tool)
        # =====================================================================
        summary_res = registry.run(
            ToolCall(
                tool_name="summarize_dataframe_tool",
                arguments={
                    "dataset_id": dataset_id,
                    "describe_numeric": True,
                    "sort_by": "salesamount",
                    "ascending": False,
                    "slice_start": 0,
                    "slice_end": 5,
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert summary_res.ok
        show_tool_result("[P4] summarize_dataframe_tool", summary_res)

        # =====================================================================
        # 4. GENERACIÓN DE GRÁFICO PLOTLY (create_plotly_chart_tool)
        # =====================================================================
        chart_res = registry.run(
            ToolCall(
                tool_name="create_plotly_chart_tool",
                arguments={
                    "dataset_id": dataset_id,
                    "chart_type": "column bar",
                    "dimensions": ["grupo"],
                    "metrics": ["salesamount"],
                    "title": "Prueba de Ventas por Grupo",
                    "x_label": "Grupo",
                    "y_label": "Monto",
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert chart_res.ok
        chart_id = chart_res.metadata["chart_id"]
        chart_path = Path(chart_res.metadata["file_path"])
        assert chart_path.exists()
        show_tool_result("[P5] create_plotly_chart_tool", chart_res)

        # =====================================================================
        # 5. AGENT SKILLS (load_skill_instructions_tool & load_skill_reference_tool)
        # =====================================================================
        available_skills = (
            [
                p.name
                for p in SKILL_ROOT_PATH.iterdir()
                if p.is_dir() and (p / "SKILL.md").exists()
            ]
            if SKILL_ROOT_PATH.exists()
            else []
        )

        if available_skills:
            target_skill = available_skills[0]
            skill_res = registry.run(
                ToolCall(
                    tool_name="load_skill_instructions_tool",
                    arguments={
                        "skill_name": target_skill,
                        "reason": "Cargar instrucciones de la skill para validar el flujo de prueba.",
                    },
                ),
                context=support_agent_context,
                policy=policy,
            )
            assert skill_res.ok
            show_tool_result(f"[P6a] load_skill_instructions_tool ({target_skill})", skill_res)

            refs_dir = SKILL_ROOT_PATH / target_skill / "references"
            ref_files = list(refs_dir.glob("*.md")) if refs_dir.exists() else []
            if ref_files:
                rel_path = f"references/{ref_files[0].name}"
                ref_res = registry.run(
                    ToolCall(
                        tool_name="load_skill_reference_tool",
                        arguments={
                            "skill_name": target_skill,
                            "relative_path": rel_path,
                            "reason": "Leer archivo de referencia de la skill durante la prueba.",
                        },
                    ),
                    context=support_agent_context,
                    policy=policy,
                )
                assert ref_res.ok
                show_tool_result(f"[P6b] load_skill_reference_tool ({rel_path})", ref_res)

        missing_skill_res = registry.run(
            ToolCall(
                tool_name="load_skill_instructions_tool",
                arguments={
                    "skill_name": "skill-inexistente-test",
                    "reason": "Verificar manejo controlado cuando una skill no existe.",
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert not missing_skill_res.ok and missing_skill_res.metadata["error_type"] == "SkillNotFoundError"
        show_tool_result("[P6c] load_skill_instructions_tool (SkillNotFoundError controlado)", missing_skill_res)

        # =====================================================================
        # 6. MEMORIA PERSISTENTE (save, recall, supersede y aislamiento)
        # =====================================================================
        no_mem_ctx = support_agent_context.model_copy(
            update={"memory_store": None, "write_db_pool": None}
        )
        blocked_mem = registry.run(
            ToolCall(
                tool_name="save_memory_tool",
                arguments={
                    "kind": "kpi_definition",
                    "key": "test_hitl_kpi",
                    "value": {"formula": "SUM(salesamount)"},
                },
            ),
            context=no_mem_ctx,
            policy=policy,
        )
        assert not blocked_mem.ok and blocked_mem.metadata["error_type"] == "authorization_error"
        show_tool_result("[P7a] Bloqueo de memoria sin write_db_pool", blocked_mem)

        save_res = registry.run(
            ToolCall(
                tool_name="save_memory_tool",
                arguments={
                    "kind": "kpi_definition",
                    "key": "test_hitl_kpi",
                    "value": {"formula": "SUM(salesamount)"},
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert save_res.ok
        saved_memory_id = save_res.metadata["memory_id"]
        show_tool_result("[P7b] save_memory_tool", save_res)

        dup_res = registry.run(
            ToolCall(
                tool_name="save_memory_tool",
                arguments={
                    "kind": "kpi_definition",
                    "key": "test_hitl_kpi",
                    "value": {"formula": "AVG(salesamount)"},
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert not dup_res.ok and dup_res.metadata["error_type"] == "DuplicateActiveMemoryKey"
        show_tool_result("[P7c] Bloqueo de clave duplicada en save_memory_tool", dup_res)

        recall_res = registry.run(
            ToolCall(
                tool_name="recall_memory_tool",
                arguments={
                    "query": "test_hitl_kpi",
                    "kinds": ["kpi_definition"],
                    "limit": 5,
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert recall_res.ok and recall_res.metadata["count"] >= 1
        show_tool_result("[P7d] recall_memory_tool", recall_res)

        supersede_res = registry.run(
            ToolCall(
                tool_name="supersede_memory_tool",
                arguments={
                    "old_memory_id": saved_memory_id,
                    "kind": "kpi_definition",
                    "key": "test_hitl_kpi",
                    "value": {"formula": "SUM(salesamount) - discount"},
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert supersede_res.ok
        show_tool_result("[P7e] supersede_memory_tool", supersede_res)

        # =====================================================================
        # 7. EXPORTACIÓN EXCEL Y REPORTE HTML (export_excel & generate_html_report)
        # =====================================================================
        excel_res = registry.run(
            ToolCall(
                tool_name="export_excel_tool",
                arguments={
                    "dataset_id": dataset_id,
                    "file_name": "test_export_ventas",
                    "sheet_name": "VentasPrueba",
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert excel_res.ok and excel_res.metadata["rows_exported"] == 15
        excel_path = Path(excel_res.metadata["file_path"])
        assert excel_path.exists()
        show_tool_result("[P8a] export_excel_tool", excel_res)

        # 7b. Rechazo cuando supera max_report_blocks configurado en ExecutionContext
        strict_report_ctx = support_agent_context.model_copy(update={"max_report_blocks": 2})
        too_long_report_res = registry.run(
            ToolCall(
                tool_name="generate_html_report_tool",
                arguments={
                    "title": "Reporte Extenso de Prueba",
                    "blocks": [
                        {"type": "parrafo", "content": "Bloque 1."},
                        {"type": "parrafo", "content": "Bloque 2."},
                        {"type": "conclusion", "content": "Bloque 3 excedido."},
                    ],
                },
            ),
            context=strict_report_ctx,
            policy=policy,
        )
        assert (
            not too_long_report_res.ok
            and too_long_report_res.metadata["error_type"] == "ReportMaxBlocksExceeded"
            and too_long_report_res.metadata["max_blocks"] == 2
        )
        show_tool_result("[P8b] generate_html_report_tool (límite de bloques excedido)", too_long_report_res)

        # 7c. Generación exitosa dentro del límite configurado
        report_res = registry.run(
            ToolCall(
                tool_name="generate_html_report_tool",
                arguments={
                    "title": "Reporte de Prueba de Ventas",
                    "file_name": "test_reporte_ventas",
                    "blocks": [
                        {
                            "type": "parrafo",
                            "heading": "Resumen Ejecutivo",
                            "content": "Este reporte consolida la distribución de ventas por grupo.",
                        },
                        {
                            "type": "tabla",
                            "heading": "Detalle de Datos",
                            "content": dataset_id,
                            "description": "Detalle de los registros de ventas por grupo incluidos en la muestra.",
                        },
                        {
                            "type": "grafico",
                            "heading": "Distribución Visual",
                            "content": chart_id,
                            "description": "Comparación del monto acumulado de ventas por cada grupo analizado en la muestra.",
                        },
                        {
                            "type": "conclusion",
                            "content": "Los tres grupos mantienen volúmenes consistentes en la muestra analizada.",
                        },
                    ],
                },
            ),
            context=support_agent_context,
            policy=policy,
        )
        assert report_res.ok and report_res.metadata["blocks_count"] == 4
        report_path = Path(report_res.metadata["file_path"])
        assert report_path.exists()
        rendered_html = report_path.read_text(encoding="utf-8")
        assert (
            "<title>Reporte de Prueba de Ventas</title>" in rendered_html
            and "plotly-graph-div" in rendered_html
            and "Comparación del monto acumulado" in rendered_html
        )
        if report_res.metadata["has_logo"]:
            assert 'class="header-logo"' in rendered_html
        show_tool_result("[P8c] generate_html_report_tool", report_res)

        print("\n>>> TODAS LAS PRUEBAS DE LAS 10 TOOLS PASARON EXITOSAMENTE.")

    finally:
        # Limpieza automática de los artefactos generados durante la prueba.
        # Si querés inspeccionar el .html y el .xlsx generados en el navegador/Excel, comentá este bucle.
#        for artifact in (chart_path, excel_path, report_path):
#            if artifact is not None:
#                artifact.unlink(missing_ok=True)

        try:
            with rw_db_pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            "DELETE FROM agent_memory.memory WHERE user_id = %s AND key = %s;",
                            ("support-agent-demo", "test_hitl_kpi"),
                        )
        except Exception:
            pass

        ro_db_pool.close()
        rw_db_pool.close()