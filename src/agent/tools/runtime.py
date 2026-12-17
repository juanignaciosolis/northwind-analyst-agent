from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, TimeoutError as FuturesTimeout
import inspect
import json
from time import perf_counter, sleep
from typing import Any, Callable, Literal

from psycopg_pool import ConnectionPool
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.agent.memory.conversational import Conversation
from src.agent.memory.persistent import PostgresMemoryStore
from src.agent.memory.working import InMemoryDataStore
from src.agent.skills.loader import SkillLoader
from src.agent.tools.security import (
    HitlRequiredError,
    inspect_query_plan,
    validate_readonly_select_sql,
)

ToolKind = Literal[
    "read",
    "compute",
    "local_write",
    "draft",
    "external_effect",
    "write",
]

Role = Literal["viewer", "support_agent", "admin"]

VALID_TOOL_KINDS: set[str] = {
    "read",
    "compute",
    "local_write",
    "draft",
    "external_effect",
    "write",
}

AUDITED_DURABLE_TOOLS: set[str] = {
    "save_memory_tool",
    "supersede_memory_tool",
    "export_excel_tool",
    "generate_html_report_tool",
}


class ExecutionContext(BaseModel):
    """Contexto confiable construido por la aplicación para gobernar cada ejecución (C9)."""

    model_config = ConfigDict(arbitrary_types_allowed=True)

    user_id: str
    role: Any
    workspace_ids: list[str] = Field(default_factory=list)
    allow_drafts: bool = False
    allow_external_writes: bool = False
    run_id: str = "run-local"
    session_id: str

    # Pool analítico de solo lectura + permisos verificados (fail-closed por defecto)
    db_pool: ConnectionPool | None = Field(default=None, exclude=True)
    db_user: str = ""
    db_has_write_permissions: bool = True

    # Pool separado con escritura para agent_memory / observabilidad / auditoría
    write_db_pool: ConnectionPool | None = Field(default=None, exclude=True)

    skill_loaders: list[SkillLoader] = Field(default_factory=list, exclude=True)
    store: InMemoryDataStore = Field(default_factory=InMemoryDataStore, exclude=True)
    conversation: Conversation | None = Field(default=None, exclude=True)
    checkpoint_store: Any = Field(default=None, exclude=True)
    pending_hitl_run: Any = Field(default=None, exclude=True)
    memory_store: PostgresMemoryStore | None = Field(default=None, exclude=True)

    project_id: str = ""
    course_id: str = ""

    # Observabilidad (fail-open) y auditoría de gobierno (append-only)
    tracer: Any = Field(default=None, exclude=True)
    audit_store: Any = Field(default=None, exclude=True)

    # Límite de bloques de reporte configurado por la aplicación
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
    """Registra eventos de gobierno de tools si `audit_store` está activo en el contexto."""
    if context is None or context.audit_store is None:
        return
    trace_id = (
        context.tracer.current_trace_id if context.tracer is not None else None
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
    """Propuesta estructurada del modelo: nombre de tool y argumentos sin validar (C9)."""

    tool_name: str
    arguments: dict[str, Any] = Field(default_factory=dict)


class ToolResult(BaseModel):
    """Salida estable del runtime que vuelve al contexto como Observation (C9)."""

    ok: bool
    content: str
    metadata: dict[str, Any] = Field(default_factory=dict)


class RetryableToolError(RuntimeError):
    """Marca un fallo transitorio de una tool idempotente que admite retry automático."""


AuthorizationGuard = Callable[[ExecutionContext, dict[str, Any]], str | None]


class Tool:
    """Contrato completo (model-facing y runtime-facing) de una capacidad del agente (C9)."""

    def __init__(
        self,
        name: str,
        description: str,
        kind: ToolKind,
        fn: Callable[..., ToolResult],
        args_model: type[BaseModel] | None = None,
        timeout_s: float = 3.0,
        retries: int = 0,
        *,
        backoff_s: float = 0.05,
        idempotent: bool = True,
        visible_roles: set[Role] | None = None,
        authorize: AuthorizationGuard | None = None,
    ) -> None:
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
        """Devuelve la categoría de riesgo/capacidad usada por ToolPolicy."""
        return self.kind

    def function_declaration(self) -> dict[str, Any]:
        """Genera el contrato JSON Schema model-facing para Function Calling."""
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


# Alias alineado al vocabulario de Clase 9
ToolSpec = Tool


class ToolPolicy:
    """Policy Gate que gobierna visibilidad, autorización previa y umbrales HITL (C9/C11)."""

    KINDS_BY_ROLE: dict[str, set[str]] = {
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

    MEMORY_TOOLS: set[str] = {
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
    ) -> None:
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
        """Devuelve las tools del registry visibles para el `context` actual."""
        return self.allowed_tools_from_list(list(registry.tools.values()), context)

    def allowed_tools_from_list(
        self,
        tools: list[Tool],
        context: ExecutionContext,
    ) -> list[Tool]:
        """Filtra una lista de tools según rol y permisos de escritura/borradores."""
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
            and (tool.visible_roles is None or context.role in tool.visible_roles)
        ]

    def authorize(
        self,
        context: ExecutionContext,
        tool: Tool,
        args: dict[str, Any],
    ) -> str | None:
        """Evalúa autorización de negocio y seguridad sobre la llamada concreta antes de ejecutar."""
        visible = {item.name for item in self.allowed_tools_from_list([tool], context)}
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
        """Convierte el costo del planificador de PostgreSQL a milisegundos estimados."""
        return round(total_cost * self.cost_to_ms_factor, 2)

    def requires_query_hitl(self, explain_metrics: dict[str, Any]) -> tuple[bool, str]:
        """Determina si el plan EXPLAIN supera los umbrales de latencia o filas estimadas."""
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
    """Catálogo y ejecutor controlado de tools: availability, validation, policy, HITL y timeout (C9)."""

    DEFAULT_ALLOWED_KINDS: set[ToolKind] = {"read", "compute", "local_write"}

    def __init__(self) -> None:
        self.tools: dict[str, Tool] = {}

    def register(self, tool: Tool) -> None:
        """Registra una tool impidiendo colisiones de nombre."""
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
        """Devuelve las tools habilitadas según `policy + context` o `allowed_kinds`."""
        if (context is None) != (policy is None):
            raise ValueError("context y policy deben proporcionarse juntos.")

        if context is not None and policy is not None:
            return policy.allowed_tools(self, context)

        allowed = self.DEFAULT_ALLOWED_KINDS if allowed_kinds is None else allowed_kinds
        return [tool for tool in self.tools.values() if tool.kind in allowed]

    def function_declarations(
        self,
        allowed_kinds: set[str] | None = None,
        *,
        context: ExecutionContext | None = None,
        policy: ToolPolicy | None = None,
    ) -> list[dict[str, Any]]:
        """Construye la lista de contratos JSON Schema visibles para el modelo."""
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
        """Ejecuta el pipeline completo: Registry -> Availability -> Validation -> Policy/HITL -> Handler."""
        if (context is None) != (policy is None):
            raise ValueError("context y policy deben proporcionarse juntos.")

        # 1. Registry: verificar existencia
        tool = self.tools.get(call.tool_name)
        if tool is None:
            return ToolResult(
                ok=False,
                content=f"Tool desconocida: {call.tool_name}",
                metadata={"error_type": "unknown_tool"},
            )

        # 2. Availability: verificar visibilidad en el contexto
        if context is not None and policy is not None:
            visible = {item.name for item in policy.allowed_tools(self, context)}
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
            allowed = self.DEFAULT_ALLOWED_KINDS if allowed_kinds is None else allowed_kinds
            if tool.kind not in allowed:
                return ToolResult(
                    ok=False,
                    content=f"Tool bloqueada por política: {tool.name}",
                    metadata={"error_type": "forbidden_tool", "kind": tool.kind},
                )

        # 3. Validation: validar argumentos contra el schema Pydantic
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
                metadata={"error_type": "validation_error", "details": details},
            )

        # 4. Authorization + verificación HITL (EXPLAIN)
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
                    details={"reason": denial, "kind": tool.kind, "arguments": args},
                )
                return ToolResult(
                    ok=False,
                    content=denial,
                    metadata={"error_type": "authorization_error", "tool": tool.name},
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

        # 5. Execution con timeout y retry selectivo
        effective_timeout_s = (
            policy.hitl_max_execution_timeout_s
            if (policy is not None and tool.name == "execute_query_tool")
            else tool.timeout_s
        )

        last_retryable_error: RetryableToolError | None = None
        sig = inspect.signature(tool.fn)
        fn_kwargs = {"context": context} if "context" in sig.parameters else {}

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

            except HitlRequiredError:
                raise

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