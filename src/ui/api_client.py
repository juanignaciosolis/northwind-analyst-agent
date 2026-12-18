from __future__ import annotations

from collections.abc import Iterator
import json
import os
from typing import Any

import httpx


class ApiClientError(RuntimeError):
    """Error estructurado devuelto por la API HTTP de Northwind."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class NorthwindApiClient:
    """Cliente HTTP síncrono sobre `httpx` para consumir FastAPI desde Streamlit.

    Mantiene la frontera estricta de C14: Streamlit nunca accede al dominio ni a
    PostgreSQL directamente; toda operación pasa por el contrato HTTP.
    """

    def __init__(
        self,
        base_url: str | None = None,
        token: str | None = None,
        *,
        timeout_seconds: float = 30.0,
    ) -> None:
        resolved_url = (
            base_url
            or os.getenv("API_BASE_URL")
            or "http://localhost:8000"
        )
        self.base_url = resolved_url.rstrip("/")
        self.token = token
        self.timeout_seconds = timeout_seconds

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    @staticmethod
    def _extract_error_detail(response: httpx.Response) -> str:
        try:
            payload = response.json()
            if isinstance(payload, dict) and "detail" in payload:
                detail = payload["detail"]
                return detail if isinstance(detail, str) else json.dumps(detail, ensure_ascii=False)
        except Exception:
            pass
        return response.text.strip() or f"Error HTTP {response.status_code}"

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Any:
        clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
        url = f"{self.base_url}{path}"
        try:
            with httpx.Client(timeout=timeout or self.timeout_seconds) as client:
                response = client.request(
                    method,
                    url,
                    headers=self._headers(),
                    json=json_body,
                    params=clean_params or None,
                )
        except httpx.RequestError as exc:
            raise ApiClientError(0, f"No se pudo conectar con la API ({self.base_url}): {exc}") from exc

        if response.status_code >= 400:
            raise ApiClientError(response.status_code, self._extract_error_detail(response))

        if not response.content:
            return None
        return response.json()

    # =========================================================================
    # Health & Auth
    # =========================================================================

    def health_ready(self) -> dict[str, Any]:
        """Consulta `/health/ready` tolerando 503 para mostrar el diagnóstico en UI."""
        url = f"{self.base_url}/health/ready"
        try:
            with httpx.Client(timeout=5.0) as client:
                response = client.get(url)
            return {"http_status": response.status_code, **response.json()}
        except Exception as exc:
            return {"http_status": 0, "status": "unreachable", "checks": {"error": str(exc)}}

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Autentica credenciales en `POST /auth/login`."""
        return self._request(
            "POST",
            "/auth/login",
            json_body={"username": username, "password": password},
        )

    def get_me(self) -> dict[str, Any]:
        """Recupera perfil activo y proveedores habilitados desde `GET /auth/me`."""
        return self._request("GET", "/auth/me")

    # =========================================================================
    # Threads & Memory
    # =========================================================================

    def list_threads(
        self,
        *,
        include_archived: bool = False,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        """Lista los hilos persistidos del usuario."""
        return self._request(
            "GET",
            "/threads",
            params={"include_archived": include_archived, "search": search},
        )

    def create_thread(
        self,
        *,
        title: str = "Nueva conversación",
        provider: str = "GEMINI",
    ) -> dict[str, Any]:
        """Crea un hilo nuevo en `POST /threads`."""
        return self._request(
            "POST",
            "/threads",
            json_body={"title": title, "provider": provider},
        )

    def get_thread(self, session_id: str) -> dict[str, Any]:
        """Recupera mensajes, artefactos y estado HITL pendiente del hilo."""
        return self._request("GET", f"/threads/{session_id}")

    def update_thread(
        self,
        session_id: str,
        *,
        title: str | None = None,
        provider: str | None = None,
        is_archived: bool | None = None,
    ) -> dict[str, Any]:
        """Actualiza título, proveedor o archivo del hilo."""
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if provider is not None:
            body["provider"] = provider
        if is_archived is not None:
            body["is_archived"] = is_archived
        return self._request("PATCH", f"/threads/{session_id}", json_body=body)

    def delete_thread(self, session_id: str) -> dict[str, Any]:
        """Elimina un hilo del usuario."""
        return self._request("DELETE", f"/threads/{session_id}")

    def list_memory(self, *, session_id: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        """Lista las memorias activas del usuario."""
        return self._request(
            "GET",
            "/memory",
            params={"session_id": session_id, "limit": limit},
        )

    def delete_memory(self, memory_id: str) -> dict[str, Any]:
        """Desactiva lógicamente una memoria del usuario."""
        return self._request("DELETE", f"/memory/{memory_id}")

    # =========================================================================
    # Runs, SSE en vivo & HITL
    # =========================================================================

    def start_run(
        self,
        session_id: str,
        *,
        message: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Encola un turno en `POST /threads/{session_id}/runs` (202 Accepted)."""
        body: dict[str, Any] = {"message": message}
        if provider:
            body["provider"] = provider
        return self._request("POST", f"/threads/{session_id}/runs", json_body=body)

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Consulta el snapshot HITL persistido (`GET /runs/{run_id}`)."""
        return self._request("GET", f"/runs/{run_id}")

    def send_hitl_decision(
        self,
        run_id: str,
        *,
        decision: str,
        action_id: str,
        proposal_version: int,
        args_hash: str,
        edited_args: dict[str, Any] | None = None,
        comment: str = "",
    ) -> dict[str, Any]:
        """Envía `approve`, `edit` o `reject` a `POST /runs/{run_id}/decisions`."""
        body: dict[str, Any] = {
            "decision": decision,
            "action_id": action_id,
            "proposal_version": proposal_version,
            "args_hash": args_hash,
            "comment": comment,
        }
        if edited_args is not None:
            body["edited_args"] = edited_args
        return self._request("POST", f"/runs/{run_id}/decisions", json_body=body)

    def resume_run(self, run_id: str) -> dict[str, Any]:
        """Encola la reanudación de un run aprobado (`POST /runs/{run_id}/resume`)."""
        return self._request("POST", f"/runs/{run_id}/resume")

    def stream_run_events(
        self,
        run_id: str,
        *,
        read_timeout_seconds: float = 240.0,
    ) -> Iterator[dict[str, Any]]:
        """Consume `GET /runs/{run_id}/events/stream` y produce cada evento SSE parseado."""
        url = f"{self.base_url}/runs/{run_id}/events/stream"
        timeout = httpx.Timeout(connect=10.0, read=read_timeout_seconds, write=10.0, pool=10.0)
        headers = self._headers({"Accept": "text/event-stream"})

        try:
            with httpx.Client(timeout=timeout) as client:
                with client.stream("GET", url, headers=headers) as response:
                    if response.status_code >= 400:
                        response.read()
                        raise ApiClientError(
                            response.status_code,
                            self._extract_error_detail(response),
                        )

                    event_name = "message"
                    data_lines: list[str] = []
                    for line in response.iter_lines():
                        if line == "":
                            if data_lines:
                                raw_data = "\n".join(data_lines)
                                try:
                                    parsed = json.loads(raw_data)
                                    if isinstance(parsed, dict):
                                        parsed.setdefault("event", event_name)
                                        yield parsed
                                except json.JSONDecodeError:
                                    yield {"event": event_name, "label": raw_data}
                            event_name = "message"
                            data_lines = []
                            continue
                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            event_name = line[len("event:"):].strip()
                        elif line.startswith("data:"):
                            data_lines.append(line[len("data:"):].strip())
        except httpx.RequestError as exc:
            raise ApiClientError(0, f"Se interrumpió el stream de eventos: {exc}") from exc

    # =========================================================================
    # Artifacts
    # =========================================================================

    def get_artifact_content(
        self,
        artifact_id: str,
        *,
        preview_rows: int = 50,
    ) -> dict[str, Any]:
        """Obtiene el HTML embebible o la vista previa tabular de un artefacto."""
        return self._request(
            "GET",
            f"/artifacts/{artifact_id}",
            params={"preview_rows": preview_rows},
        )

    def download_artifact_bytes(self, artifact_id: str) -> tuple[bytes, str]:
        """Descarga los bytes originales de un artefacto para `st.download_button`."""
        url = f"{self.base_url}/artifacts/{artifact_id}/download"
        try:
            with httpx.Client(timeout=30.0) as client:
                response = client.get(url, headers=self._headers())
        except httpx.RequestError as exc:
            raise ApiClientError(0, f"Error descargando artefacto: {exc}") from exc

        if response.status_code >= 400:
            raise ApiClientError(response.status_code, self._extract_error_detail(response))

        media_type = response.headers.get("content-type", "application/octet-stream")
        return response.content, media_type

    # =========================================================================
    # Observability (Solo Admin)
    # =========================================================================

    def obs_filter_options(self) -> dict[str, list[str]]:
        """Obtiene valores distintos para filtros del monitor."""
        return self._request("GET", "/observability/filters")

    def obs_summary(self, **filters: Any) -> dict[str, Any]:
        """Obtiene KPIs agregados del monitor."""
        return self._request("GET", "/observability/summary", params=filters)

    def obs_traces(self, **filters: Any) -> dict[str, Any]:
        """Lista trazas filtradas y paginadas."""
        return self._request("GET", "/observability/traces", params=filters)

    def obs_trace_detail(self, trace_id: str) -> dict[str, Any]:
        """Obtiene el drill-down completo de una traza."""
        return self._request("GET", f"/observability/traces/{trace_id}")

    def obs_eval_runs(self, *, limit: int = 50) -> list[dict[str, Any]]:
        """Obtiene el historial de corridas de evaluación offline."""
        return self._request("GET", "/observability/evals", params={"limit": limit})