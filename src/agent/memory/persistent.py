from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

ALLOWED_MEMORY_KINDS: set[str] = {
    "user_preference",
    "business_rule",
    "user_correction",
    "kpi_definition",
    "analysis_pattern",
}


@dataclass(frozen=True)
class MemoryScope:
    """Frontera de aislamiento por usuario, proyecto, curso y sesión (C10)."""

    user_id: str
    project_id: str = ""
    course_id: str = ""
    session_id: str = ""


@dataclass(frozen=True)
class MemoryCandidate:
    """Candidato de memoria con provenance, confianza, vigencia y flags de política (C10)."""

    kind: str
    key: str
    value: Any
    source: str = "user_explicit"
    confidence: float = 1.0
    priority: int = 5
    expires_at: datetime | None = None
    confirmed: bool = True
    durable: bool = True
    sensitive: bool = False
    persist_allowed: bool = True


@dataclass(frozen=True)
class WriteDecision:
    """Resultado del Write Gate de memoria persistente."""

    allowed: bool
    reason: str


def _validate_kind(kind: Any) -> str:
    """Valida que `kind` pertenezca al catálogo permitido."""
    if not isinstance(kind, str) or not kind.strip():
        raise ValueError(
            f"El tipo de memoria ('kind') es obligatorio. Válidos: {sorted(ALLOWED_MEMORY_KINDS)}."
        )
    normalized = kind.strip()
    if normalized not in ALLOWED_MEMORY_KINDS:
        raise ValueError(
            f"Tipo de memoria no permitido '{normalized}'. Válidos: {sorted(ALLOWED_MEMORY_KINDS)}."
        )
    return normalized


def evaluate_write(candidate: MemoryCandidate) -> WriteDecision:
    """Write Gate: decide si un candidato cumple las reglas de persistencia durable (C10)."""
    if not candidate.persist_allowed:
        return WriteDecision(False, "Persistencia deshabilitada para este candidato.")
    if candidate.sensitive:
        return WriteDecision(False, "No se permite persistir información sensible.")
    if not candidate.confirmed:
        return WriteDecision(False, "Solo se persisten datos confirmados explícitamente.")
    if not candidate.durable:
        return WriteDecision(False, "Solo se persisten datos durables (no transitorios).")
    try:
        _validate_kind(candidate.kind)
    except ValueError as exc:
        return WriteDecision(False, str(exc))
    if not candidate.key or not candidate.key.strip():
        return WriteDecision(False, "La clave ('key') de memoria no puede estar vacía.")
    if not (0.0 <= float(candidate.confidence) <= 1.0):
        return WriteDecision(False, "La confianza ('confidence') debe estar entre 0.0 y 1.0.")
    return WriteDecision(True, "Aprobado para persistencia.")


def _normalize_json_payload(
    value: Any,
) -> dict[str, Any] | list[Any] | str | int | float | bool | None:
    """Garantiza un valor compatible con columnas JSONB de PostgreSQL."""
    if value is None or isinstance(value, (dict, list, str, int, float, bool)):
        return value
    return str(value)


class PostgresMemoryStore:
    """Persistent Memory estructurada con aislamiento por scope, TTL y `supersedes` (C10)."""

    def __init__(self, pool: ConnectionPool, schema: str = "agent_memory") -> None:
        self.pool = pool
        self.schema = schema

    def _table_ref(self) -> str:
        return f"{self.schema}.memory"

    def write(self, scope: MemoryScope, candidate: MemoryCandidate) -> dict[str, Any]:
        """Valida con `evaluate_write` e inserta una nueva memoria activa en PostgreSQL."""
        decision = evaluate_write(candidate)
        if not decision.allowed:
            raise ValueError(f"Memoria rechazada: {decision.reason}")

        clean_kind = _validate_kind(candidate.kind)
        memory_id = str(uuid4())
        now = datetime.now(timezone.utc)
        payload = Jsonb(_normalize_json_payload(candidate.value))
        table = self._table_ref()

        query = f"""
            INSERT INTO {table} (
                memory_id,
                user_id,
                project_id,
                course_id,
                session_id,
                kind,
                key,
                value_json,
                source,
                confidence,
                priority,
                created_at,
                updated_at,
                expires_at,
                supersedes,
                status
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, 'active')
            RETURNING
                memory_id, user_id, project_id, course_id, session_id,
                kind, key, value_json, source, confidence, priority,
                created_at, updated_at, expires_at, supersedes, status;
        """
        params = (
            memory_id,
            scope.user_id,
            scope.project_id,
            scope.course_id,
            scope.session_id,
            clean_kind,
            candidate.key.strip(),
            payload,
            candidate.source,
            float(candidate.confidence),
            int(candidate.priority),
            now,
            now,
            candidate.expires_at,
        )

        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(query, params)
                row = cur.fetchone()
            conn.commit()

        return dict(row) if row else {}

    def retrieve(
        self,
        scope: MemoryScope,
        query: str | None = None,
        kinds: set[str] | None = None,
        limit: int = 5,
    ) -> list[dict[str, Any]]:
        """Retrieve Gate: recupera memorias activas y vigentes aisladas estrictamente al `scope`."""
        table = self._table_ref()
        now = datetime.now(timezone.utc)

        clauses = [
            "user_id = %s",
            "project_id = %s",
            "course_id = %s",
            "status = 'active'",
            "(expires_at IS NULL OR expires_at > %s)",
        ]
        params: list[Any] = [scope.user_id, scope.project_id, scope.course_id, now]

        if scope.session_id:
            clauses.append("(session_id = '' OR session_id = %s)")
            params.append(scope.session_id)
        else:
            clauses.append("session_id = ''")

        if kinds is not None:
            validated_kinds = [_validate_kind(k) for k in kinds]
            if not validated_kinds:
                raise ValueError(
                    f"Si se especifica 'kinds', debe contener al menos un tipo válido: {sorted(ALLOWED_MEMORY_KINDS)}."
                )
            clauses.append("kind = ANY(%s)")
            params.append(validated_kinds)

        if query and query.strip():
            pattern = f"%{query.strip()}%"
            clauses.append("(key ILIKE %s OR value_json::text ILIKE %s)")
            params.extend([pattern, pattern])

        params.append(limit)

        sql_query = f"""
            SELECT
                memory_id, user_id, project_id, course_id, session_id,
                kind, key, value_json, source, confidence, priority,
                created_at, updated_at, expires_at, supersedes, status
            FROM {table}
            WHERE {" AND ".join(clauses)}
            ORDER BY priority DESC, confidence DESC, updated_at DESC
            LIMIT %s;
        """

        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(sql_query, params)
                rows = cur.fetchall()

        return [dict(r) for r in rows]

    def supersede(
        self,
        old_memory_id: str,
        scope: MemoryScope,
        candidate: MemoryCandidate,
    ) -> dict[str, Any]:
        """Reemplaza atómicamente una memoria activa marcando la anterior como `superseded`."""
        decision = evaluate_write(candidate)
        if not decision.allowed:
            raise ValueError(f"Nueva memoria rechazada: {decision.reason}")

        clean_kind = _validate_kind(candidate.kind)
        new_id = str(uuid4())
        now = datetime.now(timezone.utc)
        payload = Jsonb(_normalize_json_payload(candidate.value))
        table = self._table_ref()

        with self.pool.connection() as conn:
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    f"""
                    SELECT memory_id
                    FROM {table}
                    WHERE memory_id = %s
                      AND user_id = %s
                      AND project_id = %s
                      AND course_id = %s
                      AND status = 'active'
                    FOR UPDATE;
                    """,
                    (old_memory_id, scope.user_id, scope.project_id, scope.course_id),
                )
                if not cur.fetchone():
                    raise LookupError(
                        f"No se encontró memoria activa '{old_memory_id}' para el scope indicado."
                    )

                cur.execute(
                    f"""
                    UPDATE {table}
                    SET status = 'superseded',
                        updated_at = %s
                    WHERE memory_id = %s;
                    """,
                    (now, old_memory_id),
                )

                cur.execute(
                    f"""
                    INSERT INTO {table} (
                        memory_id, user_id, project_id, course_id, session_id,
                        kind, key, value_json, source, confidence, priority,
                        created_at, updated_at, expires_at, supersedes, status
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'active')
                    RETURNING
                        memory_id, user_id, project_id, course_id, session_id,
                        kind, key, value_json, source, confidence, priority,
                        created_at, updated_at, expires_at, supersedes, status;
                    """,
                    (
                        new_id,
                        scope.user_id,
                        scope.project_id,
                        scope.course_id,
                        scope.session_id,
                        clean_kind,
                        candidate.key.strip(),
                        payload,
                        candidate.source,
                        float(candidate.confidence),
                        int(candidate.priority),
                        now,
                        now,
                        candidate.expires_at,
                        old_memory_id,
                    ),
                )
                new_row = cur.fetchone()

            conn.commit()

        return dict(new_row) if new_row else {}

    def delete(self, memory_id: str, scope: MemoryScope) -> bool:
        """Realiza borrado lógico (`status = 'deleted'`) respetando el scope."""
        now = datetime.now(timezone.utc)
        table = self._table_ref()

        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    UPDATE {table}
                    SET status = 'deleted',
                        updated_at = %s
                    WHERE memory_id = %s
                      AND user_id = %s
                      AND project_id = %s
                      AND course_id = %s
                      AND status = 'active';
                    """,
                    (now, memory_id, scope.user_id, scope.project_id, scope.course_id),
                )
                updated = cur.rowcount > 0
            conn.commit()

        return updated