from __future__ import annotations

import ast
import json
from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator, model_validator
from typing_extensions import Self


class QuerySchema(BaseModel):
    """Argumentos para ejecutar una consulta SQL analítica de solo lectura."""

    query: str = Field(
        description="Consulta SQL de solo lectura a ejecutar contra la base de datos."
    )


class SummarizeSchema(BaseModel):
    """Argumentos para inspeccionar, ordenar y extraer filas de un dataset en memoria."""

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
        """Valida rango y acota el tamaño máximo de extracción a 30 filas."""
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


class CreateChartSchema(BaseModel):
    """Argumentos para generar un gráfico interactivo con Plotly desde un dataset en memoria."""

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
        default=None,
        description="Título principal de la visualización.",
    )
    x_label: str | None = Field(
        default=None,
        description="Etiqueta personalizada para el eje horizontal.",
    )
    y_label: str | None = Field(
        default=None,
        description="Etiqueta personalizada para el eje vertical.",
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
    """Argumentos para exportar un dataset en memoria a Excel (.xlsx)."""

    dataset_id: str | None = Field(
        default=None,
        description="ID del dataset en memoria a exportar. Si se omite, toma el último generado.",
    )
    file_name: str | None = Field(
        default=None,
        description="Nombre opcional del archivo Excel sin extensión.",
    )
    sheet_name: str = Field(
        default="Datos",
        min_length=1,
        max_length=31,
        description="Nombre de la hoja dentro del libro Excel (máximo 31 caracteres).",
    )


ReportBlockType = Literal["parrafo", "conclusion", "grafico", "tabla"]


class ReportBlock(BaseModel):
    """Bloque individual de un reporte HTML (párrafo, conclusión, gráfico o tabla)."""

    type: ReportBlockType = Field(description="Tipo de sección a renderizar")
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
        """Valida contenido mínimo para texto y referencias válidas para gráficos y tablas."""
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
    """Argumentos para compilar un reporte ejecutivo autocontenido en HTML."""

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
        """Permite parsear `blocks` si el modelo lo serializó como string JSON."""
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
    """Argumentos para cargar el cuerpo de instrucciones de una Agent Skill (Nivel 2)."""

    skill_name: str = Field(
        ...,
        description="Nombre exacto de la skill a cargar (ej: 'northwind-dw-queryng').",
    )
    reason: str = Field(
        ...,
        min_length=10,
        max_length=150,
        description="Breve explicación de por qué se requiere cargar esta skill en este momento del flujo.",
    )


class LoadResourceSchema(BaseModel):
    """Argumentos para cargar un archivo complementario de una Agent Skill (Nivel 3)."""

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

_MEMORY_KIND_GUIDE = (
    "Categoría obligatoria de memoria. Usá exactamente una según el contenido: "
    "'user_preference' = preferencias de formato, idioma, moneda, cantidad de ítems en rankings (ej. Top 5) o estilo de gráficos/reportes; "
    "'business_rule' = reglas de negocio o filtros obligatorios (ej. excluir clientes de prueba o considerar solo ciertos países); "
    "'user_correction' = correcciones explícitas del usuario a un criterio o supuesto previo del agente; "
    "'kpi_definition' = fórmulas o definiciones acordadas de métricas/KPIs (ej. margen neto = ventas - costo); "
    "'analysis_pattern' = metodología o estructura recurrente preferida para analizar un tema."
)


class RecallMemoryArgs(BaseModel):
    """Recupera memorias permanentes del usuario entre conversaciones."""

    query: str | None = Field(
        default=None,
        description=(
            "Texto opcional para filtrar por palabra clave en key o valor. "
            "Dejalo vacío (null) para traer todas las memorias relevantes del usuario."
        ),
    )
    kinds: list[MemoryKind] | None = Field(
        default=None,
        description=(
            "Filtro opcional de categorías. POR DEFECTO OMITILO (null) para recuperar "
            "TODAS las categorías activas a la vez (incluyendo `user_preference`, "
            "`business_rule`, `kpi_definition`, `user_correction` y `analysis_pattern`) "
            "y no perder preferencias del usuario como límites de Top N o formatos."
        ),
    )
    limit: int = Field(
        default=10,
        ge=1,
        le=25,
        description="Cantidad máxima de memorias activas a devolver (por defecto 10).",
    )


class SaveMemoryArgs(BaseModel):
    """Guarda una nueva memoria permanente del usuario válida en todas sus conversaciones."""

    kind: MemoryKind = Field(description=_MEMORY_KIND_GUIDE)
    key: str = Field(
        min_length=1,
        max_length=120,
        description=(
            "Identificador corto en snake_case (ej. 'limite_top_elementos', "
            "'moneda_preferida', 'definicion_margen_neto')."
        ),
    )
    value: Any = Field(
        description=(
            "Valor concreto a recordar (número, texto, booleano, lista o JSON). "
            "Ej.: 5, 'USD', 'Excluir pedidos cancelados'."
        )
    )
    source: str = Field(
        default="user_explicit",
        description="Origen de la memoria (por defecto 'user_explicit').",
    )
    confidence: float = Field(
        default=1.0,
        ge=0.0,
        le=1.0,
        description="Nivel de confianza entre 0.0 y 1.0.",
    )
    priority: int = Field(
        default=5,
        ge=1,
        le=10,
        description="Prioridad de recuperación (1 a 10; 10 es máxima prioridad).",
    )
    confirmed: bool = Field(
        default=True,
        description="Debe ser True: solo guardar preferencias/reglas confirmadas por el usuario.",
    )
    durable: bool = Field(
        default=True,
        description="Debe ser True: solo guardar reglas durables (no datos temporales de un solo turno).",
    )
    allow_duplicate_key: bool = Field(
        default=False,
        description="Dejar en False para evitar duplicados; si la key ya existe usar `supersede_memory_tool`.",
    )


class SupersedeMemoryArgs(BaseModel):
    """Reemplaza una memoria activa previa por una versión actualizada."""

    old_memory_id: str = Field(
        min_length=1,
        description="UUID exacto de la memoria activa a reemplazar (obtenido con `recall_memory_tool`).",
    )
    kind: MemoryKind = Field(description=_MEMORY_KIND_GUIDE)
    key: str = Field(min_length=1, max_length=120, description="Clave en snake_case de la memoria actualizada.")
    value: Any = Field(description="Nuevo valor actualizado a persistir.")
    source: str = Field(default="user_explicit", description="Origen de la actualización.")
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    priority: int = Field(default=5, ge=1, le=10)
    confirmed: bool = Field(default=True)
    durable: bool = Field(default=True)