from __future__ import annotations

import json
from typing import Any

import pandas as pd

from src.agent.tools.runtime import ExecutionContext, ToolResult
from src.agent.tools.schemas import QuerySchema, SummarizeSchema

INLINE_ROW_THRESHOLD = 24


def _deduplicate_columns(raw_columns: list[str]) -> list[str]:
    """Desambigua nombres de columnas repetidos (ej. ['max', 'max'] -> ['max', 'max_2'])."""
    seen: dict[str, int] = {}
    unique: list[str] = []
    for col in raw_columns:
        col_str = str(col)
        count = seen.get(col_str, 0) + 1
        seen[col_str] = count
        unique.append(col_str if count == 1 else f"{col_str}_{count}")
    return unique


def execute_query_tool(
    args: QuerySchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Ejecuta un SELECT de solo lectura en PostgreSQL y guarda el DataFrame en Working Memory."""
    if context is None or context.db_pool is None:
        return ToolResult(
            ok=False,
            content="Error crítico: No hay un pool de base de datos configurado en el contexto.",
            metadata={"error_type": "NoDatabasePoolError", "name": "execute_query_tool"},
        )

    params = QuerySchema.model_validate(args)
    query = params.query

    try:
        with context.db_pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute("SET TRANSACTION READ ONLY;")
                    cur.execute("SELECT set_config('statement_timeout', '5000', true);")
                    cur.execute(query)
                    filas = cur.fetchall()
                    columnas = _deduplicate_columns([desc[0] for desc in cur.description])
                    df = pd.DataFrame(filas, columns=columnas)

        dataset_id = "ds_ephemeral"
        if hasattr(context, "store"):
            dataset_id = context.store.add(
                df=df,
                query=query,
                session_id=context.session_id,
            )

        total_rows = len(df)
        if total_rows <= INLINE_ROW_THRESHOLD:
            payload = {
                "dataset_id": dataset_id,
                "total_rows": total_rows,
                "columns": columnas,
                "data": df.to_dict(orient="records"),
                "status": "complete_data",
                "message": "Datos completos disponibles.",
            }
        else:
            payload = {
                "dataset_id": dataset_id,
                "total_rows": total_rows,
                "columns": columnas,
                "status": "metadata_only",
                "message": (
                    "Dataset guardado en memoria. "
                    f"Para ver estadísticas o filas específicas, usa 'summarize_dataframe_tool' con dataset_id='{dataset_id}'."
                ),
            }

        return ToolResult(
            ok=True,
            content=json.dumps(payload, default=str),
            metadata={
                "dataset_id": dataset_id,
                "total_rows_fetched": total_rows,
                "columns": columnas,
                "name": "execute_query_tool",
                "status": payload["status"],
            },
        )

    except Exception as exc:
        return ToolResult(
            ok=False,
            content=f"Error al ejecutar la consulta: {exc}",
            metadata={"error_type": type(exc).__name__, "name": "execute_query_tool"},
        )


def summarize_dataframe_tool(
    args: SummarizeSchema | dict[str, Any],
    context: ExecutionContext | None = None,
) -> ToolResult:
    """Inspecciona un DataFrame en memoria devolviendo estadísticas, ordenamiento y un slice acotado."""
    params = SummarizeSchema.model_validate(args)

    if context is None or not hasattr(context, "store"):
        return ToolResult(
            ok=False,
            content="Error: No hay contexto de ejecución disponible.",
            metadata={"error_type": "NoContextAvailable", "name": "summarize_dataframe_tool"},
        )

    target_dataset_id = params.dataset_id
    df = context.store.get(session_id=context.session_id, dataset_id=target_dataset_id)
    if df is None:
        session_ids = context.store.list_ids(context.session_id)
        return ToolResult(
            ok=False,
            content=(
                f"Dataset '{target_dataset_id}' no encontrado en la sesión '{context.session_id}'. "
                f"IDs disponibles en la sesión: {session_ids}"
            ),
        )

    if df.empty:
        return ToolResult(ok=False, content="El dataset está vacío (0 filas).")

    try:
        # Desambigua columnas repetidas antes de serializar a dict
        dedup_cols: list[str] = []
        seen: dict[str, int] = {}
        for col in df.columns:
            col_str = str(col)
            if col_str in seen:
                seen[col_str] += 1
                dedup_cols.append(f"{col_str}_{seen[col_str]}")
            else:
                seen[col_str] = 0
                dedup_cols.append(col_str)

        work_df = df.copy()
        work_df.columns = dedup_cols

        results: dict[str, Any] = {
            "dataset_id": target_dataset_id,
            "source_total_rows": len(work_df),
            "columns": dedup_cols,
        }

        if params.describe_numeric:
            numeric_cols = work_df.select_dtypes(include=["number"])
            if not numeric_cols.empty:
                results["descriptive_statistics"] = (
                    numeric_cols.describe().T.round(2).to_dict(orient="index")
                )
            else:
                results["descriptive_statistics"] = "No hay columnas numéricas."

        view_df = work_df
        if params.sort_by:
            if params.sort_by in view_df.columns:
                view_df = view_df.sort_values(
                    by=params.sort_by,
                    ascending=params.ascending,
                )
            else:
                return ToolResult(
                    ok=False,
                    content=f"La columna '{params.sort_by}' no existe. Válidas: {list(view_df.columns)}",
                )

        sliced_df = view_df.iloc[params.slice_start : params.slice_end]
        results["data_slice"] = {
            "showing_rows": f"Desde índice {params.slice_start} hasta {params.slice_start + len(sliced_df)}",
            "data": sliced_df.to_dict(orient="records"),
        }

        return ToolResult(
            ok=True,
            content=json.dumps(results, default=str, ensure_ascii=False),
            metadata={"dataset_id": target_dataset_id, "name": "summarize_dataframe_tool"},
        )

    except Exception as exc:
        return ToolResult(ok=False, content=f"Error inspeccionando el dataframe: {exc}")