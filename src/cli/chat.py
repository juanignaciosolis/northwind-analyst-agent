from __future__ import annotations

import asyncio
from typing import Any

from rich.console import Console
from rich.panel import Panel
from rich.table import Table

from src.agent.hitl import JsonCheckpointStore
from src.agent.llm import LLMProvider, build_provider
from src.agent.runtime import decide_next, run_agent
from src.agent.session import agent_session
from src.agent.skills import SKILL_DIR, SkillLoader
from src.agent.tools import (
    ToolPolicy,
    ToolRegistry,
    build_default_policy,
    build_default_registry,
)
from src.prompts.system_prompt import agent_skills_system_prompt
from src.settings import settings
from src.utils.database import create_db_pool
from src.utils.helpers import select_session_id

console = Console()
EXIT_COMMANDS: set[str] = {"salir", "exit", "quit", "q", ":q"}


def render_budget_trace(trace: list[dict[str, Any]]) -> None:
    """Muestra en consola una tabla con el uso de tokens y recortes por paso (C10)."""
    budget_events = [ev for ev in trace if ev.get("event") == "context_budget"]
    if not budget_events:
        return

    table = Table(
        title="Presupuesto de Contexto por Paso",
        title_style="bold magenta",
        header_style="bold cyan",
        border_style="dim",
    )
    table.add_column("Step", justify="right")
    table.add_column("Uso", justify="right")
    table.add_column("Fixed", justify="right")
    table.add_column("Obs", justify="right")
    table.add_column("Hist", justify="right")
    table.add_column("Recortes", justify="left")

    cut_details: list[str] = []

    for ev in budget_events:
        b = ev["budget"]
        pct = (b["used_input_tokens"] / b["input_budget_tokens"]) * 100
        color = "green" if pct < 75 else ("yellow" if pct < 95 else "red")

        cuts: list[str] = []
        if b["history_dropped_messages"]:
            cuts.append(f"hist -{b['history_dropped_messages']} msgs")
            cut_details.append(
                f"[bold yellow]Step {ev['step']} | History:[/bold yellow] "
                f"se descartaron los {b['history_dropped_messages']} mensajes más viejos "
                f"(restan {b['history_tokens']} tok en history)."
            )

        for t in b["observations_truncated"]:
            cuts.append(f"{t['tool']} ({t['before_tokens']}→{t['after_tokens']})")
            preview = str(t.get("preview", "")).replace("\n", " ")
            cut_details.append(
                f"[bold red]Step {ev['step']} | Obs [{t['index']}] {t['tool']}[/bold red] "
                f"({t['before_tokens']} → {t['after_tokens']} tok)\n"
                f"  [dim]Quedó:[/dim] {preview!r}"
            )

        table.add_row(
            str(ev["step"]),
            f"[{color}]{b['used_input_tokens']}/{b['input_budget_tokens']} ({pct:.1f}%)[/{color}]",
            str(b["fixed_tokens"]),
            str(b["observations_tokens"]),
            str(b["history_tokens"]),
            ", ".join(cuts) if cuts else "[dim]ninguno[/dim]",
        )

    console.print()
    console.print(table)

    if cut_details:
        console.print(
            Panel(
                "\n\n".join(cut_details),
                title="[bold red]Detalle de Recortes[/bold red]",
                border_style="red",
            )
        )


async def run_chat_session(
    client: LLMProvider,
    system_prompt: str | None,
    registry: ToolRegistry,
    policy: ToolPolicy,
    *,
    user_id: str = "support-agent-demo",
    role: str = "support_agent",
    skill_loaders: list[SkillLoader] | None = None,
    project_id: str = "northwind",
    session_id: str | None = None,
    checkpoint_store: JsonCheckpointStore | None = None,
    max_report_blocks: int | None = None,
    max_steps: int = 20,
    max_seconds: float = 100000.0,
    max_tool_calls: int = 10,
    keep_last_messages: int = 10,
    total_budget_tokens: int = 16000,
    reserve_output_tokens: int = 1500,
    hitl_approved_timeout_s: float = 30.0,
) -> None:
    """Inicia o retoma una sesión interactiva de consola sobre el runtime asíncrono."""
    with agent_session(
        user_id=user_id,
        role=role,
        skill_loaders=skill_loaders,
        project_id=project_id,
        session_id=session_id,
        checkpoint_store=checkpoint_store,
        max_report_blocks=max_report_blocks,
        system_prompt=system_prompt,
    ) as context:
        conv = context.conversation

        console.print(
            Panel.fit(
                f"[bold cyan]Chat Northwind Analyst[/bold cyan]\n"
                f"Sesión: [bold]{context.session_id}[/bold]\n"
                f"Escribí [bold]salir[/bold] para terminar.",
                border_style="cyan",
            )
        )

        # Resolver automáticamente cualquier aprobación HITL pendiente de la sesión
        if context.pending_hitl_run is not None:
            resumed_run = await run_agent(
                client,
                system_prompt=system_prompt,
                user_message=None,
                registry=registry,
                decide_next_fn=decide_next,
                token_counter=client.count_tokens,
                max_steps=max_steps,
                max_seconds=max_seconds,
                context=context,
                policy=policy,
                max_tool_calls=max_tool_calls,
                keep_last_messages=keep_last_messages,
                total_budget_tokens=total_budget_tokens,
                reserve_output_tokens=reserve_output_tokens,
                hitl_approved_timeout_s=hitl_approved_timeout_s,
            )
            if (
                conv is not None
                and resumed_run["stop_reason"] == "final_answer"
                and resumed_run["answer"].strip()
            ):
                conv.add("user", resumed_run["user_message"])
                conv.add("assistant", resumed_run["answer"])
                if len(conv.messages) > keep_last_messages:
                    conv.compact(keep_last=keep_last_messages)
            if resumed_run["stop_reason"] not in {"final_answer", "waiting_for_approval"}:
                console.print(f"[yellow]Stop reason:[/yellow] {resumed_run['stop_reason']}")
            console.print(
                f"[dim]Observabilidad | run_id={resumed_run['run_id']} | trace_id={resumed_run['trace_id']}[/dim]"
            )
            render_budget_trace(resumed_run["trace"])

            if resumed_run["stop_reason"] == "waiting_for_approval":
                console.print("[dim]Sesión cerrada con aprobación aún pendiente.[/dim]")
                return

        turn = 0
        while True:
            try:
                user_input = (
                    await asyncio.to_thread(console.input, "\n[bold blue]Vos > [/bold blue]")
                ).strip()
            except (KeyboardInterrupt, EOFError):
                console.print("\n[dim]Sesión finalizada.[/dim]")
                break

            if not user_input:
                continue

            if user_input.lower() in EXIT_COMMANDS:
                console.print("[dim]Cerrando sesión... ¡Hasta luego![/dim]")
                break

            turn += 1
            console.print(f"[dim]Turno {turn}[/dim]")

            agent_run = await run_agent(
                client,
                system_prompt=system_prompt,
                user_message=user_input,
                registry=registry,
                decide_next_fn=decide_next,
                token_counter=client.count_tokens,
                max_steps=max_steps,
                max_seconds=max_seconds,
                context=context,
                policy=policy,
                max_tool_calls=max_tool_calls,
                keep_last_messages=keep_last_messages,
                total_budget_tokens=total_budget_tokens,
                reserve_output_tokens=reserve_output_tokens,
                hitl_approved_timeout_s=hitl_approved_timeout_s,
            )

            if (
                conv is not None
                and agent_run["stop_reason"] == "final_answer"
                and agent_run["answer"].strip()
            ):
                conv.add("user", user_input)
                conv.add("assistant", agent_run["answer"])
                if len(conv.messages) > keep_last_messages:
                    conv.compact(keep_last=keep_last_messages)
            if agent_run["stop_reason"] not in {"final_answer", "waiting_for_approval"}:
                console.print(f"[yellow]Stop reason:[/yellow] {agent_run['stop_reason']}")
            console.print(
                f"[dim]Observabilidad | run_id={agent_run['run_id']} | trace_id={agent_run['trace_id']}[/dim]"
            )
            render_budget_trace(agent_run["trace"])

            if agent_run["stop_reason"] == "waiting_for_approval":
                console.print(
                    "[dim]Sesión pausada en espera de aprobación. Reconectate con el mismo session_id para continuar.[/dim]"
                )
                break


def _fetch_known_sessions(limit: int = 10) -> list[str]:
    """Obtiene los últimos `session_id` activos desde PostgreSQL para ofrecerlos en CLI."""
    pool = None
    try:
        pool = create_db_pool(read_only=False)
        with pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT session_id
                    FROM agent_memory.conversations
                    ORDER BY updated_at DESC
                    LIMIT %s;
                    """,
                    (limit,),
                )
                return [row[0] for row in cur.fetchall()]
    except Exception:
        return []
    finally:
        if pool is not None:
            pool.close()


async def _main() -> None:
    """Entrypoint asíncrono de la CLI interactiva."""
    system_prompt_content = agent_skills_system_prompt(SKILL_DIR)
    northwind_loader = SkillLoader(SKILL_DIR)
    client = build_provider(settings)
    registry = build_default_registry(timeout_s=30.0)
    policy = build_default_policy(
        expected_ro_user=settings.db_ro_user,
        hitl_max_estimated_latency_ms=2000.0,
        hitl_max_estimated_rows=500,
        hitl_max_execution_timeout_s=5.0,
        cost_to_ms_factor=0.2,
    )

    known_sessions = _fetch_known_sessions()
    selected_session_id = select_session_id(known_sessions)

    try:
        await run_chat_session(
            client=client,
            system_prompt=system_prompt_content,
            registry=registry,
            policy=policy,
            skill_loaders=[northwind_loader],
            session_id=selected_session_id,
            max_report_blocks=10,
        )
    finally:
        await client.aclose()


if __name__ == "__main__":
    asyncio.run(_main())