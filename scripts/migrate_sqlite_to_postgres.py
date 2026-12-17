"""Migra datos existentes desde SQLite (jardines.db) hacia PostgreSQL.

Uso:
    python scripts/migrate_sqlite_to_postgres.py --sqlite path/to/jardines.db --postgres-url postgresql://user:pass@host:5432/jardines
"""

import argparse
import os
from pathlib import Path
import sqlite3
import sys

from dotenv import load_dotenv
import psycopg
from psycopg.rows import dict_row

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app.db import (
    PostgresConnectionWrapper,
    apply_schema_extensions,
    normalize_db_uri,
    split_sql_statements,
)
from app.reference_data import seed_reference_data


# Orden topológico estricto respetando todas las llaves foráneas.
TABLES_IN_ORDER = [
    "roles",
    "reference_catalogs",
    "reference_items",
    "employees",
    "contractors",
    "users",
    "user_roles",
    "clients",
    "projects",
    "project_contracts",
    "project_phases",
    "crews",
    "crew_members",
    "project_assignments",
    "driver_employee_assignments",
    "payroll_periods",
    "payroll_items",
    "social_security_contributions",
    "payroll_documents",
    "payroll_approvals",
    "performance_evaluations",
    "performance_evaluation_answers",
    "document_templates",
    "generated_documents",
    "audits",
    "action_plans",
    "materials",
    "inventory_movements",
    "equipment",
    "equipment_maintenance",
    "sst_inspections",
    "sst_incidents",
    "sst_trainings",
    "sst_training_attendees",
    "telemetry_events",
    "kpi_definitions",
    "kpi_snapshots",
    "audit_log",
    "permissions",
    "role_permissions",
    "accounting_accounts",
    "accounting_entries",
    "accounting_entry_lines",
    "notifications",
    "attendance_records",
    "work_schedules",
    "hr_cutoff_novelties",
    "user_permissions",
    "job_functions",
    "role_functions",
    "employee_functions",
]

TABLES_WITHOUT_ID_SEQUENCE = {
    "reference_catalogs",
    "user_roles",
    "sst_training_attendees",
    "role_permissions",
    "user_permissions",
    "role_functions",
    "employee_functions",
}


def _sqlite_tables(sqlite_conn):
    rows = sqlite_conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name NOT LIKE 'sqlite_%'"
    ).fetchall()
    return {row[0] for row in rows}


def _sqlite_columns(sqlite_conn, table_name):
    return [row[1] for row in sqlite_conn.execute(f"PRAGMA table_info({table_name})").fetchall()]


def _pg_columns(pg_conn, table_name):
    rows = pg_conn.execute(
        """
        SELECT column_name
        FROM information_schema.columns
        WHERE table_schema = current_schema() AND table_name = %s
        """,
        (table_name,),
    ).fetchall()
    return [row["column_name"] for row in rows]


def _quote_ident(name):
    return '"' + name.replace('"', '""') + '"'


def migrate_sqlite_to_postgres(sqlite_path: Path, postgres_dsn: str) -> dict[str, int]:
    if not sqlite_path.exists():
        raise FileNotFoundError(f"No se encontró la base SQLite origen: {sqlite_path}")
    schema_path = ROOT_DIR / "schema_postgres.sql"
    schema_sql = schema_path.read_text(encoding="utf-8")

    sqlite_conn = sqlite3.connect(sqlite_path)
    sqlite_conn.row_factory = sqlite3.Row
    pg_conn = psycopg.connect(normalize_db_uri(postgres_dsn), row_factory=dict_row)
    counts: dict[str, int] = {}

    try:
        for stmt in split_sql_statements(schema_sql):
            pg_conn.execute(stmt)
        wrapper = PostgresConnectionWrapper(pg_conn)
        apply_schema_extensions(wrapper)
        pg_conn.commit()

        available_sqlite_tables = _sqlite_tables(sqlite_conn)

        seed_reference_data(wrapper)

        pg_conn.execute("SET session_replication_role = 'replica'")
        for table in TABLES_IN_ORDER:
            if table not in available_sqlite_tables:
                counts[table] = 0
                continue
            src_cols = _sqlite_columns(sqlite_conn, table)
            dst_cols = set(_pg_columns(pg_conn, table))
            common_cols = [col for col in src_cols if col in dst_cols]
            if not common_cols:
                counts[table] = 0
                continue

            col_list_sql = ", ".join(_quote_ident(col) for col in common_cols)
            placeholders_sql = ", ".join("%s" for _ in common_cols)
            insert_sql = (
                f"INSERT INTO {_quote_ident(table)} ({col_list_sql}) "
                f"VALUES ({placeholders_sql}) ON CONFLICT DO NOTHING"
            )
            rows = sqlite_conn.execute(f"SELECT {col_list_sql} FROM {_quote_ident(table)}").fetchall()
            if rows:
                payload = [tuple(row[col] for col in common_cols) for row in rows]
                with pg_conn.cursor() as cur:
                    cur.executemany(insert_sql, payload)
            counts[table] = len(rows)

        pg_conn.execute("SET session_replication_role = 'origin'")
        seed_reference_data(wrapper)

        pg_conn.execute("SET session_replication_role = 'replica'")
        for table in TABLES_IN_ORDER:
            if table in TABLES_WITHOUT_ID_SEQUENCE:
                continue
            pg_conn.execute(
                f"""
                SELECT setval(
                    pg_get_serial_sequence(%s, 'id'),
                    COALESCE((SELECT MAX(id) FROM {_quote_ident(table)}), 1),
                    EXISTS (SELECT 1 FROM {_quote_ident(table)})
                )
                """,
                (table,),
            )
        pg_conn.commit()
    except Exception:
        pg_conn.rollback()
        raise
    finally:
        sqlite_conn.close()
        pg_conn.close()

    return counts


def main():
    load_dotenv(ROOT_DIR / ".env")
    parser = argparse.ArgumentParser(description="Migra datos de SQLite a PostgreSQL para Jardines ERP.")
    parser.add_argument(
        "--sqlite",
        default=os.getenv("SQLITE_LEGACY_DATABASE") or str(ROOT_DIR / "instance" / "jardines.db"),
        help="Ruta al archivo SQLite origen (por defecto instance/jardines.db o SQLITE_LEGACY_DATABASE).",
    )
    parser.add_argument(
        "--postgres-url",
        default=os.getenv("DATABASE_URL", ""),
        help="DSN de PostgreSQL destino (por defecto DATABASE_URL).",
    )
    args = parser.parse_args()
    if not args.postgres_url:
        raise SystemExit("Debes indicar --postgres-url o definir DATABASE_URL en el entorno/.env.")

    counts = migrate_sqlite_to_postgres(Path(args.sqlite), args.postgres_url)
    total = sum(counts.values())
    print(f"Migración completada ({total} filas procesadas en {len(counts)} tablas):")
    for table, count in counts.items():
        if count:
            print(f"  - {table}: {count}")


if __name__ == "__main__":
    main()
