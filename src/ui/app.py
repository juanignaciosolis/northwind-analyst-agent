from __future__ import annotations

import base64
import os
from pathlib import Path
from typing import Any

import streamlit as st

from src.ui.api_client import ApiClientError, NorthwindApiClient
from src.ui.views.chat_view import render_chat_view
from src.ui.views.observability_view import render_observability_view

REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_LOGO_CANDIDATE_DIRS = (
    REPO_ROOT / "src" / "agent" / "skills" / "northwind-dw-reporting" / "assets",
    REPO_ROOT / "src" / "ui" / "assets",
    REPO_ROOT / "assets",
)
_LOGO_EXTS = (".png", ".jpeg", ".jpg", ".webp", ".svg")


def _find_logo_path() -> Path | None:
    """Localiza el archivo del logo sin importar módulos del dominio."""
    for folder in _LOGO_CANDIDATE_DIRS:
        if not folder.exists() or not folder.is_dir():
            continue
        for ext in _LOGO_EXTS:
            candidate = folder / f"northwind-logo{ext}"
            if candidate.is_file():
                return candidate
        for file_path in sorted(folder.iterdir()):
            if (
                file_path.is_file()
                and file_path.suffix.lower() in _LOGO_EXTS
                and any(tag in file_path.stem.lower() for tag in ("logo", "northwind"))
            ):
                return file_path
    return None


def _logo_data_uri() -> str | None:
    """Devuelve el logo codificado en base64 para renderizado limpio en HTML."""
    logo_path = _find_logo_path()
    if logo_path is None:
        return None
    mime_map = {
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
        ".svg": "image/svg+xml",
    }
    mime = mime_map.get(logo_path.suffix.lower(), "image/png")
    encoded = base64.b64encode(logo_path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


_LOGO_FILE = _find_logo_path()

st.set_page_config(
    page_title="Northwind Analyst",
    page_icon=str(_LOGO_FILE) if _LOGO_FILE else "📊",
    layout="wide",
    initial_sidebar_state="auto",
)

APP_CSS = """
<style>
@import url('https://fonts.googleapis.com/css2?family=Inter:wght@400;500;600;700&display=swap');

:root {
    --bg-base: #09090b;
    --bg-sidebar: #0e0e11;
    --bg-surface: #141417;
    --bg-elevated: #1c1c21;
    --border-subtle: #27272a;
    --border-strong: #3f3f46;
    --text-primary: #fafafa;
    --text-body: #e4e4e7;
    --text-muted: #a1a1aa;
    --accent: #ea580c;
    --accent-soft: rgba(234, 88, 12, 0.16);
}

html, body, [class*="css"] {
    font-family: 'Inter', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
    color: var(--text-body);
}

.stApp {
    background: radial-gradient(circle at 15% 0%, rgba(255, 255, 255, 0.035), transparent 40%),
                radial-gradient(circle at 85% 5%, rgba(234, 88, 12, 0.05), transparent 34%),
                var(--bg-base);
}

header[data-testid="stHeader"] {
    background: rgba(9, 9, 11, 0.88) !important;
    backdrop-filter: blur(8px);
    border-bottom: 1px solid var(--border-subtle);
}

/* Espacio superior seguro para que nada quede tapado por la barra superior de Streamlit */
.block-container {
    padding-top: 3.75rem !important;
    padding-bottom: 2.5rem !important;
    max-width: 1280px;
}

section[data-testid="stSidebar"] {
    background: var(--bg-sidebar) !important;
    border-right: 1px solid var(--border-subtle);
}
section[data-testid="stSidebar"] > div:first-child {
    padding-top: 1.25rem;
    padding-left: 1rem;
    padding-right: 1rem;
}

/* Tipografía y contraste alto en todos los controles */
h1, h2, h3, h4, h5 {
    color: var(--text-primary) !important;
    letter-spacing: -0.02em;
}
p, li, label, span {
    color: var(--text-body);
}
small, .stCaption, [data-testid="stCaptionContainer"] p {
    color: var(--text-muted) !important;
}
code {
    color: #f4f4f5 !important;
    background-color: #27272a !important;
    border: 1px solid #3f3f46;
    border-radius: 5px;
    padding: 0.1rem 0.35rem;
    font-size: 0.86em;
}

/* Landing / Login */
.nw-hero {
    background: linear-gradient(155deg, #141417 0%, #101013 100%);
    border: 1px solid var(--border-subtle);
    border-radius: 20px;
    padding: 2rem 2.2rem;
    box-shadow: 0 24px 60px rgba(0, 0, 0, 0.65);
    margin-bottom: 1.25rem;
}
.nw-hero-top {
    display: flex;
    align-items: center;
    gap: 1.25rem;
    margin-bottom: 1.25rem;
}
.nw-logo-card {
    background: #ffffff;
    border-radius: 16px;
    padding: 10px 14px;
    box-shadow: 0 8px 24px rgba(0, 0, 0, 0.5);
    flex-shrink: 0;
}
.nw-logo-card img {
    height: 76px;
    width: auto;
    display: block;
    object-fit: contain;
}
.nw-eyebrow {
    display: inline-block;
    font-size: 0.72rem;
    font-weight: 700;
    letter-spacing: 0.09em;
    text-transform: uppercase;
    color: #fdba74 !important;
    background: var(--accent-soft);
    border: 1px solid rgba(251, 146, 60, 0.35);
    padding: 4px 10px;
    border-radius: 999px;
    margin-bottom: 0.55rem;
}
.nw-hero h1 {
    margin: 0;
    font-size: 2rem;
    line-height: 1.2;
    color: var(--text-primary) !important;
}
.nw-hero p {
    margin: 0.65rem 0 0 0;
    color: #d4d4d8 !important;
    font-size: 0.96rem;
    line-height: 1.6;
}
.nw-features {
    display: grid;
    grid-template-columns: repeat(2, minmax(0, 1fr));
    gap: 0.85rem;
    margin-top: 1.25rem;
}
.nw-feature-card {
    background: #18181b;
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 0.95rem 1.05rem;
}
.nw-feature-card strong {
    display: block;
    color: var(--text-primary) !important;
    font-size: 0.92rem;
    margin-bottom: 0.25rem;
}
.nw-feature-card span {
    color: var(--text-muted) !important;
    font-size: 0.83rem;
    line-height: 1.45;
}

/* Sidebar brand */
.nw-sidebar-brand {
    display: flex;
    align-items: center;
    gap: 0.75rem;
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 0.7rem 0.85rem;
    margin-bottom: 0.7rem;
}
.nw-sidebar-logo {
    background: #ffffff;
    border-radius: 10px;
    padding: 5px 7px;
    flex-shrink: 0;
}
.nw-sidebar-logo img {
    height: 38px;
    width: auto;
    display: block;
}
.nw-sidebar-title {
    font-size: 0.95rem;
    font-weight: 700;
    color: var(--text-primary) !important;
    line-height: 1.2;
}
.nw-sidebar-sub {
    font-size: 0.76rem;
    color: var(--text-muted) !important;
    margin-top: 2px;
}

/* Badges & pills */
.nw-badge {
    display: inline-block;
    padding: 2px 9px;
    border-radius: 999px;
    font-size: 0.72rem;
    font-weight: 600;
    background: #27272a;
    color: #f4f4f5 !important;
    border: 1px solid #3f3f46;
}
.nw-badge-warm {
    background: var(--accent-soft);
    color: #fdba74 !important;
    border: 1px solid rgba(251, 146, 60, 0.4);
}
.nw-chat-header {
    background: linear-gradient(145deg, #141417 0%, #111114 100%);
    border: 1px solid var(--border-subtle);
    border-radius: 16px;
    padding: 1rem 1.25rem;
    margin-bottom: 1rem;
}
.nw-empty-state {
    border: 1px solid var(--border-subtle);
    border-radius: 16px;
    padding: 1.45rem 1.65rem;
    background: var(--bg-surface);
    color: var(--text-body);
    margin: 0.5rem 0 1.15rem 0;
}
.nw-pill-row {
    display: flex;
    flex-wrap: wrap;
    gap: 0.45rem;
    margin: 0.55rem 0 0.75rem 0;
}
.nw-pill {
    display: inline-flex;
    align-items: center;
    gap: 0.35rem;
    padding: 4px 10px;
    border-radius: 999px;
    font-size: 0.78rem;
    font-weight: 500;
    background: #1c1c21;
    border: 1px solid #3f3f46;
    color: #f4f4f5 !important;
}
.nw-pill-accent {
    background: var(--accent-soft);
    border-color: rgba(251, 146, 60, 0.42);
    color: #fed7aa !important;
}
.nw-pill-warn {
    background: rgba(234, 179, 8, 0.16);
    border-color: rgba(250, 204, 21, 0.42);
    color: #fef08a !important;
}
.nw-pill-ok {
    background: rgba(34, 197, 94, 0.16);
    border-color: rgba(74, 222, 128, 0.42);
    color: #bbf7d0 !important;
}
.nw-pill-err {
    background: rgba(239, 68, 68, 0.18);
    border-color: rgba(248, 113, 113, 0.45);
    color: #fecaca !important;
}

/* Métricas legibles sin cortes "..." */
div[data-testid="stMetric"] {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 0.85rem 1rem;
}
div[data-testid="stMetricLabel"] p {
    color: var(--text-muted) !important;
    font-size: 0.82rem !important;
    font-weight: 500 !important;
    white-space: normal !important;
}
div[data-testid="stMetricValue"] {
    font-size: 1.32rem !important;
    line-height: 1.25 !important;
    color: var(--text-primary) !important;
    white-space: normal !important;
    overflow: visible !important;
    text-overflow: unset !important;
    word-break: break-word !important;
}

/* Burbujas de chat y expanders */
div[data-testid="stChatMessage"] {
    background: var(--bg-surface);
    border: 1px solid var(--border-subtle);
    border-radius: 14px;
    padding: 0.95rem 1.1rem;
    margin-bottom: 0.8rem;
}
div[data-testid="stExpander"] {
    background: #111114;
    border: 1px solid var(--border-subtle);
    border-radius: 12px;
}
div[data-testid="stExpander"] summary p {
    color: var(--text-primary) !important;
    font-weight: 500;
}

/* Botones con contraste garantizado */
.stButton > button {
    border-radius: 10px;
    font-weight: 500;
    border: 1px solid var(--border-strong);
    background-color: var(--bg-elevated);
    color: var(--text-primary) !important;
    transition: border-color 0.15s ease, background-color 0.15s ease;
}
.stButton > button:hover {
    border-color: #71717a;
    background-color: #27272a;
    color: #ffffff !important;
}
.stButton > button[kind="primary"] {
    background-color: var(--accent) !important;
    border-color: var(--accent) !important;
    color: #ffffff !important;
}
.stButton > button[kind="primary"]:hover {
    background-color: #c2410c !important;
    border-color: #c2410c !important;
}

/* Hilo seleccionado en la sidebar: diferenciado sin repetir el naranja del CTA */
section[data-testid="stSidebar"] .stButton > button:disabled {
    opacity: 1 !important;
    background-color: #1f1f24 !important;
    border: 1px solid #3f3f46 !important;
    border-left: 3px solid var(--accent) !important;
    color: #ffffff !important;
    font-weight: 600 !important;
    cursor: default !important;
}

/* Tarjeta de veredicto Quality Gate */
.nw-gate-banner {
    border-radius: 14px;
    padding: 1.05rem 1.25rem;
    margin: 0.75rem 0 1rem 0;
    border: 1px solid var(--border-subtle);
}
.nw-gate-pass {
    background: rgba(22, 163, 74, 0.12);
    border-color: rgba(74, 222, 128, 0.4);
}
.nw-gate-fail {
    background: rgba(220, 38, 38, 0.14);
    border-color: rgba(248, 113, 113, 0.45);
}

/* Responsive: tablet y smartphone */
@media (max-width: 768px) {
    .block-container {
        padding-top: 3.1rem !important;
        padding-left: 0.75rem !important;
        padding-right: 0.75rem !important;
    }
    .nw-hero {
        padding: 1.25rem 1.15rem;
        border-radius: 16px;
    }
    .nw-hero-top {
        flex-direction: column;
        align-items: flex-start;
        gap: 0.85rem;
    }
    .nw-hero h1 {
        font-size: 1.45rem;
    }
    .nw-features {
        grid-template-columns: 1fr;
    }
    .nw-chat-header {
        padding: 0.85rem 1rem;
    }
    div[data-testid="stMetric"] {
        padding: 0.65rem 0.75rem;
    }
    div[data-testid="stMetricValue"] {
        font-size: 1.12rem !important;
    }
    .stButton > button {
        min-height: 2.65rem;
    }
}
</style>
"""
st.markdown(APP_CSS, unsafe_allow_html=True)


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
        "pending_prompt_suggestion",
    ):
        st.session_state.pop(key, None)


def _render_landing_login() -> None:
    """Landing responsive en tonos negro/grafito con logo y acceso."""
    client = _get_client()
    health = client.health_ready()
    logo_uri = _logo_data_uri()
    logo_block = (
        f'<div class="nw-logo-card"><img src="{logo_uri}" alt="Northwind Logo" /></div>'
        if logo_uri
        else ""
    )

    left_col, right_col = st.columns([1.45, 1.0], gap="large")

    with left_col:
        st.markdown(
            f"""
            <div class="nw-hero">
              <div class="nw-hero-top">
                {logo_block}
                <div>
                  <span class="nw-eyebrow">Data Warehouse · AI Analytics</span>
                  <h1>Northwind Analyst Agent</h1>
                  <p>
                    Consultá métricas comerciales, generá visualizaciones interactivas,
                    exportá planillas Excel y compilá reportes ejecutivos directamente
                    sobre tu Data Warehouse PostgreSQL.
                  </p>
                </div>
              </div>
              <div class="nw-features">
                <div class="nw-feature-card">
                  <strong>Consultas SQL seguras</strong>
                  <span>Solo lectura validada sobre el esquema estrella de Northwind con revisión humana (HITL) ante consultas pesadas.</span>
                </div>
                <div class="nw-feature-card">
                  <strong>Entregables por respuesta</strong>
                  <span>Gráficos Plotly, planillas Excel y reportes ejecutivos HTML anclados directamente en cada turno.</span>
                </div>
                <div class="nw-feature-card">
                  <strong>Memoria persistente</strong>
                  <span>Conserva el historial de cada hilo y recuerda tus reglas de negocio y preferencias por usuario.</span>
                </div>
                <div class="nw-feature-card">
                  <strong>Observabilidad y Evals</strong>
                  <span>Gantt interactivo paso a paso, auditoría de decisiones, costos en USD y Quality Gates de evaluación.</span>
                </div>
              </div>
            </div>
            """,
            unsafe_allow_html=True,
        )

    with right_col:
        with st.container(border=True):
            st.markdown("### Iniciar sesión")
            st.caption("Ingresá con tu cuenta para acceder a tus conversaciones y entregables.")

            if health.get("http_status") == 200:
                st.success("Servicio operativo y conectado a Northwind DW")
            else:
                st.error(
                    f"API no disponible ({client.base_url}) — estado: {health.get('status')}"
                )

            with st.form("login_form", clear_on_submit=False):
                username = st.text_input("Usuario", placeholder="admin o analista")
                password = st.text_input("Contraseña", type="password", placeholder="••••••••")
                submitted = st.form_submit_button(
                    "Entrar al espacio de trabajo",
                    type="primary",
                    use_container_width=True,
                )

                if submitted:
                    if not username.strip() or not password:
                        st.warning("Completá usuario y contraseña.")
                    else:
                        try:
                            resp = client.login(username.strip(), password)
                            st.session_state["auth_token"] = resp["access_token"]
                            st.session_state["auth_user"] = resp["user"]
                            st.session_state["available_providers"] = resp.get(
                                "available_providers"
                            ) or ["GEMINI"]
                            st.session_state["nav_page"] = "Chat Analítico"
                            st.rerun()
                        except ApiClientError as exc:
                            st.error(exc.detail)


def _render_sidebar(
    client: NorthwindApiClient,
    user: dict[str, Any],
) -> tuple[str, str | None, str]:
    """Renderiza barra lateral limpia con logo, perfil, navegación, hilos, memoria y limpieza."""
    # Aplicar reseteos pendientes ANTES de instanciar cualquier widget
    if st.session_state.pop("_reset_delete_threads_ui", False):
        st.session_state["confirm_delete_all_threads"] = False
        st.session_state["also_delete_all_memories"] = False

    pending_toast = st.session_state.pop("_app_toast_msg", None)
    if pending_toast:
        st.toast(pending_toast)

    is_admin = user.get("app_role") == "admin"
    available_providers: list[str] = st.session_state.get("available_providers") or ["GEMINI"]
    logo_uri = _logo_data_uri()

    with st.sidebar:
        logo_html = (
            f'<div class="nw-sidebar-logo"><img src="{logo_uri}" alt="Northwind" /></div>'
            if logo_uri
            else ""
        )
        role_badge_cls = "nw-badge nw-badge-warm" if is_admin else "nw-badge"
        st.markdown(
            f"""
            <div class="nw-sidebar-brand">
              {logo_html}
              <div>
                <div class="nw-sidebar-title">Northwind Analyst</div>
                <div class="nw-sidebar-sub">{user.get('display_name', user.get('username'))}</div>
              </div>
            </div>
            <div style="margin-bottom: 0.7rem; display:flex; align-items:center; gap:8px;">
              <span class="{role_badge_cls}">{user.get('app_role', 'user').upper()}</span>
              <span style="color:#a1a1aa; font-size:0.82rem;">{user.get('username')}</span>
            </div>
            """,
            unsafe_allow_html=True,
        )

        if st.button("Cerrar sesión", use_container_width=True):
            _logout()
            st.rerun()

        st.divider()

        pages = ["Chat Analítico", "Monitoreo y Observabilidad"] if is_admin else ["Chat Analítico"]
        current_page = st.radio(
            "Navegación",
            options=pages,
            index=pages.index(st.session_state.get("nav_page", "Chat Analítico"))
            if st.session_state.get("nav_page") in pages
            else 0,
            key="nav_page",
        )

        st.divider()

        default_provider = st.session_state.get("selected_provider", available_providers[0])
        if default_provider not in available_providers:
            default_provider = available_providers[0]

        selected_provider = st.selectbox(
            "Modelo / Proveedor",
            options=available_providers,
            index=available_providers.index(default_provider),
            key="selected_provider_widget",
        )
        st.session_state["selected_provider"] = selected_provider

        active_session_id: str | None = st.session_state.get("active_session_id")

        if current_page == "Chat Analítico":
            st.divider()
            st.markdown("#### Conversaciones")

            if st.button("+ Nueva conversación", type="primary", use_container_width=True):
                try:
                    existing_threads = client.list_threads()
                    reusable_sid = None
                    for cand in existing_threads:
                        if cand.get("title") == "Nueva conversación":
                            detail = client.get_thread(cand["session_id"])
                            if not (detail.get("messages") or []) and not detail.get("pending_hitl"):
                                reusable_sid = cand["session_id"]
                                break

                    if reusable_sid:
                        st.session_state["active_session_id"] = reusable_sid
                    else:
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
                placeholder="Buscar conversación...",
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

            if threads and (
                not active_session_id
                or all(t["session_id"] != active_session_id for t in threads)
            ):
                active_session_id = threads[0]["session_id"]
                st.session_state["active_session_id"] = active_session_id

            for t in threads:
                sid = t["session_id"]
                is_active = sid == active_session_id
                raw_title = t["title"].strip()
                display_title = "Chat sin título" if raw_title == "Nueva conversación" else raw_title
                hitl_flag = " · HITL" if t.get("has_pending_hitl") else ""
                label = f"{display_title[:28]}{hitl_flag}"
                if st.button(
                    label,
                    key=f"thread_btn_{sid}",
                    type="secondary",
                    disabled=is_active,
                    use_container_width=True,
                ):
                    st.session_state["active_session_id"] = sid
                    if t.get("provider") in available_providers:
                        st.session_state["selected_provider"] = t["provider"]
                    st.rerun()

            if active_session_id:
                active_thread = next(
                    (t for t in threads if t["session_id"] == active_session_id),
                    None,
                )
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

            with st.expander("Mi Memoria", expanded=False):
                try:
                    memories = client.list_memory(limit=50)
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

            with st.expander("🗑️ Limpiar conversaciones", expanded=False):
                st.caption(
                    "Elimina todas las conversaciones de tu usuario para arrancar limpio."
                )
                also_del_mem = st.checkbox(
                    "Borrar también mi memoria guardada",
                    value=False,
                    key="also_delete_all_memories",
                )
                confirm_del_threads = st.checkbox(
                    "Confirmo eliminar todas mis conversaciones",
                    value=False,
                    key="confirm_delete_all_threads",
                )
                if st.button(
                    "🗑️ Eliminar todas",
                    type="primary",
                    disabled=not confirm_del_threads,
                    key="btn_delete_all_threads",
                    use_container_width=True,
                ):
                    try:
                        all_user_threads = client.list_threads(include_archived=True)
                        deleted_threads = 0
                        for th in all_user_threads:
                            client.delete_thread(th["session_id"])
                            deleted_threads += 1

                        deleted_mems = 0
                        if also_del_mem:
                            all_mems = client.list_memory(limit=100)
                            for mem in all_mems:
                                client.delete_memory(mem["memory_id"])
                                deleted_mems += 1

                        st.session_state.pop("active_session_id", None)
                        st.session_state.pop("active_stream_job_id", None)
                        st.session_state.pop("artifact_content_cache", None)
                        st.session_state.pop("artifact_download_cache", None)
                        st.session_state["_reset_delete_threads_ui"] = True

                        msg = f"Usuario limpio: {deleted_threads} conversaciones eliminadas."
                        if also_del_mem:
                            msg += f" ({deleted_mems} memorias eliminadas)."
                        st.session_state["_app_toast_msg"] = msg
                        st.rerun()
                    except ApiClientError as exc:
                        st.error(f"Error al limpiar conversaciones: {exc.detail}")

        st.divider()
        health = client.health_ready()
        if health.get("http_status") == 200:
            st.caption("Estado del sistema: En línea")
        else:
            st.caption(f"Estado del sistema: {health.get('status')}")

    return current_page, active_session_id, selected_provider


def main() -> None:
    """Entrypoint principal de la aplicación web Streamlit."""
    if not st.session_state.get("auth_token"):
        _render_landing_login()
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