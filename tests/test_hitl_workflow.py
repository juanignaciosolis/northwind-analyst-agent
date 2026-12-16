from __future__ import annotations

from pathlib import Path
from psycopg_pool import ConnectionPool
import pytest

from src.agent.hitl import (
    AgentRunState,
    DecisionMismatchError,
    InvalidTransitionError,
    JsonCheckpointStore,
    StaleCheckpointError,
    apply_human_decision,
    prepare_action,
    reauthorize_current_action,
)
from src.agent.tools import (
    ExecutionContext,
    Tool,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
)


def test_hitl_edit_blocks_stale_approval_and_reauthorizes_new_version(
    base_context: ExecutionContext,
) -> None:
    state = AgentRunState(
        thread_id="thread-1",
        user_message="Dame las ventas de 2025",
    )
    prepare_action(
        state,
        tool_name="execute_query_tool",
        args={"query": "SELECT * FROM northwind.sales"},
        rationale="Plan estimado por encima del umbral",
        evidence_used=["plan_rows=10000"],
        risk_level="medium",
    )
    assert state.status == "waiting_for_approval"
    assert state.pending_action is not None

    v1_id = state.pending_action.action_id
    v1_hash = state.pending_action.args_hash

    apply_human_decision(
        state,
        {
            "decision": "edit",
            "actor": "reviewer-1",
            "action_id": v1_id,
            "proposal_version": 1,
            "args_hash": v1_hash,
            "edited_args": {"query": "SELECT orderno FROM northwind.sales LIMIT 10"},
            "comment": "Acotado a 10 filas",
        },
        editable_fields={"query"},
    )
    assert state.status == "waiting_for_approval"
    assert state.pending_action.version == 2

    with pytest.raises(DecisionMismatchError):
        apply_human_decision(
            state,
            {
                "decision": "approve",
                "actor": "reviewer-1",
                "action_id": v1_id,
                "proposal_version": 1,
                "args_hash": v1_hash,
            },
        )

    apply_human_decision(
        state,
        {
            "decision": "approve",
            "actor": "reviewer-1",
            "action_id": v1_id,
            "proposal_version": 2,
            "args_hash": state.pending_action.args_hash,
        },
    )
    assert state.status == "approved_pending_policy"

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="execute_query_tool",
            description="Consulta SQL",
            kind="read",
            fn=lambda _args: ToolResult(ok=True, content='{"rows": []}'),
        )
    )

    dummy_pool = ConnectionPool.__new__(ConnectionPool)
    ro_ctx = base_context.model_copy(
        update={
            "db_pool": dummy_pool,
            "db_user": "northwind_readonly",
            "db_has_write_permissions": False,
        }
    )
    policy = ToolPolicy(expected_ro_user="northwind_readonly")

    updated_state, validated_args, err = reauthorize_current_action(
        state,
        policy_registry=registry,
        policy=policy,
        base_context=ro_ctx,
    )
    assert err is None
    assert validated_args == {"query": "SELECT orderno FROM northwind.sales LIMIT 10"}
    assert updated_state.status == "executing"


def test_hitl_reject_and_checkpoint_optimistic_concurrency(tmp_path: Path) -> None:
    store = JsonCheckpointStore(tmp_path / "checkpoints.json")
    state = AgentRunState(thread_id="thread-2", user_message="Consulta pesada")
    prepare_action(
        state,
        tool_name="execute_query_tool",
        args={"query": "SELECT 1 FROM northwind.sales"},
        rationale="Alto costo estimado",
        evidence_used=["estimated_latency_ms=4500.0 ms"],
        risk_level="high",
    )
    assert state.pending_action is not None

    saved_v1 = store.save(state)
    assert saved_v1.checkpoint_version == 1

    with pytest.raises(StaleCheckpointError):
        store.save(state)

    apply_human_decision(
        saved_v1,
        {
            "decision": "reject",
            "actor": "reviewer-1",
            "action_id": saved_v1.pending_action.action_id,
            "proposal_version": 1,
            "args_hash": saved_v1.pending_action.args_hash,
            "comment": "No autorizada",
        },
    )
    assert saved_v1.status == "rejected"

    with pytest.raises(InvalidTransitionError):
        reauthorize_current_action(
            saved_v1,
            policy_registry=ToolRegistry(),
            policy=ToolPolicy(),
            base_context=ExecutionContext(user_id="u", role="viewer", session_id="s"),
        )