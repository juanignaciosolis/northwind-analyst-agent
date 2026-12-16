from __future__ import annotations

import pytest

from src.agent.llm import FakeProvider
from src.agent.tools import ExecutionContext, build_default_policy, build_default_registry


@pytest.fixture
def fake_provider() -> FakeProvider:
    """Proveedor LLM determinístico sin red ni consumo de tokens reales."""
    return FakeProvider(model="fake-test-model")


@pytest.fixture
def default_registry():
    """Registro estándar de las 10 tools del agente."""
    return build_default_registry(timeout_s=5.0)


@pytest.fixture
def default_policy():
    """Política estándar con umbrales HITL configurados para pruebas."""
    return build_default_policy(
        expected_ro_user="northwind_readonly",
        hitl_max_estimated_latency_ms=2000.0,
        hitl_max_estimated_rows=500,
        hitl_max_execution_timeout_s=5.0,
        cost_to_ms_factor=0.2,
    )


@pytest.fixture
def base_context() -> ExecutionContext:
    """Contexto de ejecución base sin pools reales de base de datos."""
    return ExecutionContext(
        user_id="test-user",
        session_id="test-session-01",
        role="support_agent",
        workspace_ids=["support-ops"],
        project_id="northwind",
        allow_drafts=True,
        allow_external_writes=False,
        run_id="run-test-0001",
    )