from __future__ import annotations

from typing import Any

import pandas as pd
import streamlit as st
import streamlit.components.v1 as components

from src.ui.api_client import ApiClientError, NorthwindApiClient

KIND_BADGE: dict[str, str] = {
    "plotly_chart": "Gráfico interactivo",
    "html_report": "Reporte ejecutivo HTML",
    "excel": "Planilla Excel",
}


def _consume_live_stream(
    client: NorthwindApiClient,
    job_run_id: str,
) -> dict[str, Any]:
    """Consume el stream SSE de un run y muestra cada etapa en vivo dentro de `st.status`."""
    final_payload: dict[str, Any] = {}
    seen_labels: list[str] = []

    with st.status("Iniciando análisis...", expanded=True) as status_box:
        log_placeholder = st.empty()
        try:
            for ev in client.stream_run_events(job_run_id):
                ev_type = str(ev.get("event") or "")
                label = str(ev.get("label") or "").strip()

                if label and (not seen_labels or seen_labels[-1] != label):
                    seen_labels.append(label)
                    status_box.update(label=label, state="running")
                    bullet_md = "\n".join(f"- {item}" for item in seen_labels[-12:])
                    log_placeholder.markdown(bullet_md)

                if ev_type in {"turn_completed", "run_finished", "waiting_for_approval", "job_error"}:
                    final_payload = ev

            stop_reason = final_payload.get("stop_reason")
            if final_payload.get("event") == "job_error":
                status_box.update(
                    label="Error al procesar la consulta",
                    state="error",
                    expanded=True,
                )
            elif stop_reason == "waiting_for_approval" or final_payload.get("event") == "waiting_for_approval":
                status_box.update(
                    label="Esperando tu revisión y aprobación (HITL)",
                    state="complete",
                    expanded=False,
                )
            else:
                status_box.update(
                    label="Análisis completado",
                    state="complete",
                    expanded=False,
                )
        except ApiClientError as exc:
            status_box.update(label=f"Error de conexión: {exc.detail}", state="error")
            final_payload = {"event": "job_error", "error": exc.detail}

    return final_payload


def _render_artifact_card(
    client: NorthwindApiClient,
    artifact: dict[str, Any],
    *,
    expanded_by_default: bool = False,
) -> None:
    """Renderiza un gráfico Plotly, reporte HTML o Excel directamente en la pantalla."""
    artifact_id = artifact["artifact_id"]
    kind = artifact["kind"]
    title = artifact.get("title") or artifact.get("file_name") or artifact_id
    badge = KIND_BADGE.get(kind, kind)
    header_label = f"{badge} · {title}"

    cache: dict[str, Any] = st.session_state.setdefault("artifact_content_cache", {})
    dl_cache: dict[str, tuple[bytes, str]] = st.session_state.setdefault("artifact_download_cache", {})

    with st.expander(header_label, expanded=expanded_by_default):
        top_col, btn_col = st.columns([3, 1])
        with top_col:
            meta = artifact.get("metadata") or {}
            details: list[str] = [f"Archivo: `{artifact.get('file_name', '')}`"]
            if meta.get("rows_exported") is not None:
                details.append(f"Filas: **{meta['rows_exported']:,}**")
            if meta.get("blocks_count") is not None:
                details.append(f"Bloques: **{meta['blocks_count']}**")
            st.caption(" · ".join(details))

        with btn_col:
            if artifact_id not in dl_cache:
                if st.button("Preparar descarga", key=f"prep_dl_{artifact_id}", use_container_width=True):
                    try:
                        dl_cache[artifact_id] = client.download_artifact_bytes(artifact_id)
                        st.rerun()
                    except ApiClientError as exc:
                        st.error(exc.detail)
            else:
                raw_bytes, mime_type = dl_cache[artifact_id]
                st.download_button(
                    label="Descargar archivo",
                    data=raw_bytes,
                    file_name=artifact.get("file_name") or f"{artifact_id}",
                    mime=mime_type,
                    key=f"dl_{artifact_id}",
                    use_container_width=True,
                )

        if artifact_id not in cache:
            try:
                cache[artifact_id] = client.get_artifact_content(artifact_id, preview_rows=100)
            except ApiClientError as exc:
                st.warning(f"No se pudo cargar la vista previa: {exc.detail}")
                return

        content = cache[artifact_id]
        if kind == "plotly_chart" and content.get("html_content"):
            components.html(content["html_content"], height=520, scrolling=True)
        elif kind == "html_report" and content.get("html_content"):
            components.html(content["html_content"], height=680, scrolling=True)
        elif kind == "excel" and content.get("excel_preview"):
            preview = content["excel_preview"]
            df = pd.DataFrame(preview.get("rows") or [], columns=preview.get("columns") or [])
            st.caption(
                f"Hoja: `{preview.get('selected_sheet')}` · "
                f"Mostrando {len(df)} de {preview.get('total_rows', len(df)):,} filas"
            )
            st.dataframe(df, use_container_width=True, hide_index=True)


def _render_hitl_panel(
    client: NorthwindApiClient,
    session_id: str,
    pending_hitl: dict[str, Any],
) -> None:
    """Renderiza el Human Gate (C11) inline para aprobar, editar (v2) o rechazar."""
    hitl_run_id = pending_hitl["run_id"]
    status_val = pending_hitl["status"]
    action = pending_hitl.get("pending_action") or {}
    action_id = str(action.get("action_id") or "")
    version = int(action.get("version") or 1)
    args_hash = str(action.get("args_hash") or "")
    risk_level = str(action.get("risk_level") or "medium").upper()
    rationale = str(action.get("rationale") or "")
    evidence = list(action.get("evidence_used") or [])
    current_sql = str((action.get("args") or {}).get("query") or "")

    with st.container(border=True):
        st.markdown(
            f"#### Revisión Humana Requerida (HITL · v{version}) — Riesgo `{risk_level}`"
        )
        st.caption(
            f"Run: `{hitl_run_id}` · Acción: `{action.get('tool_name', 'execute_query_tool')}` · "
            f"Hash: `{args_hash[:14]}...` · Estado: `{status_val}`"
        )

        if rationale:
            st.info(rationale)

        if evidence:
            with st.expander("Evidencia del plan de consulta (EXPLAIN)", expanded=False):
                for item in evidence:
                    st.markdown(f"- `{item}`")

        # Si ya estaba aprobado pero faltó reanudar, ofrecer reanudación directa
        if status_val == "approved_pending_policy":
            st.success("Esta versión ya fue aprobada. Podés reanudar la ejecución.")
            if st.button(
                "Reanudar ejecución aprobada",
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
            "Comentario para auditoría (opcional)",
            key=comment_key,
            placeholder="Ej.: Consulta acotada y verificada para reporte mensual",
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
                        st.warning(
                            f"La propuesta cambió o quedó obsoleta (409): {exc.detail}. "
                            "Actualizando vista..."
                        )
                        st.rerun()
                    else:
                        st.error(f"Error al aprobar: {exc.detail}")

        with col_edit:
            if st.button(
                "Editar consulta",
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
                        comment=comment or "Rechazado por el usuario desde la UI",
                    )
                    st.session_state.pop(edit_mode_key, None)
                    st.toast("Propuesta rechazada y registrada en auditoría.")
                    st.rerun()
                except ApiClientError as exc:
                    if exc.status_code == 409:
                        st.warning(f"Conflicto de versión (409): {exc.detail}")
                        st.rerun()
                    else:
                        st.error(f"Error al rechazar: {exc.detail}")

        if st.session_state.get(edit_mode_key, False):
            st.markdown("---")
            edited_sql = st.text_area(
                f"Editar consulta SQL (generará v{version + 1} y requerirá nueva aprobación)",
                value=current_sql,
                height=180,
                key=f"sql_editor_{hitl_run_id}_{version}",
            )
            save_col, cancel_col = st.columns([1, 1])
            with save_col:
                if st.button(
                    f"Guardar versión v{version + 1}",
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
                            st.toast(f"Se creó la propuesta v{version + 1}. Revisala y aprobala para ejecutar.")
                            st.rerun()
                        except ApiClientError as exc:
                            st.error(f"No se pudo guardar la edición ({exc.status_code}): {exc.detail}")
            with cancel_col:
                if st.button(
                    "Cancelar edición",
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
    """Renderiza la pantalla principal de Chat Analítico con progreso SSE, HITL y artefactos."""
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
    artifacts: list[dict[str, Any]] = detail.get("artifacts") or []
    pending_hitl: dict[str, Any] | None = detail.get("pending_hitl")
    active_job_run_id: str | None = (
        st.session_state.pop("active_stream_job_id", None)
        or detail.get("active_job_run_id")
    )

    # Encabezado limpio del hilo
    head_left, head_right = st.columns([4, 1])
    with head_left:
        st.markdown(f"### {thread['title']}")
        st.caption(
            f"Hilo `{session_id}` · Proveedor activo: **{selected_provider}** · "
            f"{len(messages)} mensajes · {len(artifacts)} entregables"
        )
    with head_right:
        if st.button("Actualizar", key=f"refresh_thread_{session_id}", use_container_width=True):
            st.rerun()

    # Historial de conversación
    if not messages and not active_job_run_id and not pending_hitl:
        st.markdown(
            """
            <div class="nw-empty-state">
                <strong>Listo para analizar Northwind.</strong><br/>
                Podés pedir consultas de negocio, gráficos interactivos, exportaciones a Excel
                o reportes ejecutivos completos.
            </div>
            """,
            unsafe_allow_html=True,
        )

    for msg in messages:
        with st.chat_message(msg["role"]):
            st.markdown(msg["content"])

    # Entregables persistidos en este hilo (abribles en la misma pantalla)
    if artifacts:
        st.markdown("#### Entregables generados en esta conversación")
        for idx, art in enumerate(artifacts):
            _render_artifact_card(
                client,
                art,
                expanded_by_default=(idx == len(artifacts) - 1),
            )

    # Si hay una ejecución en curso (o recién encolada), seguir su stream SSE en vivo
    if active_job_run_id:
        with st.chat_message("assistant"):
            outcome = _consume_live_stream(client, active_job_run_id)
            if outcome.get("event") == "job_error":
                st.error(outcome.get("error") or "Error inesperado ejecutando el agente.")
        st.rerun()

    # Si existe una propuesta HITL pendiente, mostrar la tarjeta inline y pausar input
    if pending_hitl is not None:
        _render_hitl_panel(client, session_id, pending_hitl)
        st.chat_input(
            "Resolvé la revisión humana (HITL) pendiente antes de enviar otro mensaje...",
            disabled=True,
        )
        return

    # Input libre de chat
    user_prompt = st.chat_input("Escribí tu consulta analítica, pedido de gráfico, Excel o reporte...")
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