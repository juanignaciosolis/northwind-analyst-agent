from __future__ import annotations

import re
from typing import Any, Literal

from psycopg_pool import ConnectionPool

FORBIDDEN_SQL_KEYWORDS: set[str] = {
    "INSERT",
    "UPDATE",
    "DELETE",
    "DROP",
    "CREATE",
    "ALTER",
    "TRUNCATE",
    "REPLACE",
    "MERGE",
    "UPSERT",
    "GRANT",
    "REVOKE",
    "SET",
    "RESET",
    "COPY",
    "VACUUM",
    "ANALYZE",
    "CLUSTER",
    "REINDEX",
    "LOCK",
    "CALL",
    "DO",
    "EXECUTE",
    "PREPARE",
    "DEALLOCATE",
    "BEGIN",
    "COMMIT",
    "ROLLBACK",
    "SAVEPOINT",
    "INTO",  # Bloquea SELECT ... INTO nueva_tabla
}

DANGEROUS_SQL_PATTERNS: list[re.Pattern[str]] = [
    re.compile(r"\bFOR\s+(NO\s+KEY\s+)?(UPDATE|SHARE)\b", re.IGNORECASE),
    re.compile(r"\bagent_memory\b", re.IGNORECASE),
    re.compile(r"\bagent_observability\b", re.IGNORECASE),
    re.compile(r"\bagent_audit\b", re.IGNORECASE),
    re.compile(r"\bagent_app\b", re.IGNORECASE),
    re.compile(
        r"\b(pg_sleep|set_config|pg_terminate_backend|pg_cancel_backend|"
        r"pg_reload_conf|lo_import|lo_export|lo_unlink|dblink|dblink_exec)\s*\(",
        re.IGNORECASE,
    ),
]


class HitlRequiredError(RuntimeError):
    """Excepción lanzada cuando una consulta supera los umbrales HITL configurados (C11)."""

    def __init__(
        self,
        message: str,
        *,
        reason: str | None = None,
        evidence: list[str] | None = None,
        risk_level: Literal["low", "medium", "high"] = "medium",
    ) -> None:
        super().__init__(message)
        self.reason = reason or message
        self.evidence = evidence or []
        self.risk_level = risk_level


def validate_readonly_select_sql(query: str) -> str | None:
    """Valida que la consulta sea una única sentencia SELECT ... FROM de solo lectura."""
    if not query or not query.strip():
        return "Política SQL: la consulta está vacía."

    # Quita comentarios SQL antes de inspeccionar tokens
    cleaned = re.sub(r"/\*.*?\*/", " ", query, flags=re.DOTALL)
    cleaned = re.sub(r"--[^\r\n]*", " ", cleaned).strip()

    without_trailing_semi = cleaned.rstrip(";").strip()
    if ";" in without_trailing_semi:
        return "Política SQL: no se permiten múltiples sentencias separadas por ';'."

    # Neutraliza literales entre comillas para evitar falsos positivos
    sanitized = re.sub(r"'(?:''|[^'])*'", "''", without_trailing_semi)
    sanitized = re.sub(r'"(?:""|[^"])*"', '""', sanitized)

    tokens = re.findall(r"\b[A-Z_]+\b", sanitized.upper())
    if not tokens:
        return "Política SQL: la consulta no contiene instrucciones válidas."

    if tokens[0] not in {"SELECT", "WITH"}:
        return (
            f"Política SQL: solo se permiten sentencias SELECT ... FROM "
            f"(se recibió '{tokens[0]}')."
        )

    token_set = set(tokens)
    if "SELECT" not in token_set or "FROM" not in token_set:
        return "Política SQL: toda consulta debe contener explícitamente SELECT y FROM."

    forbidden_found = sorted(token_set & FORBIDDEN_SQL_KEYWORDS)
    if forbidden_found:
        return (
            f"Política SQL: palabras clave prohibidas en modo lectura: "
            f"{', '.join(forbidden_found)}."
        )

    for pattern in DANGEROUS_SQL_PATTERNS:
        if pattern.search(sanitized):
            return "Política SQL: la consulta usa cláusulas, funciones o esquemas no permitidos."

    return None


def _collect_plan_nodes(plan_node: dict[str, Any]) -> list[str]:
    """Recorre recursivamente el árbol de EXPLAIN y devuelve los tipos de nodo."""
    nodes = [plan_node.get("Node Type", "Unknown")]
    for subplan in plan_node.get("Plans", []):
        nodes.extend(_collect_plan_nodes(subplan))
    return nodes


def inspect_query_plan(
    pool: ConnectionPool,
    query: str,
    *,
    cost_to_ms_factor: float = 0.2,
) -> dict[str, Any]:
    """Ejecuta EXPLAIN (FORMAT JSON) sin ANALYZE y estima filas y latencia antes de ejecutar."""
    clean_query = query.strip().rstrip(";")
    with pool.connection() as conn:
        with conn.transaction():
            with conn.cursor() as cur:
                cur.execute("SET TRANSACTION READ ONLY;")
                cur.execute(f"EXPLAIN (FORMAT JSON) {clean_query};")
                raw_plan = cur.fetchone()[0]

    plan_node = raw_plan[0]["Plan"]
    total_cost = float(plan_node.get("Total Cost", 0.0))
    plan_rows = int(plan_node.get("Plan Rows", 0))
    estimated_latency_ms = round(total_cost * cost_to_ms_factor, 2)

    return {
        "node_types": _collect_plan_nodes(plan_node),
        "total_cost": total_cost,
        "plan_rows": plan_rows,
        "estimated_latency_ms": estimated_latency_ms,
    }