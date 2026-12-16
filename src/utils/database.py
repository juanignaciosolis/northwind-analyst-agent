from __future__ import annotations

import logging
from typing import Any

from psycopg_pool import ConnectionPool

from src.settings import settings

logger = logging.getLogger(__name__)


def create_db_pool(read_only: bool = False) -> ConnectionPool:
    """Crea un ConnectionPool explícito hacia PostgreSQL en modo lectura o escritura.

    Args:
        read_only: Si es True, conecta con el rol analítico de solo lectura sobre
            `northwind` forzando `default_transaction_read_only=on`. Si es False,
            conecta con permisos administrativos sobre `northwind` y `agent_memory`.
    """
    if read_only:
        user = settings.db_ro_user
        password = settings.get_db_ro_password()
        options = "-c search_path=northwind,public -c default_transaction_read_only=on"
        mode_label = "READ-ONLY"
    else:
        user = settings.db_user
        password = settings.get_db_password()
        options = "-c search_path=northwind,agent_memory,public"
        mode_label = "READ-WRITE"

    logger.info("Creando ConnectionPool [%s] como usuario '%s'...", mode_label, user)
    return ConnectionPool(
        conninfo="",
        kwargs={
            "host": settings.db_host,
            "dbname": settings.db_name,
            "user": user,
            "password": password,
            "port": settings.db_port,
            "options": options,
        },
        min_size=settings.db_pool_min_connections,
        max_size=settings.db_pool_max_connections,
        timeout=settings.db_pool_timeout_seconds,
        open=True,
    )


def inspect_db_pool_permissions(
    pool: ConnectionPool,
    schema: str = "northwind",
) -> dict[str, Any]:
    """Verifica en PostgreSQL si el usuario del pool tiene privilegios de escritura (fail-closed)."""
    with pool.connection() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT
                    current_user AS db_user,
                    current_setting('transaction_read_only') = 'on' AS is_tx_read_only,
                    (
                        SELECT rolsuper
                        FROM pg_catalog.pg_roles
                        WHERE rolname = current_user
                    ) AS is_superuser,
                    has_schema_privilege(current_user, %s, 'CREATE') AS can_create_in_schema,
                    COALESCE((
                        SELECT bool_or(
                            has_table_privilege(
                                current_user,
                                quote_ident(table_schema) || '.' || quote_ident(table_name),
                                'INSERT,UPDATE,DELETE,TRUNCATE'
                            )
                        )
                        FROM information_schema.tables
                        WHERE table_schema = %s
                    ), false) AS can_write_tables;
                """,
                (schema, schema),
            )
            row = cur.fetchone()

    if not row:
        raise RuntimeError(
            "No se pudieron inspeccionar los permisos del pool en PostgreSQL."
        )

    db_user, is_tx_read_only, is_superuser, can_create, can_write_tables = row
    has_write_permissions = bool(
        is_superuser or can_create or can_write_tables or not is_tx_read_only
    )

    return {
        "db_user": str(db_user),
        "db_has_write_permissions": has_write_permissions,
        "is_tx_read_only": bool(is_tx_read_only),
    }