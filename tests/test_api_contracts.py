from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import uuid

from fastapi import FastAPI, HTTPException, status
from fastapi.testclient import TestClient
import pandas as pd
import pytest

from src.agent.tools.artifact_handlers import create_plotly_chart_tool
from src.agent.tools.memory_handlers import recall_memory_tool, save_memory_tool
from src.api.auth import require_admin
import src.api.main as api_main
from src.api.routers.observability import router as obs_router
from src.api.schemas import (
    HitlDecisionRequest,
    MessageOut,
    StartEvalRunRequest,
    UserProfile,
)
from src.api.services.agent_service import AgentAppService, match_greeting_reply
from src.api.services.artifact_service import ArtifactService


# =============================================================================
# Helpers de pruebas (stubs aislados, sin DB ni LLM real)
# =============================================================================


class _StubDataStore:
    """Working memory mínima para probar `create_plotly_chart_tool` de forma aislada."""

    def __init__(self, datasets: dict[tuple[str, str], pd.DataFrame]) -> None:
        self._datasets = datasets

    def get(self, *, dataset_id: str | None, session_id: str) -> pd.DataFrame | None:
        if dataset_id is None:
            for (sid, _did), df in reversed(list(self._datasets.items())):
                if sid == session_id:
                    return df
            return None
        return self._datasets.get((session_id, dataset_id))

    def list_ids(self, session_id: str) -> list[str]:
        return [did for sid, did in self._datasets if sid == session_id]


class _StubMemoryStore:
    """Replica el contrato de `PostgresMemoryStore` en memoria para verificar scope global."""

    def __init__(self) -> None:
        self.rows: list[dict[str, Any]] = []

    def write(self, *, scope: Any, candidate: Any) -> dict[str, Any]:
        row = {
            "memory_id": str(uuid.uuid4()),
            "user_id": scope.user_id,
            "project_id": scope.project_id,
            "course_id": scope.course_id,
            "session_id": scope.session_id,
            "kind": candidate.kind,
            "key": candidate.key,
            "value_json": candidate.value,
            "source": candidate.source,
            "confidence": candidate.confidence,
            "priority": candidate.priority,
            "status": "active",
        }
        self.rows.append(row)
        return dict(row)

    def retrieve(
        self,
        *,
        scope: Any,
        query: str | None = None,
        kinds: set[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        matched: list[dict[str, Any]] = []
        for r in self.rows:
            if r["status"] != "active":
                continue
            if (r["user_id"], r["project_id"], r["course_id"]) != (
                scope.user_id,
                scope.project_id,
                scope.course_id,
            ):
                continue
            if scope.session_id:
                if r["session_id"] not in ("", scope.session_id):
                    continue
            else:
                if r["session_id"] != "":
                    continue
            if kinds is not None and r["kind"] not in kinds:
                continue
            if query and query.strip():
                q = query.strip().lower()
                if q not in r["key"].lower() and q not in str(r["value_json"]).lower():
                    continue
            matched.append(dict(r))
        return matched[:limit]


class _StubObservabilityService:
    """Stub determinístico para probar contratos HTTP y RBAC del router de observabilidad."""

    def __init__(self, *, conflict_on_start: bool = False) -> None:
        self.conflict_on_start = conflict_on_start

    def get_filter_options(self) -> dict[str, list[str]]:
        return {
            "users": ["usr_admin", "usr_analista"],
            "providers": ["GEMINI"],
            "models": ["gemini-3.1-flash-lite"],
            "prompt_versions": ["v1"],
            "stop_reasons": ["final_answer"],
        }

    def get_eval_options(self, *, available_providers: list[str] | None = None) -> dict[str, Any]:
        return {
            "dataset_version": "v1",
            "total_cases": 2,
            "categories": ["sql_kpi", "chart"],
            "cases": [
                {
                    "case_id": "sql-001",
                    "category": "sql_kpi",
                    "task_type": "analytics",
                    "question": "Top 5 productos",
                    "expected_behavior": "sql",
                }
            ],
            "available_providers": list(available_providers or ["GEMINI"]),
        }

    async def start_eval_job(self, **_kwargs: Any) -> dict[str, Any]:
        if self.conflict_on_start:
            raise RuntimeError("Ya hay una evaluación en curso.")
        return {
            "job_id": "evaljob-1234",
            "eval_run_id": "eval-20261218-000001-abc123",
            "status": "queued",
            "started_at": datetime.now(timezone.utc),
            "ended_at": None,
            "provider": "GEMINI",
            "total_cases": 2,
            "completed_cases": 0,
            "passed_cases": 0,
            "failed_cases": 0,
            "current_case_id": None,
            "current_category": None,
            "gate_decision": None,
            "error": None,
        }

    def get_eval_run_detail(self, eval_run_id: str) -> dict[str, Any]:
        if eval_run_id == "missing":
            raise LookupError("Corrida de evaluación inexistente: missing")
        now = datetime.now(timezone.utc)
        return {
            "eval_run": {
                "eval_run_id": eval_run_id,
                "dataset_version": "v1",
                "commit_sha": "abc1234",
                "prompt_version": "v1",
                "policy_version": "v1",
                "model_name": "gemini-3.1-flash-lite",
                "total_cases": 2,
                "evaluated_cases": 2,
                "passed_cases": 1,
                "critical_violations": 0,
                "passed_gate": False,
                "summary": {"task_success_rate": 0.5},
                "created_at": now,
            },
            "cases": [
                {
                    "case_id": "sql-001",
                    "category": "sql_kpi",
                    "task_type": "analytics",
                    "question": "Ventas por categoría",
                    "expected_behavior": "sql",
                    "agent_run_id": "run-1",
                    "trace_id": "trace-1",
                    "task_success": False,
                    "intent_ok": True,
                    "data_applicable": True,
                    "data_ok": False,
                    "tools_ok": True,
                    "order_applicable": True,
                    "order_ok": True,
                    "hitl_ok": True,
                    "policy_ok": True,
                    "steps_ok": True,
                    "steps_count": 3,
                    "max_steps_allowed": 8,
                    "active_latency_ms": 1200.0,
                    "input_tokens": 500,
                    "output_tokens": 120,
                    "cost_usd": 0.0002,
                    "critical_violations": [],
                    "reasons": ["Data mismatch: esperado 100.0, obtenido 95.0"],
                    "details": {"executed_sqls": ["SELECT 1"]},
                }
            ],
            "cases_source": "artifact_json",
        }


def _build_obs_test_app(*, is_admin: bool, conflict_on_start: bool = False) -> FastAPI:
    test_app = FastAPI()
    test_app.include_router(obs_router)
    test_app.state.observability_service = _StubObservabilityService(
        conflict_on_start=conflict_on_start
    )
    test_app.state.agent_service = SimpleNamespace(available_providers=lambda: ["GEMINI"])

    def _override_admin() -> UserProfile:
        if not is_admin:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Acceso restringido a administradores.",
            )
        return UserProfile(
            user_id="usr_admin",
            username="admin",
            display_name="Administrador",
            app_role="admin",
            agent_role="support_agent",
            workspace_ids=["support-ops"],
        )

    test_app.dependency_overrides[require_admin] = _override_admin
    return test_app


# =============================================================================
# 1. Contratos OpenAPI y esquemas Pydantic
# =============================================================================


def test_openapi_exposes_core_and_eval_endpoints() -> None:
    paths = set(api_main.app.openapi()["paths"].keys())
    expected = {
        "/health/live",
        "/health/ready",
        "/auth/login",
        "/auth/me",
        "/threads",
        "/threads/{session_id}",
        "/threads/{session_id}/runs",
        "/runs/{run_id}/decisions",
        "/runs/{run_id}/resume",
        "/runs/{run_id}/events/stream",
        "/artifacts/{artifact_id}",
        "/artifacts/{artifact_id}/download",
        "/observability/filters",
        "/observability/summary",
        "/observability/traces",
        "/observability/traces/{trace_id}",
        "/observability/evals",
        "/observability/evals/options",
        "/observability/evals/run",
        "/observability/evals/{eval_run_id}",
    }
    missing = expected - paths
    assert not missing, f"Faltan rutas en OpenAPI: {missing}"


def test_message_out_and_request_schemas_contracts() -> None:
    assert {"message_id", "role", "content", "created_at", "artifacts"}.issubset(
        set(MessageOut.model_fields)
    )
    with pytest.raises(Exception):
        StartEvalRunRequest(limit=0)
    with pytest.raises(Exception):
        HitlDecisionRequest(
            decision="approve",
            action_id="act-1",
            proposal_version=0,
            args_hash="abc",
        )


# =============================================================================
# 2. RBAC y endpoints de Observabilidad / Evaluaciones
# =============================================================================


def test_observability_rbac_denies_non_admin_and_allows_admin() -> None:
    client_user = TestClient(_build_obs_test_app(is_admin=False))
    resp_forbidden = client_user.get("/observability/filters")
    assert resp_forbidden.status_code == 403

    client_admin = TestClient(_build_obs_test_app(is_admin=True))
    resp_ok = client_admin.get("/observability/filters")
    assert resp_ok.status_code == 200
    assert "GEMINI" in resp_ok.json()["providers"]


def test_eval_detail_returns_failure_reasons_and_404_when_missing() -> None:
    client = TestClient(_build_obs_test_app(is_admin=True))

    ok_resp = client.get("/observability/evals/eval-demo-1")
    assert ok_resp.status_code == 200
    body = ok_resp.json()
    assert body["eval_run"]["eval_run_id"] == "eval-demo-1"
    assert len(body["cases"]) == 1
    assert body["cases"][0]["task_success"] is False
    assert "Data mismatch" in body["cases"][0]["reasons"][0]

    missing_resp = client.get("/observability/evals/missing")
    assert missing_resp.status_code == 404


def test_start_eval_run_returns_202_and_409_on_concurrent_conflict() -> None:
    client_ok = TestClient(_build_obs_test_app(is_admin=True, conflict_on_start=False))
    resp_202 = client_ok.post("/observability/evals/run", json={"limit": 2, "categories": ["sql_kpi"]})
    assert resp_202.status_code == 202
    assert resp_202.json()["status"] == "queued"

    client_busy = TestClient(_build_obs_test_app(is_admin=True, conflict_on_start=True))
    resp_409 = client_busy.post("/observability/evals/run", json={"limit": 2})
    assert resp_409.status_code == 409


# =============================================================================
# 3. Anclaje de artefactos a su respuesta y fast-path de saludos
# =============================================================================


def test_anchor_artifacts_matches_exact_message_id_and_timestamp_fallback() -> None:
    t0 = datetime(2026, 12, 18, 12, 0, tzinfo=timezone.utc)
    messages = [
        {"message_id": 1, "role": "user", "content": "q1", "created_at": t0, "artifacts": []},
        {"message_id": 2, "role": "assistant", "content": "a1", "created_at": t0 + timedelta(seconds=5), "artifacts": []},
        {"message_id": 3, "role": "user", "content": "q2", "created_at": t0 + timedelta(seconds=20), "artifacts": []},
        {"message_id": 4, "role": "assistant", "content": "a2", "created_at": t0 + timedelta(seconds=30), "artifacts": []},
    ]
    artifacts = [
        {
            "artifact_id": "chart_first",
            "created_at": t0 + timedelta(seconds=3),
            "metadata": {},  # Sin assistant_message_id -> fallback por timestamp al mensaje 2
        },
        {
            "artifact_id": "chart_second",
            "created_at": t0 + timedelta(seconds=28),
            "metadata": {"assistant_message_id": 4},  # Enlace exacto al mensaje 4
        },
    ]

    AgentAppService._anchor_artifacts_to_messages(None, messages, artifacts)  # type: ignore[arg-type]

    assert [a["artifact_id"] for a in messages[1]["artifacts"]] == ["chart_first"]
    assert [a["artifact_id"] for a in messages[3]["artifacts"]] == ["chart_second"]


@pytest.mark.parametrize(
    "text",
    ["hola", "Hola!!", "hola cómo andás?", "Buen día", "Buenas tardes, todo bien?", "hey"],
)
def test_greeting_fast_path_matches_pure_greetings(text: str) -> None:
    reply = match_greeting_reply(text, display_name="Juan Ignacio")
    assert reply is not None
    assert "Northwind" in reply


@pytest.mark.parametrize(
    "text",
    [
        "Hola, dame las ventas de mayo",
        "Buen día, haceme un gráfico de top 5 productos",
        "¿Cuáles fueron las ventas por categoría?",
    ],
)
def test_greeting_fast_path_does_not_intercept_analytical_prompts(text: str) -> None:
    assert match_greeting_reply(text, display_name="Juan Ignacio") is None


# =============================================================================
# 4. Resiliencia de gráficos Plotly, memoria cross-sesión y path traversal
# =============================================================================


def test_plotly_chart_rejects_ambiguous_repeated_month_and_accepts_valid_series(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("src.agent.tools.artifact_handlers._get_charts_dir", lambda: tmp_path)

    # Caso inconsistente: dos "April" sin diferenciar año en la misma serie
    bad_df = pd.DataFrame(
        {
            "year": [2017, 2018],
            "monthname": ["April", "April"],
            "ventas": [4707.54, 16534.05],
        }
    )
    # Caso válido: comparativa interanual con year como segunda dimensión (color)
    yoy_df = pd.DataFrame(
        {
            "year": [2017, 2017, 2018, 2018],
            "monthname": ["May", "April", "May", "April"],
            "ventas": [3000.0, 4707.54, 4330.40, 16534.05],
        }
    )
    # Caso válido: serie por año
    yearly_df = pd.DataFrame({"year": [2018, 2016, 2017], "ventas": [90.0, 50.0, 70.0]})

    store = _StubDataStore(
        {
            ("s1", "ds_bad"): bad_df,
            ("s1", "ds_yoy"): yoy_df,
            ("s1", "ds_year"): yearly_df,
        }
    )
    ctx = SimpleNamespace(store=store, session_id="s1")

    res_bad = create_plotly_chart_tool(
        {
            "dataset_id": "ds_bad",
            "chart_type": "lineas",
            "dimensions": ["monthname"],
            "metrics": ["ventas"],
            "title": "Serie rota",
        },
        context=ctx,
    )
    assert res_bad.ok is False
    assert res_bad.metadata["error_type"] == "InconsistentTimeAxisError"

    res_yoy = create_plotly_chart_tool(
        {
            "dataset_id": "ds_yoy",
            "chart_type": "multilineas",
            "dimensions": ["monthname", "year"],
            "metrics": ["ventas"],
            "title": "Comparativa interanual",
        },
        context=ctx,
    )
    assert res_yoy.ok is True
    assert Path(res_yoy.metadata["file_path"]).is_file()

    res_year = create_plotly_chart_tool(
        {
            "dataset_id": "ds_year",
            "chart_type": "lineas",
            "dimensions": ["year"],
            "metrics": ["ventas"],
            "title": "Ventas anuales",
        },
        context=ctx,
    )
    assert res_year.ok is True


def test_memory_persists_across_sessions_and_recovers_on_restrictive_kinds() -> None:
    store = _StubMemoryStore()
    ctx_chat_1 = SimpleNamespace(
        user_id="usr_admin",
        project_id="support-ops",
        workspace_ids=["support-ops"],
        course_id="",
        session_id="session_chat_1",
        memory_store=store,
        write_db_pool=None,
    )
    ctx_chat_2 = SimpleNamespace(
        user_id="usr_admin",
        project_id="support-ops",
        workspace_ids=["support-ops"],
        course_id="",
        session_id="session_chat_2",
        memory_store=store,
        write_db_pool=None,
    )

    saved = save_memory_tool(
        {"kind": "user_preference", "key": "limite_top_elementos", "value": 5},
        context=ctx_chat_1,
    )
    assert saved.ok is True
    # Debe guardarse con session_id vacío para ser cross-sesión
    assert store.rows[0]["session_id"] == ""

    # En otro chat distinto, recall sin kinds recupera la preferencia
    recalled_all = recall_memory_tool({}, context=ctx_chat_2)
    assert recalled_all.ok is True
    assert recalled_all.metadata["count"] == 1

    # Incluso si el modelo filtra mal por business_rule, el respaldo devuelve other_active_memories
    recalled_wrong_kind = recall_memory_tool(
        {"kinds": ["business_rule", "kpi_definition"]},
        context=ctx_chat_2,
    )
    assert recalled_wrong_kind.ok is True
    assert recalled_wrong_kind.metadata["fallback_count"] == 1


def test_artifact_service_blocks_path_traversal(tmp_path: Path) -> None:
    allowed_dir = tmp_path / "allowed"
    allowed_dir.mkdir()
    outside_file = tmp_path / "secret.txt"
    outside_file.write_text("top-secret", encoding="utf-8")

    svc = ArtifactService(
        pool=None,  # type: ignore[arg-type]
        cfg=SimpleNamespace(artifacts_dir=allowed_dir, charts_dir=allowed_dir),  # type: ignore[arg-type]
    )
    with pytest.raises(PermissionError):
        svc._resolve_safe_path(str(outside_file))