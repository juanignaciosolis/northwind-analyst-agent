from __future__ import annotations

import json
import re
from typing import Any

from src.agent.hitl.state import (
    PENDING_HITL_STATUSES,
    AgentRunState,
    StaleCheckpointError,
)

_SAFE_SCHEMA_RE = re.compile(r"^[a-zA-Z_][a-zA-Z0-9_]*$")


class PostgresCheckpointStore:
    """Almacén transaccional de checkpoints HITL en PostgreSQL (`agent_app.hitl_checkpoints`).

    Reemplaza a `JsonCheckpointStore` en entornos multiusuario concurrentes manteniendo
    el mismo contrato (`save`, `load`, `find_pending_by_thread`) y la verificación
    optimista de versión (`StaleCheckpointError`).
    """

    def __init__(self, pool: Any, *, schema: str = "agent_app") -> None:
        """Inicializa el store sobre un pool `psycopg_pool` de lectura/escritura."""
        if not _SAFE_SCHEMA_RE.fullmatch(schema):
            raise ValueError(f"Nombre de esquema inválido: {schema!r}")
        self.pool = pool
        self.schema = schema

    def save(self, state: AgentRunState) -> AgentRunState:
        """Persiste un snapshot del `AgentRunState` verificando `checkpoint_version` bajo lock."""
        with self.pool.connection() as conn:
            with conn.transaction():
                with conn.cursor() as cur:
                    cur.execute(
                        f"""
                        SELECT checkpoint_version
                        FROM {self.schema}.hitl_checkpoints
                        WHERE run_id = %s
                        FOR UPDATE;
                        """,
                        (state.run_id,),
                    )
                    row = cur.fetchone()
                    current_version = int(row[0]) if row else 0

                    if state.checkpoint_version != current_version:
                        raise StaleCheckpointError(
                            f"snapshot viejo: state={state.checkpoint_version}, "
                            f"store={current_version}"
                        )

                    new_version = current_version + 1
                    saved = state.model_copy(update={"checkpoint_version": new_version})
                    user_id = str(saved.context_capsule.get("user_id") or "")
                    payload = json.dumps(saved.model_dump(mode="json"), ensure_ascii=False)

                    cur.execute(
                        f"""
                        INSERT INTO {self.schema}.hitl_checkpoints (
                            run_id,
                            thread_id,
                            user_id,
                            status,
                            checkpoint_version,
                            state_json,
                            created_at,
                            updated_at
                        )
                        VALUES (%s, %s, %s, %s, %s, %s::jsonb, NOW(), NOW())
                        ON CONFLICT (run_id) DO UPDATE SET
                            thread_id = EXCLUDED.thread_id,
                            user_id = EXCLUDED.user_id,
                            status = EXCLUDED.status,
                            checkpoint_version = EXCLUDED.checkpoint_version,
                            state_json = EXCLUDED.state_json,
                            updated_at = NOW();
                        """,
                        (
                            saved.run_id,
                            saved.thread_id,
                            user_id,
                            saved.status,
                            new_version,
                            payload,
                        ),
                    )
                    return saved

    def load(self, run_id: str) -> AgentRunState:
        """Recupera y valida el último snapshot persistido para `run_id`."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT state_json
                    FROM {self.schema}.hitl_checkpoints
                    WHERE run_id = %s;
                    """,
                    (run_id,),
                )
                row = cur.fetchone()
                if row is None:
                    raise KeyError(f"Run inexistente: {run_id}")
                raw_state = row[0]
                if isinstance(raw_state, str):
                    raw_state = json.loads(raw_state)
                return AgentRunState.model_validate(raw_state)

    def find_pending_by_thread(self, thread_id: str) -> AgentRunState | None:
        """Devuelve el checkpoint HITL pendiente más reciente del hilo, si existe."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT state_json
                    FROM {self.schema}.hitl_checkpoints
                    WHERE thread_id = %s
                      AND status = ANY(%s)
                    ORDER BY updated_at DESC
                    LIMIT 1;
                    """,
                    (thread_id, list(PENDING_HITL_STATUSES)),
                )
                row = cur.fetchone()
                if row is None:
                    return None
                raw_state = row[0]
                if isinstance(raw_state, str):
                    raw_state = json.loads(raw_state)
                return AgentRunState.model_validate(raw_state)

    def list_by_thread(self, thread_id: str, *, limit: int = 20) -> list[AgentRunState]:
        """Lista los checkpoints HITL registrados en un hilo ordenados del más reciente al más antiguo."""
        with self.pool.connection() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    f"""
                    SELECT state_json
                    FROM {self.schema}.hitl_checkpoints
                    WHERE thread_id = %s
                    ORDER BY updated_at DESC
                    LIMIT %s;
                    """,
                    (thread_id, max(1, int(limit))),
                )
                rows = cur.fetchall()
                results: list[AgentRunState] = []
                for (raw_state,) in rows:
                    if isinstance(raw_state, str):
                        raw_state = json.loads(raw_state)
                    results.append(AgentRunState.model_validate(raw_state))
                return results