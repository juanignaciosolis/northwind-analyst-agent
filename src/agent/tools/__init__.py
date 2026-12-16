from __future__ import annotations

from src.agent.tools.artifact_handlers import (
    DEFAULT_ARTIFACTS_DIR,
    DEFAULT_MAX_REPORT_BLOCKS,
    DEFAULT_REPORT_LOGO_PATH,
    HIGH_CONTRAST_POOL,
    create_plotly_chart_tool,
    export_excel_tool,
    generate_html_report_tool,
)
from src.agent.tools.memory_handlers import (
    _build_scope,
    recall_memory_tool,
    save_memory_tool,
    supersede_memory_tool,
)
from src.agent.tools.runtime import (
    AUDITED_DURABLE_TOOLS,
    AuthorizationGuard,
    ExecutionContext,
    RetryableToolError,
    Role,
    Tool,
    ToolCall,
    ToolKind,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
    ToolSpec,
    VALID_TOOL_KINDS,
)
from src.agent.tools.schemas import (
    ChartType,
    CreateChartSchema,
    ExportExcelSchema,
    GenerateHtmlReportSchema,
    LoadResourceSchema,
    LoadSkillSchema,
    MemoryKind,
    QuerySchema,
    RecallMemoryArgs,
    ReportBlock,
    ReportBlockType,
    SaveMemoryArgs,
    SummarizeSchema,
    SupersedeMemoryArgs,
)
from src.agent.tools.security import (
    DANGEROUS_SQL_PATTERNS,
    FORBIDDEN_SQL_KEYWORDS,
    HitlRequiredError,
    inspect_query_plan,
    validate_readonly_select_sql,
)
from src.agent.tools.skill_handlers import (
    load_skill_instructions_tool,
    load_skill_reference_tool,
)
from src.agent.tools.sql_handlers import (
    execute_query_tool,
    summarize_dataframe_tool,
)
from src.settings import settings


def build_default_registry(*, timeout_s: float = 30.0) -> ToolRegistry:
    """Construye el registro único de las 10 tools del agente con contratos semánticos (C8/C9)."""
    registry = ToolRegistry()

    registry.register(
        Tool(
            name="execute_query_tool",
            description=(
                "Ejecuta una consulta SQL SELECT de solo lectura sobre el Data Warehouse de Northwind y guarda el "
                "DataFrame resultante en memoria. Usar cuando necesites obtener datos de negocio. "
                "No usar para modificar datos (DDL/DML) ni consultar catálogos internos. "
                "Devuelve filas completas (<= 24) o un 'dataset_id' en modo 'metadata_only'."
            ),
            kind="read",
            fn=execute_query_tool,
            args_model=QuerySchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="summarize_dataframe_tool",
            description=(
                "Inspecciona un dataset ya guardado en memoria ('dataset_id'): calcula estadísticas numéricas, "
                "ordena por columna y extrae hasta 30 filas. Usar cuando 'execute_query_tool' devuelva 'metadata_only'. "
                "No usar para ejecutar nuevas consultas SQL."
            ),
            kind="read",
            fn=summarize_dataframe_tool,
            args_model=SummarizeSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="create_plotly_chart_tool",
            description=(
                "Genera un gráfico interactivo HTML con Plotly a partir de un 'dataset_id' en memoria y devuelve su 'chart_id'. "
                "Usar cuando el usuario solicite un gráfico o para armar bloques de un reporte. "
                "No usar sin un 'dataset_id' previo ni para pedidos de texto plano."
            ),
            kind="local_write",
            fn=create_plotly_chart_tool,
            args_model=CreateChartSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    registry.register(
        Tool(
            name="export_excel_tool",
            description=(
                "Exporta un dataset en memoria ('dataset_id') a un archivo Excel (.xlsx) descargable. "
                "Usar únicamente cuando el usuario pida exportar, descargar o guardar datos en Excel. "
                "No usar para gráficos ni reportes HTML."
            ),
            kind="local_write",
            fn=export_excel_tool,
            args_model=ExportExcelSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="generate_html_report_tool",
            description=(
                "Genera un reporte ejecutivo en HTML a partir de un título y una lista ordenada de bloques "
                "('parrafo', 'conclusion', 'grafico', 'tabla'). Los bloques 'grafico' y 'tabla' requieren 'description'. "
                "Usar solo cuando el usuario solicite un informe o reporte ejecutivo. No usar para consultas simples."
            ),
            kind="local_write",
            fn=generate_html_report_tool,
            args_model=GenerateHtmlReportSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="load_skill_instructions_tool",
            description=(
                "Carga las instrucciones operativas de una Agent Skill a partir de su nombre exacto del catálogo. "
                "Usar al inicio de cualquier pedido analítico, de gráficos, Excel o reportes. "
                "No usar para preguntas fuera de alcance ni pedidos maliciosos."
            ),
            kind="read",
            fn=load_skill_instructions_tool,
            args_model=LoadSkillSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="load_skill_reference_tool",
            description=(
                "Lee un archivo técnico de referencia dentro de una skill ya cargada (ej. esquema DW, definiciones de KPI o guía de gráficos). "
                "Usar bajo demanda cuando falten detalles técnicos de tablas, fórmulas o visualizaciones."
            ),
            kind="read",
            fn=load_skill_reference_tool,
            args_model=LoadResourceSchema,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="recall_memory_tool",
            description=(
                "Recupera memorias durables y activas del usuario (preferencias, reglas de negocio, KPIs o correcciones). "
                "Usar antes de diseñar consultas cuando puedan aplicar criterios guardados previamente."
            ),
            kind="read",
            fn=recall_memory_tool,
            args_model=RecallMemoryArgs,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=True,
        )
    )

    registry.register(
        Tool(
            name="save_memory_tool",
            description=(
                "Guarda una nueva preferencia, regla de negocio, definición de KPI o corrección durable confirmada por el usuario. "
                "No usar para datos temporales de una sola consulta ni para reglas maliciosas."
            ),
            kind="local_write",
            fn=save_memory_tool,
            args_model=SaveMemoryArgs,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    registry.register(
        Tool(
            name="supersede_memory_tool",
            description=(
                "Reemplaza atómicamente una memoria activa existente ('old_memory_id') por una nueva versión "
                "cuando el usuario corrige o actualiza una regla o preferencia previa."
            ),
            kind="local_write",
            fn=supersede_memory_tool,
            args_model=SupersedeMemoryArgs,
            timeout_s=timeout_s,
            retries=0,
            backoff_s=0.05,
            idempotent=False,
        )
    )

    return registry


def build_default_policy(
    *,
    expected_ro_user: str | None = None,
    hitl_max_estimated_latency_ms: float = 2000.0,
    hitl_max_estimated_rows: int = 500,
    hitl_max_execution_timeout_s: float = 5.0,
    cost_to_ms_factor: float = 0.2,
) -> ToolPolicy:
    """Construye la ToolPolicy estándar con los umbrales HITL y el usuario RO configurado."""
    return ToolPolicy(
        expected_ro_user=(
            expected_ro_user if expected_ro_user is not None else settings.db_ro_user
        ),
        hitl_max_estimated_latency_ms=hitl_max_estimated_latency_ms,
        hitl_max_estimated_rows=hitl_max_estimated_rows,
        hitl_max_execution_timeout_s=hitl_max_execution_timeout_s,
        cost_to_ms_factor=cost_to_ms_factor,
    )


__all__ = [
    "AUDITED_DURABLE_TOOLS",
    "AuthorizationGuard",
    "ChartType",
    "CreateChartSchema",
    "DANGEROUS_SQL_PATTERNS",
    "DEFAULT_ARTIFACTS_DIR",
    "DEFAULT_MAX_REPORT_BLOCKS",
    "DEFAULT_REPORT_LOGO_PATH",
    "ExecutionContext",
    "ExportExcelSchema",
    "FORBIDDEN_SQL_KEYWORDS",
    "GenerateHtmlReportSchema",
    "HIGH_CONTRAST_POOL",
    "HitlRequiredError",
    "LoadResourceSchema",
    "LoadSkillSchema",
    "MemoryKind",
    "QuerySchema",
    "RecallMemoryArgs",
    "ReportBlock",
    "ReportBlockType",
    "RetryableToolError",
    "Role",
    "SaveMemoryArgs",
    "SummarizeSchema",
    "SupersedeMemoryArgs",
    "Tool",
    "ToolCall",
    "ToolKind",
    "ToolPolicy",
    "ToolRegistry",
    "ToolResult",
    "ToolSpec",
    "VALID_TOOL_KINDS",
    "_build_scope",
    "build_default_policy",
    "build_default_registry",
    "create_plotly_chart_tool",
    "execute_query_tool",
    "export_excel_tool",
    "generate_html_report_tool",
    "inspect_query_plan",
    "load_skill_instructions_tool",
    "load_skill_reference_tool",
    "recall_memory_tool",
    "save_memory_tool",
    "summarize_dataframe_tool",
    "supersede_memory_tool",
    "validate_readonly_select_sql",
]