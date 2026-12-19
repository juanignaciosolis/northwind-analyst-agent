from __future__ import annotations

import base64
from datetime import datetime
import html
import json
from pathlib import Path
import random
import re
import textwrap
from typing import Any
import unicodedata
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

REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
DEFAULT_ARTIFACTS_DIR = Path(__file__).resolve().parent.parent / "artifacts"
DEFAULT_REPORT_ASSETS_DIR = (
    Path(__file__).resolve().parent.parent
    / "skills"
    / "northwind-dw-reporting"
    / "assets"
)
DEFAULT_REPORT_LOGO_PATH = DEFAULT_REPORT_ASSETS_DIR / "northwind-logo.jpeg"
DEFAULT_MAX_REPORT_BLOCKS = 6

_IMAGE_EXTENSIONS = (".png", ".jpeg", ".jpg", ".webp", ".svg")

HIGH_CONTRAST_POOL: list[str] = [
    "#0284c7",  # azul océano
    "#ea580c",  # naranja vivo
    "#0f766e",  # teal profundo
    "#dc2626",  # rojo intenso
    "#7c3aed",  # violeta
    "#16a34a",  # verde esmeralda
    "#d97706",  # ámbar
    "#1d4ed8",  # azul cobalto
    "#be185d",  # magenta oscuro
    "#0d9488",  # verde azulado
    "#b45309",  # cobre
    "#4338ca",  # índigo
    "#15803d",  # verde bosque
    "#9333ea",  # púrpura
    "#0369a1",  # petróleo
    "#9f1239",  # borgoña
]

_TIME_SERIES_CHART_TYPES: set[str] = {
    "lineas",
    "multilineas",
    "area char",
    "multiareachart",
}

_MONTH_NAME_TO_NUM: dict[str, int] = {
    "january": 1, "jan": 1, "enero": 1, "ene": 1,
    "february": 2, "feb": 2, "febrero": 2,
    "march": 3, "mar": 3, "marzo": 3,
    "april": 4, "apr": 4, "abril": 4, "abr": 4,
    "may": 5, "mayo": 5,
    "june": 6, "jun": 6, "junio": 6,
    "july": 7, "jul": 7, "julio": 7,
    "august": 8, "aug": 8, "agosto": 8, "ago": 8,
    "september": 9, "sep": 9, "sept": 9, "septiembre": 9, "setiembre": 9,
    "october": 10, "oct": 10, "octubre": 10,
    "november": 11, "nov": 11, "noviembre": 11,
    "december": 12, "dec": 12, "diciembre": 12, "dic": 12,
}

_MONTH_COL_NAMES: set[str] = {
    "month", "monthname", "month_name", "monthnumber", "month_number",
    "monthno", "mes", "nombre_mes", "mes_nombre", "mes_num", "num_mes",
}

_YEAR_COL_NAMES: set[str] = {
    "year", "anio", "ano", "año", "yearnumber", "year_number", "ejercicio",
}

_QUARTER_COL_NAMES: set[str] = {
    "quarter", "quartername", "quarter_name", "trimestre", "trim",
}

_NO_THOUSANDS_SEP_COLS: set[str] = {
    "year", "anio", "ano", "año", "yearnumber", "monthnumber", "month_number",
    "quarter", "orderno", "orderid", "id", "productid", "customerid", "employeeid",
}

_YYYY_MM_RE = re.compile(r"^(\d{4})[-/](\d{1,2})$")
_YYYY_Q_RE = re.compile(r"^(\d{4})[-/\s]?[QqTt]([1-4])$")
_ISO_DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})(?:[T\s].*)?$")

_CHART_RESPONSIVE_BLOCK = """
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<style>
  html, body {
    margin: 0;
    padding: 0;
    overflow-x: hidden;
    background: #ffffff;
  }
  .plotly-graph-div {
    width: 100% !important;
  }
  @media (max-width: 640px) {
    .modebar-container, .modebar {
      display: none !important;
    }
  }
</style>
<script>
(function () {
  function adaptPlotlyMobile() {
    var w = window.innerWidth || document.documentElement.clientWidth || 800;
    var divs = document.querySelectorAll('.plotly-graph-div');
    divs.forEach(function (gd) {
      if (!window.Plotly || !gd.layout) return;
      if (w < 560) {
        var isHorizontal = Array.isArray(gd.data) && gd.data.some(function (t) {
          return t && t.orientation === 'h';
        });
        var upd = {
          'font.size': 10,
          'title.font.size': 13,
          'margin.l': isHorizontal ? 8 : 36,
          'margin.r': 12,
          'margin.t': 54,
          'margin.b': 64,
          'xaxis.automargin': true,
          'yaxis.automargin': true,
          'xaxis.tickfont.size': 10,
          'yaxis.tickfont.size': 10,
          'legend.font.size': 10
        };
        if (isHorizontal) {
          upd['yaxis.title.text'] = '';
        }
        window.Plotly.relayout(gd, upd).then(function () {
          window.Plotly.Plots.resize(gd);
        });
      } else {
        window.Plotly.Plots.resize(gd);
      }
    });
  }
  window.addEventListener('load', function () { setTimeout(adaptPlotlyMobile, 150); });
  window.addEventListener('resize', function () { setTimeout(adaptPlotlyMobile, 120); });
})();
</script>
"""


def _strip_accents_lower(text: str) -> str:
    norm = unicodedata.normalize("NFKD", str(text).strip().lower())
    return "".join(ch for ch in norm if not unicodedata.combining(ch))


def _parse_month_value(val: Any) -> int | None:
    if pd.isna(val):
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        iv = int(val)
        return iv if 1 <= iv <= 12 and float(val) == float(iv) else None
    raw = _strip_accents_lower(str(val))
    if raw in _MONTH_NAME_TO_NUM:
        return _MONTH_NAME_TO_NUM[raw]
    if raw.isdigit():
        iv = int(raw)
        return iv if 1 <= iv <= 12 else None
    return None


def _parse_year_value(val: Any) -> int | None:
    if pd.isna(val):
        return None
    if isinstance(val, (int, float)) and not isinstance(val, bool):
        iv = int(val)
        return iv if 1900 <= iv <= 2100 and float(val) == float(iv) else None
    raw = str(val).strip().replace(",", "")
    if raw.isdigit():
        iv = int(raw)
        return iv if 1900 <= iv <= 2100 else None
    return None


def _is_month_column(col_name: str, series: pd.Series) -> bool:
    norm_col = _strip_accents_lower(col_name)
    non_null = series.dropna()
    if non_null.empty:
        return False
    if norm_col in _MONTH_COL_NAMES:
        return all(_parse_month_value(v) is not None for v in non_null)
    if pd.api.types.is_object_dtype(series) or pd.api.types.is_string_dtype(series):
        return all(_strip_accents_lower(str(v)) in _MONTH_NAME_TO_NUM for v in non_null)
    return False


def _wrap_axis_label(val: Any, *, width: int = 18) -> Any:
    """Divide etiquetas categóricas largas en varias líneas para que no aplasten barras horizontales."""
    if pd.isna(val) or not isinstance(val, str):
        return val
    clean = " ".join(val.strip().split())
    if len(clean) <= width:
        return clean
    return "<br>".join(textwrap.wrap(clean, width=width))


def _inject_before_body_close(raw_html: str, snippet: str) -> str:
    lower = raw_html.lower()
    idx = lower.rfind("</body>")
    if idx != -1:
        return raw_html[:idx] + snippet + raw_html[idx:]
    return raw_html + snippet


def _validate_and_order_chart_dataframe(
    df: pd.DataFrame,
    *,
    chart_type: str,
    dim_primary: str,
    dim_color: str | None,
) -> tuple[pd.DataFrame, list[Any] | None, str | None, str | None]:
    """Aplica controles básicos de consistencia y orden cronológico ASC sin mutar valores.

    No inventa ni combina columnas: si una serie temporal tiene valores repetidos en el
    eje X dentro de la misma serie, falla de forma explícita para que el agente corrija
    el SQL o la dimensión elegida.
    """
    work_df = df.copy()
    if work_df.empty:
        return (
            work_df,
            None,
            "EmptyDatasetError",
            "El dataset está vacío; no hay registros para graficar.",
        )

    is_series_chart = chart_type in _TIME_SERIES_CHART_TYPES

    if is_series_chart:
        dup_cols = [dim_color, dim_primary] if dim_color else [dim_primary]
        dup_mask = work_df.duplicated(subset=dup_cols, keep=False)
        if dup_mask.any():
            sample_dups = list(
                dict.fromkeys(work_df.loc[dup_mask, dim_primary].astype(str).tolist())
            )[:5]
            return (
                work_df,
                None,
                "InconsistentTimeAxisError",
                (
                    f"Inconsistencia en el eje X de la serie temporal: la columna '{dim_primary}' "
                    f"tiene valores repetidos dentro de la misma serie (ej.: {sample_dups}). "
                    "Esto suele ocurrir al graficar varios años usando solo mes/trimestre o al no "
                    "agregar correctamente en SQL. Revisá la consulta para usar un período único "
                    "(por ej. `TO_CHAR(d.date, 'YYYY-MM') AS periodo` o `d.year`), o usá el año "
                    "como dimensión de color/serie (`dimensions=['monthname', 'year']`)."
                ),
            )

    series = work_df[dim_primary]
    non_null = series.dropna()
    if non_null.empty:
        return work_df, None, None, None

    if _is_month_column(dim_primary, series):
        months = series.map(_parse_month_value)
        if months.notna().all():
            work_df["_sort_m"] = months.astype(int)
            sort_cols = [dim_color, "_sort_m"] if dim_color else ["_sort_m"]
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort")
            cat_order = (
                work_df[[dim_primary, "_sort_m"]]
                .drop_duplicates(subset=[dim_primary])
                .sort_values("_sort_m", ascending=True)[dim_primary]
                .tolist()
            )
            work_df = work_df.drop(columns=["_sort_m"])
            return work_df, cat_order, None, None

    if _strip_accents_lower(dim_primary) in _QUARTER_COL_NAMES:
        q_nums = series.astype(str).str.extract(r"([1-4])")[0]
        if q_nums.notna().all():
            work_df["_sort_q"] = q_nums.astype(int)
            sort_cols = [dim_color, "_sort_q"] if dim_color else ["_sort_q"]
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort")
            cat_order = (
                work_df[[dim_primary, "_sort_q"]]
                .drop_duplicates(subset=[dim_primary])
                .sort_values("_sort_q", ascending=True)[dim_primary]
                .tolist()
            )
            work_df = work_df.drop(columns=["_sort_q"])
            return work_df, cat_order, None, None

    if all(_YYYY_MM_RE.fullmatch(str(v).strip()) for v in non_null):
        parsed_ym = [
            (int(m.group(1)), int(m.group(2)))
            for m in (_YYYY_MM_RE.fullmatch(str(v).strip()) for v in series)
            if m is not None
        ]
        if len(parsed_ym) == len(work_df):
            work_df["_sort_y"] = [p[0] for p in parsed_ym]
            work_df["_sort_m"] = [p[1] for p in parsed_ym]
            sort_cols = (
                [dim_color, "_sort_y", "_sort_m"] if dim_color else ["_sort_y", "_sort_m"]
            )
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort")
            cat_order = (
                work_df[[dim_primary, "_sort_y", "_sort_m"]]
                .drop_duplicates(subset=[dim_primary])
                .sort_values(["_sort_y", "_sort_m"], ascending=True)[dim_primary]
                .tolist()
            )
            work_df = work_df.drop(columns=["_sort_y", "_sort_m"])
            return work_df, cat_order, None, None

    if all(_YYYY_Q_RE.fullmatch(str(v).strip()) for v in non_null):
        parsed_yq = [
            (int(m.group(1)), int(m.group(2)))
            for m in (_YYYY_Q_RE.fullmatch(str(v).strip()) for v in series)
            if m is not None
        ]
        if len(parsed_yq) == len(work_df):
            work_df["_sort_y"] = [p[0] for p in parsed_yq]
            work_df["_sort_q"] = [p[1] for p in parsed_yq]
            sort_cols = (
                [dim_color, "_sort_y", "_sort_q"] if dim_color else ["_sort_y", "_sort_q"]
            )
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort")
            cat_order = (
                work_df[[dim_primary, "_sort_y", "_sort_q"]]
                .drop_duplicates(subset=[dim_primary])
                .sort_values(["_sort_y", "_sort_q"], ascending=True)[dim_primary]
                .tolist()
            )
            work_df = work_df.drop(columns=["_sort_y", "_sort_q"])
            return work_df, cat_order, None, None

    if pd.api.types.is_datetime64_any_dtype(series) or all(
        _ISO_DATE_RE.fullmatch(str(v).strip()) for v in non_null
    ):
        dt_series = pd.to_datetime(series, errors="coerce")
        if dt_series.notna().all():
            work_df["_sort_dt"] = dt_series
            sort_cols = [dim_color, "_sort_dt"] if dim_color else ["_sort_dt"]
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort").drop(
                columns=["_sort_dt"]
            )
            return work_df, None, None, None

    if _strip_accents_lower(dim_primary) in _YEAR_COL_NAMES:
        years = series.map(_parse_year_value)
        if years.notna().all():
            work_df["_sort_y"] = years.astype(int)
            sort_cols = [dim_color, "_sort_y"] if dim_color else ["_sort_y"]
            work_df = work_df.sort_values(sort_cols, ascending=True, kind="mergesort")
            cat_order = (
                work_df[[dim_primary, "_sort_y"]]
                .drop_duplicates(subset=[dim_primary])
                .sort_values("_sort_y", ascending=True)[dim_primary]
                .tolist()
            )
            work_df = work_df.drop(columns=["_sort_y"])
            return work_df, cat_order, None, None

    return work_df, None, None, None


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


def resolve_report_logo_path() -> Path | None:
    """Localiza el logo corporativo en `northwind-dw-reporting/assets/` o carpetas alternativas."""
    configured = getattr(settings, "report_logo_path", None)
    candidates: list[Path] = []

    if configured:
        cfg_path = Path(configured)
        if cfg_path.is_file():
            return cfg_path
        if cfg_path.is_dir():
            candidates.append(cfg_path)
        elif cfg_path.parent.is_dir():
            for ext in _IMAGE_EXTENSIONS:
                alt = cfg_path.with_suffix(ext)
                if alt.is_file():
                    return alt
            candidates.append(cfg_path.parent)

    candidates.extend(
        [
            DEFAULT_REPORT_ASSETS_DIR,
            REPO_ROOT / "src" / "ui" / "assets",
            REPO_ROOT / "assets",
        ]
    )

    for folder in candidates:
        if not folder.exists() or not folder.is_dir():
            continue
        for ext in _IMAGE_EXTENSIONS:
            exact = folder / f"northwind-logo{ext}"
            if exact.is_file():
                return exact
        for file_path in sorted(folder.iterdir()):
            if (
                file_path.is_file()
                and file_path.suffix.lower() in _IMAGE_EXTENSIONS
                and any(tag in file_path.stem.lower() for tag in ("logo", "northwind"))
            ):
                return file_path
    return None


def _get_report_logo_data_uri() -> str | None:
    """Codifica el logo corporativo como Data URI base64 si existe en disco."""
    logo_path = resolve_report_logo_path()
    if logo_path is None:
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


def _wrap_chart_title(title: str | None, *, width: int = 46) -> tuple[str | None, int]:
    """Divide títulos largos en varias líneas para evitar cortes en escritorio y móvil."""
    if not title or not title.strip():
        return None, 0
    lines = textwrap.wrap(title.strip(), width=width)
    return "<br>".join(lines), len(lines)


def create_plotly_chart_tool(
    args: CreateChartSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Genera un gráfico interactivo HTML con Plotly responsive para desktop y celular."""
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

    color_palette = list(HIGH_CONTRAST_POOL)
    if len(color_palette) > 4:
        tail = color_palette[4:]
        random.shuffle(tail)
        color_palette = color_palette[:4] + tail

    dim_primary = params.dimensions[0]
    dim_color = params.filter_column or (
        params.dimensions[1] if len(params.dimensions) > 1 else None
    )
    metric_primary = params.metrics[0]
    metric_list = params.metrics
    hover_dict = {col: True for col in (params.hover_columns or [])}

    work_df, x_category_order, err_type, err_msg = _validate_and_order_chart_dataframe(
        df,
        chart_type=params.chart_type,
        dim_primary=dim_primary,
        dim_color=dim_color,
    )
    if err_msg:
        return ToolResult(
            ok=False,
            content=err_msg,
            metadata={
                "error_type": err_type or "ChartValidationError",
                "name": "create_plotly_chart_tool",
            },
        )

    is_horizontal = params.chart_type in {"horizontal bar", "horizontal stacker bar"}
    is_pie = params.chart_type == "pie chart"

    # En barras horizontales, envolver etiquetas largas para no aplastar el área gráfica en móvil
    if is_horizontal and (
        pd.api.types.is_object_dtype(work_df[dim_primary])
        or pd.api.types.is_string_dtype(work_df[dim_primary])
    ):
        work_df[dim_primary] = work_df[dim_primary].map(_wrap_axis_label)

    try:
        if params.chart_type == "lineas":
            fig = px.line(
                work_df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                markers=True,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "multilineas":
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.line(
                work_df,
                x=dim_primary,
                y=y_param,
                color=dim_color if not (len(metric_list) > 1 and not dim_color) else None,
                markers=True,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "pie chart":
            fig = px.pie(
                work_df,
                names=dim_primary,
                values=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )
            fig.update_traces(
                textposition="inside",
                textinfo="percent+label",
                hovertemplate="<b>%{label}</b><br>Valor: %{value:,.2f}<br>Participación: %{percent}<extra></extra>",
            )

        elif params.chart_type == "column bar":
            fig = px.bar(
                work_df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "column stacker bar":
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.bar(
                work_df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                barmode="stack",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "horizontal bar":
            fig = px.bar(
                work_df,
                x=metric_primary,
                y=dim_primary,
                color=dim_color,
                orientation="h",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "horizontal stacker bar":
            x_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.bar(
                work_df,
                x=x_param,
                y=dim_primary,
                color=dim_color,
                orientation="h",
                barmode="stack",
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        elif params.chart_type == "area char":
            fig = px.area(
                work_df,
                x=dim_primary,
                y=metric_primary,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        else:  # multiareachart
            y_param = metric_list if (len(metric_list) > 1 and not dim_color) else metric_primary
            fig = px.area(
                work_df,
                x=dim_primary,
                y=y_param,
                color=dim_color,
                color_discrete_sequence=color_palette,
                hover_data=hover_dict or None,
            )

        wrapped_title, title_lines = _wrap_chart_title(params.title)
        updatemenus: list[dict[str, Any]] = []

        if params.filter_column and len(fig.data) > 1:
            base_title = wrapped_title or ""
            buttons = [
                {
                    "label": "Todos",
                    "method": "update",
                    "args": [
                        {"visible": [True] * len(fig.data)},
                        {
                            "title.text": (
                                f"<b>{base_title}</b> (Todos)" if base_title else "<b>Todos</b>"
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
                                "title.text": (
                                    f"<b>{base_title}</b> · {trace.name}"
                                    if base_title
                                    else f"<b>{trace.name}</b>"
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
                    "y": 1.13,
                    "yanchor": "top",
                    "bgcolor": "#ffffff",
                    "bordercolor": "#cbd5e1",
                    "font": {"size": 12, "color": "#0f172a"},
                    "pad": {"r": 8, "t": 4, "b": 4},
                    "buttons": buttons,
                }
            )

        if not is_pie:
            for trace in fig.data:
                series_prefix = f"<i>{trace.name}</i><br>" if trace.name else ""
                if "orientation" in trace and trace.orientation == "h":
                    trace.hovertemplate = (
                        f"{series_prefix}<b>%{{y}}</b><br>"
                        + f"{params.x_label or metric_primary}: "
                        + "<b>%{x:,.2f}</b><extra></extra>"
                    )
                else:
                    trace.hovertemplate = (
                        f"{series_prefix}<b>%{{x}}</b><br>"
                        + f"{params.y_label or metric_primary}: "
                        + "<b>%{y:,.2f}</b><extra></extra>"
                    )

        has_legend = is_pie or len(fig.data) > 1
        extra_title_px = max(0, title_lines - 1) * 24

        top_margin = (122 if updatemenus else 76) + extra_title_px
        if is_pie:
            bottom_margin = 96
            legend_y = -0.08
        elif has_legend:
            bottom_margin = 122
            legend_y = -0.26
        else:
            bottom_margin = 68
            legend_y = -0.18

        title_layout = (
            {
                "text": f"<b>{wrapped_title}</b>",
                "x": 0.02,
                "xanchor": "left",
                "y": 0.97,
                "yanchor": "top",
                "yref": "container",
                "font": {"size": 16, "color": "#0f172a", "family": "Inter, Segoe UI, Arial, sans-serif"},
            }
            if wrapped_title
            else None
        )

        # Altura adaptada si hay muchas barras horizontales
        if is_horizontal:
            n_cats = max(1, int(work_df[dim_primary].nunique()))
            chart_height = max(430, min(680, n_cats * 42 + 120))
        else:
            chart_height = 460 if not has_legend else 500

        fig.update_layout(
            template="plotly_white",
            autosize=True,
            height=chart_height,
            title=title_layout,
            font={"family": "Inter, Segoe UI, Arial, sans-serif", "color": "#1e293b", "size": 12},
            hovermode="closest",
            hoverlabel={
                "bgcolor": "rgba(255, 255, 255, 0.96)",
                "font_size": 13,
                "font_color": "#0f172a",
                "font_family": "Inter, Segoe UI, Arial, sans-serif",
                "bordercolor": "#cbd5e1",
            },
            margin={"l": 44, "r": 24, "t": top_margin, "b": bottom_margin},
            updatemenus=updatemenus if updatemenus else None,
            showlegend=has_legend,
            legend={
                "orientation": "h",
                "yanchor": "top",
                "y": legend_y,
                "xanchor": "center",
                "x": 0.5,
                "title_text": "",
                "font": {"size": 12, "color": "#334155"},
                "itemsizing": "constant",
            },
        )

        if not is_pie:
            if is_horizontal:
                x_title = params.x_label or metric_primary
                y_title = params.y_label or dim_primary
                fig.update_xaxes(title_text=x_title, automargin=True, gridcolor="#e2e8f0", zerolinecolor="#cbd5e1")
                fig.update_yaxes(title_text=y_title, automargin=True, showgrid=False, linecolor="#cbd5e1")
            else:
                x_title = params.x_label or dim_primary
                y_title = params.y_label or metric_primary
                xaxis_kwargs: dict[str, Any] = {
                    "title_text": x_title,
                    "automargin": True,
                    "showgrid": False,
                    "linecolor": "#cbd5e1",
                }
                if x_category_order is not None:
                    xaxis_kwargs["type"] = "category"
                    xaxis_kwargs["categoryorder"] = "array"
                    xaxis_kwargs["categoryarray"] = x_category_order
                fig.update_xaxes(**xaxis_kwargs)
                fig.update_yaxes(title_text=y_title, automargin=True, gridcolor="#e2e8f0", zerolinecolor="#cbd5e1")

        charts_dir = _get_charts_dir()
        chart_id = f"chart_{uuid.uuid4().hex[:8]}"
        html_path = charts_dir / f"{chart_id}.html"
        fig.write_html(
            str(html_path),
            include_plotlyjs="cdn",
            config={"responsive": True, "displaylogo": False, "displayModeBar": "hover"},
        )
        # Incorporar bloque responsive para que el HTML standalone también se vea perfecto en móvil
        enriched_html = _inject_before_body_close(
            html_path.read_text(encoding="utf-8"),
            _CHART_RESPONSIVE_BLOCK,
        )
        html_path.write_text(enriched_html, encoding="utf-8")

        response_payload = {
            "status": "success",
            "chart_id": chart_id,
            "chart_type": params.chart_type,
            "artifact_path": str(html_path),
            "filter_applied": bool(params.filter_column),
            "message": (
                f"Gráfico generado exitosamente en '{html_path}' "
                "con diseño responsive para escritorio y móvil."
            ),
        }

        return ToolResult(
            ok=True,
            content=json.dumps(response_payload, ensure_ascii=False),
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


def _should_skip_thousands_sep(col_name: str) -> bool:
    norm = _strip_accents_lower(col_name)
    return norm in _NO_THOUSANDS_SEP_COLS or norm.endswith(("id", "key", "code", "year"))


def _df_to_html_table(df: pd.DataFrame) -> str:
    """Formatea un DataFrame como tabla HTML limpia, evitando comas en años e IDs."""
    col_names = [str(col) for col in df.columns]
    skip_sep_flags = [_should_skip_thousands_sep(c) for c in col_names]
    headers_html = "".join(f"<th>{html.escape(c)}</th>" for c in col_names)
    rows_html: list[str] = []

    for row in df.itertuples(index=False, name=None):
        cells_html: list[str] = []
        for val, skip_sep in zip(row, skip_sep_flags):
            if pd.isna(val):
                cells_html.append("<td></td>")
            elif isinstance(val, (int, float)) and not isinstance(val, bool):
                if skip_sep and float(val).is_integer():
                    formatted = str(int(val))
                elif isinstance(val, float):
                    formatted = f"{val:,.2f}"
                else:
                    formatted = f"{val:,}"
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
    """Compila un reporte ejecutivo autocontenido en HTML responsive con encabezado informativo y logo."""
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
    now_dt = datetime.now()
    generated_at = now_dt.strftime("%d/%m/%Y · %H:%M")
    short_id = uuid.uuid4().hex[:8]
    report_id = f"report_{short_id}"

    num_charts = sum(1 for b in params.blocks if b.type == "grafico")
    num_tables = sum(1 for b in params.blocks if b.type == "tabla")
    author_label = html.escape(str(getattr(context, "user_id", "") or "Analista Northwind"))
    session_label = html.escape(str(getattr(context, "session_id", "") or "N/D"))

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
                heading_text = block.heading.strip() if block.heading else "Conclusión Ejecutiva"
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
            f'<div class="logo-box"><img src="{logo_data_uri}" alt="Northwind Logo" class="header-logo" /></div>'
            if logo_data_uri
            else ""
        )

        composition_parts = [f"{len(params.blocks)} secciones"]
        if num_charts:
            composition_parts.append(f"{num_charts} {'gráfico' if num_charts == 1 else 'gráficos'}")
        if num_tables:
            composition_parts.append(f"{num_tables} {'tabla' if num_tables == 1 else 'tablas'}")
        composition_text = " · ".join(composition_parts)

        full_html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{safe_title}</title>
  <style>
    :root {{
      --bg: #f4f4f5;
      --surface: #ffffff;
      --text: #18181b;
      --muted: #52525b;
      --border: #e4e4e7;
      --dark: #09090b;
      --accent: #ea580c;
      --accent-soft: #fff7ed;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 28px 16px;
      font-family: "Inter", -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
      background-color: var(--bg);
      color: var(--text);
      line-height: 1.65;
    }}
    .container {{
      max-width: 1040px;
      margin: 0 auto;
      background: var(--surface);
      border-radius: 14px;
      box-shadow: 0 10px 30px rgba(9, 9, 11, 0.08);
      border: 1px solid var(--border);
      overflow: hidden;
    }}
    .brand-bar {{
      height: 6px;
      background: linear-gradient(90deg, var(--dark) 0%, #3f3f46 55%, var(--accent) 100%);
    }}
    .report-header {{
      padding: 32px 44px 24px 44px;
      background: linear-gradient(180deg, #fafafa 0%, #ffffff 100%);
      border-bottom: 1px solid var(--border);
    }}
    .header-top {{
      display: flex;
      justify-content: space-between;
      align-items: center;
      gap: 24px;
    }}
    .header-text {{ flex: 1; min-width: 0; }}
    .eyebrow {{
      display: inline-block;
      font-size: 0.72rem;
      font-weight: 700;
      letter-spacing: 0.09em;
      text-transform: uppercase;
      color: var(--accent);
      background: var(--accent-soft);
      border: 1px solid #fed7aa;
      padding: 4px 10px;
      border-radius: 999px;
      margin-bottom: 10px;
    }}
    h1 {{
      margin: 0 0 6px 0;
      font-size: 1.85rem;
      line-height: 1.25;
      color: var(--dark);
      letter-spacing: -0.02em;
    }}
    .subtitle {{
      margin: 0;
      font-size: 0.94rem;
      color: var(--muted);
    }}
    .logo-box {{
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: 12px;
      padding: 10px 14px;
      box-shadow: 0 2px 8px rgba(9, 9, 11, 0.05);
      flex-shrink: 0;
    }}
    .header-logo {{
      max-height: 76px;
      max-width: 150px;
      width: auto;
      display: block;
      object-fit: contain;
    }}
    .meta-grid {{
      display: grid;
      grid-template-columns: repeat(4, minmax(0, 1fr));
      gap: 12px;
      margin-top: 22px;
      padding-top: 18px;
      border-top: 1px dashed var(--border);
    }}
    .meta-card {{
      background: #ffffff;
      border: 1px solid var(--border);
      border-radius: 8px;
      padding: 10px 12px;
    }}
    .meta-label {{
      display: block;
      font-size: 0.72rem;
      text-transform: uppercase;
      letter-spacing: 0.05em;
      color: var(--muted);
      font-weight: 600;
      margin-bottom: 3px;
    }}
    .meta-value {{
      display: block;
      font-size: 0.88rem;
      font-weight: 600;
      color: var(--text);
      word-break: break-word;
    }}
    .report-body {{
      padding: 32px 44px 20px 44px;
    }}
    .report-block {{ margin-bottom: 34px; }}
    h2 {{
      font-size: 1.22rem;
      margin: 0 0 14px 0;
      color: var(--dark);
      border-left: 4px solid var(--accent);
      padding-left: 12px;
      letter-spacing: -0.01em;
    }}
    p {{ margin: 0 0 12px 0; color: #27272a; }}
    .chart-card {{
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px;
      background: #ffffff;
      overflow-x: auto;
      box-shadow: 0 2px 8px rgba(9, 9, 11, 0.03);
    }}
    .chart-description {{
      margin-top: 10px;
      padding: 12px 16px;
      background: #fafafa;
      border-radius: 8px;
      border: 1px solid var(--border);
      font-size: 0.93rem;
      color: #3f3f46;
    }}
    .chart-description p:last-child {{ margin-bottom: 0; }}
    .conclusion-box {{
      margin: 0;
      padding: 18px 22px;
      background: var(--accent-soft);
      border: 1px solid #fed7aa;
      border-left: 5px solid var(--accent);
      border-radius: 10px;
      color: #7c2d12;
    }}
    .conclusion-box p:last-child {{ margin-bottom: 0; }}
    .table-wrapper {{
      overflow-x: auto;
      border: 1px solid var(--border);
      border-radius: 10px;
    }}
    table {{
      width: 100%;
      border-collapse: collapse;
      font-size: 0.91rem;
    }}
    th, td {{
      padding: 11px 14px;
      text-align: left;
      border-bottom: 1px solid var(--border);
    }}
    th {{
      background: #f4f4f5;
      font-weight: 600;
      color: var(--dark);
      white-space: nowrap;
    }}
    tr:nth-child(even) td {{ background: #fafafa; }}
    tr:hover td {{ background: #fff7ed; }}
    td.num {{
      text-align: right;
      font-variant-numeric: tabular-nums;
      white-space: nowrap;
    }}
    .muted {{
      color: var(--muted);
      font-size: 0.85rem;
      margin-top: 8px;
    }}
    .report-footer {{
      padding: 16px 44px;
      background: #fafafa;
      border-top: 1px solid var(--border);
      display: flex;
      justify-content: space-between;
      flex-wrap: wrap;
      gap: 8px;
      font-size: 0.8rem;
      color: var(--muted);
    }}
    @media (max-width: 768px) {{
      body {{ padding: 10px 6px; }}
      .report-header, .report-body, .report-footer {{ padding-left: 14px; padding-right: 14px; }}
      .header-top {{ flex-direction: column-reverse; align-items: flex-start; gap: 12px; }}
      .meta-grid {{ grid-template-columns: repeat(2, minmax(0, 1fr)); }}
      .chart-card {{ padding: 6px; }}
      .modebar-container, .modebar {{ display: none !important; }}
      h1 {{ font-size: 1.4rem; }}
    }}
    @media (max-width: 480px) {{
      .meta-grid {{ grid-template-columns: 1fr; }}
      h1 {{ font-size: 1.25rem; }}
    }}
    @media print {{
      body {{ background: #ffffff; padding: 0; }}
      .container {{ box-shadow: none; border: none; }}
    }}
  </style>
</head>
<body>
  <main class="container">
    <div class="brand-bar"></div>
    <header class="report-header">
      <div class="header-top">
        <div class="header-text">
          <span class="eyebrow">Northwind Analytics · Informe Ejecutivo</span>
          <h1>{safe_title}</h1>
          <p class="subtitle">Análisis automatizado basado en datos verificados del Data Warehouse Northwind.</p>
        </div>
        {logo_html}
      </div>
      <div class="meta-grid">
        <div class="meta-card">
          <span class="meta-label">Fecha de emisión</span>
          <span class="meta-value">{generated_at}</span>
        </div>
        <div class="meta-card">
          <span class="meta-label">Fuente de datos</span>
          <span class="meta-value">Northwind DW (PostgreSQL)</span>
        </div>
        <div class="meta-card">
          <span class="meta-label">Composición</span>
          <span class="meta-value">{composition_text}</span>
        </div>
        <div class="meta-card">
          <span class="meta-label">Emitido para / Ref.</span>
          <span class="meta-value">{author_label} · {report_id}</span>
        </div>
      </div>
    </header>
    <div class="report-body">
      {body_content}
    </div>
    <footer class="report-footer">
      <span>Northwind Analyst Agent · Documento generado automáticamente</span>
      <span>Sesión: {session_label} · ID: {report_id}</span>
    </footer>
  </main>
</body>
</html>
"""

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