from __future__ import annotations

from datetime import datetime, timezone
import json
from typing import Any

TOOL_PROGRESS_LABELS: dict[str, str] = {
    "load_skill_instructions_tool": "Cargando mis habilidades...",
    "load_skill_reference_tool": "Revisando mis recursos...",
    "recall_memory_tool": "Consultando mi memoria y reglas...",
    "save_memory_tool": "Guardando nueva regla en memoria...",
    "supersede_memory_tool": "Actualizando regla en memoria...",
    "execute_query_tool": "Consultando la base de datos...",
    "summarize_dataframe_tool": "Analizando y resumiendo datos...",
    "create_plotly_chart_tool": "Graficando...",
    "export_excel_tool": "Exportando a Excel...",
    "generate_html_report_tool": "Diseñando reporte ejecutivo...",
}

RESOURCE_PROGRESS_LABELS: list[tuple[str, str]] = [
    ("dw-star-schema", "Revisando esquema de base de datos..."),
    ("kpi-definitions", "Revisando definiciones de métricas y KPIs..."),
    ("kpi-sql-examples", "Revisando ejemplos SQL complejos..."),
    ("chart-selection-guide", "Revisando guía de gráficos..."),
    ("executive-report-template", "Revisando plantilla de reporte..."),
    ("report-workflow-example", "Revisando guía de flujo de reporte..."),
]


def _utc_now_iso() -> str:
    """Devuelve el timestamp UTC actual en formato ISO-8601."""
    return datetime.now(timezone.utc).isoformat()


def _resolve_tool_label(tool_name: str | None, arguments: dict[str, Any] | None) -> str:
    """Traduce una tool (y recurso puntual) a un mensaje breve y claro para el usuario."""
    if not tool_name:
        return "Ejecutando herramienta..."

    if tool_name == "load_skill_reference_tool" and isinstance(arguments, dict):
        rel_path = str(arguments.get("relative_path") or "").lower()
        for fragment, label in RESOURCE_PROGRESS_LABELS:
            if fragment in rel_path:
                return label

    return TOOL_PROGRESS_LABELS.get(tool_name, f"Ejecutando {tool_name}...")


def map_runtime_event(raw_event: dict[str, Any]) -> dict[str, Any]:
    """Convierte un evento interno de `runtime.py` o `RunQueueManager` en payload SSE legible."""
    event_type = str(raw_event.get("type") or "progress")
    tool_name = raw_event.get("tool_name")
    arguments = raw_event.get("arguments")
    step = raw_event.get("step")

    if event_type == "queued":
        pos = int(raw_event.get("queue_position") or 1)
        label = (
            f"En cola (posición #{pos})... esperando turno"
            if pos > 0
            else "Preparando ejecución..."
        )
    elif event_type == "queue_update":
        pos = int(raw_event.get("queue_position") or 0)
        label = (
            f"En cola (posición #{pos})... esperando turno"
            if pos > 0
            else "Iniciando análisis..."
        )
    elif event_type in {"job_started", "run_started"}:
        label = (
            "Retomando ejecución tras aprobación..."
            if raw_event.get("resumed_from_hitl")
            else "Iniciando análisis..."
        )
    elif event_type == "thinking":
        label = "Analizando el próximo paso..."
    elif event_type == "tool_started":
        label = _resolve_tool_label(tool_name, arguments)
    elif event_type == "tool_finished":
        ok = bool(raw_event.get("ok", True))
        base = _resolve_tool_label(tool_name, arguments).rstrip(".")
        label = f"{base} listo" if ok else f"Ajustando tras incidencia en {tool_name}"
    elif event_type == "hitl_resuming":
        label = "Revalidando política y ejecutando acción aprobada..."
    elif event_type == "hitl_resolved":
        label = (
            "Consulta aprobada ejecutada"
            if raw_event.get("ok")
            else "Acción HITL finalizada sin ejecución exitosa"
        )
    elif event_type == "waiting_for_approval":
        label = "Esperando tu revisión y aprobación..."
    elif event_type == "final_answer":
        label = "Redactando respuesta final..."
    elif event_type == "run_finished":
        stop_reason = raw_event.get("stop_reason")
        if stop_reason == "final_answer":
            label = "Listo"
        elif stop_reason == "waiting_for_approval":
            label = "En espera de aprobación humana"
        else:
            label = f"Ejecución finalizada ({stop_reason})"
    elif event_type == "job_error":
        label = "Ocurrió un error al procesar la solicitud."
    else:
        label = str(raw_event.get("label") or "Procesando...")

    return {
        "event": event_type,
        "label": label,
        "run_id": raw_event.get("run_id"),
        "trace_id": raw_event.get("trace_id"),
        "step": step,
        "tool_name": tool_name,
        "ok": raw_event.get("ok"),
        "stop_reason": raw_event.get("stop_reason"),
        "queue_position": raw_event.get("queue_position"),
        "answer": raw_event.get("answer"),
        "artifacts": raw_event.get("artifacts"),
        "hitl_state": raw_event.get("state") or raw_event.get("hitl_state"),
        "error": raw_event.get("error"),
        "ts": _utc_now_iso(),
    }


def format_sse(event_name: str, data: dict[str, Any]) -> str:
    """Serializa un evento en formato estándar SSE (`text/event-stream`)."""
    serialized = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {serialized}\n\n"