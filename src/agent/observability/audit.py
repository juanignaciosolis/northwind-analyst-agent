from __future__ import annotations

import json
import logging
from typing import Any, Literal

from psycopg_pool import ConnectionPool
from pydantic import BaseModel, Field

from src.agent.observability.sanitizer import sanitize_payload

logger = logging.getLogger(__name__)

AuditDecision = Literal[
    "allowed",
    "denied",
    "approved",
    "edited",
    "rejected",
    "deferred",
    "blocked",
    "proposed",
]

AuditOutcome = Literal["ok", "failed", "blocked", "pending", "rejected"]


class AuditEventInput(BaseModel):
    """Contrato estructurado de un evento auditable de gobierno (C15)."""

    run_id: str = Field(min_length=1)
    session_id: str = Field(min_length=1)
    trace_id: str | None = None
    actor: str = Field(min_length=1)
    event_type: str = Field(min_length=1)
    tool_name: str | None = None
    action_id: str | None = None
    action_version: int | None = None
    args_hash: str | None = None
    idempotency_key: str | None = None
    decision: str | None = None
    risk_level: str | None = None
    outcome: str = Field(min_length=1)
    details: dict[str, Any] = Field(default_factory=dict)


class PostgresAuditStore:
    """Almacén durable y append-only de eventos de gobierno en `agent_audit.audit_events` (C15)."""

    def __init__(
        self,
        pool: ConnectionPool,
        *,
        schema: str = "agent_audit",
        fail_closed: bool = False,
    ) -> None:
        """Inicializa el store de auditoría sobre el pool con permisos de escritura."""
        self.pool = pool
        self.schema = schema
        self.fail_closed = fail_closed

    def record(
        self,
        *,
        run_id: str,
        session_id: str,
        actor: str,
        event_type: str,
        outcome: str,
        trace_id: str | None = None,
        tool_name: str | None = None,
        action_id: str | None = None,
        action_version: int | None = None,
        args_hash: str | None = None,
        idempotency_key: str | None = None,
        decision: str | None = None,
        risk_level: str | None = None,
        details: dict[str, Any] | None = None,
    ) -> int | None:
        """Inserta un registro inmutable en `agent_audit.audit_events` y devuelve su `audit_id`."""
        event = AuditEventInput(
            run_id=run_id,
            session_id=session_id,
            trace_id=trace_id,
            actor=actor,
            event_type=event_type,
            tool_name=tool_name,
            action_id=action_id,
            action_version=action_version,
            args_hash=args_hash,
            idempotency_key=idempotency_key,
            decision=decision,
            risk_level=risk_level,
            outcome=outcome,
            details=details or {},
        )
        safe_details = sanitize_payload(event.details, capture_content=True)

        try:
            with self.pool.connection() as conn:
                with conn.transaction():
                    with conn.cursor() as cur:
                        cur.execute(
                            f"""
                            INSERT INTO {self.schema}.audit_events (
                                run_id,
                                session_id,
                                trace_id,
                                actor,
                                event_type,
                                tool_name,
                                action_id,
                                action_version,
                                args_hash,
                                idempotency_key,
                                decision,
                                risk_level,
                                outcome,
                                details_json
                            )
                            VALUES (
                                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s::jsonb
                            )
                            RETURNING audit_id;
                            """,
                            (
                                event.run_id,
                                event.session_id,
                                event.trace_id,
                                event.actor,
                                event.event_type,
                                event.tool_name,
                                event.action_id,
                                event.action_version,
                                event.args_hash,
                                event.idempotency_key,
                                event.decision,
                                event.risk_level,
                                event.outcome,
                                json.dumps(safe_details, ensure_ascii=False, default=str),
                            ),
                        )
                        row = cur.fetchone()
                        return int(row[0]) if row else None
        except Exception as exc:
            logger.error(
                "Error escribiendo evento de auditoría '%s' (run_id=%s): %s",
                event_type,
                run_id,
                exc,
            )
            if self.fail_closed:
                raise
            return None