import logging
from logging import Logger
import os
from typing import Any

import pandas as pd
import psycopg2
from psycopg2 import DataError, Error, OperationalError, ProgrammingError
from psycopg2.extensions import connection as PGConnection
from psycopg_pool import ConnectionPool
from dotenv import load_dotenv

from src.settings import settings

logger: Logger = logging.getLogger(__name__)


class DatabaseManager:
    def __init__(self):
        self.conn = None

    def __enter__(self):
        """Se ejecuta al entrar al bloque 'with'"""
        try:
            self.conn = psycopg2.connect(
                host=settings.db_host,
                database=settings.db_name,
                user=settings.db_user,
                password=settings.get_db_password(),
                port=settings.db_port,
                options="-c search_path=northwind,agent_memory,public",
            )
            logger.info(f"Conexión a {settings.db_name} establecida.")
        except Exception as e:
            logger.error(f"Error de conexión: {e}")
            raise e
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        """Se ejecuta al salir del bloque 'with', garantizando el cierre"""
        if self.conn:
            self.conn.close()
            logger.info("Conexión a la DB cerrada.")

    def execute(self, query: str, limit: int | None = None) -> pd.DataFrame:
        """Gestiona el cursor y las transacciones de forma segura"""
        try:
            with self.conn.cursor() as cursor:
                cursor.execute(query)
                filas = cursor.fetchall()
                columnas = [desc[0] for desc in cursor.description]
                logger.info("Consulta ejecutada con exito!.")
                if limit:
                    return pd.DataFrame(filas, columns=columnas).head(limit)
                else:
                    return pd.DataFrame(filas, columns=columnas)
        except Exception as e:
            self.conn.rollback()
            logger.error(f"Error en consulta: {e}")
            raise e


def clean_sql_query(raw_query: str) -> str | None:
    """
    Limpia los bloques de código Markdown y normaliza los saltos de línea
    para que la query quede en una sola línea plana de texto ejecutable.
    """
    if not raw_query or not isinstance(raw_query, str):
        return None

    clean_query = raw_query.strip()

    if clean_query.startswith("```sql"):
        clean_query = clean_query[6:]
    elif clean_query.startswith("```"):
        clean_query = clean_query[3:]

    if clean_query.endswith("```"):
        clean_query = clean_query[:-3]

    clean_query = clean_query.strip()
    clean_query = clean_query.replace("\n", " ")

    while "  " in clean_query:
        clean_query = clean_query.replace("  ", " ")

    return clean_query.strip()


def create_db_pool(read_only: bool = False) -> ConnectionPool:
    """Crea y devuelve una nueva instancia explícita del ConnectionPool.

    Args:
        read_only: Si es True, conecta con el rol de solo lectura sobre el schema
            `northwind` y fuerza `default_transaction_read_only=on`. Si es False,
            usa las credenciales administrativas con acceso a `agent_memory`.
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

    logger.info(f"Creando ConnectionPool [{mode_label}] como usuario '{user}'...")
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
    """Inspecciona una sola vez en PostgreSQL si el usuario del pool tiene permisos de escritura."""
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
        raise RuntimeError("No se pudieron inspeccionar los permisos del pool en PostgreSQL.")

    db_user, is_tx_read_only, is_superuser, can_create, can_write_tables = row
    has_write_permissions = bool(
        is_superuser or can_create or can_write_tables or not is_tx_read_only
    )

    return {
        "db_user": str(db_user),
        "db_has_write_permissions": has_write_permissions,
        "is_tx_read_only": bool(is_tx_read_only),
    }