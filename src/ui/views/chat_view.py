from __future__ import annotations

import base64
import re
from typing import Any

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.ui.api_client import ApiClientError, NorthwindApiClient

KIND_LABEL: dict[str, tuple[str, str]] = {
    "plotly_chart": ("📊", "Gráfico interactivo"),
    "html_report": ("📑", "Reporte ejecutivo"),
    "excel": ("📗", "Planilla Excel"),
}

STARTER_PROMPTS: list[tuple[str, str]] = [
    ("Top 10 productos", "¿Cuáles son los 10 productos con mayores ventas totales y qué porcentaje representan?"),
    ("Evolución mensual", "Mostrame un gráfico de evolución mensual de ventas totales de los últimos 12 meses disponibles."),
    ("Exportar a Excel", "Exportá a Excel el ranking de ventas por categoría de producto."),
    ("Reporte ejecutivo", "Generá un reporte ejecutivo HTML con ventas por categoría, gráfico y conclusiones."),
]

_RAW_ARTIFACT_BLOCK_RE = re.compile(
    r'```(?:json)?\s*\{\s*"type"\s*:\s*"(?:grafico|tabla|reporte)"[\s\S]*?\}\s*```'
    r'|\{\s*"type"\s*:\s*"(?:grafico|tabla|reporte)"\s*,[\s\S]*?"content"\s*:\s*"(?:chart|report|excel)_[a-zA-Z0-9_-]+"[\s\S]*?\}',
    re.IGNORECASE,
)

# Detecta links Markdown locales/rotos generados por el modelo (no http/https)
_LOCAL_MD_LINK_RE = re.compile(
    r"\[([^\]]+)\]\((?!https?://)([^)]+)\)",
    re.IGNORECASE,
)

_MOBILE_PLOTLY_INJECTION = """
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<style>
  html, body {
    margin: 0 !important;
    padding: 0 !important;
    overflow-x: hidden !important;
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
  function adaptChartsForViewport() {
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
          'title.x': 0.02,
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
  window.addEventListener('load', function () { setTimeout(adaptChartsForViewport, 150); });
  window.addEventListener('resize', function () { setTimeout(adaptChartsForViewport, 120); });
})();
</script>
"""

_MOBILE_REPORT_INJECTION = """
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<style>
  @media (max-width: 640px) {
    body { padding: 6px 4px !important; }
    .container { border-radius: 10px !important; }
    .report-header, .report-body, .report-footer {
      padding-left: 12px !important;
      padding-right: 12px !important;
    }
    .meta-grid { grid-template-columns: 1fr !important; }
    .chart-card { padding: 4px !important; }
    .modebar-container, .modebar { display: none !important; }
    h1 { font-size: 1.3rem !important; }
    h2 { font-size: 1.05rem !important; }
  }
</style>
<script>
(function () {
  function adaptReportCharts() {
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
          'margin.l': isHorizontal ? 8 : 34,
          'margin.r': 10,
          'margin.t': 52,
          'margin.b': 60,
          'xaxis.automargin': true,
          'yaxis.automargin': true,
          'xaxis.tickfont.size': 10,
          'yaxis.tickfont.size': 10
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
  window.addEventListener('load', function () { setTimeout(adaptReportCharts, 180); });
  window.addEventListener('resize', function () { setTimeout(adaptReportCharts, 120); });
})();
</script>
"""


def _inject_html_snippet(raw_html: str, snippet: str) -> str:
    """Inserta CSS/JS responsive antes de `</body>` (o al final si no existe)."""
    if not raw_html:
        return raw_html
    lower = raw_html.lower()
    idx = lower.rfind("</body>")
    if idx != -1:
        return raw_html[:idx] + snippet + raw_html[idx:]
    return raw_html + snippet


def _clean_message_content(content: str, has_artifacts: bool) -> str:
    """Quita bloques JSON crudos y enlaces Markdown locales rotos cuando hay entregables."""
    if not content:
        return content

    cleaned = content
    if has_artifacts:
        cleaned = _RAW_ARTIFACT_BLOCK_RE.sub("", cleaned)

    # Eliminar líneas que solo contienen un enlace local roto (ej. [Gráfico: ...](chart_...))
    out_lines: list[str] = []
    for line in cleaned.splitlines():
        stripped = line.strip()
        if has_artifacts and _LOCAL_MD_LINK_RE.fullmatch(stripped):
            continue
        # Si aparece inline dentro de una oración, dejar solo el texto visible sin enlace roto
        line = _LOCAL_MD_LINK_RE.sub(r"\1", line)
        out_lines.append(line)

    cleaned = re.sub(r"\n{3,}", "\n\n", "\n".join(out_lines)).strip()
    return cleaned or content


def _render_fullscreen_button(
    html_content: str,
    *,
    label: str = "⛶ Pantalla completa",
) -> None:
    """Renderiza un botón que abre el gráfico o reporte HTML en una pestaña nueva vía Blob UTF-8."""
    b64_html = base64.b64encode(html_content.encode("utf-8")).decode("ascii")
    btn_html = f"""<!DOCTYPE html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <style>
    html, body {{
      margin: 0;
      padding: 0;
      background: transparent;
      font-family: Inter, -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    }}
    .nw-fs-btn {{
      width: 100%;
      height: 40px;
      border-radius: 10px;
      border: 1px solid #ea580c;
      background: #ea580c;
      color: #ffffff;
      font-size: 14px;
      font-weight: 600;
      cursor: pointer;
      display: inline-flex;
      align-items: center;
      justify-content: center;
      gap: 6px;
      transition: background-color 0.15s ease, border-color 0.15s ease;
    }}
    .nw-fs-btn:hover {{
      background: #c2410c;
      border-color: #c2410c;
    }}
  </style>
</head>
<body>
  <button type="button" class="nw-fs-btn" onclick="openFullscreenArtifact()">{label}</button>
  <script>
    function openFullscreenArtifact() {{
      try {{
        var raw = atob("{b64_html}");
        var bytes = new Uint8Array(raw.length);
        for (var i = 0; i < raw.length; i++) {{
          bytes[i] = raw.charCodeAt(i);
        }}
        var blob = new Blob([bytes], {{ type: "text/html;charset=utf-8" }});
        var url = URL.createObjectURL(blob);
        var win = window.open(url, "_blank");
        if (!win) {{
          alert("Habilitá las ventanas emergentes en tu navegador para abrir en pantalla completa.");
        }}
      }} catch (err) {{
        console.error("Error abriendo artefacto en pantalla completa:", err);
      }}
    }}
  </script>
</body>
</html>
"""
    components.html(btn_html, height=44, scrolling=False)


def _resolve_artifacts_by_message(
    messages: list[dict[str, Any]],
    all_artifacts: list[dict[str, Any]],
) -> dict[int, list[dict[str, Any]]]:
    """Usa el anclaje del backend y agrega respaldo por ID si algún artefacto quedó suelto."""
    grouped: dict[int, list[dict[str, Any]]] = {
        idx: list(m.get("artifacts") or []) for idx, m in enumerate(messages)
    }
    attached_ids = {
        a["artifact_id"]
        for arts in grouped.values()
        for a in arts
    }
    assistant_indices = [i for i, m in enumerate(messages) if m.get("role") == "assistant"]
    if not assistant_indices:
        return grouped

    for art in all_artifacts:
        aid = art["artifact_id"]
        if aid in attached_ids:
            continue
        matched_idx = next(
            (i for i in assistant_indices if aid in str(messages[i].get("content") or "")),
            None,
        )
        target_idx = matched_idx if matched_idx is not None else assistant_indices[-1]
        grouped[target_idx].append(art)
        attached_ids.add(aid)

    return grouped


def _wait_for_run_completion(
    client: NorthwindApiClient,
    job_run_id: str,
) -> dict[str, Any]:
    """Espera el cierre del turno SSE mostrando un indicador limpio y discreto."""
    final_payload: dict[str, Any] = {}
    with st.spinner("Pensando y preparando tu respuesta..."):
        try:
            for ev in client.stream_run_events(job_run_id):
                ev_type = str(ev.get("event") or "")
                if ev_type in {"turn_completed", "run_finished", "waiting_for_approval", "job_error"}:
                    final_payload = ev
        except ApiClientError as exc:
            final_payload = {"event": "job_error", "error": exc.detail}
    return final_payload


def _render_artifact_card(
    client: NorthwindApiClient,
    artifact: dict[str, Any],
    *,
    key_prefix: str,
    expanded_by_default: bool = True,
) -> None:
    """Renderiza un entregable anclado a su mensaje, con vista móvil y apertura a pantalla completa."""
    artifact_id = artifact["artifact_id"]
    kind = artifact["kind"]
    title = artifact.get("title") or artifact.get("file_name") or artifact_id
    icon, badge = KIND_LABEL.get(kind, ("📎", kind))
    header_label = f"{icon} {badge} · {title}"

    cache: dict[str, Any] = st.session_state.setdefault("artifact_content_cache", {})
    dl_cache: dict[str, tuple[bytes, str]] = st.session_state.setdefault("artifact_download_cache", {})
    widget_key = f"{key_prefix}_{artifact_id}"

    with st.expander(header_label, expanded=expanded_by_default):
        if artifact_id not in cache:
            try:
                cache[artifact_id] = client.get_artifact_content(artifact_id, preview_rows=100)
            except ApiClientError as exc:
                st.warning(f"No se pudo cargar la vista previa: {exc.detail}")
                return

        content = cache[artifact_id]
        raw_html = content.get("html_content") if kind in {"plotly_chart", "html_report"} else None

        responsive_html: str | None = None
        if raw_html:
            snippet = (
                _MOBILE_PLOTLY_INJECTION
                if kind == "plotly_chart"
                else _MOBILE_REPORT_INJECTION
            )
            responsive_html = _inject_html_snippet(raw_html, snippet)

        meta = artifact.get("metadata") or {}
        details: list[str] = [f"`{artifact.get('file_name', '')}`"]
        if meta.get("rows_exported") is not None:
            details.append(f"**{meta['rows_exported']:,}** filas")
        if meta.get("blocks_count") is not None:
            details.append(f"**{meta['blocks_count']}** secciones")
        st.caption(" · ".join(details))

        if artifact_id not in dl_cache:
            try:
                dl_cache[artifact_id] = client.download_artifact_bytes(artifact_id)
            except ApiClientError as exc:
                st.caption(f"Descarga no disponible: {exc.detail}")

        # Barra de acciones: Pantalla completa (para HTML) + Descargar
        if responsive_html:
            fs_col, dl_col = st.columns([1.25, 1.0])
            with fs_col:
                _render_fullscreen_button(responsive_html)
            with dl_col:
                if artifact_id in dl_cache:
                    raw_bytes, mime_type = dl_cache[artifact_id]
                    st.download_button(
                        label="Descargar",
                        data=raw_bytes,
                        file_name=artifact.get("file_name") or artifact_id,
                        mime=mime_type,
                        key=f"dl_{widget_key}",
                        use_container_width=True,
                    )
        elif artifact_id in dl_cache:
            raw_bytes, mime_type = dl_cache[artifact_id]
            st.download_button(
                label="Descargar Excel",
                data=raw_bytes,
                file_name=artifact.get("file_name") or artifact_id,
                mime=mime_type,
                key=f"dl_{widget_key}",
                use_container_width=True,
            )

        if kind == "plotly_chart" and responsive_html:
            components.html(responsive_html, height=460, scrolling=True)
        elif kind == "html_report" and responsive_html:
            components.html(responsive_html, height=620, scrolling=True)
        elif kind == "excel" and content.get("excel_preview"):
            preview = content["excel_preview"]
            df = pd.DataFrame(preview.get("rows") or [], columns=preview.get("columns") or [])
            st.caption(
                f"Hoja `{preview.get('selected_sheet')}` · "
                f"Mostrando {len(df)} de {preview.get('total_rows', len(df)):,} filas"
            )
            st.dataframe(df, use_container_width=True, hide_index=True)


def _render_hitl_panel(
    client: NorthwindApiClient,
    pending_hitl: dict[str, Any],
) -> None:
    """Renderiza el panel de Revisión Humana (HITL) inline para aprobar, editar o rechazar."""
    hitl_run_id = pending_hitl["run_id"]
    status_val = pending_hitl["status"]
    action = pending_hitl.get("pending_action") or {}
    action_id = str(action.get("action_id") or "")
    version = int(action.get("version") or 1)
    args_hash = str(action.get("args_hash") or "")
    risk_level = str(action.get("risk_level") or "medium").lower()
    rationale = str(action.get("rationale") or "")
    evidence = list(action.get("evidence_used") or [])
    current_sql = str((action.get("args") or {}).get("query") or "")

    risk_pill = {
        "low": ("nw-pill nw-pill-ok", "Riesgo bajo"),
        "medium": ("nw-pill nw-pill-warn", "Riesgo medio"),
        "high": ("nw-pill nw-pill-err", "Riesgo alto"),
    }.get(risk_level, ("nw-pill nw-pill-warn", f"Riesgo {risk_level}"))

    with st.container(border=True):
        st.markdown(
            f"""
            <div style="display:flex;justify-content:space-between;align-items:center;flex-wrap:wrap;gap:8px;">
              <strong style="font-size:1.05rem;color:#fafafa;">🛡️ Revisión Humana Requerida (Versión {version})</strong>
              <span class="{risk_pill[0]}">{risk_pill[1]}</span>
            </div>
            """,
            unsafe_allow_html=True,
        )
        st.caption(f"Consulta detenida por política de seguridad · Ref. `{hitl_run_id}`")

        if rationale:
            st.info(rationale)

        if evidence:
            with st.expander("Ver estimación técnica del plan de consulta (EXPLAIN)", expanded=False):
                for item in evidence:
                    st.markdown(f"- `{item}`")

        if status_val == "approved_pending_policy":
            st.success("Esta versión ya fue aprobada. Podés continuar con la ejecución.")
            if st.button(
                "Ejecutar consulta aprobada",
                type="primary",
                key=f"resume_only_{hitl_run_id}_{version}",
            ):
                try:
                    accepted = client.resume_run(hitl_run_id)
                    st.session_state["active_stream_job_id"] = accepted["run_id"]
                    st.rerun()
                except ApiClientError as exc:
                    st.error(f"Error al reanudar ({exc.status_code}): {exc.detail}")
            return

        edit_mode_key = f"hitl_edit_mode_{hitl_run_id}"
        comment_key = f"hitl_comment_{hitl_run_id}_{version}"

        st.code(current_sql, language="sql")
        comment = st.text_input(
            "Nota para auditoría (opcional)",
            key=comment_key,
            placeholder="Ej.: Consulta verificada para reporte comercial",
        )

        col_approve, col_edit, col_reject = st.columns(3)

        with col_approve:
            if st.button(
                "Aprobar y ejecutar",
                type="primary",
                key=f"approve_{hitl_run_id}_{version}",
                use_container_width=True,
            ):
                try:
                    client.send_hitl_decision(
                        hitl_run_id,
                        decision="approve",
                        action_id=action_id,
                        proposal_version=version,
                        args_hash=args_hash,
                        comment=comment,
                    )
                    accepted = client.resume_run(hitl_run_id)
                    st.session_state["active_stream_job_id"] = accepted["run_id"]
                    st.session_state.pop(edit_mode_key, None)
                    st.rerun()
                except ApiClientError as exc:
                    if exc.status_code == 409:
                        st.warning(f"La propuesta cambió ({exc.detail}). Actualizando...")
                        st.rerun()
                    else:
                        st.error(f"Error al aprobar: {exc.detail}")

        with col_edit:
            if st.button(
                "Editar SQL",
                key=f"toggle_edit_{hitl_run_id}_{version}",
                use_container_width=True,
            ):
                st.session_state[edit_mode_key] = not st.session_state.get(edit_mode_key, False)
                st.rerun()

        with col_reject:
            if st.button(
                "Rechazar",
                key=f"reject_{hitl_run_id}_{version}",
                use_container_width=True,
            ):
                try:
                    client.send_hitl_decision(
                        hitl_run_id,
                        decision="reject",
                        action_id=action_id,
                        proposal_version=version,
                        args_hash=args_hash,
                        comment=comment or "Rechazado por el usuario",
                    )
                    st.session_state.pop(edit_mode_key, None)
                    st.toast("Propuesta rechazada y registrada en auditoría.")
                    st.rerun()
                except ApiClientError as exc:
                    if exc.status_code == 409:
                        st.warning(f"Conflicto de versión: {exc.detail}")
                        st.rerun()
                    else:
                        st.error(f"Error al rechazar: {exc.detail}")

        if st.session_state.get(edit_mode_key, False):
            st.markdown("---")
            edited_sql = st.text_area(
                f"Editar consulta SQL (creará versión {version + 1})",
                value=current_sql,
                height=170,
                key=f"sql_editor_{hitl_run_id}_{version}",
            )
            save_col, cancel_col = st.columns(2)
            with save_col:
                if st.button(
                    f"Guardar versión {version + 1}",
                    type="primary",
                    key=f"save_edit_{hitl_run_id}_{version}",
                    use_container_width=True,
                ):
                    if not edited_sql.strip():
                        st.warning("La consulta editada no puede estar vacía.")
                    else:
                        try:
                            client.send_hitl_decision(
                                hitl_run_id,
                                decision="edit",
                                action_id=action_id,
                                proposal_version=version,
                                args_hash=args_hash,
                                edited_args={"query": edited_sql.strip()},
                                comment=comment or "Consulta acotada manualmente",
                            )
                            st.session_state[edit_mode_key] = False
                            st.toast(f"Versión {version + 1} guardada. Revisala y aprobala para ejecutar.")
                            st.rerun()
                        except ApiClientError as exc:
                            st.error(f"No se pudo guardar ({exc.status_code}): {exc.detail}")
            with cancel_col:
                if st.button(
                    "Cancelar",
                    key=f"cancel_edit_{hitl_run_id}_{version}",
                    use_container_width=True,
                ):
                    st.session_state[edit_mode_key] = False
                    st.rerun()


def render_chat_view(
    client: NorthwindApiClient,
    session_id: str | None,
    selected_provider: str,
) -> None:
    """Renderiza el chat analítico con cada entregable anclado dentro de su respuesta."""
    if not session_id:
        st.info("Creá o seleccioná una conversación desde la barra lateral para comenzar.")
        return

    try:
        detail = client.get_thread(session_id)
    except ApiClientError as exc:
        st.error(f"No se pudo cargar la conversación: {exc.detail}")
        return

    thread = detail["thread"]
    messages: list[dict[str, Any]] = detail.get("messages") or []
    all_artifacts: list[dict[str, Any]] = detail.get("artifacts") or []
    pending_hitl: dict[str, Any] | None = detail.get("pending_hitl")
    active_job_run_id: str | None = (
        st.session_state.pop("active_stream_job_id", None)
        or detail.get("active_job_run_id")
    )

    st.markdown(
        f"""
        <div class="nw-chat-header">
          <div style="font-size:1.25rem;font-weight:700;color:#fafafa;">{thread['title']}</div>
          <div class="nw-pill-row" style="margin-bottom:0;">
            <span class="nw-pill nw-pill-accent">Modelo: {selected_provider}</span>
            <span class="nw-pill">{len(messages)} mensajes</span>
            <span class="nw-pill">{len(all_artifacts)} entregables</span>
          </div>
        </div>
        """,
        unsafe_allow_html=True,
    )

    if not messages and not active_job_run_id and not pending_hitl:
        st.markdown(
            """
            <div class="nw-empty-state">
              <strong style="font-size:1.05rem;color:#fafafa;">¿Qué querés analizar hoy en Northwind?</strong><br/>
              <span style="color:#a1a1aa;">
                Elegí una consulta sugerida o escribí tu propia pregunta abajo.
              </span>
            </div>
            """,
            unsafe_allow_html=True,
        )
        cols = st.columns(2)
        for idx, (short_title, prompt_text) in enumerate(STARTER_PROMPTS):
            with cols[idx % 2]:
                if st.button(
                    f"✨ {short_title}",
                    key=f"starter_{session_id}_{idx}",
                    use_container_width=True,
                ):
                    st.session_state["pending_prompt_suggestion"] = prompt_text
                    st.rerun()

    artifacts_by_idx = _resolve_artifacts_by_message(messages, all_artifacts)
    last_assistant_idx = max(
        (i for i, m in enumerate(messages) if m.get("role") == "assistant"),
        default=-1,
    )

    for idx, msg in enumerate(messages):
        role = msg["role"]
        msg_artifacts = artifacts_by_idx.get(idx, []) if role == "assistant" else []
        with st.chat_message(role):
            st.markdown(_clean_message_content(msg["content"], bool(msg_artifacts)))
            if role == "assistant" and msg_artifacts:
                st.markdown("")
                for art in msg_artifacts:
                    _render_artifact_card(
                        client,
                        art,
                        key_prefix=f"msg_{msg.get('message_id', idx)}",
                        expanded_by_default=(idx == last_assistant_idx),
                    )

    if active_job_run_id:
        with st.chat_message("assistant"):
            outcome = _wait_for_run_completion(client, active_job_run_id)
            if outcome.get("event") == "job_error":
                st.error(outcome.get("error") or "Ocurrió un error al procesar la solicitud.")
                return
        st.rerun()

    if pending_hitl is not None:
        _render_hitl_panel(client, pending_hitl)
        st.chat_input(
            "Resolvé la revisión humana pendiente antes de enviar otro mensaje...",
            disabled=True,
        )
        return

    suggested = st.session_state.pop("pending_prompt_suggestion", None)
    user_prompt = suggested or st.chat_input(
        "Preguntá sobre ventas, clientes, productos o pedí un gráfico, Excel o reporte..."
    )
    if user_prompt and user_prompt.strip():
        with st.chat_message("user"):
            st.markdown(user_prompt)

        try:
            accepted = client.start_run(
                session_id,
                message=user_prompt.strip(),
                provider=selected_provider,
            )
            st.session_state["active_stream_job_id"] = accepted["run_id"]
            st.rerun()
        except ApiClientError as exc:
            st.error(f"No se pudo enviar el mensaje ({exc.status_code}): {exc.detail}")