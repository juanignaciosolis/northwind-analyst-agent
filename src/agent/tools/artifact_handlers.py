from __future__ import annotations

import base64
from datetime import datetime
import html
import json
from pathlib import Path
import random
import re
from typing import Any
import uuid

import pandas as pd
import plotly.express as px

from src.agent.tools.runtime import ExecutionContext, ToolResult
from src.agent.tools.schemas import (
    CreateChartSchema,
    ExportExcelSchema,
    GenerateHtmlReportSchema,
)
from src.settings import settings

DEFAULT_ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"
DEFAULT_REPORT_LOGO_PATH = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "northwind-dw-analytics"
    / "assets"
    / "northwind-logo.png"
)
DEFAULT_MAX_REPORT_BLOCKS = 6

HIGH_CONTRAST_POOL: list[str] = [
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


def _get_artifacts_dir() -> Path:
    """Resuelve y crea el directorio de salida para reportes y archivos Excel."""
    configured = getattr(settings, "artifacts_dir", None)
    path = Path(configured) if configured else DEFAULT_ARTIFACTS_DIR
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_charts_dir() -> Path:
    """Resuelve y crea el directorio de salida para gráficos HTML de Plotly."""
    configured = getattr(settings, "charts_dir", None)
    path = Path(configured) if configured else _get_artifacts_dir()
    path.mkdir(parents=True, exist_ok=True)
    return path


def _get_report_logo_data_uri() -> str | None:
    """Codifica el logo corporativo como Data URI base64 si existe en disco."""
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
    """Resuelve el máximo de bloques permitidos en el reporte desde contexto o settings."""
    if context is not None and getattr(context, "max_report_blocks", None) is not None:
        return int(context.max_report_blocks)
    configured = getattr(settings, "report_max_blocks", None)
    return int(configured) if configured is not None else DEFAULT_MAX_REPORT_BLOCKS


def _sanitize_filename(raw_name: str | None, fallback: str) -> str:
    """Normaliza un nombre de archivo eliminando caracteres no seguros."""
    if not raw_name or not raw_name.strip():
        return fallback
    cleaned = re.sub(r"[^a-zA-Z0-9_-]+", "_", raw_name.strip()).strip("_")
    return cleaned or fallback


def create_plotly_chart_tool(
    args: CreateChartSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Genera un gráfico interactivo HTML con Plotly a partir de un dataset en Working Memory."""
    params = CreateChartSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No existe un contexto de ejecución activo.",
            metadata={"error_type": "NoContextAvailable", "name": "create_plotly_chart_tool"},
        )

    df = context.store.get(dataset_id=params.dataset_id, session_id=context.session_id)
    if df is None:
        valid_ids = context.store.list_ids(context.session_id)
        return ToolResult(
            ok=False,
            content=f"Dataset '{params.dataset_id}' no encontrado. IDs disponibles: {valid_ids}",
            metadata={"error_type": "DatasetNotFound", "name": "create_plotly_chart_tool"},
        )

    check_cols = params.dimensions + params.metrics
    if params.filter_column:
        check_cols.append(params.filter_column)
    if params.hover_columns:
        check_cols.extend(params.hover_columns)

    missing = [c for c in check_cols if c not in df.columns]
    if missing:
        return ToolResult(
            ok=False,
            content=f"Las siguientes columnas no existen en el dataset: {set(missing)}",
            metadata={"error_type": "ColumnNotFoundError", "name": "create_plotly_chart_tool"},
        )

    color_palette = random.sample(HIGH_CONTRAST_POOL, len(HIGH_CONTRAST_POOL))
    labels: dict[str, str] = {}
    if params.x_label:
        labels["x"] = params.x_label
    if params.y_label:
        labels["y"] = params.y_label

    dim_primary = params.dimensions[0]
    dim_color = params.filter_column or (
        params.dimensions[1] if len(params.dimensions) > 1 else None
    )
    metric_primary = params.metrics[0]
    metric_list = params.metrics
    hover_dict = {col: True for col in (params.hover_columns or [])}

    try:
        if params.chart_type == "lineas":
            fig = px.line(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        elif params.chart_type == "multilineas":
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.line(
                df,
                x=dim_primary,
                y=y_param,
                color=dim_color if not (len(metric_list) > 1 and not dim_color) else None,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        elif params.chart_type == "pie chart":
            fig = px.pie(
                df,
                names=dim_primary,
                values=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                title=params.title,
            )
            fig.update_traces(
                textposition="inside",
                textinfo="percent+label",
                hovertemplate="<b>%{label}</b><br>Valor: %{value:,.2f}<br>Participación: %{percent}<extra></extra>",
            )

        elif params.chart_type == "column bar":
            fig = px.bar(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        elif params.chart_type == "column stacker bar":
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.bar(
                df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                barmode="stack",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        elif params.chart_type == "horizontal bar":
            fig = px.bar(
                df,
                x=metric_primary,
                y=dim_primary,
                color=dim_color,
                orientation="h",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        elif params.chart_type == "horizontal stacker bar":
            x_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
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
                title=params.title,
            )

        elif params.chart_type == "area char":
            fig = px.area(
                df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        else:  # multiareachart
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.area(
                df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
                labels=labels,
                title=params.title,
            )

        updatemenus: list[dict[str, Any]] = []
        if params.filter_column and len(fig.data) > 1:
            buttons = [
                {
                    "label": "Todos",
                    "method": "update",
                    "args": [
                        {"visible": [True] * len(fig.data)},
                        {
                            "title": (
                                f"{params.title or ''} (Filtro: Todos)"
                                if params.title
                                else "Todos"
                            )
                        },
                    ],
                }
            ]
            for i, trace in enumerate(fig.data):
                visibility_mask = [False] * len(fig.data)
                visibility_mask[i] = True
                buttons.append(
                    {
                        "label": trace.name,
                        "method": "update",
                        "args": [
                            {"visible": visibility_mask},
                            {
                                "title": (
                                    f"{params.title or ''} - {trace.name}"
                                    if params.title
                                    else trace.name
                                )
                            },
                        ],
                    }
                )

            updatemenus.append(
                {
                    "type": "dropdown",
                    "direction": "down",
                    "showactive": True,
                    "x": 0.0,
                    "xanchor": "left",
                    "y": 1.18,
                    "yanchor": "top",
                    "pad": {"r": 10, "t": 10},
                    "buttons": buttons,
                }
            )

        if params.chart_type != "pie chart":
            for trace in fig.data:
                if "orientation" in trace and trace.orientation == "h":
                    trace.hovertemplate = (
                        "<b>%{y}</b><br>"
                        + f"{params.x_label or metric_primary}: "
                        + "<b>%{x:,.2f}</b><extra></extra>"
                    )
                else:
                    trace.hovertemplate = (
                        "<b>%{x}</b><br>"
                        + f"{params.y_label or metric_primary}: "
                        + "<b>%{y:,.2f}</b><extra></extra>"
                    )

        fig.update_layout(
            template="plotly_white",
            hovermode="closest",
            hoverlabel={
                "bgcolor": "rgba(255, 255, 255, 0.95)",
                "font_size": 13,
                "font_color": "#111827",
                "font_family": "Arial, sans-serif",
                "bordercolor": "#d1d5db",
            },
            margin={"l": 40, "r": 40, "t": 80 if updatemenus else 60, "b": 40},
            updatemenus=updatemenus if updatemenus else None,
            legend={"orientation": "h", "yanchor": "bottom", "y": 1.02, "xanchor": "right", "x": 1},
        )

        charts_dir = _get_charts_dir()
        chart_id = f"chart_{uuid.uuid4().hex[:8]}"
        html_path = charts_dir / f"{chart_id}.html"
        fig.write_html(str(html_path), include_plotlyjs="cdn")

        response_payload = {
            "status": "success",
            "chart_id": chart_id,
            "chart_type": params.chart_type,
            "artifact_path": str(html_path),
            "filter_applied": bool(params.filter_column),
            "message": (
                f"Gráfico generado exitosamente en '{html_path}' "
                "con selector interactivo y tooltips dinámicos."
            ),
        }

        return ToolResult(
            ok=True,
            content=json.dumps(response_payload),
            metadata={
                "chart_id": chart_id,
                "title": params.title or chart_id,
                "file_path": str(html_path),
                "dataset_id": params.dataset_id,
                "has_filter": bool(params.filter_column),
                "name": "create_plotly_chart_tool",
            },
        )

    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al generar el gráfico con Plotly: {exc}",
            metadata={"error_type": type(exc).__name__, "name": "create_plotly_chart_tool"},
        )


def export_excel_tool(
    args: ExportExcelSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Exporta un dataset de Working Memory a un archivo Excel (.xlsx) con ajuste de columnas."""
    params = ExportExcelSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No existe un contexto de ejecución activo.",
            metadata={"error_type": "NoContextAvailable", "name": "export_excel_tool"},
        )

    df = context.store.get(dataset_id=params.dataset_id, session_id=context.session_id)
    if df is None:
        session_ids = context.store.list_ids(context.session_id)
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
        short_id = uuid.uuid4().hex[:8]
        excel_id = f"excel_{short_id}"
        safe_stem = _sanitize_filename(params.file_name, excel_id)
        final_stem = f"{safe_stem}_{short_id}" if params.file_name else safe_stem
        file_path = artifacts_dir / f"{final_stem}.xlsx"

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
                "title": params.file_name or safe_stem,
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
    """Formatea un DataFrame como tabla HTML limpia y escapada contra XSS."""
    headers_html = "".join(f"<th>{html.escape(str(col))}</th>" for col in df.columns)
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
    """Convierte texto plano con saltos de línea en párrafos `<p>` escapados."""
    paragraphs = [p.strip() for p in text.strip().split("\n\n") if p.strip()]
    return "\n".join(
        f"<p>{html.escape(p).replace(chr(10), '<br>')}</p>" for p in paragraphs
    )


def _extract_plotly_body(chart_html_path: Path) -> str:
    """Extrae el `<body>` de un archivo HTML de Plotly para incrustarlo en el reporte."""
    raw_html = chart_html_path.read_text(encoding="utf-8")
    match = re.search(r"<body[^>]*>([\s\S]*?)</body>", raw_html, flags=re.IGNORECASE)
    if match:
        return match.group(1).strip()
    return (
        f'<iframe src="{html.escape(str(chart_html_path.resolve()))}" '
        'width="100%" height="520" style="border:none;"></iframe>'
    )


def generate_html_report_tool(
    args: GenerateHtmlReportSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Compila un reporte ejecutivo autocontenido en HTML combinando texto, conclusiones, gráficos y tablas."""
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
                "(agrupando párrafos o priorizando los gráficos, tablas y conclusiones principales) "
                "y volvé a invocar `generate_html_report_tool`."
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
                desc_html = _text_to_html_paragraphs((block.description or "").strip())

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
                    session_ids = context.store.list_ids(context.session_id)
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
    .header-text {{ flex: 1; }}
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
    .report-block {{ margin-bottom: 32px; }}
    h2 {{
      font-size: 1.25rem;
      margin: 0 0 12px 0;
      color: #1e293b;
      border-left: 4px solid var(--accent);
      padding-left: 10px;
    }}
    p {{ margin: 0 0 12px 0; }}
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
    .chart-description p:last-child {{ margin-bottom: 0; }}
    .conclusion-box {{
      margin: 0;
      padding: 16px 20px;
      background: var(--accent-soft);
      border-left: 4px solid var(--accent);
      border-radius: 0 8px 8px 0;
      color: #1e3a8a;
    }}
    .conclusion-box p:last-child {{ margin-bottom: 0; }}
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
    tr:nth-child(even) td {{ background: #f8fafc; }}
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

        short_id = uuid.uuid4().hex[:8]
        report_id = f"report_{short_id}"
        safe_stem = _sanitize_filename(params.file_name, report_id)
        final_stem = f"{safe_stem}_{short_id}" if params.file_name else safe_stem
        file_path = artifacts_dir / f"{final_stem}.html"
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
                "title": params.title,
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
            metadata={"error_type": type(exc).__name__, "name": "generate_html_report_tool"},
        )