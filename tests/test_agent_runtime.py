from __future__ import annotations

from src.agent.llm import FakeProvider, GenerationResult
from src.agent.runtime import decide_next, run_agent
from src.agent.tools import (
    ExecutionContext,
    HitlRequiredError,
    Tool,
    ToolPolicy,
    ToolRegistry,
    ToolResult,
)


async def test_run_agent_executes_tool_and_returns_final_answer(
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    provider = FakeProvider(
        scripted_responses=[
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=2.0,
                input_tokens=15,
                output_tokens=12,
                total_tokens=27,
                executed=True,
                tool_name="load_skill_instructions_tool",
                tool_arguments={
                    "skill_name": "northwind-dw-queryng",
                    "reason": "Consultar reglas de SQL sobre Northwind.",
                },
            ),
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=3.0,
                input_tokens=25,
                output_tokens=18,
                total_tokens=43,
                executed=False,
                final_text="Las ventas totales alcanzan 125,400.00 USD.",
            ),
        ]
    )

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="load_skill_instructions_tool",
            description="Carga instrucciones de prueba.",
            kind="read",
            fn=lambda _args: ToolResult(ok=True, content="Usá alias en español."),
        )
    )

    out = await run_agent(
        provider,
        system_prompt="Sos un analista de datos.",
        user_message="¿Cuáles son las ventas totales?",
        registry=registry,
        decide_next_fn=decide_next,
        context=base_context,
        policy=default_policy,
        verbose=False,
    )

    assert out["stop_reason"] == "final_answer"
    assert "125,400.00" in out["answer"]
    assert len(out["observations"]) == 1
    assert len(provider.calls) == 2


async def test_run_agent_stops_at_max_steps_on_infinite_tool_loop(
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    infinite_tool = GenerationResult(
        provider="fake",
        model="fake-llm",
        latency_ms=1.0,
        input_tokens=5,
        output_tokens=5,
        total_tokens=10,
        executed=True,
        tool_name="load_skill_instructions_tool",
        tool_arguments={
            "skill_name": "northwind-dw-queryng",
            "reason": "Reintento repetido en prueba de límite.",
        },
    )
    provider = FakeProvider(scripted_responses=[infinite_tool, infinite_tool, infinite_tool])
    registry = ToolRegistry()
    registry.register(
        Tool(
            name="load_skill_instructions_tool",
            description="Carga instrucciones.",
            kind="read",
            fn=lambda _args: ToolResult(ok=True, content="ok"),
        )
    )

    out = await run_agent(
        provider,
        system_prompt="Sistema",
        user_message="Loop de prueba",
        registry=registry,
        decide_next_fn=decide_next,
        context=base_context,
        policy=default_policy,
        max_steps=2,
        verbose=False,
    )

    assert out["stop_reason"] == "max_steps"


async def test_run_agent_sql_leak_guardrail_retries_and_cleans_response(
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    provider = FakeProvider(
        scripted_responses=[
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=1.0,
                input_tokens=10,
                output_tokens=20,
                total_tokens=30,
                executed=False,
                final_text="```sql\nSELECT * FROM northwind.sales;\n```",
            ),
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=1.0,
                input_tokens=15,
                output_tokens=15,
                total_tokens=30,
                executed=False,
                final_text="El total vendido fue de 9.800,00 USD.",
            ),
        ]
    )

    out = await run_agent(
        provider,
        system_prompt="Sistema",
        user_message="Mostrá el total vendido",
        registry=ToolRegistry(),
        decide_next_fn=decide_next,
        context=base_context,
        policy=default_policy,
        verbose=False,
    )

    assert out["stop_reason"] == "final_answer"
    assert "9.800,00" in out["answer"]
    assert "SELECT *" not in out["answer"]


async def test_run_agent_handles_hitl_rejection_without_executing_tool(
    tmp_path,
    default_policy: ToolPolicy,
    base_context: ExecutionContext,
) -> None:
    from src.agent.hitl import JsonCheckpointStore

    executed = {"called": False}

    def _boom_handler(_args):
        executed["called"] = True
        raise HitlRequiredError(
            "Plan pesado",
            reason="filas estimadas (9000) superan el umbral (500)",
            evidence=["plan_rows=9000"],
            risk_level="high",
        )

    provider = FakeProvider(
        scripted_responses=[
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=1.0,
                input_tokens=10,
                output_tokens=10,
                total_tokens=20,
                executed=True,
                tool_name="heavy_tool",
                tool_arguments={},
            ),
            GenerationResult(
                provider="fake",
                model="fake-llm",
                latency_ms=1.0,
                input_tokens=20,
                output_tokens=15,
                total_tokens=35,
                executed=False,
                final_text="La consulta fue rechazada en revisión humana.",
            ),
        ]
    )

    registry = ToolRegistry()
    registry.register(
        Tool(
            name="heavy_tool",
            description="Tool de prueba HITL",
            kind="read",
            fn=_boom_handler,
        )
    )

    def _reject_callback(action, _user_id):
        return {
            "decision": "reject",
            "actor": "reviewer-test",
            "action_id": action.action_id,
            "proposal_version": action.version,
            "args_hash": action.args_hash,
            "comment": "Rechazo en test",
        }

    isolated_ctx = base_context.model_copy(
        update={"checkpoint_store": JsonCheckpointStore(tmp_path / "ckpt.json")}
    )

    out = await run_agent(
        provider,
        system_prompt="Sistema",
        user_message="Ejecutá consulta pesada",
        registry=registry,
        decide_next_fn=decide_next,
        context=isolated_ctx,
        policy=default_policy,
        human_decision_fn=_reject_callback,
        verbose=False,
    )

    assert out["stop_reason"] == "final_answer"
    assert executed["called"] is True
    assert any(
        obs.metadata.get("error_type") == "HitlRejectedByUser"
        for obs in out["observations"]
    )