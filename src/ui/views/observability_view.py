from __future__ import annotations

from datetime import datetime, time, timedelta, timezone
from typing import Any

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from src.ui.api_client import ApiClientError, NorthwindApiClient

SPAN_TYPE_COLORS: dict[str, str] = {
    "agent_run": "#1e3a8a",
    "step": "#475569",
    "context": "#64748b",
    "llm_generation": "#7c3aed",
    "sql_query": "#0d9488",
    "skill": "#2563eb",
    "memory": "#0284c7",
    "artifact": "#d97706",
    "tool": "#0f766e",
    "guardrail": "#ea580c",
    "hitl": "#ca8a04",
    "final_answer": "#16a34a",
}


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


def _build_span_gantt_figure(spans: list[dict[str, Any]]) -> go.Figure:
    """Construye un Gantt/Waterfall horizontal en milisegundos con jerarquía padre -> hijos."""
    fig = go.Figure()
    if not spans:
        fig.update_layout(
            template="plotly_dark",
            height=220,
            annotations=[{"text": "Sin spans registrados", "showarrow": False, "font": {"size": 14}}],
        )
        return fig

    y_labels: list[str] = []
    bases: list[float] = []
    widths: list[float] = []
    colors: list[str] = []
    hover_texts: list[str] = []
    bar_texts: list[str] = []

    for idx, sp in enumerate(spans):
        depth = int(sp.get("depth") or 0)
        prefix = ("&nbsp;" * (depth * 4) + "└ ") if depth > 0 else ""
        label = f"{prefix}{sp['name']} ({idx + 1})"
        duration_ms = float(sp.get("duration_ms") or 0.0)
        start_ms = float(sp.get("start_offset_ms") or 0.0)
        end_ms = float(sp.get("end_offset_ms") or (start_ms + duration_ms))
        span_type = str(sp.get("span_type") or "tool")
        status_val = str(sp.get("status") or "ok")

        color = "#dc2626" if status_val != "ok" else SPAN_TYPE_COLORS.get(span_type, "#3b82f6")
        tok_str = (
            f"<br>Tokens: {sp.get('input_tokens') or 0:,} in / {sp.get('output_tokens') or 0:,} out"
            if sp.get("total_tokens") is not None
            else ""
        )
        cost_str = (
            f"<br>Costo: {_fmt_usd(sp.get('cost_usd'))}"
            if sp.get("cost_usd") is not None
            else ""
        )
        err_str = f"<br>Error: {sp['error_message']}" if sp.get("error_message") else ""

        y_labels.append(label)
        bases.append(start_ms)
        # Ancho mínimo visual para spans ultra-rápidos (< 2 ms)
        widths.append(max(duration_ms, 2.0))
        colors.append(color)
        bar_texts.append(f"{duration_ms:.0f} ms")
        hover_texts.append(
            f"<b>{sp['name']}</b><br>"
            f"Tipo: {span_type} · Estado: {status_val}<br>"
            f"Ventana: {start_ms:.1f} ms → {end_ms:.1f} ms<br>"
            f"Duración: <b>{duration_ms:.2f} ms</b>"
            f"{tok_str}{cost_str}{err_str}"
        )

    fig.add_trace(
        go.Bar(
            y=y_labels,
            x=widths,
            base=bases,
            orientation="h",
            marker={"color": colors, "line": {"color": "rgba(15, 23, 42, 0.45)", "width": 1}},
            text=bar_texts,
            textposition="outside",
            hovertext=hover_texts,
            hoverinfo="text",
            showlegend=False,
        )
    )

    chart_height = max(320, min(920, 42 * len(spans) + 90))
    fig.update_layout(
        template="plotly_dark",
        paper_bgcolor="rgba(0,0,0,0)",
        plot_bgcolor="rgba(15, 23, 42, 0.5)",
        height=chart_height,
        margin={"l": 20, "r": 60, "t": 24, "b": 40},
        xaxis={
            "title": "Tiempo relativo desde el inicio de la traza (ms)",
            "gridcolor": "rgba(148, 163, 184, 0.16)",
            "zerolinecolor": "rgba(148, 163, 184, 0.35)",
        },
        yaxis={
            "autorange": "reversed",
            "tickfont": {"size": 12},
        },
    )
    return fig


def _render_trace_drilldown(client: NorthwindApiClient, trace_id: str) -> None:
    """Renderiza el drill-down completo de una traza: Gantt, costos LLM, inspector y auditoría."""
    try:
        detail = client.obs_trace_detail(trace_id)
    except ApiClientError as exc:
        st.error(f"No se pudo cargar el detalle de la traza `{trace_id}`: {exc.detail}")
        return

    tr = detail["trace"]
    cost = detail.get("cost_summary") or {}
    spans = detail.get("spans") or []
    llm_calls = detail.get("llm_calls") or []
    scores = detail.get("scores") or []
    audit_events = detail.get("audit_events") or []

    st.markdown(f"#### Drill-Down de Traza `{tr['trace_id']}`")
    st.caption(
        f"Run: `{tr['run_id']}` · Hilo: `{tr['session_id']}` · Usuario: `{tr['user_id'] or 'N/D'}` · "
        f"Modelo: `{tr['provider'] or 'N/D'} / {tr['model_name'] or 'N/D'}` · "
        f"Prompt: `{tr['prompt_version'] or 'N/D'}` · Stop: `{tr['stop_reason'] or 'N/D'}`"
    )

    if tr.get("user_message_preview"):
        st.info(f"**Consulta:** {tr['user_message_preview']}")

    # Totales consolidados de la respuesta (sin doble conteo padre/hijo)
    c1, c2, c3, c4, c5, c6 = st.columns(6)
    c1.metric("Latencia activa", _fmt_ms(cost.get("active_duration_ms")))
    c2.metric("Espera HITL", _fmt_ms(cost.get("human_wait_ms")))
    c3.metric("Llamadas LLM", str(cost.get("llm_calls", 0)))
    c4.metric("Tokens In", f"{int(cost.get('total_input_tokens') or 0):,}")
    c5.metric("Tokens Out", f"{int(cost.get('total_output_tokens') or 0):,}")
    cost_label = (
        f"{_fmt_usd(cost.get('total_cost_usd'))}*"
        if cost.get("has_unknown_cost")
        else _fmt_usd(cost.get("total_cost_usd"))
    )
    c6.metric("Costo Total USD", cost_label)

    if cost.get("has_unknown_cost"):
        st.caption("* Al menos una llamada no informó tarifa/tokens completos; el costo desconocido no se asume cero.")

    # 1. Gantt / Waterfall de Spans
    st.markdown("##### Gantt / Waterfall de Spans")
    st.plotly_chart(_build_span_gantt_figure(spans), use_container_width=True)

    # 2. Costos, tokens y latencia por llamada LLM + detalle
    tab_cost, tab_spans, tab_audit = st.tabs(
        ["Costos y Latencia por Llamada", "Inspector de Spans (Drill-Down)", "Scores y Auditoría"]
    )

    with tab_cost:
        if llm_calls:
            df_llm = pd.DataFrame(llm_calls)
            display_cols = [
                "step",
                "name",
                "provider",
                "model_name",
                "action",
                "tool_name",
                "duration_ms",
                "input_tokens",
                "output_tokens",
                "total_tokens",
                "cost_usd",
                "pct_of_total_cost",
                "status",
            ]
            existing_cols = [c for c in display_cols if c in df_llm.columns]
            st.dataframe(df_llm[existing_cols], use_container_width=True, hide_index=True)
        else:
            st.caption("Esta traza no registró spans de tipo `llm_generation`.")

    with tab_spans:
        if spans:
            span_options = {
                f"{idx + 1}. {'  ' * int(sp.get('depth') or 0)}{sp['name']} [{sp['span_type']} · {sp['duration_ms']:.1f} ms · {sp['status']}]": sp
                for idx, sp in enumerate(spans)
            }
            selected_label = st.selectbox(
                "Seleccioná un span para inspeccionar sus atributos",
                options=list(span_options.keys()),
                key=f"span_select_{trace_id}",
            )
            chosen = span_options[selected_label]
            s1, s2, s3, s4 = st.columns(4)
            s1.metric("Tipo", chosen["span_type"])
            s2.metric("Estado", chosen["status"])
            s3.metric("Offset inicio", f"{chosen['start_offset_ms']:.1f} ms")
            s4.metric("Duración", f"{chosen['duration_ms']:.2f} ms")

            if chosen.get("error_message"):
                st.error(f"Error del span: {chosen['error_message']}")

            attrs = chosen.get("attributes") or {}
            if attrs.get("sql_query"):
                st.markdown("**SQL ejecutada/propuesta:**")
                st.code(str(attrs["sql_query"]), language="sql")

            st.markdown("**Atributos del span (saneados):**")
            st.json(attrs)
        else:
            st.caption("Sin spans disponibles.")

    with tab_audit:
        left, right = st.columns(2)
        with left:
            st.markdown("**Scores de evaluación / runtime**")
            if scores:
                st.dataframe(pd.DataFrame(scores), use_container_width=True, hide_index=True)
            else:
                st.caption("Sin scores registrados para esta traza.")
        with right:
            st.markdown("**Eventos inmutables de auditoría (`agent_audit`)**")
            if audit_events:
                df_audit = pd.DataFrame(
                    [
                        {
                            "created_at": ev["created_at"],
                            "actor": ev["actor"],
                            "event_type": ev["event_type"],
                            "tool_name": ev.get("tool_name"),
                            "decision": ev.get("decision"),
                            "risk": ev.get("risk_level"),
                            "outcome": ev["outcome"],
                        }
                        for ev in audit_events
                    ]
                )
                st.dataframe(df_audit, use_container_width=True, hide_index=True)
                with st.expander("Ver JSON completo de auditoría"):
                    st.json(audit_events)
            else:
                st.caption("Sin eventos de auditoría asociados a este run.")


def _render_evals_tab(client: NorthwindApiClient) -> None:
    """Muestra el historial de evaluaciones offline y decisiones del Quality Gate."""
    try:
        evals = client.obs_eval_runs(limit=50)
    except ApiClientError as exc:
        st.error(f"Error consultando evaluaciones: {exc.detail}")
        return

    if not evals:
        st.info("Todavía no hay corridas de evaluación offline registradas en PostgreSQL.")
        return

    df = pd.DataFrame(
        [
            {
                "Fecha": ev["created_at"],
                "Eval Run ID": ev["eval_run_id"],
                "Dataset": ev["dataset_version"],
                "Modelo": ev["model_name"],
                "Commit": ev["commit_sha"],
                "Evaluados": f"{ev['evaluated_cases']}/{ev['total_cases']}",
                "Aprobados": ev["passed_cases"],
                "Críticos": ev["critical_violations"],
                "Quality Gate": "PASS" if ev["passed_gate"] else "BLOCKED",
            }
            for ev in evals
        ]
    )
    st.dataframe(df, use_container_width=True, hide_index=True)

    selected_id = st.selectbox(
        "Inspeccionar resumen completo de una corrida",
        options=[ev["eval_run_id"] for ev in evals],
        key="eval_run_selector",
    )
    chosen = next(ev for ev in evals if ev["eval_run_id"] == selected_id)
    st.json(chosen.get("summary") or {})


def render_observability_view(client: NorthwindApiClient) -> None:
    """Renderiza el tablero completo de Monitoreo, Trazas, Gantt y Evals (solo Admin)."""
    st.markdown("### Monitoreo y Observabilidad del Agente")
    st.caption("Trazabilidad completa, waterfall de spans, consumo de tokens/USD, auditoría HITL y Quality Gates.")

    tab_monitor, tab_evals = st.tabs(["Trazas y Telemetría", "Evaluaciones y Quality Gates"])

    with tab_evals:
        _render_evals_tab(client)

    with tab_monitor:
        try:
            options = client.obs_filter_options()
        except ApiClientError as exc:
            st.error(f"No se pudieron cargar los filtros de observabilidad: {exc.detail}")
            return

        # Barra de filtros
        with st.container(border=True):
            f1, f2, f3, f4 = st.columns(4)
            default_from = (datetime.now(timezone.utc) - timedelta(days=30)).date()
            default_to = datetime.now(timezone.utc).date()

            with f1:
                date_from = st.date_input("Desde", value=default_from, key="obs_from")
                date_to = st.date_input("Hasta", value=default_to, key="obs_to")
            with f2:
                user_filter = st.selectbox(
                    "Usuario",
                    options=["Todos", *options.get("users", [])],
                    key="obs_user",
                )
                provider_filter = st.selectbox(
                    "Proveedor",
                    options=["Todos", *options.get("providers", [])],
                    key="obs_provider",
                )
            with f3:
                model_filter = st.selectbox(
                    "Modelo",
                    options=["Todos", *options.get("models", [])],
                    key="obs_model",
                )
                stop_filter = st.selectbox(
                    "Stop reason",
                    options=["Todos", *options.get("stop_reasons", [])],
                    key="obs_stop",
                )
            with f4:
                search_q = st.text_input(
                    "Buscar (run_id, trace_id, hilo o texto)",
                    key="obs_search",
                    placeholder="run-... / trace-... / ventas",
                )
                limit = st.slider("Máx. trazas", min_value=10, max_value=200, value=50, step=10)

        filters_payload: dict[str, Any] = {
            "date_from": datetime.combine(date_from, time.min, tzinfo=timezone.utc).isoformat()
            if date_from
            else None,
            "date_to": datetime.combine(date_to, time.max, tzinfo=timezone.utc).isoformat()
            if date_to
            else None,
            "user_id": None if user_filter == "Todos" else user_filter,
            "provider": None if provider_filter == "Todos" else provider_filter,
            "model_name": None if model_filter == "Todos" else model_filter,
            "stop_reason": None if stop_filter == "Todos" else stop_filter,
        }

        try:
            summary = client.obs_summary(**filters_payload)
            traces_resp = client.obs_traces(**filters_payload, search=search_q, limit=limit)
        except ApiClientError as exc:
            st.error(f"Error consultando métricas y trazas: {exc.detail}")
            return

        # Fila de KPIs
        k1, k2, k3, k4, k5, k6 = st.columns(6)
        k1.metric("Runs totales", f"{summary.get('total_runs', 0):,}")
        k2.metric("Éxito", f"{summary.get('success_rate_pct', 0.0):.1f}%")
        k3.metric("Latencia p50 / p95", f"{_fmt_ms(summary.get('p50_active_ms'))} / {_fmt_ms(summary.get('p95_active_ms'))}")
        k4.metric("Tokens Totales", f"{int(summary.get('total_tokens') or 0):,}")
        k5.metric("Costo Total USD", _fmt_usd(summary.get("total_cost_usd")))
        k6.metric(
            "HITL / Violaciones",
            f"{summary.get('hitl_runs', 0)} / {summary.get('critical_violations', 0)}",
        )

        items: list[dict[str, Any]] = traces_resp.get("items") or []
        st.markdown(f"#### Trazas registradas ({traces_resp.get('total', 0)} encontradas)")

        if not items:
            st.info("No se encontraron trazas con los filtros seleccionados.")
            return

        df_traces = pd.DataFrame(
            [
                {
                    "Fecha": it["started_at"],
                    "trace_id": it["trace_id"],
                    "run_id": it["run_id"],
                    "Usuario": it["user_id"],
                    "Proveedor": it["provider"],
                    "Modelo": it["model_name"],
                    "Pasos": it["step_count"],
                    "LLM": it["llm_call_count"],
                    "Tools": it["tool_call_count"],
                    "Latencia (ms)": round(float(it["active_duration_ms"] or 0.0), 1),
                    "Tokens": it["total_tokens"],
                    "Costo USD": it["estimated_cost_usd"],
                    "Estado": it["stop_reason"] or it["status"],
                    "Consulta": it["user_message_preview"],
                }
                for it in items
            ]
        )
        st.dataframe(df_traces, use_container_width=True, hide_index=True)

        # Selector para drill-down
        trace_labels = {
            f"{it['started_at'][:19]} · {it['trace_id']} · {it['model_name'] or 'N/D'} · {it['stop_reason'] or it['status']} · {it['user_message_preview'][:55]}": it["trace_id"]
            for it in items
        }
        chosen_label = st.selectbox(
            "Seleccioná una traza para ver el Gantt y el detalle completo",
            options=list(trace_labels.keys()),
            key="obs_selected_trace",
        )
        st.divider()
        _render_trace_drilldown(client, trace_labels[chosen_label])