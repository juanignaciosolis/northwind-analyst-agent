import logging
from pathlib import Path
import psycopg2
from psycopg2 import sql
from src.settings import settings
from src.utils.logger import setup_logger

setup_logger()
logger = logging.getLogger(__name__)

DB_DIR = Path(__file__).resolve().parent / "db"
DW_SCHEMA_SQL_PATH = DB_DIR / "schema.sql"
DW_SEED_SQL_PATH = DB_DIR / "seed.sql"
MEMORY_SCHEMA_SQL_PATH = DB_DIR / "memory_schema.sql"
OBSERVABILITY_SCHEMA_SQL_PATH = DB_DIR / "observability_schema.sql"
EVALS_SCHEMA_SQL_PATH = DB_DIR / "agent_evals_schema.sql"

DW_SCHEMA = "northwind"
DW_TABLES = ["sales", "product", "customer", "city", "state"]
DW_SEED_CHECK_TABLE = "sales"

MEMORY_SCHEMA = "agent_memory"
MEMORY_TABLES = ["memory", "conversations", "conversation_messages"]

OBSERVABILITY_SCHEMA = "agent_observability"
OBSERVABILITY_TABLES = ["traces", "spans", "scores", "eval_runs", "model_pricing"]

AUDIT_SCHEMA = "agent_audit"
AUDIT_TABLES = ["audit_events"]

EVALS_SCHEMA = "agent_evals"
EVALS_TABLES = ["eval_runs", "eval_case_results"]


def _tables_exist(cursor, schema: str, tables: list[str]) -> bool:
    cursor.execute(
        """
        SELECT table_name
        FROM information_schema.tables
        WHERE table_schema = %s
          AND table_name = ANY(%s);
        """,
        (schema, tables),
    )
    existing = {row[0] for row in cursor.fetchall()}
    return set(tables).issubset(existing)


def _table_has_rows(cursor, schema: str, table: str) -> bool:
    query = sql.SQL("SELECT EXISTS (SELECT 1 FROM {}.{} LIMIT 1);").format(
        sql.Identifier(schema),
        sql.Identifier(table),
    )
    cursor.execute(query)
    return bool(cursor.fetchone()[0])


def _run_sql_file(cursor, path: Path, label: str) -> None:
    if not path.exists():
        raise FileNotFoundError(f"No se encontró el archivo SQL para '{label}': {path}")
    logger.info(f"Ejecutando {label} desde '{path.name}'...")
    sql_content = path.read_text(encoding="utf-8")
    if sql_content.strip():
        cursor.execute(sql_content)


def _ensure_readonly_user(cursor, ro_user: str, ro_password: str) -> None:
    """Crea o actualiza el rol de solo lectura para las consultas analíticas del agente."""
    cursor.execute("SELECT current_database();")
    db_name = cursor.fetchone()[0]

    cursor.execute(
        "SELECT 1 FROM pg_catalog.pg_roles WHERE rolname = %s;",
        (ro_user,),
    )
    exists = cursor.fetchone() is not None

    if not exists:
        logger.info(f"Creando usuario de solo lectura '{ro_user}'...")
        cursor.execute(
            sql.SQL("CREATE ROLE {} LOGIN PASSWORD {};").format(
                sql.Identifier(ro_user),
                sql.Literal(ro_password),
            )
        )
    else:
        logger.info(f"El usuario '{ro_user}' ya existe. Actualizando permisos y configuración...")
        cursor.execute(
            sql.SQL("ALTER ROLE {} WITH LOGIN PASSWORD {};").format(
                sql.Identifier(ro_user),
                sql.Literal(ro_password),
            )
        )

    # Forzar modo solo lectura y search_path por defecto en cada conexión del rol
    cursor.execute(
        sql.SQL("ALTER ROLE {} SET default_transaction_read_only = on;").format(
            sql.Identifier(ro_user)
        )
    )
    cursor.execute(
        sql.SQL("ALTER ROLE {} SET search_path TO {}, public;").format(
            sql.Identifier(ro_user),
            sql.Identifier(DW_SCHEMA),
        )
    )
    cursor.execute(
        sql.SQL("GRANT CONNECT ON DATABASE {} TO {};").format(
            sql.Identifier(db_name),
            sql.Identifier(ro_user),
        )
    )

    for schema_name in (DW_SCHEMA, "public"):
        cursor.execute(
            sql.SQL("GRANT USAGE ON SCHEMA {} TO {};").format(
                sql.Identifier(schema_name),
                sql.Identifier(ro_user),
            )
        )
        cursor.execute(
            sql.SQL("GRANT SELECT ON ALL TABLES IN SCHEMA {} TO {};").format(
                sql.Identifier(schema_name),
                sql.Identifier(ro_user),
            )
        )
        cursor.execute(
            sql.SQL(
                "ALTER DEFAULT PRIVILEGES IN SCHEMA {} GRANT SELECT ON TABLES TO {};"
            ).format(
                sql.Identifier(schema_name),
                sql.Identifier(ro_user),
            )
        )


def init_database() -> None:
    conn = None
    ro_user = getattr(settings, "db_ro_user", "northwind_readonly")
    ro_password = (
        settings.get_db_ro_password()
        if hasattr(settings, "get_db_ro_password")
        else getattr(settings, "db_ro_password", "northwind_ro_pass")
    )

    try:
        conn = psycopg2.connect(
            host=settings.db_host,
            database=settings.db_name,
            user=settings.db_user,
            password=settings.get_db_password(),
            port=settings.db_port,
            options="-c search_path=northwind,agent_memory,agent_observability,agent_audit,agent_evals,public",
        )
        conn.autocommit = False

        with conn.cursor() as cursor:
            # 1. Schema y tablas de memoria (persistente y conversacional)
            if _tables_exist(cursor, MEMORY_SCHEMA, MEMORY_TABLES):
                logger.info(
                    f"Las tablas {MEMORY_TABLES} en '{MEMORY_SCHEMA}' ya existen. Se omite memory_schema.sql."
                )
            else:
                _run_sql_file(cursor, MEMORY_SCHEMA_SQL_PATH, "schema de memoria")

            # 2. Schemas de observabilidad y auditoría
            obs_ready = _tables_exist(cursor, OBSERVABILITY_SCHEMA, OBSERVABILITY_TABLES)
            audit_ready = _tables_exist(cursor, AUDIT_SCHEMA, AUDIT_TABLES)
            if obs_ready and audit_ready:
                logger.info(
                    f"Las tablas en '{OBSERVABILITY_SCHEMA}' y '{AUDIT_SCHEMA}' ya existen. "
                    "Se omite observability_schema.sql."
                )
            else:
                _run_sql_file(
                    cursor,
                    OBSERVABILITY_SCHEMA_SQL_PATH,
                    "schemas de observabilidad y auditoría",
                )

            # 3. Schema y tablas de evaluaciones (Agent Evals)
            if _tables_exist(cursor, EVALS_SCHEMA, EVALS_TABLES):
                logger.info(
                    f"Las tablas {EVALS_TABLES} en '{EVALS_SCHEMA}' ya existen. Se omite agent_evals_schema.sql."
                )
            else:
                _run_sql_file(cursor, EVALS_SCHEMA_SQL_PATH, "schema de evaluaciones")

            # 4. Tablas del DW en schema `northwind`
            if _tables_exist(cursor, DW_SCHEMA, DW_TABLES):
                logger.info(f"Las tablas en '{DW_SCHEMA}' ya existen. Se omite schema.sql.")
            else:
                _run_sql_file(cursor, DW_SCHEMA_SQL_PATH, "DDL del DW")

            # 5. Carga inicial del DW en schema `northwind`
            if _table_has_rows(cursor, DW_SCHEMA, DW_SEED_CHECK_TABLE):
                logger.info(
                    f"La tabla '{DW_SCHEMA}.{DW_SEED_CHECK_TABLE}' ya tiene datos. Se omite seed.sql."
                )
            else:
                _run_sql_file(cursor, DW_SEED_SQL_PATH, "seed del DW")

            # 6. Usuario de solo lectura para consultas analíticas (solo northwind y public)
            _ensure_readonly_user(cursor, ro_user=ro_user, ro_password=ro_password)

        conn.commit()

        with conn.cursor() as verify_cur:
            verify_cur.execute("SELECT COUNT(*) FROM northwind.sales;")
            sales_count = verify_cur.fetchone()[0]

            verify_cur.execute("SELECT COUNT(*) FROM agent_memory.memory;")
            memory_count = verify_cur.fetchone()[0]

            verify_cur.execute("SELECT COUNT(*) FROM agent_memory.conversations;")
            conv_count = verify_cur.fetchone()[0]

            verify_cur.execute("SELECT COUNT(*) FROM agent_observability.traces;")
            traces_count = verify_cur.fetchone()[0]

            verify_cur.execute("SELECT COUNT(*) FROM agent_audit.audit_events;")
            audit_count = verify_cur.fetchone()[0]

            verify_cur.execute("SELECT COUNT(*) FROM agent_evals.eval_runs;")
            eval_runs_count = verify_cur.fetchone()[0]

            verify_cur.execute(
                "SELECT rolconfig FROM pg_catalog.pg_roles WHERE rolname = %s;",
                (ro_user,),
            )
            ro_row = verify_cur.fetchone()
            ro_config = ro_row[0] if ro_row and ro_row[0] else []

        summary_msg = (
            f"OK | Inicialización completa: schema 'northwind' listo ({sales_count} filas en sales), "
            f"'agent_memory' listo ({memory_count} memorias, {conv_count} conversaciones), "
            f"'agent_observability' listo ({traces_count} trazas), "
            f"'agent_audit' listo ({audit_count} eventos), "
            f"'agent_evals' listo ({eval_runs_count} corridas) "
            f"y rol '{ro_user}' configurado ({ro_config})."
        )
        logger.info(summary_msg)
        print(summary_msg, flush=True)

    except Exception as exc:
        logger.error(f"Error durante la inicialización de la base de datos: {exc}")
        if conn is not None:
            conn.rollback()
        raise
    finally:
        if conn is not None:
            conn.close()


if __name__ == "__main__":
    init_database()