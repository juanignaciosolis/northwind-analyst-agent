from __future__ import annotations

import json

from src.agent.tools import (
    ExecutionContext,
    ToolCall,
    ToolPolicy,
    ToolRegistry,
    validate_readonly_select_sql,
)


def test_validate_readonly_select_sql_allows_valid_queries() -> None:
    assert validate_readonly_select_sql("SELECT orderno, salesamount FROM northwind.sales LIMIT 10") is None
    assert (
        validate_readonly_select_sql(
            "WITH top_orders AS (SELECT orderno FROM northwind.sales) SELECT * FROM top_orders"
        )
        is None
    )


def test_validate_readonly_select_sql_blocks_dml_ddl_and_internal_schemas() -> None:
    assert validate_readonly_select_sql("") is not None
    assert validate_readonly_select_sql("UPDATE northwind.sales SET salesamount = 0") is not None
    assert validate_readonly_select_sql("DROP TABLE northwind.sales") is not None
    assert validate_readonly_select_sql("SELECT 1 FROM northwind.sales; SELECT 2 FROM northwind.sales") is not None
    assert validate_readonly_select_sql("SELECT * FROM agent_memory.memory") is not None
    assert validate_readonly_select_sql("SELECT * FROM agent_audit.audit_events") is not None


def test_registry_handles_unknown_tool_and_role_restrictions(
    default_registry: ToolRegistry,
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    unknown = default_registry.run(
        ToolCall(tool_name="nonexistent_tool", arguments={}),
        context=base_context,
        policy=default_policy,
    )
    assert not unknown.ok
    assert unknown.metadata["error_type"] == "unknown_tool"

    # Un rol 'viewer' no habilita 'draft' ni 'external_effect' si se restringe por kind
    viewer_ctx = base_context.model_copy(update={"role": "viewer"})
    policy_without_write_user = ToolPolicy(expected_ro_user=None)
    res = default_registry.run(
        ToolCall(tool_name="execute_query_tool", arguments={"query": "SELECT 1 FROM sales"}),
        context=viewer_ctx,
        policy=policy_without_write_user,
    )
    # Sin db_pool configurado, la política debe denegar antes de ejecutar SQL
    assert not res.ok
    assert res.metadata["error_type"] == "authorization_error"


def test_registry_validation_error_is_json_serializable(
    default_registry: ToolRegistry,
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    bad_report = default_registry.run(
        ToolCall(
            tool_name="generate_html_report_tool",
            arguments={"title": "Reporte", "blocks": "{json-invalido"},
        ),
        context=base_context,
        policy=default_policy,
    )
    assert not bad_report.ok
    assert bad_report.metadata["error_type"] == "validation_error"
    serialized = json.dumps(bad_report.metadata["details"])
    assert "blocks" in serialized


def test_policy_requires_query_hitl_on_rows_or_latency_thresholds(
    default_policy: ToolPolicy,
) -> None:
    ok_hitl, _ = default_policy.requires_query_hitl(
        {"plan_rows": 50, "estimated_latency_ms": 120.0}
    )
    assert not ok_hitl

    rows_hitl, rows_reason = default_policy.requires_query_hitl(
        {"plan_rows": 5000, "estimated_latency_ms": 120.0}
    )
    assert rows_hitl and "filas estimadas" in rows_reason

    lat_hitl, lat_reason = default_policy.requires_query_hitl(
        {"plan_rows": 10, "estimated_latency_ms": 4500.0}
    )
    assert lat_hitl and "tiempo estimado" in lat_reason