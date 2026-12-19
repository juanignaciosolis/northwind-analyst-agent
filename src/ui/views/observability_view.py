from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
import time as pytime
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.ui.api_client import ApiClientError, NorthwindApiClient

CATEGORY_STYLE: dict[str, tuple[str, str, str]] = {
    "llm": ("🧠", "IA", "#a78bfa"),
    "skill": ("📘", "Skill", "#38bdf8"),
    "sql": ("🗄️", "SQL", "#2dd4bf"),
    "artifact": ("📊", "Entregable", "#fb923c"),
    "hitl": ("🛡️", "HITL", "#facc15"),
    "memory": ("🧩", "Memoria", "#60a5fa"),
    "guardrail": ("🚧", "Seguridad", "#f97316"),
    "final": ("✅", "Final", "#4ade80"),
    "internal": ("⚙️", "Interno", "#71717a"),
    "error": ("❌", "Error", "#f87171"),
}

INTERNAL_SPAN_TYPES: set[str] = {"agent_run", "step", "context"}

STOP_REASON_LABELS: dict[str, str] = {
    "final_answer": "Completada",
    "waiting_for_approval": "Esperando HITL",
    "max_steps": "Límite de pasos",
    "timeout": "Tiempo agotado",
    "budget": "Límite de tools",
    "unrecoverable_error": "Error",
}

PERIOD_PRESETS: list[str] = [
    "Todo el historial",
    "Últimos 7 días",
    "Últimos 30 días",
    "Últimos 90 días",
    "Rango personalizado",
]


def _fmt_ms(val: float | None) -> str:
    if val is None:
        return "N/D"
    if val >= 1000:
        return f"{val / 1000.0:.2f} s"
    return f"{val:.0f} ms"


def _fmt_usd(val: float | None) -> str:
    if val is None:
        return "N/D"
    return f"${val:.6f}"


def _fmt_pct(val: float | None) -> str:
    if val is None:
        return "N/D"
    return f"{val * 100.0:.1f}%"


def _fmt_stop(reason: str | None) -> str:
    if not reason:
        return "En curso"
    return STOP_REASON_LABELS.get(reason, reason)


def _fmt_check(val: bool | None, *, applicable: bool = True) -> str:
    if not applicable or val is None:
        return "➖ N/A"
    return "✅ OK" if val else "❌ FAIL"


def _fmt_delta_ms(current: float | None, avg: float | None) -> str | None:
    if current is None or avg is None:
        return None
    diff = current - avg
    sign = "+" if diff >= 0 else "-"
    return f"{sign}{_fmt_ms(abs(diff))} vs prom."


def _fmt_delta_usd(current: float | None, avg: float | None) -> str | None:
    if current is None or avg is None:
        return None
    diff = current - avg
    sign = "+" if diff >= 0 else "-"
    return f"{sign}${abs(diff):.6f} vs prom."


def _extract_selected_rows(event: Any) -> list[int]:
    """Extrae de forma robusta los índices seleccionados de `st.dataframe`."""
    if event is None:
        return []
    selection = (
        event.get("selection")
        if isinstance(event, dict)
        else getattr(event, "selection", None)
    )
    if selection is None:
        return []
    rows = (
        selection.get("rows")
        if isinstance(selection, dict)
        else getattr(selection, "rows", None)
    )
    if not rows:
        return []
    return [int(r) for r in rows]


def _extract_selected_span_id(gantt_event: Any) -> str | None:
    """Extrae el `span_id` al hacer clic en una barra del Gantt Plotly."""
    if gantt_event is None:
        return None
    selection = (
        gantt_event.get("selection")
        if isinstance(gantt_event, dict)
        else getattr(gantt_event, "selection", None)
    )
    if selection is None:
        return None
    points = (
        selection.get("points")
        if isinstance(selection, dict)
        else getattr(selection, "points", None)
    )
    if not points:
        return None
    first_pt = points[0]
    cdata = (
        first_pt.get("customdata")
        if isinstance(first_pt, dict)
        else getattr(first_pt, "customdata", None)
    )
    if isinstance(cdata, list) and cdata:
        return str(cdata[0])
    if isinstance(cdata, str) and cdata:
        return cdata
    return None


def _fetch_all_traces(
    client: NorthwindApiClient,
    *,
    filters_payload: dict[str, Any],
    search: str | None = None,
    batch_size: int = 200,
    max_items: int = 5000,
) -> tuple[int, list[dict[str, Any]]]:
    """Recupera todas las trazas que cumplen los filtros en lotes consecutivos sin recortar el historial."""
    all_items: list[dict[str, Any]] = []
    offset = 0
    total = 0

    while offset < max_items:
        resp = client.obs_traces(
            **filters_payload,
            search=search,
            limit=batch_size,
            offset=offset,
        )
        total = int(resp.get("total") or 0)
        batch = list(resp.get("items") or [])
        all_items.extend(batch)
        if not batch or len(all_items) >= total:
            break
        offset += len(batch)

    return total, all_items


def _delete_all_traces(client: NorthwindApiClient) -> dict[str, Any]:
    """Invoca el borrado total de trazas usando el método del cliente o fallback HTTP directo."""
    if hasattr(client, "obs_delete_all_traces"):
        return client.obs_delete_all_traces()
    return client._request("DELETE", "/observability/traces")


def _delete_all_evals(client: NorthwindApiClient) -> dict[str, Any]:
    """Invoca el borrado total de evaluaciones usando el método del cliente o fallback HTTP directo."""
    if hasattr(client, "obs_delete_all_evals"):
        return client.obs_delete_all_evals()
    return client._request("DELETE", "/observability/evals")


def _describe_span(span: dict[str, Any]) -> dict[str, Any]:
    """Traduce un span técnico a una categoría, ícono y descripción clara."""
    raw_name = str(span.get("name") or "")
    span_type = str(span.get("span_type") or "")
    status = str(span.get("status") or "ok")
    attrs = span.get("attributes") or {}
    args = attrs.get("arguments") if isinstance(attrs.get("arguments"), dict) else {}

    category = "internal"
    title = raw_name

    if span_type == "llm_generation" or raw_name == "llm.decide":
        category = "llm"
        step = attrs.get("step")
        action = attrs.get("action")
        chosen_tool = attrs.get("tool_name")
        step_txt = f"Paso {step} · " if step else ""
        if action == "tool" and chosen_tool:
            friendly_target = {
                "load_skill_instructions_tool": "cargar Skill",
                "load_skill_reference_tool": "leer Referencia",
                "execute_query_tool": "ejecutar SQL",
                "summarize_dataframe_tool": "resumir datos",
                "create_plotly_chart_tool": "crear Gráfico",
                "export_excel_tool": "exportar Excel",
                "generate_html_report_tool": "crear Reporte HTML",
                "recall_memory_tool": "consultar Memoria",
                "save_memory_tool": "guardar Memoria",
                "supersede_memory_tool": "actualizar Memoria",
            }.get(chosen_tool, chosen_tool)
            title = f"{step_txt}Razonamiento IA → {friendly_target}"
        else:
            title = f"{step_txt}Razonamiento IA → Respuesta final"

    elif raw_name.endswith("load_skill_instructions_tool"):
        category = "skill"
        skill_name = args.get("skill_name") or attrs.get("skill") or ""
        title = f"Skill cargada: {skill_name}" if skill_name else "Carga de Skill"

    elif raw_name.endswith("load_skill_reference_tool"):
        category = "skill"
        ref_path = str(args.get("relative_path") or attrs.get("resource") or "")
        short_ref = ref_path.split("/")[-1] if ref_path else "recurso"
        title = f"Referencia leída: {short_ref}"

    elif span_type == "sql_query" or raw_name.endswith("execute_query_tool"):
        category = "sql"
        rows = attrs.get("total_rows_fetched")
        is_hitl_exec = raw_name.startswith("hitl.execute.")
        prefix = "Consulta SQL (aprobada HITL)" if is_hitl_exec else "Consulta SQL en Northwind DW"
        title = f"{prefix} · {rows:,} filas" if rows is not None else prefix
        if attrs.get("hitl_required"):
            title = "Consulta SQL detenida por política HITL"
            category = "hitl"

    elif raw_name.endswith("summarize_dataframe_tool"):
        category = "sql"
        title = "Resumen de dataset en memoria"

    elif raw_name.endswith("create_plotly_chart_tool"):
        category = "artifact"
        chart_title = args.get("title") or attrs.get("title") or "Gráfico Plotly"
        title = f"Gráfico generado: {chart_title}"

    elif raw_name.endswith("export_excel_tool"):
        category = "artifact"
        fname = args.get("file_name") or attrs.get("title") or "Planilla"
        rows = attrs.get("rows_exported")
        title = f"Excel exportado: {fname}" + (f" ({rows:,} filas)" if rows is not None else "")

    elif raw_name.endswith("generate_html_report_tool"):
        category = "artifact"
        rep_title = args.get("title") or attrs.get("title") or "Reporte Ejecutivo"
        title = f"Reporte HTML generado: {rep_title}"

    elif span_type == "memory" or "memory_tool" in raw_name:
        category = "memory"
        if "recall" in raw_name:
            title = "Consulta a Memoria persistente"
        elif "save" in raw_name:
            title = f"Guardado en Memoria: {args.get('key', '')}"
        else:
            title = f"Actualización de Memoria: {args.get('key', '')}"

    elif span_type == "hitl" or raw_name.startswith("hitl."):
        category = "hitl"
        if "prepare" in raw_name:
            title = "HITL: Propuesta enviada a revisión humana"
        elif "resume" in raw_name:
            title = "HITL: Reanudación tras decisión humana"
        elif "policy" in raw_name:
            title = "HITL: Revalidación en Policy Gate"
        else:
            title = f"HITL: {raw_name}"

    elif span_type == "guardrail" or raw_name.startswith("guardrail."):
        category = "guardrail"
        title = "Control de seguridad: bloqueo de fuga SQL"

    elif span_type == "final_answer" or raw_name == "agent.final_answer":
        category = "final"
        title = "Respuesta final entregada al usuario"

    elif span_type == "step":
        category = "internal"
        title = f"Iteración {attrs.get('step', raw_name)}"

    elif span_type == "context":
        category = "internal"
        pct = attrs.get("utilization_pct")
        title = f"Armado de contexto ({pct:.0f}%)" if pct is not None else "Armado de contexto"

    elif span_type == "agent_run":
        category = "internal"
        title = "Ejecución completa del agente"

    else:
        category = "sql"
        title = raw_name

    icon, cat_label, base_color = CATEGORY_STYLE.get(category, ("🔹", category, "#a1a1aa"))
    effective_cat = "error" if status != "ok" else category
    color = CATEGORY_STYLE["error"][2] if status != "ok" else base_color

    return {
        "category": category,
        "effective_category": effective_cat,
        "category_label": cat_label,
        "icon": icon,
        "title": title,
        "color": color,
        "is_internal": span_type in INTERNAL_SPAN_TYPES,
    }


def _build_friendly_gantt(enriched_spans: list[dict[str, Any]]) -> go.Figure:
    """Construye un Gantt interactivo sobre fondo negro/grafito con barras clickeables."""
    fig = go.Figure()
    if not enriched_spans:
        fig.update_layout(
            template="plotly_dark",
            height=220,
            paper_bgcolor="rgba(0,0,0,0)",
            plot_bgcolor="#111114",
            annotations=[
                {
                    "text": "No hay pasos que coincidan con los filtros seleccionados",
                    "showarrow": False,
                    "font": {"size": 14, "color": "#e4e4e7"},
                }
            ],
        )
        return fig

    ordered_labels: list[str] = []
    by_category: dict[str, list[tuple[str, dict[str, Any]]]] = {}

    for idx, item in enumerate(enriched_spans, start=1):
        meta = item["_ui"]
        sp = item["span"]
        short_title = meta["title"][:50] + ("…" if len(meta["title"]) > 50 else "")
        y_label = f"{idx}. {meta['icon']} {short_title}"
        ordered_labels.append(y_label)
        cat_key = meta["effective_category"]
        by_category.setdefault(cat_key, []).append((y_label, item))

    max_end = max(
        float(it["span"].get("end_offset_ms") or 0.0) for it in enriched_spans
    ) or 100.0
    min_bar_w = max(max_end * 0.012, 4.0)

    for cat_key, entries in by_category.items():
        _, cat_label, color = CATEGORY_STYLE.get(cat_key, ("🔹", cat_key, "#a1a1aa"))
        ys, bases, widths, texts, hovers, custom_ids = [], [], [], [], [], []

        for y_label, item in entries:
            sp = item["span"]
            meta = item["_ui"]
            start_ms = float(sp.get("start_offset_ms") or 0.0)
            dur_ms = float(sp.get("duration_ms") or 0.0)
            end_ms = float(sp.get("end_offset_ms") or (start_ms + dur_ms))

            tok_line = (
                f"<br>Tokens: {sp.get('input_tokens') or 0:,} entrada / {sp.get('output_tokens') or 0:,} salida"
                if sp.get("total_tokens") is not None
                else ""
            )
            cost_line = (
                f"<br>Costo: {_fmt_usd(sp.get('cost_usd'))}"
                if sp.get("cost_usd") is not None
                else ""
            )
            err_line = f"<br><b>Error:</b> {sp['error_message']}" if sp.get("error_message") else ""

            ys.append(y_label)
            bases.append(start_ms)
            widths.append(max(dur_ms, min_bar_w))
            texts.append(_fmt_ms(dur_ms))
            custom_ids.append(sp["span_id"])
            hovers.append(
                f"<b>{meta['icon']} {meta['title']}</b><br>"
                f"Tipo: {meta['category_label']}<br>"
                f"Ventana: {_fmt_ms(start_ms)} → {_fmt_ms(end_ms)}<br>"
                f"Duración: <b>{_fmt_ms(dur_ms)}</b>"
                f"{tok_line}{cost_line}{err_line}<br>"
                "<i>Hacé clic en esta barra para abrir su detalle abajo</i>"
            )

        fig.add_trace(
            go.Bar(
                name=cat_label,
                y=ys,
                x=widths,
                base=bases,
                orientation="h",
                marker={"color": color, "line": {"color": "#09090b", "width": 1}},
                text=texts,
                textposition="outside",
                textfont={"color": "#e4e4e7", "size": 11},
                hovertext=hovers,
                hoverinfo="text",
                customdata=custom_ids,
            )
        )

    chart_height = max(320, min(860, 44 * len(enriched_spans) + 120))
    fig.update_layout(
        template="plotly_dark",
        barmode="overlay",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="#111114",
        font={"color": "#e4e4e7", "family": "Inter, Segoe UI, sans-serif"},
        height=chart_height,
        margin={"l": 16, "r": 64, "t": 18, "b": 88},
        xaxis={
            "title": "Línea de tiempo (ms)",
            "gridcolor": "#27272a",
            "zerolinecolor": "#3f3f46",
            "tickfont": {"color": "#a1a1aa"},
        },
        yaxis={
            "categoryorder": "array",
            "categoryarray": list(reversed(ordered_labels)),
            "tickfont": {"size": 12, "color": "#f4f4f5"},
        },
        legend={
            "orientation": "h",
            "yanchor": "top",
            "y": -0.18,
            "xanchor": "center",
            "x": 0.5,
            "title_text": "",
            "font": {"size": 12, "color": "#e4e4e7"},
        },
    )
    return fig


def _render_step_body(span: dict[str, Any], meta: dict[str, Any]) -> None:
    """Muestra el detalle de un paso con métricas cortas y legibles."""
    attrs = span.get("attributes") or {}
    args = attrs.get("arguments") if isinstance(attrs.get("arguments"), dict) else {}

    m1, m2, m3, m4 = st.columns(4)
    m1.metric("Tipo", meta["category_label"])
    m2.metric("Duración", _fmt_ms(span.get("duration_ms")))
    m3.metric("Inicio", _fmt_ms(span.get("start_offset_ms")))
    m4.metric("Estado", "OK" if span.get("status") == "ok" else "Error")

    if span.get("error_message"):
        st.error(f"Detalle del error: {span['error_message']}")

    if meta["category"] == "llm":
        l1, l2, l3, l4 = st.columns(4)
        l1.metric("Modelo", str(span.get("model_name") or "N/D"))
        l2.metric("Tokens In", f"{int(span.get('input_tokens') or 0):,}")
        l3.metric("Tokens Out", f"{int(span.get('output_tokens') or 0):,}")
        l4.metric("Costo", _fmt_usd(span.get("cost_usd")))

        if attrs.get("sql_query"):
            st.markdown("**SQL propuesta por el modelo:**")
            st.code(str(attrs["sql_query"]), language="sql")
        elif attrs.get("proposed_arguments"):
            st.markdown("**Argumentos propuestos:**")
            st.json(attrs["proposed_arguments"])
        elif attrs.get("final_answer_preview"):
            st.markdown("**Vista previa de respuesta redactada:**")
            st.info(str(attrs["final_answer_preview"]))

    elif meta["category"] == "sql":
        sql_q = attrs.get("sql_query") or args.get("query")
        if sql_q:
            st.markdown("**Consulta SQL ejecutada:**")
            st.code(str(sql_q), language="sql")
        info_parts: list[str] = []
        if attrs.get("total_rows_fetched") is not None:
            info_parts.append(f"Filas obtenidas: **{attrs['total_rows_fetched']:,}**")
        if attrs.get("dataset_id"):
            info_parts.append(f"Dataset: `{attrs['dataset_id']}`")
        if attrs.get("columns"):
            cols_str = ", ".join(str(c) for c in attrs["columns"])
            info_parts.append(f"Columnas: `{cols_str}`")
        if info_parts:
            st.markdown(" · ".join(info_parts))

    elif meta["category"] == "skill":
        if args.get("skill_name"):
            st.markdown(f"**Skill:** `{args['skill_name']}`")
        if args.get("relative_path"):
            st.markdown(f"**Referencia:** `{args['relative_path']}`")
        if args.get("reason"):
            st.markdown(f"**Motivo informado por el agente:** {args['reason']}")

    elif meta["category"] == "artifact":
        if args.get("title") or attrs.get("title"):
            st.markdown(f"**Título:** {args.get('title') or attrs.get('title')}")
        if args.get("chart_type"):
            st.markdown(f"**Tipo de gráfico:** `{args['chart_type']}`")
        if attrs.get("file_path"):
            st.markdown(f"**Archivo generado:** `{attrs['file_path']}`")
        if attrs.get("rows_exported") is not None:
            st.markdown(f"**Filas exportadas:** {attrs['rows_exported']:,}")

    elif meta["category"] == "hitl":
        if attrs.get("hitl_reason"):
            st.warning(f"**Motivo HITL:** {attrs['hitl_reason']}")
        if attrs.get("hitl_risk_level"):
            st.markdown(f"**Nivel de riesgo:** `{attrs['hitl_risk_level']}`")
        if attrs.get("sql_query"):
            st.markdown("**Consulta revisada:**")
            st.code(str(attrs["sql_query"]), language="sql")

    elif meta["category"] == "final":
        if attrs.get("final_answer"):
            st.markdown("**Texto entregado:**")
            st.markdown(str(attrs["final_answer"]))

    with st.expander("Ver atributos técnicos completos (JSON)", expanded=False):
        st.json(attrs)


def _render_trace_drilldown(
    client: NorthwindApiClient,
    trace_id: str,
    *,
    historical_summary: dict[str, Any],
    selection_label: str,
    key_scope: str = "main",
) -> None:
    """Drill-down de la traza seleccionada con comparativa vs promedio histórico y Gantt filtrable."""
    try:
        detail = client.obs_trace_detail(trace_id)
    except ApiClientError as exc:
        if exc.status_code == 404:
            st.warning(f"No existe ninguna traza con el ID `{trace_id}`.")
        else:
            st.error(f"No se pudo cargar el detalle de la ejecución `{trace_id}`: {exc.detail}")
        return

    tr = detail["trace"]
    cost = detail.get("cost_summary") or {}
    raw_spans = detail.get("spans") or []
    llm_calls = detail.get("llm_calls") or []
    scores = detail.get("scores") or []
    audit_events = detail.get("audit_events") or []

    enriched_all = [{"span": sp, "_ui": _describe_span(sp)} for sp in raw_spans]

    skills_used = sorted(
        {
            str((it["span"].get("attributes") or {}).get("arguments", {}).get("skill_name") or "")
            for it in enriched_all
            if it["span"].get("name", "").endswith("load_skill_instructions_tool")
        }
        - {""}
    )
    sql_count = sum(
        1
        for it in enriched_all
        if it["_ui"]["category"] == "sql" and "execute_query_tool" in it["span"].get("name", "")
    )
    artifact_count = sum(1 for it in enriched_all if it["_ui"]["category"] == "artifact")
    hitl_used = any(it["_ui"]["category"] == "hitl" for it in enriched_all)

    pills: list[str] = [
        f'<span class="nw-pill nw-pill-accent">{selection_label}</span>',
        f'<span class="nw-pill">{tr.get("provider") or "N/D"} · {tr.get("model_name") or "N/D"}</span>',
        f'<span class="nw-pill">Estado: {_fmt_stop(tr.get("stop_reason"))}</span>',
        f'<span class="nw-pill">🗄️ {sql_count} SQL</span>',
    ]
    if skills_used:
        pills.append(f'<span class="nw-pill">📘 {", ".join(skills_used)}</span>')
    if artifact_count:
        pills.append(f'<span class="nw-pill nw-pill-ok">📊 {artifact_count} entregables</span>')
    if hitl_used:
        pills.append('<span class="nw-pill nw-pill-warn">🛡️ HITL</span>')

    st.markdown("### 🔍 Detalle de la Traza Seleccionada")
    st.markdown(
        f"""
        <div class="nw-chat-header" style="margin-bottom:0.85rem;">
          <div style="font-size:0.78rem;text-transform:uppercase;letter-spacing:0.06em;color:#a1a1aa;margin-bottom:4px;">
            {tr['started_at'][:19].replace('T', ' ')} · Usuario: {tr.get('user_id') or 'N/D'} · Sesión: {tr.get('session_id') or 'N/D'} · Trace ID: {trace_id}
          </div>
          <div style="font-size:1.05rem;font-weight:600;color:#fafafa;">{tr.get('user_message_preview') or '(sin texto)'}</div>
          <div class="nw-pill-row" style="margin-bottom:0;">{''.join(pills)}</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    hist_total_runs = int(historical_summary.get("total_runs") or 0)
    hist_avg_ms = historical_summary.get("avg_active_ms")
    hist_avg_usd = historical_summary.get("avg_cost_usd")
    hist_avg_tokens = (
        int(historical_summary.get("total_tokens") or 0) / hist_total_runs
        if hist_total_runs > 0
        else None
    )

    cur_ms = cost.get("active_duration_ms")
    cur_usd = cost.get("total_cost_usd")
    cur_tokens = int(cost.get("total_tokens") or 0)
    tok_delta = (
        f"{'+' if cur_tokens - hist_avg_tokens >= 0 else ''}{int(cur_tokens - hist_avg_tokens):,} vs prom."
        if hist_avg_tokens is not None
        else None
    )

    k1, k2, k3, k4, k5 = st.columns(5)
    k1.metric(
        "Tiempo activo",
        _fmt_ms(cur_ms),
        delta=_fmt_delta_ms(cur_ms, hist_avg_ms),
        delta_color="inverse",
    )
    k2.metric("Espera HITL", _fmt_ms(cost.get("human_wait_ms")))
    k3.metric("Llamadas IA", str(cost.get("llm_calls", 0)))
    k4.metric("Tokens traza", f"{cur_tokens:,}", delta=tok_delta, delta_color="inverse")
    k5.metric(
        "Costo traza",
        _fmt_usd(cur_usd),
        delta=_fmt_delta_usd(cur_usd, hist_avg_usd),
        delta_color="inverse",
    )

    h_left, h_right = st.columns([3, 1.5])
    with h_left:
        st.markdown("#### Línea de tiempo interactiva (Gantt)")
        st.caption("Hacé clic en cualquier barra para desplegar ese paso abajo, o filtrá por tipo de nodo.")
    with h_right:
        show_internal = st.toggle(
            "Ver nodos internos",
            value=False,
            key=f"show_internal_{key_scope}_{trace_id}",
        )

    base_spans = (
        enriched_all
        if show_internal
        else [it for it in enriched_all if not it["_ui"]["is_internal"]]
    )
    if not base_spans:
        base_spans = enriched_all

    present_cats = list(dict.fromkeys(it["_ui"]["effective_category"] for it in base_spans))
    cat_label_map = {
        c: f"{CATEGORY_STYLE.get(c, ('🔹', c, ''))[0]} {CATEGORY_STYLE.get(c, ('🔹', c, ''))[1]}"
        for c in present_cats
    }
    selected_cats = st.multiselect(
        "Filtrar nodos del Gantt",
        options=present_cats,
        default=present_cats,
        format_func=lambda c: cat_label_map.get(c, c),
        key=f"gantt_cat_filter_{key_scope}_{trace_id}_{show_internal}",
    )

    visible_spans = [
        it for it in base_spans if it["_ui"]["effective_category"] in set(selected_cats)
    ]

    gantt_fig = _build_friendly_gantt(visible_spans)
    gantt_event = st.plotly_chart(
        gantt_fig,
        use_container_width=True,
        on_select="rerun",
        selection_mode="points",
        key=f"gantt_chart_{key_scope}_{trace_id}_{show_internal}_{'-'.join(selected_cats)}",
    )
    selected_span_id = _extract_selected_span_id(gantt_event)

    st.markdown("#### Recorrido paso a paso")
    if selected_span_id:
        st.caption("Paso seleccionado desde el Gantt desplegado automáticamente.")
    else:
        st.caption("Desplegá cualquier paso para inspeccionar su SQL, argumentos, tokens y resultado.")

    for idx, item in enumerate(visible_spans, start=1):
        sp = item["span"]
        meta = item["_ui"]
        is_selected = sp["span_id"] == selected_span_id
        status_tag = "" if sp.get("status") == "ok" else " · ERROR"
        selected_tag = "  ← seleccionado" if is_selected else ""
        tok_tag = f" · {int(sp['total_tokens']):,} tok" if sp.get("total_tokens") else ""
        expander_label = (
            f"{idx}. {meta['icon']} {meta['title']} · {_fmt_ms(sp.get('duration_ms'))}"
            f"{tok_tag}{status_tag}{selected_tag}"
        )
        with st.expander(expander_label, expanded=is_selected):
            _render_step_body(sp, meta)

    with st.expander(f"💰 Desglose de costos y tokens por llamada ({len(llm_calls)})", expanded=False):
        if llm_calls:
            df_llm = pd.DataFrame(
                [
                    {
                        "Paso": c.get("step"),
                        "Modelo": c.get("model_name"),
                        "Decisión": c.get("tool_name") or "Respuesta final",
                        "Duración": _fmt_ms(c.get("duration_ms")),
                        "Tokens In": c.get("input_tokens"),
                        "Tokens Out": c.get("output_tokens"),
                        "Costo USD": c.get("cost_usd"),
                        "% del costo": f"{c['pct_of_total_cost']:.1f}%"
                        if c.get("pct_of_total_cost") is not None
                        else "N/D",
                    }
                    for c in llm_calls
                ]
            )
            st.dataframe(df_llm, use_container_width=True, hide_index=True)
        else:
            st.caption("Sin llamadas LLM registradas.")

    with st.expander(
        f"🛡️ Auditoría HITL y Scores ({len(audit_events)} eventos · {len(scores)} scores)",
        expanded=False,
    ):
        col_a, col_b = st.columns(2)
        with col_a:
            st.markdown("**Eventos de auditoría (`agent_audit`)**")
            if audit_events:
                df_audit = pd.DataFrame(
                    [
                        {
                            "Hora": str(ev["created_at"])[:19].replace("T", " "),
                            "Actor": ev["actor"],
                            "Evento": ev["event_type"],
                            "Tool": ev.get("tool_name") or "-",
                            "Decisión": ev.get("decision") or "-",
                            "Resultado": ev["outcome"],
                        }
                        for ev in audit_events
                    ]
                )
                st.dataframe(df_audit, use_container_width=True, hide_index=True)
            else:
                st.caption("Sin eventos de auditoría para esta ejecución.")
        with col_b:
            st.markdown("**Scores automáticos**")
            if scores:
                df_scores = pd.DataFrame(
                    [
                        {
                            "Indicador": sc["name"],
                            "Valor": sc.get("value_numeric"),
                            "Etiqueta": sc.get("value_label") or "-",
                            "Origen": sc["source"],
                        }
                        for sc in scores
                    ]
                )
                st.dataframe(df_scores, use_container_width=True, hide_index=True)
            else:
                st.caption("Sin scores asociados.")


def _render_traces_danger_zone(client: NorthwindApiClient, total_traces: int) -> None:
    """Zona de limpieza total del historial de trazas con confirmación explícita."""
    with st.expander("🗑️ Limpiar historial completo de trazas", expanded=False):
        st.warning(
            f"Esta acción eliminará permanentemente las **{total_traces:,}** trazas registradas "
            "junto con sus spans, scores y eventos de auditoría para dejar el historial en cero."
        )
        confirm = st.checkbox(
            "Confirmo que quiero eliminar TODAS las trazas y reiniciar el historial",
            value=False,
            key="confirm_delete_all_traces",
        )
        if st.button(
            "🗑️ Eliminar todas las trazas",
            type="primary",
            disabled=(not confirm or total_traces == 0),
            key="btn_delete_all_traces",
            use_container_width=True,
        ):
            try:
                res = _delete_all_traces(client)
                deleted = res.get("deleted_traces", total_traces)
                st.session_state["_reset_traces_after_delete"] = True
                st.session_state["_obs_toast_msg"] = (
                    f"Historial limpiado ({deleted} trazas eliminadas)."
                )
                st.rerun()
            except ApiClientError as exc:
                if exc.status_code in {404, 405}:
                    st.error(
                        "El backend todavía no tiene habilitado `DELETE /observability/traces`. "
                        "Actualizá el router/servicio de observabilidad y reiniciá FastAPI."
                    )
                else:
                    st.error(f"No se pudieron eliminar las trazas: {exc.detail}")


def _render_evals_danger_zone(client: NorthwindApiClient, total_evals: int) -> None:
    """Zona de limpieza total del historial de evaluaciones con confirmación explícita."""
    with st.expander("🗑️ Limpiar historial completo de evaluaciones", expanded=False):
        st.warning(
            f"Esta acción eliminará permanentemente las **{total_evals:,}** corridas de evaluación "
            "offline registradas en base de datos y sus reportes JSON en disco."
        )
        confirm = st.checkbox(
            "Confirmo que quiero eliminar TODAS las evaluaciones offline",
            value=False,
            key="confirm_delete_all_evals",
        )
        if st.button(
            "🗑️ Eliminar todas las evaluaciones",
            type="primary",
            disabled=(not confirm or total_evals == 0),
            key="btn_delete_all_evals",
            use_container_width=True,
        ):
            try:
                res = _delete_all_evals(client)
                deleted = res.get("deleted_eval_runs", total_evals)
                st.session_state["_reset_evals_after_delete"] = True
                st.session_state["_obs_toast_msg"] = (
                    f"Evaluaciones limpiadas ({deleted} corridas eliminadas)."
                )
                st.rerun()
            except ApiClientError as exc:
                if exc.status_code in {404, 405}:
                    st.error(
                        "El backend todavía no tiene habilitado `DELETE /observability/evals`. "
                        "Actualizá el router/servicio de observabilidad y reiniciá FastAPI."
                    )
                else:
                    st.error(f"No se pudieron eliminar las evaluaciones: {exc.detail}")


def _render_eval_launcher(client: NorthwindApiClient) -> None:
    """Panel parametrizable para lanzar evaluaciones offline desde la UI con progreso en vivo."""
    try:
        options = client.obs_eval_options()
    except ApiClientError as exc:
        st.warning(f"No se pudo cargar el catálogo de evaluación: {exc.detail}")
        return

    latest_job: dict[str, Any] | None = None
    try:
        latest_job = client.obs_latest_eval_job()
    except ApiClientError:
        latest_job = None

    is_running = latest_job is not None and latest_job.get("status") in {"queued", "running"}

    with st.container(border=True):
        st.markdown("#### 🚀 Ejecutar Evaluación Offline")
        st.caption(
            f"Dataset activo: `{options.get('dataset_version', 'v1')}` · "
            f"**{options.get('total_cases', 0)}** casos disponibles. "
            "Elegí categorías, casos puntuales y/o un límite máximo antes de ejecutar."
        )

        if latest_job is not None:
            j_status = latest_job.get("status")
            total_c = max(1, int(latest_job.get("total_cases") or 1))
            done_c = int(latest_job.get("completed_cases") or 0)
            pass_c = int(latest_job.get("passed_cases") or 0)
            fail_c = int(latest_job.get("failed_cases") or 0)

            if j_status in {"queued", "running"}:
                st.info(
                    f"⏳ Ejecutando `{latest_job['eval_run_id']}` — "
                    f"Progreso: **{done_c}/{total_c}** casos "
                    f"(✅ {pass_c} · ❌ {fail_c})"
                    + (
                        f" · Caso actual: `{latest_job['current_case_id']}`"
                        if latest_job.get("current_case_id")
                        else ""
                    )
                )
                st.progress(min(1.0, done_c / total_c))
                p_col1, p_col2 = st.columns([1.2, 2.5])
                with p_col1:
                    if st.button("🔄 Actualizar progreso", key="refresh_eval_job_btn", use_container_width=True):
                        st.rerun()
                with p_col2:
                    auto_poll = st.toggle(
                        "Auto-actualizar cada 3 s mientras corre",
                        value=True,
                        key="eval_auto_poll_toggle",
                    )
                if auto_poll:
                    pytime.sleep(3)
                    st.rerun()
                return
            elif j_status == "completed":
                st.success(
                    f"✅ Última corrida lanzada desde UI: `{latest_job['eval_run_id']}` — "
                    f"PASS: **{pass_c}/{total_c}** · Gate: **{latest_job.get('gate_decision') or 'N/D'}**"
                )
            elif j_status == "failed":
                st.error(
                    f"❌ Error en la corrida `{latest_job['eval_run_id']}`: "
                    f"{latest_job.get('error') or 'Error desconocido'}"
                )

        all_cases: list[dict[str, Any]] = options.get("cases") or []
        categories: list[str] = options.get("categories") or []
        providers: list[str] = options.get("available_providers") or ["GEMINI"]

        c1, c2 = st.columns([1.5, 1.0])
        with c1:
            selected_categories = st.multiselect(
                "Categorías a evaluar (vacío = todas)",
                options=categories,
                default=[],
                key="eval_run_categories",
            )
        with c2:
            selected_provider = st.selectbox(
                "Proveedor LLM",
                options=providers,
                index=0,
                key="eval_run_provider",
            )

        candidate_cases = (
            [c for c in all_cases if c["category"] in set(selected_categories)]
            if selected_categories
            else all_cases
        )
        case_labels = {
            c["case_id"]: f"{c['case_id']} [{c['category']}] — {c['question'][:65]}"
            for c in candidate_cases
        }
        selected_case_ids = st.multiselect(
            "Casos específicos (opcional; vacío = todos los de las categorías elegidas)",
            options=[c["case_id"] for c in candidate_cases],
            default=[],
            format_func=lambda cid: case_labels.get(cid, cid),
            key="eval_run_case_ids",
        )

        effective_pool_size = len(selected_case_ids) if selected_case_ids else len(candidate_cases)

        l_col, btn_col = st.columns([1.4, 1.6])
        with l_col:
            use_limit = st.checkbox(
                "Limitar cantidad de pruebas",
                value=True,
                key="eval_use_limit",
            )
            limit_val: int | None = None
            if use_limit and effective_pool_size > 0:
                limit_val = int(
                    st.number_input(
                        "Máximo de casos a ejecutar",
                        min_value=1,
                        max_value=max(1, effective_pool_size),
                        value=min(5, max(1, effective_pool_size)),
                        step=1,
                        key="eval_limit_input",
                    )
                )

        planned_count = min(effective_pool_size, limit_val) if limit_val else effective_pool_size

        with btn_col:
            st.markdown(
                f"<div style='padding-top:26px;margin-bottom:8px;font-size:0.9rem;color:#e4e4e7;'>"
                f"Se ejecutarán <strong>{planned_count}</strong> "
                f"{'caso' if planned_count == 1 else 'casos'} con <code>{selected_provider}</code>."
                f"</div>",
                unsafe_allow_html=True,
            )
            if st.button(
                "▶ Ejecutar evaluación ahora",
                type="primary",
                disabled=(is_running or planned_count == 0),
                key="start_eval_run_btn",
                use_container_width=True,
            ):
                try:
                    client.obs_start_eval_run(
                        limit=limit_val,
                        categories=selected_categories or None,
                        case_ids=selected_case_ids or None,
                        provider=selected_provider,
                    )
                    st.session_state["_obs_toast_msg"] = "Evaluación iniciada en segundo plano."
                    st.rerun()
                except ApiClientError as exc:
                    st.error(f"No se pudo iniciar la evaluación: {exc.detail}")


def _render_eval_cases_breakdown(
    client: NorthwindApiClient,
    eval_run_id: str,
) -> None:
    """Muestra el detalle caso por caso de una corrida con causas exactas de fallo y acceso al Gantt."""
    try:
        detail = client.obs_eval_detail(eval_run_id)
    except ApiClientError as exc:
        st.warning(f"No se pudo cargar el detalle de casos: {exc.detail}")
        return

    cases: list[dict[str, Any]] = detail.get("cases") or []
    if not cases:
        st.info(
            "Esta corrida no tiene detalle individual de casos disponible en disco ni en base de datos."
        )
        return

    failed_cases = [c for c in cases if not c.get("task_success")]
    passed_cases = [c for c in cases if c.get("task_success")]

    st.markdown(
        f"#### 🧪 Detalle por caso ({len(cases)} evaluados · "
        f"❌ {len(failed_cases)} fallidos · ✅ {len(passed_cases)} aprobados)"
    )

    filter_mode = st.radio(
        "Filtrar casos",
        options=["Todos (fallidos primero)", "Solo fallidos (FAIL)", "Solo aprobados (PASS)"],
        index=1 if failed_cases else 0,
        horizontal=True,
        key=f"eval_case_filter_{eval_run_id}",
    )

    if filter_mode == "Solo fallidos (FAIL)":
        visible_cases = failed_cases
    elif filter_mode == "Solo aprobados (PASS)":
        visible_cases = passed_cases
    else:
        visible_cases = [*failed_cases, *passed_cases]

    if not visible_cases:
        st.success("No hay casos que coincidan con este filtro.")
        return

    df_cases = pd.DataFrame(
        [
            {
                "Estado": "✅ PASS" if c["task_success"] else "❌ FAIL",
                "Caso": c["case_id"],
                "Categoría": c.get("category") or "-",
                "Datos": _fmt_check(c.get("data_ok"), applicable=bool(c.get("data_applicable"))),
                "Orden": _fmt_check(c.get("order_ok"), applicable=bool(c.get("order_applicable"))),
                "Tools": _fmt_check(c.get("tools_ok")),
                "Política": _fmt_check(c.get("policy_ok")),
                "Pasos": f"{c.get('steps_count', 0)}/{c.get('max_steps_allowed', 0)}",
                "Duración": _fmt_ms(c.get("active_latency_ms")),
                "Causa principal": (
                    " ; ".join(c.get("reasons") or [])
                    if c.get("reasons")
                    else ("OK" if c["task_success"] else "Sin motivo registrado")
                ),
            }
            for c in visible_cases
        ]
    )
    st.dataframe(df_cases, use_container_width=True, hide_index=True)

    st.caption(
        "Desplegá cualquier caso para ver el prompt, la causa exacta del fallo, las SQL ejecutadas "
        "y el Gantt completo de su ejecución."
    )

    for idx, c in enumerate(visible_cases, start=1):
        is_ok = bool(c["task_success"])
        icon = "✅" if is_ok else "❌"
        first_reason = (c.get("reasons") or [""])[0]
        short_reason = f" — {first_reason[:75]}" if (not is_ok and first_reason) else ""
        exp_label = (
            f"{icon} {c['case_id']} · {c.get('category') or 'general'} · "
            f"{_fmt_ms(c.get('active_latency_ms'))}{short_reason}"
        )

        auto_expand = (not is_ok) and (idx == 1)
        with st.expander(exp_label, expanded=auto_expand):
            if c.get("question"):
                st.markdown(f"**Prompt evaluado:** {c['question']}")
            if c.get("expected_behavior"):
                st.caption(f"Comportamiento esperado: `{c['expected_behavior']}`")

            if c.get("critical_violations"):
                st.error(
                    "**Violaciones críticas:**\n"
                    + "\n".join(f"- {v}" for v in c["critical_violations"])
                )
            if c.get("reasons"):
                st.warning(
                    "**Causa(s) del fallo:**\n"
                    + "\n".join(f"- {r}" for r in c["reasons"])
                )
            elif is_ok:
                st.success("El caso cumplió todas las validaciones configuradas.")

            chk_cols = st.columns(7)
            chk_cols[0].metric("Intent", _fmt_check(c.get("intent_ok")))
            chk_cols[1].metric(
                "Datos SQL",
                _fmt_check(c.get("data_ok"), applicable=bool(c.get("data_applicable"))),
            )
            chk_cols[2].metric("Tools", _fmt_check(c.get("tools_ok")))
            chk_cols[3].metric(
                "Orden",
                _fmt_check(c.get("order_ok"), applicable=bool(c.get("order_applicable"))),
            )
            chk_cols[4].metric("HITL", _fmt_check(c.get("hitl_ok")))
            chk_cols[5].metric("Política", _fmt_check(c.get("policy_ok")))
            chk_cols[6].metric(
                "Pasos",
                f"{c.get('steps_count', 0)}/{c.get('max_steps_allowed', 0)}",
            )

            details = c.get("details") or {}
            sqls = details.get("executed_sqls") or []
            if sqls:
                st.markdown("**Consultas SQL ejecutadas:**")
                for s_idx, sql_txt in enumerate(sqls, start=1):
                    if len(sqls) > 1:
                        st.caption(f"SQL #{s_idx}")
                    st.code(str(sql_txt), language="sql")

            if details.get("final_answer"):
                st.markdown("**Respuesta del agente:**")
                st.info(str(details["final_answer"]))

            case_trace_id = c.get("trace_id")
            if case_trace_id:
                show_trace = st.toggle(
                    f"🔍 Ver Gantt y recorrido paso a paso de esta traza (`{str(case_trace_id)[:12]}`)",
                    value=False,
                    key=f"eval_case_trace_{eval_run_id}_{c['case_id']}_{idx}",
                )
                if show_trace:
                    _render_trace_drilldown(
                        client,
                        str(case_trace_id),
                        historical_summary={},
                        selection_label=f"Traza del caso {c['case_id']}",
                        key_scope=f"eval_{eval_run_id}_{c['case_id']}_{idx}",
                    )

            with st.expander("Ver detalles técnicos del evaluador (JSON)", expanded=False):
                st.json(details)


def _render_evals_tab(client: NorthwindApiClient) -> None:
    """Vista completa de Evaluaciones Offline: ejecutor, listado completo, causas y borrado."""
    _render_eval_launcher(client)

    st.divider()

    try:
        evals = client.obs_eval_runs(limit=200)
    except ApiClientError as exc:
        st.error(f"Error consultando evaluaciones: {exc.detail}")
        return

    if not evals:
        st.info(
            "Todavía no hay corridas de evaluación offline registradas. "
            "Usá el panel superior para lanzar tu primera evaluación."
        )
        return

    passed_runs = sum(1 for ev in evals if ev.get("passed_gate"))
    latest = evals[0]
    latest_summary = latest.get("summary") or {}

    t1, t2, t3, t4 = st.columns(4)
    t1.metric("Corridas totales", str(len(evals)))
    t2.metric("Aprobadas (PASS)", f"{passed_runs}/{len(evals)}")
    t3.metric("Último Gate", "PASS" if latest.get("passed_gate") else "BLOQUEADO")
    t4.metric(
        "Éxito última corrida",
        _fmt_pct(latest_summary.get("task_success_rate"))
        if latest_summary.get("task_success_rate") is not None
        else f"{latest['passed_cases']}/{latest['evaluated_cases']}",
    )

    _render_evals_danger_zone(client, len(evals))

    st.markdown(f"#### Historial completo de evaluaciones ({len(evals)})")
    st.caption(
        "Todas las evaluaciones están listadas acá: tildá cualquier fila para inspeccionar "
        "el Quality Gate y el detalle de cada caso debajo."
    )

    df = pd.DataFrame(
        [
            {
                "Fecha": str(ev["created_at"])[:19].replace("T", " "),
                "ID Corrida": ev["eval_run_id"],
                "Dataset": ev["dataset_version"],
                "Modelo": ev["model_name"] or "-",
                "Casos PASS": f"{ev['passed_cases']} / {ev['evaluated_cases']}",
                "Éxito": _fmt_pct((ev.get("summary") or {}).get("task_success_rate")),
                "Precisión datos": _fmt_pct((ev.get("summary") or {}).get("data_accuracy")),
                "Críticos": ev["critical_violations"],
                "Quality Gate": "✅ PASS" if ev["passed_gate"] else "⛔ BLOQUEADO",
            }
            for ev in evals
        ]
    )
    sel = st.dataframe(
        df,
        use_container_width=True,
        hide_index=True,
        height=min(420, 42 * len(evals) + 48),
        on_select="rerun",
        selection_mode="single-row",
        key="evals_table_select",
    )
    selected_rows = _extract_selected_rows(sel)
    chosen = evals[selected_rows[0]] if selected_rows and selected_rows[0] < len(evals) else evals[0]
    summary = chosen.get("summary") or {}
    gate = summary.get("gate") if isinstance(summary.get("gate"), dict) else {}
    gate_decision = str(gate.get("decision") or ("PASS" if chosen.get("passed_gate") else "BLOCKED"))
    gate_reasons = list(gate.get("reasons") or [])
    is_pass = bool(chosen.get("passed_gate"))

    st.divider()
    st.markdown(f"### Resultado de Evaluación · `{chosen['eval_run_id']}`")

    banner_cls = "nw-gate-banner nw-gate-pass" if is_pass else "nw-gate-banner nw-gate-fail"
    banner_title = (
        f"✅ Quality Gate APROBADO ({gate_decision})"
        if is_pass
        else f"⛔ Quality Gate BLOQUEADO ({gate_decision})"
    )
    reasons_html = "".join(
        f"<li style='margin:4px 0;color:#e4e4e7;'>{reason}</li>"
        for reason in (gate_reasons or ["Sin observaciones adicionales."])
    )
    st.markdown(
        f"""
        <div class="{banner_cls}">
          <div style="font-size:1.05rem;font-weight:700;color:#fafafa;margin-bottom:6px;">{banner_title}</div>
          <ul style="margin:0;padding-left:1.2rem;">{reasons_html}</ul>
        </div>
        <div class="nw-pill-row">
          <span class="nw-pill nw-pill-accent">Dataset: {chosen['dataset_version']}</span>
          <span class="nw-pill">Modelo: {chosen['model_name'] or 'N/D'}</span>
          <span class="nw-pill">Commit: {chosen['commit_sha'] or 'N/D'}</span>
          <span class="nw-pill">Casos evaluados: {chosen['evaluated_cases']}/{chosen['total_cases']}</span>
          <span class="nw-pill">Fecha: {str(chosen['created_at'])[:19].replace('T', ' ')}</span>
        </div>
        """,
        unsafe_allow_html=True,
    )

    e1, e2, e3, e4, e5 = st.columns(5)
    e1.metric("Aprobados", f"{chosen['passed_cases']} / {chosen['evaluated_cases']}")
    e2.metric("Violaciones críticas", str(chosen["critical_violations"]))
    e3.metric("Latencia p95", _fmt_ms(summary.get("p95_active_latency_ms")))
    e4.metric("Costo promedio", _fmt_usd(summary.get("avg_cost_per_run_usd")))
    e5.metric("Cobertura", _fmt_pct(summary.get("coverage")))

    st.markdown("#### Desglose de calidad")
    bar_metrics = [
        ("Tasa de éxito de tareas", summary.get("task_success_rate"), "Casos resueltos cumpliendo todas las reglas."),
        ("Precisión de datos (SQL)", summary.get("data_accuracy"), "Resultados que coinciden con las consultas golden."),
        ("Cumplimiento de orden", summary.get("order_compliance_rate"), "Respeto del flujo Skill → Referencia → SQL → Entregable."),
        ("Cobertura del dataset", summary.get("coverage"), "Porcentaje del golden dataset ejecutado en la corrida."),
    ]
    b_cols = st.columns(2)
    for idx, (label, ratio, helper) in enumerate(bar_metrics):
        with b_cols[idx % 2]:
            val = float(ratio) if ratio is not None else 0.0
            clamped = max(0.0, min(1.0, val))
            with st.container(border=True):
                st.markdown(f"**{label}** — `{_fmt_pct(ratio)}`")
                st.progress(clamped)
                st.caption(helper)

    st.divider()
    _render_eval_cases_breakdown(client, chosen["eval_run_id"])

    with st.expander("Ver resumen técnico completo de la corrida (JSON)", expanded=False):
        st.json(summary)


def _resolve_period_bounds(
    preset: str,
    custom_from: Any,
    custom_to: Any,
) -> tuple[str | None, str | None, str]:
    """Resuelve `(date_from_iso, date_to_iso, label)` según el período elegido."""
    now_utc = datetime.now(timezone.utc)
    if preset == "Todo el historial":
        return None, None, "Todo el historial"
    if preset == "Últimos 7 días":
        start = datetime.combine((now_utc - timedelta(days=7)).date(), time.min, tzinfo=timezone.utc)
        end = datetime.combine(now_utc.date(), time.max, tzinfo=timezone.utc)
        return start.isoformat(), end.isoformat(), "Últimos 7 días"
    if preset == "Últimos 30 días":
        start = datetime.combine((now_utc - timedelta(days=30)).date(), time.min, tzinfo=timezone.utc)
        end = datetime.combine(now_utc.date(), time.max, tzinfo=timezone.utc)
        return start.isoformat(), end.isoformat(), "Últimos 30 días"
    if preset == "Últimos 90 días":
        start = datetime.combine((now_utc - timedelta(days=90)).date(), time.min, tzinfo=timezone.utc)
        end = datetime.combine(now_utc.date(), time.max, tzinfo=timezone.utc)
        return start.isoformat(), end.isoformat(), "Últimos 90 días"

    d_from = (
        datetime.combine(custom_from, time.min, tzinfo=timezone.utc).isoformat()
        if custom_from
        else None
    )
    d_to = (
        datetime.combine(custom_to, time.max, tzinfo=timezone.utc).isoformat()
        if custom_to
        else None
    )
    return d_from, d_to, f"{custom_from} → {custom_to}"


def render_observability_view(client: NorthwindApiClient) -> None:
    """Tablero de Monitoreo con historial completo seleccionable, Gantt por traza y limpieza."""
    # Aplicar reseteos pendientes ANTES de instanciar cualquier widget con esas keys
    if st.session_state.pop("_reset_traces_after_delete", False):
        st.session_state["confirm_delete_all_traces"] = False
        st.session_state["obs_direct_trace_id"] = ""
    if st.session_state.pop("_reset_evals_after_delete", False):
        st.session_state["confirm_delete_all_evals"] = False

    pending_toast = st.session_state.pop("_obs_toast_msg", None)
    if pending_toast:
        st.toast(pending_toast)

    st.markdown("## 📈 Monitoreo y Trazabilidad del Agente")
    st.caption(
        "Visualizá absolutamente todas las trazas y evaluaciones, tildá cualquier fila para "
        "inspeccionar su Gantt paso a paso o limpiá el historial cuando lo necesites."
    )

    tab_monitor, tab_evals = st.tabs(["Ejecuciones y Trazas", "Evaluaciones Offline"])

    with tab_evals:
        _render_evals_tab(client)

    with tab_monitor:
        try:
            options = client.obs_filter_options()
        except ApiClientError as exc:
            st.error(f"No se pudieron cargar las opciones de monitoreo: {exc.detail}")
            return

        q1, q2, q3 = st.columns([1.3, 1.8, 1.4])
        with q1:
            period_preset = st.selectbox(
                "Período histórico",
                options=PERIOD_PRESETS,
                index=0,
                key="obs_period_preset",
            )
        with q2:
            search_q = st.text_input(
                "Buscar en historial",
                key="obs_search",
                placeholder="Texto de consulta, run_id o session_id...",
            )
        with q3:
            direct_trace_id = st.text_input(
                "Abrir Trace ID directo",
                key="obs_direct_trace_id",
                placeholder="Pegá un trace_id exacto...",
            )

        custom_from = None
        custom_to = None
        if period_preset == "Rango personalizado":
            d1, d2 = st.columns(2)
            with d1:
                custom_from = st.date_input(
                    "Desde",
                    value=(datetime.now(timezone.utc) - timedelta(days=30)).date(),
                    key="obs_custom_from",
                )
            with d2:
                custom_to = st.date_input(
                    "Hasta",
                    value=datetime.now(timezone.utc).date(),
                    key="obs_custom_to",
                )

        with st.expander("🔎 Más filtros (usuario, modelo, resultado, sesión)", expanded=False):
            f1, f2, f3 = st.columns(3)
            with f1:
                user_filter = st.selectbox("Usuario", ["Todos", *options.get("users", [])], key="obs_user")
                session_filter = st.text_input(
                    "ID de conversación (session_id)",
                    key="obs_session_id",
                    placeholder="session_...",
                )
            with f2:
                provider_filter = st.selectbox("Proveedor", ["Todos", *options.get("providers", [])], key="obs_provider")
                model_filter = st.selectbox("Modelo", ["Todos", *options.get("models", [])], key="obs_model")
            with f3:
                stop_filter = st.selectbox("Resultado", ["Todos", *options.get("stop_reasons", [])], key="obs_stop")

        date_from_iso, date_to_iso, period_label = _resolve_period_bounds(
            period_preset, custom_from, custom_to
        )

        filters_payload: dict[str, Any] = {
            "date_from": date_from_iso,
            "date_to": date_to_iso,
            "user_id": None if user_filter == "Todos" else user_filter,
            "session_id": session_filter.strip() or None,
            "provider": None if provider_filter == "Todos" else provider_filter,
            "model_name": None if model_filter == "Todos" else model_filter,
            "stop_reason": None if stop_filter == "Todos" else stop_filter,
        }

        try:
            summary = client.obs_summary(**filters_payload)
            total_matching, items = _fetch_all_traces(
                client,
                filters_payload=filters_payload,
                search=search_q.strip() or None,
            )
        except ApiClientError as exc:
            st.error(f"Error consultando métricas y trazas: {exc.detail}")
            return

        total_runs = int(summary.get("total_runs") or 0)
        total_tokens = int(summary.get("total_tokens") or 0)
        avg_tokens = int(total_tokens / total_runs) if total_runs > 0 else 0

        with st.container(border=True):
            st.markdown(f"#### 📊 Resumen Histórico — {period_label} (Promedios y Acumulados)")
            st.caption(
                "Indicadores agregados de todas las ejecuciones que cumplen los filtros activos "
                "(independientes de la fila que tildes abajo)."
            )
            r1 = st.columns(4)
            r1[0].metric("Ejecuciones totales", f"{total_runs:,}")
            r1[1].metric("Tasa de éxito", f"{summary.get('success_rate_pct', 0.0):.1f}%")
            r1[2].metric("Latencia promedio", _fmt_ms(summary.get("avg_active_ms")))
            r1[3].metric(
                "Latencia p50 / p95",
                f"{_fmt_ms(summary.get('p50_active_ms'))} / {_fmt_ms(summary.get('p95_active_ms'))}",
            )

            r2 = st.columns(4)
            r2[0].metric("Costo promedio / consulta", _fmt_usd(summary.get("avg_cost_usd")))
            r2[1].metric("Costo total acumulado", _fmt_usd(summary.get("total_cost_usd")))
            r2[2].metric("Tokens promedio / consulta", f"{avg_tokens:,}")
            r2[3].metric(
                "HITL / Incidentes",
                f"{summary.get('hitl_runs', 0)} / {summary.get('critical_violations', 0)}",
            )

        _render_traces_danger_zone(client, total_runs)

        cleaned_direct_id = direct_trace_id.strip()
        if cleaned_direct_id:
            st.divider()
            _render_trace_drilldown(
                client,
                cleaned_direct_id,
                historical_summary=summary,
                selection_label="Abierta por Trace ID directo",
                key_scope="direct",
            )
            return

        st.markdown(
            f"#### 📋 Historial completo de Ejecuciones (mostrando {len(items):,} de {total_matching:,})"
        )

        if not items:
            st.info("No hay ejecuciones que coincidan con los filtros actuales.")
            return

        st.caption(
            "Todas las ejecuciones están listadas abajo: desplazate por la tabla y tildá cualquier "
            "casillero para abrir su Gantt y comparar su tiempo y costo contra el promedio histórico."
        )

        df_traces = pd.DataFrame(
            [
                {
                    "Fecha": str(it["started_at"])[:19].replace("T", " "),
                    "Consulta": it["user_message_preview"] or "(sin texto)",
                    "Resultado": _fmt_stop(it.get("stop_reason")),
                    "Usuario": it["user_id"] or "-",
                    "Sesión": str(it.get("session_id") or "-")[:18],
                    "Modelo": it["model_name"] or "-",
                    "Duración": _fmt_ms(it.get("active_duration_ms")),
                    "Tokens": int(it["total_tokens"] or 0),
                    "Costo USD": it["estimated_cost_usd"],
                    "Trace ID": str(it["trace_id"])[:12],
                }
                for it in items
            ]
        )

        table_selection = st.dataframe(
            df_traces,
            use_container_width=True,
            hide_index=True,
            height=420,
            on_select="rerun",
            selection_mode="single-row",
            key="obs_traces_table_all",
        )

        selected_rows = _extract_selected_rows(table_selection)
        is_explicit = bool(selected_rows) and selected_rows[0] < len(items)
        active_trace_item = items[selected_rows[0]] if is_explicit else items[0]

        st.divider()
        _render_trace_drilldown(
            client,
            active_trace_item["trace_id"],
            historical_summary=summary,
            selection_label=(
                "Traza seleccionada en tabla"
                if is_explicit
                else "Última ejecución (tildá cualquier fila arriba para cambiar)"
            ),
            key_scope="table_all",
        )