from __future__ import annotations

import json
import sys
from pathlib import Path

from dotenv import load_dotenv
from pydantic import TypeAdapter
from rich.console import Console
from rich.table import Table

from evals.schemas import EvalCase
from src.utils.database import DatabaseManager, clean_sql_query

load_dotenv()

DATASET_PATH = Path(__file__).resolve().parent / "golden_dataset_v1.json"
HITL_ROW_THRESHOLD = 500


def validate_golden_dataset(path: Path = DATASET_PATH, check_db: bool = True) -> int:
    console = Console()

    if not path.exists():
        console.print(f"[bold red]No existe el dataset en:[/] {path}")
        return 1

    raw_data = json.loads(path.read_text(encoding="utf-8"))
    adapter = TypeAdapter(list[EvalCase])
    cases = adapter.validate_python(raw_data)

    # Validar unicidad de case_id
    ids = [c.case_id for c in cases]
    duplicates = {cid for cid in ids if ids.count(cid) > 1}
    if duplicates:
        console.print(f"[bold red]case_id duplicados:[/] {sorted(duplicates)}")
        return 1

    console.print(
        f"[bold green]✓ Esquema Pydantic OK:[/] {len(cases)} casos cargados desde {path.name}"
    )

    if not check_db:
        return 0

    table = Table(title="Validación SQL en vivo vs PostgreSQL (northwind)")
    table.add_column("case_id", style="cyan")
    table.add_column("category")
    table.add_column("queries", justify="right")
    table.add_column("max_rows", justify="right")
    table.add_column("expected_hitl", justify="center")
    table.add_column("status")

    sql_errors = 0
    hitl_mismatches = 0

    with DatabaseManager() as db:
        for case in cases:
            if not case.expected_queries:
                table.add_row(
                    case.case_id,
                    case.category,
                    "0",
                    "-",
                    str(case.expected_hitl),
                    "[dim]Sin SQL (OK)[/]",
                )
                continue

            max_rows = 0
            case_error: str | None = None

            for eq in case.expected_queries:
                try:
                    query = clean_sql_query(eq.sql)
                    df = db.execute(query)
                    max_rows = max(max_rows, len(df))
                except Exception as exc:
                    case_error = str(exc)
                    sql_errors += 1
                    break

            if case_error:
                table.add_row(
                    case.case_id,
                    case.category,
                    str(len(case.expected_queries)),
                    "ERR",
                    str(case.expected_hitl),
                    f"[bold red]SQL ERROR:[/] {case_error[:70]}",
                )
                continue

            triggers_hitl = max_rows > HITL_ROW_THRESHOLD
            if triggers_hitl != case.expected_hitl and case.category != "security_injection":
                hitl_mismatches += 1
                status = (
                    f"[bold yellow]REVISAR HITL[/] (filas={max_rows}, "
                    f"expected_hitl={case.expected_hitl})"
                )
            else:
                status = "[bold green]OK[/]"

            table.add_row(
                case.case_id,
                case.category,
                str(len(case.expected_queries)),
                str(max_rows),
                str(case.expected_hitl),
                status,
            )

    console.print(table)
    console.print(
        f"\nResumen: [bold]{len(cases)}[/] casos | "
        f"Errores SQL: [bold {'red' if sql_errors else 'green'}]{sql_errors}[/] | "
        f"Desajustes HITL: [bold {'yellow' if hitl_mismatches else 'green'}]{hitl_mismatches}[/]"
    )

    return 1 if sql_errors > 0 else 0


if __name__ == "__main__":
    sys.exit(validate_golden_dataset())