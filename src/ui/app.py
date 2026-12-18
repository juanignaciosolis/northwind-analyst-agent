from __future__ import annotations

import os
from typing import Any

import streamlit as st

from src.ui.api_client import ApiClientError, NorthwindApiClient
from src.ui.views.chat_view import render_chat_view
from src.ui.views.observability_view import render_observability_view

st.set_page_config(
    page_title="Northwind Analyst Agent",
    page_icon="📊",
    layout="wide",
    initial_sidebar_state="expanded",
)

SOBRIO_CSS = """
<style>
.block-container {
    padding-top: 1.5rem;
    padding-bottom: 2rem;
}
.nw-empty-state {
    border: 1px dashed rgba(148, 163, 184, 0.35);
    border-radius: 10px;
    padding: 1.4rem 1.6rem;
    background: rgba(30, 41, 59, 0.45);
    color: #cbd5e1;
    margin: 1rem 0;
}
.nw-badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 0.75rem;
    font-weight: 600;
    background: rgba(59, 130, 246, 0.18);
    color: #93c5fd;
    border: 1px solid rgba(59, 130, 246, 0.35);
}
</style>
"""
st.markdown(SOBRIO_CSS, unsafe_allow_html=True)


def _get_client() -> NorthwindApiClient:
    """Construye el cliente HTTP usando el JWT guardado en la sesión de Streamlit."""
    return NorthwindApiClient(
        base_url=os.getenv("API_BASE_URL", "http://localhost:8000"),
        token=st.session_state.get("auth_token"),
    )


def _logout() -> None:
    """Limpia únicamente el estado efímero de la interfaz."""
    for key in (
        "auth_token",
        "auth_user",
        "available_providers",
        "active_session_id",
        "active_stream_job_id",
        "artifact_content_cache",
        "artifact_download_cache",
        "nav_page",
    ):
        st.session_state.pop(key, None)


def _render_login_screen() -> None:
    """Pantalla de ingreso limpia conectada a `POST /auth/login`."""
    client = _get_client()
    health = client.health_ready()

    _, center, _ = st.columns([1.2, 1.6, 1.2])
    with center:
        st.markdown("## Northwind Analyst Agent")
        st.caption("Plataforma analítica conversacional con trazabilidad, HITL y observabilidad.")

        if health.get("http_status") == 200:
            st.success("API conectada y lista")
        else:
            st.error(
                f"API no disponible ({client.base_url}) — estado: {health.get('status')}"
            )

        with st.form("login_form", clear_on_submit=False):
            username = st.text_input("Usuario", placeholder="admin o analista")
            password = st.text_input("Contraseña", type="password")
            submitted = st.form_submit_button("Ingresar", type="primary", use_container_width=True)

            if submitted:
                if not username.strip() or not password:
                    st.warning("Completá usuario y contraseña.")
                else:
                    try:
                        resp = client.login(username.strip(), password)
                        st.session_state["auth_token"] = resp["access_token"]
                        st.session_state["auth_user"] = resp["user"]
                        st.session_state["available_providers"] = resp.get("available_providers") or ["GEMINI"]
                        st.session_state["nav_page"] = "Chat Analítico"
                        st.rerun()
                    except ApiClientError as exc:
                        st.error(exc.detail)


def _render_sidebar(client: NorthwindApiClient, user: dict[str, Any]) -> tuple[str, str | None, str]:
    """Renderiza navegación, selector Gemini/OpenAI, gestor de hilos y memoria."""
    is_admin = user.get("app_role") == "admin"
    available_providers: list[str] = st.session_state.get("available_providers") or ["GEMINI"]

    with st.sidebar:
        st.markdown(f"### {user.get('display_name', user.get('username'))}")
        st.markdown(
            f"<span class='nw-badge'>{user.get('app_role', 'user').upper()}</span> "
            f"&nbsp; <small style='color:#94a3b8'>rol agente: {user.get('agent_role')}</small>",
            unsafe_allow_html=True,
        )
        if st.button("Cerrar sesión", use_container_width=True):
            _logout()
            st.rerun()

        st.divider()

        # Navegación entre pantallas principales
        pages = ["Chat Analítico", "Monitoreo y Observabilidad"] if is_admin else ["Chat Analítico"]
        current_page = st.radio(
            "Pantalla",
            options=pages,
            index=pages.index(st.session_state.get("nav_page", "Chat Analítico"))
            if st.session_state.get("nav_page") in pages
            else 0,
            key="nav_page",
        )

        st.divider()

        # Selector de proveedor LLM (Gemini / OpenAI)
        default_provider = st.session_state.get("selected_provider", available_providers[0])
        if default_provider not in available_providers:
            default_provider = available_providers[0]

        selected_provider = st.selectbox(
            "Proveedor LLM",
            options=available_providers,
            index=available_providers.index(default_provider),
            key="selected_provider_widget",
        )
        st.session_state["selected_provider"] = selected_provider

        active_session_id: str | None = st.session_state.get("active_session_id")

        # Gestor de hilos de conversación
        if current_page == "Chat Analítico":
            st.divider()
            st.markdown("#### Conversaciones")

            if st.button("+ Nueva conversación", type="primary", use_container_width=True):
                try:
                    created = client.create_thread(
                        title="Nueva conversación",
                        provider=selected_provider,
                    )
                    st.session_state["active_session_id"] = created["session_id"]
                    st.rerun()
                except ApiClientError as exc:
                    st.error(exc.detail)

            thread_search = st.text_input(
                "Filtrar hilos",
                placeholder="Buscar por título...",
                label_visibility="collapsed",
                key="sidebar_thread_search",
            )

            try:
                threads = client.list_threads(search=thread_search or None)
            except ApiClientError as exc:
                if exc.status_code == 401:
                    _logout()
                    st.rerun()
                st.error(f"Error cargando hilos: {exc.detail}")
                threads = []

            if not threads and not thread_search:
                try:
                    created = client.create_thread(
                        title="Nueva conversación",
                        provider=selected_provider,
                    )
                    threads = [created]
                    st.session_state["active_session_id"] = created["session_id"]
                    active_session_id = created["session_id"]
                except ApiClientError:
                    pass

            if threads and (not active_session_id or all(t["session_id"] != active_session_id for t in threads)):
                active_session_id = threads[0]["session_id"]
                st.session_state["active_session_id"] = active_session_id

            for t in threads:
                sid = t["session_id"]
                hitl_flag = " [HITL]" if t.get("has_pending_hitl") else ""
                label = f"{t['title'][:30]}{hitl_flag}"
                btn_type = "primary" if sid == active_session_id else "secondary"
                if st.button(label, key=f"thread_btn_{sid}", type=btn_type, use_container_width=True):
                    st.session_state["active_session_id"] = sid
                    if t.get("provider") in available_providers:
                        st.session_state["selected_provider"] = t["provider"]
                    st.rerun()

            # Acciones sobre el hilo activo (renombrar / eliminar)
            if active_session_id:
                active_thread = next((t for t in threads if t["session_id"] == active_session_id), None)
                if active_thread is not None:
                    with st.expander("Opciones del hilo", expanded=False):
                        new_title = st.text_input(
                            "Renombrar",
                            value=active_thread["title"],
                            key=f"rename_input_{active_session_id}",
                        )
                        c_save, c_del = st.columns(2)
                        with c_save:
                            if st.button("Guardar", key=f"save_title_{active_session_id}", use_container_width=True):
                                try:
                                    client.update_thread(
                                        active_session_id,
                                        title=new_title,
                                        provider=selected_provider,
                                    )
                                    st.rerun()
                                except ApiClientError as exc:
                                    st.error(exc.detail)
                        with c_del:
                            if st.button("Eliminar", key=f"del_thread_{active_session_id}", use_container_width=True):
                                try:
                                    client.delete_thread(active_session_id)
                                    st.session_state.pop("active_session_id", None)
                                    st.rerun()
                                except ApiClientError as exc:
                                    st.error(exc.detail)

            # Memoria persistente del usuario
            with st.expander("Mi Memoria", expanded=False):
                try:
                    memories = client.list_memory(session_id=active_session_id, limit=25)
                except ApiClientError as exc:
                    st.caption(f"Error: {exc.detail}")
                    memories = []

                if not memories:
                    st.caption("Sin reglas o preferencias guardadas.")
                else:
                    for mem in memories:
                        st.markdown(f"**{mem['key']}** (`{mem['kind']}`)")
                        st.caption(str(mem["value"])[:140])
                        if st.button("Eliminar", key=f"del_mem_{mem['memory_id']}"):
                            try:
                                client.delete_memory(mem["memory_id"])
                                st.rerun()
                            except ApiClientError as exc:
                                st.error(exc.detail)

        st.divider()
        health = client.health_ready()
        if health.get("http_status") == 200:
            st.caption("Estado API: OK")
        else:
            st.caption(f"Estado API: {health.get('status')}")

    return current_page, active_session_id, selected_provider


def main() -> None:
    """Entrypoint principal de la aplicación web Streamlit."""
    if not st.session_state.get("auth_token"):
        _render_login_screen()
        return

    client = _get_client()
    user = st.session_state.get("auth_user")
    if not user:
        try:
            me = client.get_me()
            user = me["user"]
            st.session_state["auth_user"] = user
            st.session_state["available_providers"] = me.get("available_providers") or ["GEMINI"]
        except ApiClientError:
            _logout()
            st.rerun()

    page, active_session_id, selected_provider = _render_sidebar(client, user)

    if page == "Monitoreo y Observabilidad":
        if user.get("app_role") != "admin":
            st.error("Acceso restringido a administradores.")
        else:
            render_observability_view(client)
    else:
        render_chat_view(client, active_session_id, selected_provider)


if __name__ == "__main__":
    main()