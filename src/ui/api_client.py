from __future__ import annotations

from collections.abc import Iterator
import json
from typing import Any

import httpx


class ApiClientError(Exception):
    """Error estructurado devuelto por la API FastAPI o por fallos de red."""

    def __init__(self, status_code: int, detail: str) -> None:
        self.status_code = int(status_code)
        self.detail = str(detail)
        super().__init__(self.detail)


def _extract_error_detail(response: httpx.Response) -> str:
    """Extrae un mensaje legible desde respuestas de error JSON o texto plano."""
    try:
        payload = response.json()
    except Exception:
        text = response.text.strip()
        return text or f"Error HTTP {response.status_code}"

    if isinstance(payload, dict):
        detail = payload.get("detail")
        if isinstance(detail, str) and detail.strip():
            return detail.strip()
        if isinstance(detail, list) and detail:
            parts: list[str] = []
            for item in detail:
                if isinstance(item, dict):
                    loc = ".".join(str(x) for x in item.get("loc") or [])
                    msg = str(item.get("msg") or item)
                    parts.append(f"{loc}: {msg}" if loc else msg)
                else:
                    parts.append(str(item))
            return "; ".join(parts)
        if payload.get("message"):
            return str(payload["message"])
    return f"Error HTTP {response.status_code}"


class NorthwindApiClient:
    """Cliente HTTP síncrono para consumir la API FastAPI de Northwind desde Streamlit."""

    def __init__(
        self,
        base_url: str = "http://localhost:8000",
        token: str | None = None,
        timeout_s: float = 30.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.timeout_s = float(timeout_s)

    def _headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        headers: dict[str, str] = {}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        if extra:
            headers.update(extra)
        return headers

    def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: dict[str, Any] | None = None,
        timeout_s: float | None = None,
    ) -> Any:
        url = f"{self.base_url}{path}"
        timeout = self.timeout_s if timeout_s is None else float(timeout_s)
        try:
            with httpx.Client(timeout=timeout) as client:
                response = client.request(
                    method=method,
                    url=url,
                    headers=self._headers(),
                    params=params,
                    json=json_body,
                )
        except httpx.RequestError as exc:
            raise ApiClientError(
                0,
                f"No se pudo conectar con la API ({self.base_url}): {exc}",
            ) from exc

        if response.status_code >= 400:
            raise ApiClientError(response.status_code, _extract_error_detail(response))

        if not response.content:
            return {}
        try:
            return response.json()
        except Exception as exc:
            raise ApiClientError(
                response.status_code,
                f"Respuesta inválida de la API: {exc}",
            ) from exc

    # =========================================================================
    # Health
    # =========================================================================

    def health_live(self) -> dict[str, Any]:
        """Consulta el liveness probe sin lanzar excepciones ante cortes de red."""
        url = f"{self.base_url}/health/live"
        try:
            with httpx.Client(timeout=5.0) as client:
                response = client.get(url)
            data = response.json() if response.content else {}
            if not isinstance(data, dict):
                data = {"status": str(data)}
            data["http_status"] = response.status_code
            data.setdefault("status", "ok" if response.status_code == 200 else "error")
            return data
        except httpx.RequestError as exc:
            return {"http_status": 0, "status": "unreachable", "checks": {"error": str(exc)}}

    def health_ready(self) -> dict[str, Any]:
        """Consulta el readiness probe (PostgreSQL, proveedores y directorio de artefactos)."""
        url = f"{self.base_url}/health/ready"
        try:
            with httpx.Client(timeout=5.0) as client:
                response = client.get(url)
            try:
                data = response.json() if response.content else {}
            except Exception:
                data = {}
            if not isinstance(data, dict):
                data = {"status": str(data)}
            data["http_status"] = response.status_code
            data.setdefault("status", "ready" if response.status_code == 200 else "not_ready")
            return data
        except httpx.RequestError as exc:
            return {"http_status": 0, "status": "unreachable", "checks": {"error": str(exc)}}

    # =========================================================================
    # Auth
    # =========================================================================

    def login(self, username: str, password: str) -> dict[str, Any]:
        """Autentica credenciales y obtiene el JWT Bearer + perfil de usuario."""
        return self._request(
            "POST",
            "/auth/login",
            json_body={"username": username, "password": password},
        )

    def get_me(self) -> dict[str, Any]:
        """Recupera el perfil activo y los proveedores LLM disponibles."""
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
        """Lista los hilos de conversación del usuario autenticado."""
        params: dict[str, Any] = {"include_archived": include_archived}
        if search and search.strip():
            params["search"] = search.strip()
        return self._request("GET", "/threads", params=params)

    def create_thread(
        self,
        *,
        title: str = "Nueva conversación",
        provider: str = "GEMINI",
    ) -> dict[str, Any]:
        """Crea un nuevo hilo persistido en PostgreSQL."""
        return self._request(
            "POST",
            "/threads",
            json_body={"title": title, "provider": provider},
        )

    def get_thread(self, session_id: str) -> dict[str, Any]:
        """Obtiene cabecera, mensajes con artefactos anclados y estado HITL del hilo."""
        return self._request("GET", f"/threads/{session_id}")

    def update_thread(
        self,
        session_id: str,
        *,
        title: str | None = None,
        provider: str | None = None,
        is_archived: bool | None = None,
    ) -> dict[str, Any]:
        """Actualiza título, proveedor LLM o estado de archivo del hilo."""
        body: dict[str, Any] = {}
        if title is not None:
            body["title"] = title
        if provider is not None:
            body["provider"] = provider
        if is_archived is not None:
            body["is_archived"] = is_archived
        return self._request("PATCH", f"/threads/{session_id}", json_body=body)

    def delete_thread(self, session_id: str) -> dict[str, Any]:
        """Elimina un hilo del usuario junto con sus mensajes, artefactos y HITL."""
        return self._request("DELETE", f"/threads/{session_id}")

    def list_memory(
        self,
        *,
        session_id: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        """Lista las memorias persistentes activas del usuario."""
        params: dict[str, Any] = {"limit": int(limit)}
        if session_id:
            params["session_id"] = session_id
        return self._request("GET", "/memory", params=params)

    def delete_memory(self, memory_id: str) -> dict[str, Any]:
        """Desactiva lógicamente una memoria perteneciente al usuario."""
        return self._request("DELETE", f"/memory/{memory_id}")

    def clear_user_conversations(self, *, include_memory: bool = False) -> dict[str, int]:
        """Elimina todas las conversaciones del usuario (y opcionalmente toda su memoria)."""
        threads = self.list_threads(include_archived=True)
        deleted_threads = 0
        for th in threads:
            self.delete_thread(th["session_id"])
            deleted_threads += 1

        deleted_memories = 0
        if include_memory:
            while True:
                batch = self.list_memory(limit=100)
                if not batch:
                    break
                for mem in batch:
                    self.delete_memory(mem["memory_id"])
                    deleted_memories += 1
                if len(batch) < 100:
                    break

        return {
            "threads": deleted_threads,
            "memories": deleted_memories,
        }

    # =========================================================================
    # Runs, SSE & HITL
    # =========================================================================

    def start_run(
        self,
        session_id: str,
        *,
        message: str,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Encola un turno del agente sobre un hilo (`202 Accepted`)."""
        body: dict[str, Any] = {"message": message}
        if provider:
            body["provider"] = provider
        return self._request("POST", f"/threads/{session_id}/runs", json_body=body)

    def get_run(self, run_id: str) -> dict[str, Any]:
        """Consulta el snapshot de un run HITL persistido."""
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
        """Envía `approve`, `edit` o `reject` sobre una propuesta HITL."""
        body: dict[str, Any] = {
            "decision": decision,
            "action_id": action_id,
            "proposal_version": int(proposal_version),
            "args_hash": args_hash,
            "comment": comment,
        }
        if edited_args is not None:
            body["edited_args"] = edited_args
        return self._request("POST", f"/runs/{run_id}/decisions", json_body=body)

    def resume_run(self, run_id: str) -> dict[str, Any]:
        """Encola la reanudación de un run HITL ya aprobado."""
        return self._request("POST", f"/runs/{run_id}/resume")

    def get_run_events(self, run_id: str) -> list[dict[str, Any]]:
        """Obtiene el historial de eventos de un run en formato JSON."""
        return self._request("GET", f"/runs/{run_id}/events")

    def stream_run_events(
        self,
        run_id: str,
        *,
        read_timeout_s: float = 300.0,
    ) -> Iterator[dict[str, Any]]:
        """Consume el stream Server-Sent Events (SSE) de un run en ejecución."""
        url = f"{self.base_url}/runs/{run_id}/events/stream"
        timeout = httpx.Timeout(connect=10.0, read=read_timeout_s, write=10.0, pool=10.0)

        def _parse_frame(event_name: str | None, data_lines: list[str]) -> dict[str, Any] | None:
            if not data_lines:
                return None
            raw_data = "\n".join(data_lines).strip()
            if not raw_data:
                return None
            try:
                parsed = json.loads(raw_data)
            except json.JSONDecodeError:
                parsed = {"raw": raw_data}
            if not isinstance(parsed, dict):
                parsed = {"data": parsed}
            if not parsed.get("event"):
                parsed["event"] = event_name or str(parsed.get("type") or "message")
            return parsed

        try:
            with httpx.Client(timeout=timeout) as client:
                with client.stream(
                    "GET",
                    url,
                    headers=self._headers({"Accept": "text/event-stream"}),
                ) as response:
                    if response.status_code >= 400:
                        response.read()
                        raise ApiClientError(
                            response.status_code,
                            _extract_error_detail(response),
                        )

                    current_event: str | None = None
                    data_buffer: list[str] = []

                    for line in response.iter_lines():
                        if line == "":
                            frame = _parse_frame(current_event, data_buffer)
                            current_event = None
                            data_buffer = []
                            if frame is not None:
                                yield frame
                            continue

                        if line.startswith(":"):
                            continue
                        if line.startswith("event:"):
                            current_event = line[6:].strip()
                        elif line.startswith("data:"):
                            data_buffer.append(line[5:].lstrip())

                    trailing = _parse_frame(current_event, data_buffer)
                    if trailing is not None:
                        yield trailing
        except ApiClientError:
            raise
        except httpx.RequestError as exc:
            raise ApiClientError(
                0,
                f"Se interrumpió la conexión SSE con la API ({self.base_url}): {exc}",
            ) from exc

    # =========================================================================
    # Artifacts
    # =========================================================================

    def get_artifact_content(
        self,
        artifact_id: str,
        *,
        preview_rows: int = 50,
    ) -> dict[str, Any]:
        """Obtiene el HTML o vista previa tabular de un artefacto."""
        return self._request(
            "GET",
            f"/artifacts/{artifact_id}",
            params={"preview_rows": int(preview_rows)},
        )

    def download_artifact_bytes(self, artifact_id: str) -> tuple[bytes, str]:
        """Descarga el contenido binario de un artefacto junto con su MIME type."""
        url = f"{self.base_url}/artifacts/{artifact_id}/download"
        try:
            with httpx.Client(timeout=max(self.timeout_s, 60.0)) as client:
                response = client.get(url, headers=self._headers())
        except httpx.RequestError as exc:
            raise ApiClientError(
                0,
                f"Error descargando el artefacto '{artifact_id}': {exc}",
            ) from exc

        if response.status_code >= 400:
            raise ApiClientError(response.status_code, _extract_error_detail(response))

        content_type = (
            response.headers.get("content-type", "application/octet-stream")
            .split(";")[0]
            .strip()
        )
        return response.content, content_type

    # =========================================================================
    # Observability & Evals (Solo Admin)
    # =========================================================================

    def obs_filter_options(self) -> dict[str, Any]:
        """Devuelve valores distintos para poblar los filtros del monitor."""
        return self._request("GET", "/observability/filters")

    def obs_summary(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        stop_reason: str | None = None,
    ) -> dict[str, Any]:
        """Consulta KPIs históricos agregados (totales, promedios, p50/p95 y costos)."""
        params = {
            k: v
            for k, v in {
                "date_from": date_from,
                "date_to": date_to,
                "user_id": user_id,
                "session_id": session_id,
                "provider": provider,
                "model_name": model_name,
                "prompt_version": prompt_version,
                "stop_reason": stop_reason,
            }.items()
            if v is not None and v != ""
        }
        return self._request("GET", "/observability/summary", params=params)

    def obs_traces(
        self,
        *,
        date_from: str | None = None,
        date_to: str | None = None,
        user_id: str | None = None,
        session_id: str | None = None,
        provider: str | None = None,
        model_name: str | None = None,
        prompt_version: str | None = None,
        stop_reason: str | None = None,
        search: str | None = None,
        limit: int | None = None,
        offset: int = 0,
    ) -> dict[str, Any]:
        """Consulta trazas históricas; con `limit=None` trae TODAS las que cumplen el filtro."""
        params: dict[str, Any] = {
            k: v
            for k, v in {
                "date_from": date_from,
                "date_to": date_to,
                "user_id": user_id,
                "session_id": session_id,
                "provider": provider,
                "model_name": model_name,
                "prompt_version": prompt_version,
                "stop_reason": stop_reason,
                "search": search,
            }.items()
            if v is not None and v != ""
        }
        if limit is not None:
            params["limit"] = int(limit)
        if offset > 0:
            params["offset"] = int(offset)
        return self._request("GET", "/observability/traces", params=params, timeout_s=60.0)

    def obs_trace_detail(self, trace_id: str) -> dict[str, Any]:
        """Obtiene el drill-down completo (spans, Gantt, llamadas LLM, scores y auditoría) de una traza."""
        return self._request("GET", f"/observability/traces/{trace_id}")

    def obs_delete_trace(self, trace_id: str) -> dict[str, Any]:
        """Elimina una traza puntual del historial."""
        return self._request("DELETE", f"/observability/traces/{trace_id}")

    def obs_clear_all_traces(self, *, include_audit: bool = True) -> dict[str, Any]:
        """Borra por completo el historial de trazas, spans, scores y auditoría."""
        return self._request(
            "DELETE",
            "/observability/traces",
            params={"include_audit": bool(include_audit)},
            timeout_s=60.0,
        )

    def obs_eval_runs(self, *, limit: int | None = None) -> list[dict[str, Any]]:
        """Lista corridas offline; con `limit=None` devuelve TODAS."""
        params = {"limit": int(limit)} if limit is not None else None
        return self._request("GET", "/observability/evals", params=params, timeout_s=60.0)

    def obs_eval_options(self) -> dict[str, Any]:
        """Obtiene categorías, casos del golden dataset y proveedores disponibles para evaluar."""
        return self._request("GET", "/observability/evals/options")

    def obs_eval_detail(self, eval_run_id: str) -> dict[str, Any]:
        """Obtiene el detalle caso por caso (checks, SQL y causas de fallo) de una corrida."""
        return self._request("GET", f"/observability/evals/{eval_run_id}")

    def obs_delete_eval_run(self, eval_run_id: str) -> dict[str, Any]:
        """Elimina una corrida de evaluación puntual."""
        return self._request("DELETE", f"/observability/evals/{eval_run_id}")

    def obs_clear_all_eval_runs(self) -> dict[str, Any]:
        """Elimina todas las corridas de evaluación y sus JSON en disco."""
        return self._request("DELETE", "/observability/evals", timeout_s=60.0)

    def obs_start_eval_run(
        self,
        *,
        limit: int | None = None,
        categories: list[str] | None = None,
        case_ids: list[str] | None = None,
        provider: str | None = None,
    ) -> dict[str, Any]:
        """Lanza una evaluación parametrizada en segundo plano (`202 Accepted`)."""
        body: dict[str, Any] = {}
        if limit is not None:
            body["limit"] = int(limit)
        if categories:
            body["categories"] = categories
        if case_ids:
            body["case_ids"] = case_ids
        if provider:
            body["provider"] = provider
        return self._request("POST", "/observability/evals/run", json_body=body)

    def obs_latest_eval_job(self) -> dict[str, Any] | None:
        """Devuelve el estado del último job de evaluación lanzado desde la UI."""
        data = self._request("GET", "/observability/evals/jobs/latest")
        return data if isinstance(data, dict) and data.get("job_id") else None

    def obs_eval_job_status(self, job_id: str) -> dict[str, Any]:
        """Consulta el progreso en vivo de un job de evaluación por ID."""
        return self._request("GET", f"/observability/evals/jobs/{job_id}")