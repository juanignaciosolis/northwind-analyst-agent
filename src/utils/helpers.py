from __future__ import annotations

import json
from typing import Any
import uuid

from rich.console import Console
from rich.markdown import Markdown
from rich.panel import Panel
from rich.prompt import Prompt
from rich.syntax import Syntax
from rich.table import Table
import sqlparse

console = Console()


def _summarize_tool_output(tool_name: str, content: Any) -> str:
    """Extrae un resumen breve de la salida de una tool para imprimir en consola."""
    try:
        data = json.loads(content) if isinstance(content, str) else content
    except (json.JSONDecodeError, TypeError):
        text = str(content).strip().replace("\n", " ")
        return text[:100] + ("..." if len(text) > 100 else "")

    if not isinstance(data, dict):
        return str(data)[:100]

    if tool_name == "recall_memory_tool":
        keys = [m.get("key") for m in data.get("memories", [])]
        return f"{data.get('count', 0)} memorias activas {keys if keys else ''}".strip()

    if tool_name in ("save_memory_tool", "supersede_memory_tool"):
        mem = data.get("memory", {})
        return (
            f"status={data.get('status')} | key='{mem.get('key')}' "
            f"(id={mem.get('memory_id')})"
        )

    if tool_name == "execute_query_tool":
        if "dataset_id" in data:
            return f"dataset_id='{data['dataset_id']}' ({data.get('total_rows', '?')} filas)"
        return f"filas devueltas={len(data.get('rows', data))}"

    if tool_name == "summarize_dataframe_tool":
        return f"resumen generado ({len(json.dumps(data))} chars)"

    if tool_name == "create_plotly_chart_tool":
        return (
            f"gráfico exportado en "
            f"{data.get('artifact_path', data.get('file_path', 'artifacts/'))}"
        )

    if tool_name == "export_excel_tool":
        return (
            f"Excel generado en {data.get('artifact_path', 'artifacts/')} "
            f"({data.get('rows_exported', '?')} filas)"
        )

    if tool_name == "generate_html_report_tool":
        return (
            f"reporte HTML generado en {data.get('artifact_path', 'artifacts/')} "
            f"({data.get('blocks_count', '?')} bloques)"
        )

    if tool_name in ("load_skill_instructions_tool", "load_skill_reference_tool"):
        return "recurso cargado"

    return json.dumps(data, ensure_ascii=False)[:100]


def log_agent_event(
    event: str,
    *,
    step: int | None = None,
    tool_name: str | None = None,
    arguments: dict[str, Any] | None = None,
    result: Any | None = None,
    message: str | None = None,
) -> None:
    """Imprime trazas limpias y acotadas del ciclo Decide -> Act -> Observe en CLI."""
    if event == "step":
        console.print(f"[dim]── Paso {step} ──[/dim]")

    elif event == "tool_call":
        is_query = tool_name == "execute_query_tool" and isinstance(arguments, dict)
        raw_sql = arguments.get("query") or arguments.get("sql") if is_query else None

        if raw_sql:
            other_args = {
                k: v for k, v in arguments.items() if k not in ("query", "sql")
            }
            extra = f" [dim]{other_args}[/dim]" if other_args else ""
            formatted_sql = sqlparse.format(
                str(raw_sql).strip(),
                reindent=True,
                keyword_case="upper",
            )
            console.print(f"  [cyan]⚙ Tool:[/cyan] [bold]{tool_name}[/bold]{extra}")
            console.print(
                Syntax(formatted_sql, "sql", theme="monokai", word_wrap=True)
            )
        else:
            args_str = ""
            if arguments:
                compact_args = {
                    k: (v if len(str(v)) <= 60 else f"{str(v)[:57]}...")
                    for k, v in arguments.items()
                }
                args_str = f" [dim]{compact_args}[/dim]"
            console.print(f"  [cyan]⚙ Tool:[/cyan] [bold]{tool_name}[/bold]{args_str}")

    elif event == "tool_result" and result is not None:
        meta = getattr(result, "metadata", None) or {}
        latency = meta.get("latency_ms")
        latency_str = f" [dim]({latency} ms)[/dim]" if latency is not None else ""

        if getattr(result, "ok", False):
            summary = _summarize_tool_output(tool_name or "", result.content)
            console.print(f"  [green]✔ OK[/green]{latency_str} → {summary}")
        else:
            if tool_name == "execute_query_tool":
                console.print(
                    Panel(
                        str(result.content).strip(),
                        title=f"[bold red]Error en {tool_name}[/bold red]{latency_str}",
                        border_style="red",
                        padding=(0, 1),
                    )
                )
            else:
                err_preview = str(result.content).splitlines()[0][:120]
                console.print(f"  [red]✖ Error[/red]{latency_str} → {err_preview}")

    elif event == "final":
        console.print(
            Panel(
                Markdown(message or ""),
                title="[bold green]Asistente[/bold green]",
                border_style="green",
                padding=(1, 2),
            )
        )

    elif event == "warn":
        console.print(f"[bold yellow]⚠ {message}[/bold yellow]")


def select_session_id(known_sessions: list[str] | None = None) -> str:
    """Permite iniciar una sesión nueva o retomar un session_id previo desde CLI."""
    console.print("\n[bold cyan]Sesión[/bold cyan]")
    console.print(
        "[dim]Escribí 'nueva' (o Enter) para una sesión nueva, o elegí/pegá un session_id.[/dim]"
    )

    if known_sessions:
        table = Table(show_header=True, header_style="bold magenta")
        table.add_column("#", justify="right", style="dim", width=4)
        table.add_column("Session ID", style="cyan")

        for idx, sid in enumerate(known_sessions, start=1):
            table.add_row(str(idx), sid)
        console.print(table)

    choice = Prompt.ask("[bold blue]Sesión[/bold blue]", default="nueva").strip()

    if not choice or choice.lower() in {"nueva", "new", "n"}:
        return f"session_{uuid.uuid4().hex[:8]}"

    if known_sessions and choice.isdigit():
        idx = int(choice)
        if 1 <= idx <= len(known_sessions):
            return known_sessions[idx - 1]

    return choice