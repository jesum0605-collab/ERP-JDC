import atexit
from contextlib import contextmanager
from datetime import datetime, timezone
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import threading

import click
from flask import current_app, g
import psycopg
from psycopg import errors as psycopg_errors
from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool


IntegrityError = (
    sqlite3.IntegrityError,
    psycopg.IntegrityError,
    psycopg_errors.DataError,
)

_POOL_LOCK = threading.Lock()


def is_postgres_uri(uri):
    value = str(uri or "").strip().lower()
    return value.startswith("postgresql://") or value.startswith("postgres://")


def normalize_db_uri(uri):
    value = str(uri or "").strip()
    if value.lower().startswith("postgres://"):
        return "postgresql://" + value[len("postgres://") :]
    return value


def get_db_uri(app=None):
    target_app = app or current_app
    raw = target_app.config.get("DATABASE_URL") or target_app.config.get("DATABASE") or ""
    return normalize_db_uri(raw)


def is_postgres(app=None):
    return is_postgres_uri(get_db_uri(app))


def _strip_sql_literals_and_comments(sql):
    """Replace string/identifier literals and comments with spaces for safe keyword inspection."""
    out = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            while i < n and sql[i] != "\n":
                out.append(" ")
                i += 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            out.append("  ")
            i += 2
            while i < n - 1 and not (sql[i] == "*" and sql[i + 1] == "/"):
                out.append(" ")
                i += 1
            if i < n - 1:
                out.append("  ")
                i += 2
            continue
        if ch in ("'", '"'):
            quote = ch
            out.append(" ")
            i += 1
            while i < n:
                if sql[i] == quote:
                    out.append(" ")
                    i += 1
                    if i < n and sql[i] == quote:
                        out.append(" ")
                        i += 1
                        continue
                    break
                out.append(" ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _has_dml_returning(sql):
    cleaned = _strip_sql_literals_and_comments(sql).lstrip()
    head = cleaned.split(None, 1)[0].upper() if cleaned else ""
    if head not in {"INSERT", "UPDATE", "DELETE"}:
        return False
    return bool(re.search(r"\bRETURNING\b", cleaned, re.IGNORECASE))


def _translate_sql_for_sqlite(sql):
    """Translate PostgreSQL placeholders (%s) and ILIKE to SQLite equivalents outside literals."""
    out = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            end = sql.find("\n", i)
            if end == -1:
                out.append(sql[i:])
                break
            out.append(sql[i : end + 1])
            i = end + 1
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            end = sql.find("*/", i + 2)
            if end == -1:
                out.append(sql[i:])
                break
            out.append(sql[i : end + 2])
            i = end + 2
            continue
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < n:
                if sql[i] == quote:
                    i += 1
                    if i < n and sql[i] == quote:
                        i += 1
                        continue
                    break
                i += 1
            out.append(sql[start:i])
            continue
        if ch == "%" and i + 1 < n and sql[i + 1] == "s":
            out.append("?")
            i += 2
            continue
        if ch == "%" and i + 1 < n and sql[i + 1] == "%":
            out.append("%")
            i += 2
            continue
        if sql[i : i + 5].upper() == "ILIKE":
            prev_ok = i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_")
            next_ok = i + 5 >= n or not (sql[i + 5].isalnum() or sql[i + 5] == "_")
            if prev_ok and next_ok:
                out.append("LIKE")
                i += 5
                continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_sql_statements(sql_text):
    """Split a SQL script into individual statements outside quotes and comments."""
    statements = []
    current = []
    i = 0
    n = len(sql_text)
    while i < n:
        ch = sql_text[i]
        if ch == "-" and i + 1 < n and sql_text[i + 1] == "-":
            end = sql_text.find("\n", i)
            if end == -1:
                current.append(sql_text[i:])
                break
            current.append(sql_text[i : end + 1])
            i = end + 1
            continue
        if ch == "/" and i + 1 < n and sql_text[i + 1] == "*":
            end = sql_text.find("*/", i + 2)
            if end == -1:
                current.append(sql_text[i:])
                break
            current.append(sql_text[i : end + 2])
            i = end + 2
            continue
        if ch in ("'", '"'):
            quote = ch
            start = i
            i += 1
            while i < n:
                if sql_text[i] == quote:
                    i += 1
                    if i < n and sql_text[i] == quote:
                        i += 1
                        continue
                    break
                i += 1
            current.append(sql_text[start:i])
            continue
        if ch == ";":
            stmt = "".join(current).strip()
            if stmt:
                statements.append(stmt)
            current = []
            i += 1
            continue
        current.append(ch)
        i += 1
    tail = "".join(current).strip()
    if tail:
        statements.append(tail)
    return statements


class CursorResult:
    """Uniform cursor/result wrapper across PostgreSQL (psycopg) and SQLite."""

    def __init__(self, cursor, *, fetch_returning=False):
        self._cursor = cursor
        self.rowcount = cursor.rowcount
        self.returned = None
        if fetch_returning:
            row = cursor.fetchone()
            self.returned = row
            if row is not None and "id" in row.keys():
                self.lastrowid = row["id"]
            else:
                self.lastrowid = None
        else:
            self.lastrowid = getattr(cursor, "lastrowid", None)

    def fetchone(self):
        return self._cursor.fetchone()

    def fetchall(self):
        return self._cursor.fetchall()


class PostgresConnectionWrapper:
    backend = "postgres"

    def __init__(self, conn, pool=None):
        self.raw = conn
        self._pool = pool
        self._closed = False

    def execute(self, query, args=()):
        params = tuple(args) if args else None
        cursor = self.raw.execute(query, params)
        return CursorResult(cursor, fetch_returning=_has_dml_returning(query))

    def executescript(self, sql_text):
        for stmt in split_sql_statements(sql_text):
            self.raw.execute(stmt)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        try:
            self.raw.rollback()
        except Exception:
            pass
        if self._pool is not None:
            self._pool.putconn(self.raw)
        else:
            self.raw.close()


class SqliteConnectionWrapper:
    backend = "sqlite"

    def __init__(self, conn):
        self.raw = conn
        self._closed = False

    def execute(self, query, args=()):
        translated = _translate_sql_for_sqlite(query)
        cursor = self.raw.execute(translated, tuple(args) if args else ())
        return CursorResult(cursor, fetch_returning=_has_dml_returning(query))

    def executescript(self, sql_text):
        self.raw.executescript(sql_text)

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        if self._closed:
            return
        self._closed = True
        self.raw.close()


def _get_pg_pool(app, dsn):
    pools = app.extensions.setdefault("pg_pools", {})
    if dsn in pools:
        return pools[dsn]
    with _POOL_LOCK:
        if dsn not in pools:
            pool = ConnectionPool(
                conninfo=dsn,
                min_size=1,
                max_size=int(os.getenv("PG_POOL_MAX_SIZE", "10")),
                kwargs={"row_factory": dict_row},
                check=ConnectionPool.check_connection,
                open=True,
            )
            pools[dsn] = pool
            real_app = app._get_current_object() if hasattr(app, "_get_current_object") else app
            if not real_app.extensions.get("pg_pool_atexit_registered"):
                real_app.extensions["pg_pool_atexit_registered"] = True
                atexit.register(close_pg_pools, real_app)
        return pools[dsn]


def close_pg_pools(app):
    pools = app.extensions.pop("pg_pools", {})
    for pool in pools.values():
        try:
            pool.close()
        except Exception:
            pass


def get_db():
    if "db" not in g:
        uri = get_db_uri()
        if is_postgres_uri(uri):
            pool = _get_pg_pool(current_app, uri)
            conn = pool.getconn()
            g.db = PostgresConnectionWrapper(conn, pool=pool)
        else:
            conn = sqlite3.connect(uri)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
            g.db = SqliteConnectionWrapper(conn)
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def _table_columns(db, table_name):
    if db.backend == "postgres":
        rows = db.execute(
            """
            SELECT column_name AS name, is_nullable
            FROM information_schema.columns
            WHERE table_schema = current_schema() AND table_name = %s
            """,
            (table_name,),
        ).fetchall()
        return {
            row["name"]: {"name": row["name"], "notnull": row["is_nullable"] == "NO"}
            for row in rows
        }
    rows = db.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {row["name"]: {"name": row["name"], "notnull": bool(row["notnull"])} for row in rows}


def init_db():
    db = get_db()
    root = Path(current_app.root_path).parent
    schema_file = "schema_postgres.sql" if db.backend == "postgres" else "schema.sql"
    schema_path = root / schema_file
    db.executescript(schema_path.read_text(encoding="utf-8"))
    apply_schema_extensions(db)
    from .reference_data import seed_reference_data

    seed_reference_data(db)
    db.commit()


def _backfill_project_hierarchy(db):
    """Migra de forma idempotente proyectos/fases existentes a Cliente -> Proyecto -> Contrato -> Fases."""
    projects_without_client = db.execute(
        "SELECT id, client_name, client_contact FROM projects WHERE client_id IS NULL"
    ).fetchall()
    for row in projects_without_client:
        raw_name = (row["client_name"] or "").strip() or "Cliente por definir"
        existing = db.execute(
            "SELECT id FROM clients WHERE LOWER(TRIM(name)) = LOWER(%s) AND deleted_at IS NULL LIMIT 1",
            (raw_name,),
        ).fetchone()
        if existing:
            client_id = existing["id"]
        else:
            contact = (row["client_contact"] or "").strip() or None
            client_id = db.execute(
                "INSERT INTO clients (name, contact_phone) VALUES (%s, %s) RETURNING id",
                (raw_name, contact),
            ).lastrowid
        db.execute(
            "UPDATE projects SET client_id = %s, client_name = COALESCE(NULLIF(TRIM(client_name), ''), %s) WHERE id = %s",
            (client_id, raw_name, row["id"]),
        )

    projects_without_contract = db.execute(
        """
        SELECT p.id, p.code, p.name, p.progress_mode, p.start_date, p.planned_end_date,
               p.actual_end_date, p.budget, p.status
        FROM projects p
        WHERE NOT EXISTS (
            SELECT 1 FROM project_contracts pc
            WHERE pc.project_id = p.id AND pc.deleted_at IS NULL
        )
        """
    ).fetchall()
    status_map = {
        "planning": "draft",
        "active": "active",
        "paused": "paused",
        "completed": "completed",
        "cancelled": "cancelled",
    }
    for proj in projects_without_contract:
        contract_status = status_map.get(proj["status"], "active")
        mode = proj["progress_mode"] if proj["progress_mode"] in {"quantity", "time"} else "quantity"
        db.execute(
            """
            INSERT INTO project_contracts
                (project_id, contract_number, name, contract_type, progress_mode,
                 start_date, planned_end_date, actual_end_date, contract_value, status, notes)
            VALUES (%s, %s, %s, 'main', %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (project_id, contract_number) DO NOTHING
            """,
            (
                proj["id"],
                proj["code"],
                proj["name"],
                mode,
                proj["start_date"],
                proj["planned_end_date"],
                proj["actual_end_date"],
                proj["budget"] or 0,
                contract_status,
                "Contrato inicial migrado automáticamente conservando el historial del proyecto.",
            ),
        )

    orphan_phases = db.execute(
        "SELECT id, project_id FROM project_phases WHERE contract_id IS NULL"
    ).fetchall()
    for phase in orphan_phases:
        primary_contract = db.execute(
            """
            SELECT id FROM project_contracts
            WHERE project_id = %s AND deleted_at IS NULL
            ORDER BY id ASC LIMIT 1
            """,
            (phase["project_id"],),
        ).fetchone()
        if primary_contract:
            db.execute(
                "UPDATE project_phases SET contract_id = %s WHERE id = %s",
                (primary_contract["id"], phase["id"]),
            )


def apply_schema_extensions(db):
    """Aplica cambios aditivos para instalaciones que ya tienen la base creada."""
    is_pg = db.backend == "postgres"
    pk_def = "INTEGER GENERATED BY DEFAULT AS IDENTITY PRIMARY KEY" if is_pg else "INTEGER PRIMARY KEY AUTOINCREMENT"

    user_info = _table_columns(db, "users")
    user_columns = set(user_info.keys())
    if "username" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN username TEXT")
        if is_pg:
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username_ci ON users (LOWER(username)) WHERE username IS NOT NULL")
        else:
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username) WHERE username IS NOT NULL")
    if "failed_login_attempts" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER NOT NULL DEFAULT 0")
    if "locked_until" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN locked_until TEXT")
    if "must_change_password" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
    if "employee_id" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN employee_id INTEGER REFERENCES employees(id) ON DELETE SET NULL")

    if not is_pg:
        # En instalaciones SQLite antiguas, email era NOT NULL; reconstruimos la tabla si hace falta.
        email_column = user_info.get("email")
        if email_column and email_column["notnull"]:
            database_path = Path(get_db_uri())
            backup_dir = database_path.parent / "backups"
            backup_dir.mkdir(parents=True, exist_ok=True)
            migration_backup = backup_dir / f"pre_users_migration_{datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')}.db"
            db.commit()
            shutil.copy2(database_path, migration_backup)
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("""
                CREATE TABLE users_optional_email (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    username TEXT UNIQUE COLLATE NOCASE,
                    email TEXT UNIQUE COLLATE NOCASE,
                    password_hash TEXT NOT NULL,
                    full_name TEXT NOT NULL,
                    employee_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
                    is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
                    last_login_at TEXT,
                    failed_login_attempts INTEGER NOT NULL DEFAULT 0,
                    locked_until TEXT,
                    must_change_password INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
                )
            """)
            db.execute("""
                INSERT INTO users_optional_email
                (id, username, email, password_hash, full_name, employee_id, is_active,
                 last_login_at, failed_login_attempts, locked_until, must_change_password, created_at, updated_at)
                SELECT id, username, email, password_hash, full_name, employee_id, is_active,
                       last_login_at, failed_login_attempts, locked_until, must_change_password, created_at, updated_at
                FROM users
            """)
            db.execute("DROP TABLE users")
            db.execute("ALTER TABLE users_optional_email RENAME TO users")
            db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username) WHERE username IS NOT NULL")
            db.commit()
            db.execute("PRAGMA foreign_keys=ON")

    crew_columns = set(_table_columns(db, "crews").keys())
    if "project_id" not in crew_columns:
        db.execute("ALTER TABLE crews ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")
    if "project_phase_id" not in crew_columns:
        db.execute("ALTER TABLE crews ADD COLUMN project_phase_id INTEGER REFERENCES project_phases(id) ON DELETE SET NULL")
    db.execute("CREATE INDEX IF NOT EXISTS idx_crews_phase ON crews(project_phase_id)")

    db.execute(f"""
        CREATE TABLE IF NOT EXISTS clients (
            id {pk_def},
            name TEXT NOT NULL,
            tax_id TEXT,
            contact_name TEXT,
            contact_phone TEXT,
            contact_email TEXT,
            address TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT
        )
    """)
    db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_clients_name_ci ON clients (LOWER(name)) WHERE deleted_at IS NULL")

    project_columns = set(_table_columns(db, "projects").keys())
    if "client_id" not in project_columns:
        db.execute("ALTER TABLE projects ADD COLUMN client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL")
    if "progress_mode" not in project_columns:
        db.execute("ALTER TABLE projects ADD COLUMN progress_mode TEXT NOT NULL DEFAULT 'quantity'")
    db.execute("CREATE INDEX IF NOT EXISTS idx_projects_client ON projects(client_id)")

    db.execute(f"""
        CREATE TABLE IF NOT EXISTS project_contracts (
            id {pk_def},
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            contract_number TEXT NOT NULL,
            name TEXT NOT NULL,
            contract_type TEXT NOT NULL DEFAULT 'main' CHECK (contract_type IN ('main', 'addendum', 'maintenance', 'obra')),
            progress_mode TEXT NOT NULL DEFAULT 'quantity' CHECK (progress_mode IN ('quantity', 'time')),
            start_date TEXT,
            planned_end_date TEXT,
            actual_end_date TEXT,
            contract_value NUMERIC NOT NULL DEFAULT 0 CHECK (contract_value >= 0),
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('draft', 'active', 'paused', 'completed', 'cancelled')),
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT,
            UNIQUE (project_id, contract_number)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_project_contracts_project ON project_contracts(project_id, status)")

    phase_columns = set(_table_columns(db, "project_phases").keys())
    for name, definition in {
        "contract_id": "INTEGER REFERENCES project_contracts(id) ON DELETE CASCADE",
        "progress_method": "TEXT NOT NULL DEFAULT 'manual'",
        "unit": "TEXT",
        "planned_quantity": "NUMERIC",
        "executed_quantity": "NUMERIC",
        "planned_value": "NUMERIC",
        "executed_value": "NUMERIC",
    }.items():
        if name not in phase_columns:
            db.execute(f"ALTER TABLE project_phases ADD COLUMN {name} {definition}")
    db.execute("CREATE INDEX IF NOT EXISTS idx_project_phases_contract ON project_phases(contract_id, sequence)")

    _backfill_project_hierarchy(db)

    employee_columns = set(_table_columns(db, "employees").keys())
    additions = {
        "document_type": "TEXT",
        "blood_type": "TEXT",
        "eps_reference_id": "INTEGER REFERENCES reference_items(id) ON DELETE SET NULL",
        "pension_fund_reference_id": "INTEGER REFERENCES reference_items(id) ON DELETE SET NULL",
        "arl_reference_id": "INTEGER REFERENCES reference_items(id) ON DELETE SET NULL",
        "bank_reference_id": "INTEGER REFERENCES reference_items(id) ON DELETE SET NULL",
        "emergency_contact_name": "TEXT",
        "emergency_contact_phone": "TEXT",
        "emergency_contact_relationship": "TEXT",
        "education_level": "TEXT",
        "marital_status": "TEXT",
        "sex": "TEXT",
        "profile_photo": "TEXT",
        "community": "TEXT",
        "labor_category": "TEXT",
    }
    for name, definition in additions.items():
        if name not in employee_columns:
            db.execute(f"ALTER TABLE employees ADD COLUMN {name} {definition}")

    incident_columns = set(_table_columns(db, "sst_incidents").keys())
    if incident_columns:
        for name, definition in {
            "report_type": "TEXT NOT NULL DEFAULT 'sst_incident'",
            "assigned_to_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
            "resolution_notes": "TEXT",
            "resolved_at": "TEXT",
            "resolved_by_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        }.items():
            if name not in incident_columns:
                db.execute(f"ALTER TABLE sst_incidents ADD COLUMN {name} {definition}")

    material_columns = set(_table_columns(db, "materials").keys())
    if material_columns and "category" not in material_columns:
        db.execute("ALTER TABLE materials ADD COLUMN category TEXT NOT NULL DEFAULT 'general'")
    if "pay_frequency" not in employee_columns:
        db.execute("ALTER TABLE employees ADD COLUMN pay_frequency TEXT NOT NULL DEFAULT 'biweekly'")

    payroll_columns = set(_table_columns(db, "payroll_items").keys())
    payroll_additions = {
        "base_salary_amount": "NUMERIC NOT NULL DEFAULT 0",
        "total_base_amount": "NUMERIC NOT NULL DEFAULT 0",
        "biweekly_salary_amount": "NUMERIC NOT NULL DEFAULT 0",
        "transport_subsidy_amount": "NUMERIC NOT NULL DEFAULT 0",
        "overtime_amount": "NUMERIC NOT NULL DEFAULT 0",
        "other_earnings_amount": "NUMERIC NOT NULL DEFAULT 0",
    }
    for name, definition in payroll_additions.items():
        if name not in payroll_columns:
            db.execute(f"ALTER TABLE payroll_items ADD COLUMN {name} {definition}")

    equipment_columns = set(_table_columns(db, "equipment").keys())
    for name, definition in {
        "assigned_driver_employee_id": "INTEGER REFERENCES employees(id) ON DELETE SET NULL",
        "vehicle_restrictions": "TEXT",
    }.items():
        if name not in equipment_columns:
            db.execute(f"ALTER TABLE equipment ADD COLUMN {name} {definition}")

    db.execute(f"""
        CREATE TABLE IF NOT EXISTS driver_employee_assignments (
            id {pk_def},
            driver_employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            notes TEXT,
            status TEXT NOT NULL DEFAULT 'active' CHECK (status IN ('active', 'inactive')),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (driver_employee_id, employee_id, project_id)
        )
    """)
    db.execute("""
        UPDATE users SET employee_id=(
            SELECT e.id FROM employees e
            WHERE e.identification_number=users.username
              AND e.deleted_at IS NULL
        )
        WHERE employee_id IS NULL AND username IS NOT NULL
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS payroll_documents (
            id {pk_def},
            payroll_period_id INTEGER NOT NULL REFERENCES payroll_periods(id) ON DELETE CASCADE,
            employee_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
            document_type TEXT NOT NULL DEFAULT 'pay_stub' CHECK (document_type IN ('pay_stub', 'payroll_sheet')),
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL UNIQUE,
            mime_type TEXT,
            uploaded_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (payroll_period_id, employee_id, document_type)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS performance_evaluation_answers (
            id {pk_def},
            evaluation_id INTEGER NOT NULL REFERENCES performance_evaluations(id) ON DELETE CASCADE,
            question_number INTEGER NOT NULL CHECK (question_number BETWEEN 1 AND 10),
            answer_score INTEGER NOT NULL CHECK (answer_score BETWEEN 1 AND 3),
            UNIQUE (evaluation_id, question_number)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS document_templates (
            id {pk_def},
            name TEXT NOT NULL,
            description TEXT,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL UNIQUE,
            mime_type TEXT,
            field_mapping TEXT,
            uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0,1))
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS generated_documents (
            id {pk_def},
            template_id INTEGER NOT NULL REFERENCES document_templates(id) ON DELETE RESTRICT,
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL UNIQUE,
            generated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    template_columns = set(_table_columns(db, "document_templates").keys())
    if "field_mapping" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN field_mapping TEXT")
    if "template_code" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN template_code TEXT")
    if "body_text" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN body_text TEXT")
    if "custom_fields_json" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN custom_fields_json TEXT")
    if "prefix_code" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN prefix_code TEXT")
    if "require_validity_notice" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN require_validity_notice INTEGER NOT NULL DEFAULT 0")
    if "include_employee_card" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN include_employee_card INTEGER NOT NULL DEFAULT 0")
    if "template_kind" not in template_columns:
        db.execute("ALTER TABLE document_templates ADD COLUMN template_kind TEXT NOT NULL DEFAULT 'file'")

    gen_doc_columns = set(_table_columns(db, "generated_documents").keys())
    if "doc_code" not in gen_doc_columns:
        db.execute("ALTER TABLE generated_documents ADD COLUMN doc_code TEXT")

    audit_columns = set(_table_columns(db, "audit_log").keys())
    audit_additions = {
        "module": "TEXT NOT NULL DEFAULT 'system'",
        "result": "TEXT NOT NULL DEFAULT 'success'",
        "reason": "TEXT",
        "before_json": "TEXT",
        "after_json": "TEXT",
        "correlation_id": "TEXT",
    }
    for name, definition in audit_additions.items():
        if name not in audit_columns:
            db.execute(f"ALTER TABLE audit_log ADD COLUMN {name} {definition}")
    db.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_entity ON audit_log(entity_type, entity_id, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_audit_log_actor ON audit_log(user_id, created_at)")

    pp_cols = set(_table_columns(db, "payroll_periods").keys())
    for name, definition in {
        "approval_status": "TEXT NOT NULL DEFAULT 'pending'",
        "approved_by": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        "approved_at": "TEXT",
        "approval_signature": "TEXT",
    }.items():
        if name not in pp_cols:
            db.execute(f"ALTER TABLE payroll_periods ADD COLUMN {name} {definition}")

    db.execute(f"""
        CREATE TABLE IF NOT EXISTS payroll_approvals (
            id {pk_def},
            payroll_period_id INTEGER NOT NULL REFERENCES payroll_periods(id) ON DELETE CASCADE,
            approval_stage TEXT NOT NULL CHECK (approval_stage IN ('rrhh_review', 'gerencia_approval', 'rejected')),
            status TEXT NOT NULL CHECK (status IN ('approved', 'rejected')),
            approver_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            approver_name TEXT NOT NULL,
            signature_hash TEXT NOT NULL,
            notes TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_payroll_approvals_period ON payroll_approvals(payroll_period_id, created_at)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS permissions (
            id {pk_def},
            code TEXT NOT NULL UNIQUE,
            module TEXT NOT NULL,
            description TEXT NOT NULL
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS role_permissions (
            role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            permission_id INTEGER NOT NULL REFERENCES permissions(id) ON DELETE CASCADE,
            PRIMARY KEY (role_id, permission_id)
        )
    """)
    db.execute("""
        INSERT INTO roles (name, description) VALUES
            ('contabilidad', 'Contabilidad, causaciones y reportes financieros'),
            ('conductor', 'Conducción, vehículos y apoyo logístico'),
            ('jardinero', 'Personal de campo y mantenimiento')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO permissions (code, module, description) VALUES
            ('payroll.calculate', 'payroll', 'Calcular planillas de nómina'),
            ('payroll.review', 'payroll', 'Marcar planilla de nómina como revisada'),
            ('payroll.approve', 'payroll', 'Aprobar y firmar planillas de nómina'),
            ('payroll.close', 'payroll', 'Cerrar períodos de nómina'),
            ('accounting.create', 'accounting', 'Crear y causar comprobantes contables'),
            ('accounting.post', 'accounting', 'Contabilizar comprobantes en firme'),
            ('accounting.void', 'accounting', 'Anular comprobantes contables'),
            ('accounting.export', 'accounting', 'Exportar comprobantes y reportes contables'),
            ('entities.delete', 'system', 'Eliminar lógicamente registros maestros'),
            ('audit.view', 'security', 'Consultar historial de auditoría y rechazos'),
            ('users.manage', 'security', 'Administrar usuarios, roles y permisos'),
            ('attendance.manage_tolerance', 'attendance', 'Modificar margen de tolerancia de horarios de asistencia'),
            ('hr.validate_resignations', 'hr', 'Validar manualmente renuncias y retiros de personal'),
            ('hr.validate_vacations', 'hr', 'Aprobar vacaciones con soporte y actualizar estatus del colaborador'),
            ('hr.validate_suspensions', 'hr', 'Validar suspensiones disciplinarias y reintegros con soporte documental'),
            ('sst.validate_incapacities', 'sst', 'Validar o rechazar incapacidades médicas y actualizar estatus')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        DELETE FROM role_permissions
        WHERE role_id IN (SELECT id FROM roles WHERE name = 'coordinador_operativo')
          AND permission_id IN (SELECT id FROM permissions WHERE module IN ('payroll', 'accounting'))
    """)
    db.execute("""
        DELETE FROM role_permissions
        WHERE role_id IN (SELECT id FROM roles WHERE name IN ('rrhh', 'asistente_administrativa'))
          AND permission_id IN (SELECT id FROM permissions WHERE module = 'accounting')
    """)
    db.execute("""
        DELETE FROM role_permissions
        WHERE role_id IN (SELECT id FROM roles WHERE name = 'asistente_administrativa')
          AND permission_id IN (SELECT id FROM permissions WHERE code IN ('payroll.approve', 'payroll.close', 'entities.delete'))
    """)
    db.execute("""
        DELETE FROM role_permissions
        WHERE role_id IN (SELECT id FROM roles WHERE name = 'rrhh')
          AND permission_id IN (SELECT id FROM permissions WHERE code IN ('payroll.approve', 'entities.delete'))
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name = 'gerencia' AND p.code IN ('payroll.calculate', 'payroll.review', 'payroll.approve', 'payroll.close', 'accounting.create', 'accounting.post', 'accounting.void', 'accounting.export', 'audit.view', 'entities.delete')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name = 'contabilidad' AND p.code IN ('accounting.create', 'accounting.post', 'accounting.void', 'accounting.export')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name = 'rrhh' AND p.code IN ('payroll.calculate', 'payroll.review', 'payroll.close')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name = 'asistente_administrativa' AND p.code IN ('payroll.calculate', 'payroll.review')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name = 'coordinador_operativo' AND p.code = 'attendance.manage_tolerance'
        ON CONFLICT DO NOTHING
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS accounting_accounts (
            id {pk_def},
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL CHECK (account_type IN ('asset', 'liability', 'equity', 'income', 'expense', 'cost')),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS accounting_entries (
            id {pk_def},
            entry_number TEXT NOT NULL UNIQUE,
            entry_date TEXT NOT NULL,
            source_module TEXT NOT NULL CHECK (source_module IN ('payroll', 'inventory', 'maintenance', 'manual')),
            source_id INTEGER,
            description TEXT NOT NULL,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            status TEXT NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'posted', 'exported', 'void')),
            total_debit NUMERIC NOT NULL DEFAULT 0 CHECK (total_debit >= 0),
            total_credit NUMERIC NOT NULL DEFAULT 0 CHECK (total_credit >= 0),
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            posted_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            posted_at TEXT,
            exported_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS accounting_entry_lines (
            id {pk_def},
            entry_id INTEGER NOT NULL REFERENCES accounting_entries(id) ON DELETE CASCADE,
            account_id INTEGER REFERENCES accounting_accounts(id) ON DELETE SET NULL,
            account_code TEXT NOT NULL,
            account_name TEXT NOT NULL,
            description TEXT,
            third_party_name TEXT,
            third_party_id TEXT,
            debit NUMERIC NOT NULL DEFAULT 0 CHECK (debit >= 0),
            credit NUMERIC NOT NULL DEFAULT 0 CHECK (credit >= 0)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS notifications (
            id {pk_def},
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            target_role TEXT,
            category TEXT NOT NULL CHECK (category IN ('payroll', 'sst', 'equipment', 'inventory', 'projects', 'accounting', 'attendance', 'system')),
            severity TEXT NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'warning', 'critical')),
            title TEXT NOT NULL,
            message TEXT NOT NULL,
            link_url TEXT,
            entity_type TEXT,
            entity_id INTEGER,
            dedupe_key TEXT,
            is_read INTEGER NOT NULL DEFAULT 0 CHECK (is_read IN (0, 1)),
            read_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_accounting_entries_source ON accounting_entries(source_module, source_id)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_accounting_entries_status ON accounting_entries(status, entry_date)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_notifications_unread ON notifications(is_read, created_at)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_notifications_dedupe ON notifications(dedupe_key, is_read)")
    if is_pg:
        db.execute("ALTER TABLE notifications DROP CONSTRAINT IF EXISTS notifications_category_check")
        db.execute(
            "ALTER TABLE notifications ADD CONSTRAINT notifications_category_check "
            "CHECK (category IN ('payroll', 'sst', 'equipment', 'inventory', 'projects', 'accounting', 'attendance', 'system'))"
        )
        db.execute("ALTER TABLE employees DROP CONSTRAINT IF EXISTS employees_status_check")
        db.execute(
            "ALTER TABLE employees ADD CONSTRAINT employees_status_check "
            "CHECK (status IN ('active', 'inactive', 'suspended', 'incapacitated', 'vacation'))"
        )
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS attendance_records (
            id {pk_def},
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            crew_id INTEGER REFERENCES crews(id) ON DELETE SET NULL,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            attendance_date TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'present' CHECK (status IN ('present', 'late', 'absent', 'justified', 'incapacity', 'permission')),
            check_in_time TEXT,
            notes TEXT,
            recorded_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            UNIQUE (employee_id, attendance_date)
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_attendance_date ON attendance_records(attendance_date)")
    db.execute("CREATE INDEX IF NOT EXISTS idx_attendance_employee_date ON attendance_records(employee_id, attendance_date)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS work_schedules (
            id {pk_def},
            name TEXT NOT NULL,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            entry_time TEXT NOT NULL,
            exit_time TEXT,
            grace_minutes INTEGER NOT NULL DEFAULT 20 CHECK (grace_minutes >= 0 AND grace_minutes <= 120),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_work_schedules_project ON work_schedules(project_id, is_active)")
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS hr_cutoff_novelties (
            id {pk_def},
            payroll_period_id INTEGER REFERENCES payroll_periods(id) ON DELETE SET NULL,
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            novelty_type TEXT NOT NULL CHECK (novelty_type IN ('inasistencia', 'horas_extra', 'vacaciones', 'incapacidad', 'suspension', 'reintegro', 'reembolso_dias', 'renuncia', 'ingreso', 'licencia_permiso', 'otro')),
            start_date TEXT NOT NULL,
            end_date TEXT,
            quantity NUMERIC NOT NULL DEFAULT 1 CHECK (quantity >= 0),
            unit TEXT NOT NULL DEFAULT 'días',
            amount NUMERIC NOT NULL DEFAULT 0 CHECK (amount >= 0),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'applied', 'rejected')),
            notes TEXT,
            created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            approved_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
            approved_at TEXT,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("CREATE INDEX IF NOT EXISTS idx_hr_cutoff_novelties_dates ON hr_cutoff_novelties(start_date, novelty_type)")
    if is_pg:
        db.execute("ALTER TABLE hr_cutoff_novelties DROP CONSTRAINT IF EXISTS hr_cutoff_novelties_novelty_type_check")
        db.execute(
            "ALTER TABLE hr_cutoff_novelties ADD CONSTRAINT hr_cutoff_novelties_novelty_type_check "
            "CHECK (novelty_type IN ('inasistencia', 'horas_extra', 'vacaciones', 'incapacidad', 'suspension', 'reintegro', 'reembolso_dias', 'renuncia', 'ingreso', 'licencia_permiso', 'otro'))"
        )
    else:
        cn_sql_row = db.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='hr_cutoff_novelties'").fetchone()
        if cn_sql_row and cn_sql_row["sql"] and "'suspension'" not in cn_sql_row["sql"]:
            cn_existing_cols = set(_table_columns(db, "hr_cutoff_novelties").keys())
            for cname, cdef in {
                "requires_replacement": "INTEGER NOT NULL DEFAULT 0",
                "replacement_employee_id": "INTEGER REFERENCES employees(id) ON DELETE SET NULL",
                "support_document_name": "TEXT",
                "support_stored_name": "TEXT",
            }.items():
                if cname not in cn_existing_cols:
                    db.execute(f"ALTER TABLE hr_cutoff_novelties ADD COLUMN {cname} {cdef}")
            db.execute("PRAGMA foreign_keys=OFF")
            db.execute("""
                CREATE TABLE hr_cutoff_novelties_v2 (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    payroll_period_id INTEGER REFERENCES payroll_periods(id) ON DELETE SET NULL,
                    employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
                    project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
                    novelty_type TEXT NOT NULL CHECK (novelty_type IN ('inasistencia', 'horas_extra', 'vacaciones', 'incapacidad', 'suspension', 'reintegro', 'reembolso_dias', 'renuncia', 'ingreso', 'licencia_permiso', 'otro')),
                    start_date TEXT NOT NULL,
                    end_date TEXT,
                    quantity NUMERIC NOT NULL DEFAULT 1 CHECK (quantity >= 0),
                    unit TEXT NOT NULL DEFAULT 'días',
                    amount NUMERIC NOT NULL DEFAULT 0 CHECK (amount >= 0),
                    status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'applied', 'rejected')),
                    notes TEXT,
                    created_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    approved_by_user_id INTEGER REFERENCES users(id) ON DELETE SET NULL,
                    approved_at TEXT,
                    created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                    requires_replacement INTEGER NOT NULL DEFAULT 0,
                    replacement_employee_id INTEGER REFERENCES employees(id) ON DELETE SET NULL,
                    support_document_name TEXT,
                    support_stored_name TEXT
                )
            """)
            db.execute("""
                INSERT INTO hr_cutoff_novelties_v2
                (id, payroll_period_id, employee_id, project_id, novelty_type, start_date, end_date, quantity, unit, amount, status, notes, created_by_user_id, approved_by_user_id, approved_at, created_at, updated_at, requires_replacement, replacement_employee_id, support_document_name, support_stored_name)
                SELECT id, payroll_period_id, employee_id, project_id, novelty_type, start_date, end_date, quantity, unit, amount, status, notes, created_by_user_id, approved_by_user_id, approved_at, created_at, updated_at, requires_replacement, replacement_employee_id, support_document_name, support_stored_name
                FROM hr_cutoff_novelties
            """)
            db.execute("DROP TABLE hr_cutoff_novelties")
            db.execute("ALTER TABLE hr_cutoff_novelties_v2 RENAME TO hr_cutoff_novelties")
            db.execute("CREATE INDEX IF NOT EXISTS idx_hr_cutoff_novelties_dates ON hr_cutoff_novelties(start_date, novelty_type)")
            db.commit()
            db.execute("PRAGMA foreign_keys=ON")

    att_cols = set(_table_columns(db, "attendance_records").keys())
    for name, definition in {
        "validation_status": "TEXT NOT NULL DEFAULT 'validated'",
        "support_document_name": "TEXT",
        "support_stored_name": "TEXT",
        "validated_by_user_id": "INTEGER REFERENCES users(id) ON DELETE SET NULL",
        "validated_at": "TEXT",
        "validation_notes": "TEXT",
    }.items():
        if name not in att_cols:
            db.execute(f"ALTER TABLE attendance_records ADD COLUMN {name} {definition}")

    cn_cols = set(_table_columns(db, "hr_cutoff_novelties").keys())
    for name, definition in {
        "requires_replacement": "INTEGER NOT NULL DEFAULT 0",
        "replacement_employee_id": "INTEGER REFERENCES employees(id) ON DELETE SET NULL",
        "support_document_name": "TEXT",
        "support_stored_name": "TEXT",
    }.items():
        if name not in cn_cols:
            db.execute(f"ALTER TABLE hr_cutoff_novelties ADD COLUMN {name} {definition}")

    # Sembrar permisos por defecto para validaciones de novedades de estatus
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name IN ('gerencia', 'sst', 'supervisor_sst', 'coordinador_operativo')
          AND p.code = 'hr.validate_resignations'
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name IN ('gerencia', 'coordinador_operativo')
          AND p.code = 'hr.validate_vacations'
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name IN ('gerencia', 'sst', 'supervisor_sst')
          AND p.code = 'sst.validate_incapacities'
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO role_permissions (role_id, permission_id)
        SELECT r.id, p.id FROM roles r, permissions p
        WHERE r.name IN ('gerencia', 'rrhh', 'coordinador_operativo')
          AND p.code = 'hr.validate_suspensions'
        ON CONFLICT DO NOTHING
    """)

    # Plantillas documentales oficiales SIG (PDF membretado nativo con campos de firma libres)
    builtin_templates = [
        ("JDC-GH-CIT-001", "Citación a Diligencia de Descargos", "Notificación formal de citación a descargos con relación de hechos, fecha, hora y garantías de defensa.", "JDC-GH-CIT-001_Citacion_Descargos.pdf", "builtin:JDC-GH-CIT-001"),
        ("JDC-GH-ACT-001", "Acta de Diligencia de Descargos", "Formato oficial para registrar preguntas, versión libre del colaborador, pruebas y firmas con testigo.", "JDC-GH-ACT-001_Acta_Descargos.pdf", "builtin:JDC-GH-ACT-001"),
        ("JDC-GH-SUS-001", "Notificación de Suspensión Disciplinaria", "Comunicación formal de sanción de suspensión con fechas de inicio, fin, reintegro y soporte para nómina.", "JDC-GH-SUS-001_Notificacion_Suspension.pdf", "builtin:JDC-GH-SUS-001"),
        ("JDC-GH-MEM-001", "Llamado de Atención Escrito / Memorando", "Registro preventivo o disciplinario formal con compromisos de mejora operativa o SST.", "JDC-GH-MEM-001_Llamado_Atencion.pdf", "builtin:JDC-GH-MEM-001"),
        ("JDC-GH-VAC-001", "Solicitud y Autorización de Vacaciones", "Formato oficial con fechas de disfrute, días, reemplazo y firmas para validar cambio a estatus Vacaciones.", "JDC-GH-VAC-001_Autorizacion_Vacaciones.pdf", "builtin:JDC-GH-VAC-001"),
        ("JDC-GH-RET-001", "Constancia de Retiro y Paz y Salvo Laboral", "Acta de entrega de puesto, herramientas, EPP y validación de retiro definitivo.", "JDC-GH-RET-001_Paz_y_Salvo_Retiro.pdf", "builtin:JDC-GH-RET-001"),
        ("JDC-SST-EPP-001", "Acta de Entrega de Dotación y EPP", "Constancia firmada de entrega de elementos de protección personal y dotación de campo.", "JDC-SST-EPP-001_Entrega_EPP_Dotacion.pdf", "builtin:JDC-SST-EPP-001"),
        ("JDC-GH-REL-001", "Relación de Personal en Obra (Compromiso Social)", "Listado por obra/contrato separado en personal calificado y no calificado con % de cumplimiento comunitario y 4 firmas.", "JDC-GH-REL-001_Relacion_Personal_Obra.pdf", "builtin:JDC-GH-REL-001"),
        ("JDC-COM-COT-001", "Cotización Comercial", "Propuesta comercial oficial con tabla de ítems, IVA o AIU, descuentos, alcance, condiciones comerciales y bloque de aceptación del cliente.", "JDC-COM-COT-001_Cotizacion_Comercial.pdf", "builtin:JDC-COM-COT-001"),
    ]
    for t_code, t_name, t_desc, t_orig, t_stored in builtin_templates:
        db.execute(
            """
            INSERT INTO document_templates (template_code, name, description, original_name, stored_name, mime_type, is_active)
            VALUES (%s, %s, %s, %s, %s, 'application/pdf', 1)
            ON CONFLICT (stored_name) DO UPDATE SET
                template_code = EXCLUDED.template_code,
                name = EXCLUDED.name,
                description = EXCLUDED.description,
                original_name = EXCLUDED.original_name
            """,
            (t_code, t_name, t_desc, t_orig, t_stored),
        )
    db.execute(
        "UPDATE document_templates SET template_code = 'JDC-GH-CER-001' WHERE stored_name = 'certificate-base' AND (template_code IS NULL OR template_code = '')"
    )

    db.execute("""
        CREATE TABLE IF NOT EXISTS user_permissions (
            user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            permission_id INTEGER NOT NULL REFERENCES permissions(id) ON DELETE CASCADE,
            effect TEXT NOT NULL DEFAULT 'allow' CHECK (effect IN ('allow', 'deny')),
            updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (user_id, permission_id)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS job_functions (
            id {pk_def},
            code TEXT NOT NULL UNIQUE,
            area TEXT NOT NULL,
            name TEXT NOT NULL,
            description TEXT,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS role_functions (
            role_id INTEGER NOT NULL REFERENCES roles(id) ON DELETE CASCADE,
            function_id INTEGER NOT NULL REFERENCES job_functions(id) ON DELETE CASCADE,
            PRIMARY KEY (role_id, function_id)
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS employee_functions (
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            function_id INTEGER NOT NULL REFERENCES job_functions(id) ON DELETE CASCADE,
            notes TEXT,
            assigned_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            assigned_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            PRIMARY KEY (employee_id, function_id)
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS project_documents (
            id {pk_def},
            project_id INTEGER NOT NULL REFERENCES projects(id) ON DELETE CASCADE,
            category TEXT NOT NULL DEFAULT 'otro',
            title TEXT NOT NULL,
            reference_code TEXT,
            doc_date TEXT,
            notes TEXT,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            mime_type TEXT,
            file_size INTEGER NOT NULL DEFAULT 0,
            uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS employee_history_documents (
            id {pk_def},
            employee_id INTEGER NOT NULL REFERENCES employees(id) ON DELETE CASCADE,
            category TEXT NOT NULL DEFAULT 'historia_laboral',
            title TEXT NOT NULL,
            doc_date TEXT,
            notes TEXT,
            original_name TEXT NOT NULL,
            stored_name TEXT NOT NULL,
            mime_type TEXT,
            file_size INTEGER NOT NULL DEFAULT 0,
            uploaded_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS quotation_catalog_items (
            id {pk_def},
            code TEXT NOT NULL UNIQUE,
            description TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'servicio',
            unit TEXT NOT NULL DEFAULT 'Unid',
            unit_price NUMERIC NOT NULL DEFAULT 0,
            iva_pct NUMERIC NOT NULL DEFAULT 19,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS quotations (
            id {pk_def},
            doc_code TEXT NOT NULL UNIQUE,
            title TEXT NOT NULL DEFAULT 'Propuesta de servicios',
            client_id INTEGER REFERENCES clients(id) ON DELETE SET NULL,
            client_name TEXT NOT NULL,
            client_tax_id TEXT,
            client_contact TEXT,
            client_phone TEXT,
            client_email TEXT,
            client_address TEXT,
            issue_date TEXT NOT NULL,
            valid_until TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'draft'
                CHECK (status IN ('draft', 'sent', 'approved', 'rejected', 'expired')),
            subtotal NUMERIC NOT NULL DEFAULT 0,
            discount_type TEXT NOT NULL DEFAULT 'amount',
            discount_value NUMERIC NOT NULL DEFAULT 0,
            discount_amount NUMERIC NOT NULL DEFAULT 0,
            use_aiu INTEGER NOT NULL DEFAULT 0,
            aiu_a NUMERIC NOT NULL DEFAULT 0,
            aiu_i NUMERIC NOT NULL DEFAULT 0,
            aiu_u NUMERIC NOT NULL DEFAULT 0,
            iva_5 NUMERIC NOT NULL DEFAULT 0,
            iva_19 NUMERIC NOT NULL DEFAULT 0,
            iva_total NUMERIC NOT NULL DEFAULT 0,
            withholding NUMERIC NOT NULL DEFAULT 0,
            total NUMERIC NOT NULL DEFAULT 0,
            scope_includes TEXT,
            scope_excludes TEXT,
            payment_terms TEXT,
            delivery_time TEXT,
            warranty TEXT,
            bank_info TEXT,
            advisor_name TEXT,
            advisor_role TEXT,
            advisor_contact TEXT,
            project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL,
            pdf_stored_name TEXT,
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            deleted_at TEXT
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS quotation_items (
            id {pk_def},
            quotation_id INTEGER NOT NULL REFERENCES quotations(id) ON DELETE CASCADE,
            position INTEGER NOT NULL DEFAULT 1,
            code TEXT,
            description TEXT NOT NULL,
            unit TEXT NOT NULL DEFAULT 'Unid',
            qty NUMERIC NOT NULL DEFAULT 1,
            unit_price NUMERIC NOT NULL DEFAULT 0,
            discount_pct NUMERIC NOT NULL DEFAULT 0,
            iva_pct NUMERIC NOT NULL DEFAULT 19,
            line_subtotal NUMERIC NOT NULL DEFAULT 0
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS api_webhooks (
            id {pk_def},
            name TEXT NOT NULL,
            target_url TEXT NOT NULL,
            event_types TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS api_outbound_messages (
            id {pk_def},
            channel TEXT NOT NULL CHECK (channel IN ('notification', 'email', 'whatsapp', 'sms')),
            recipient TEXT NOT NULL,
            subject TEXT,
            body TEXT NOT NULL,
            provider TEXT,
            status TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'sent', 'failed')),
            metadata_json TEXT,
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS system_settings (
            setting_key TEXT PRIMARY KEY,
            setting_value TEXT,
            is_secret INTEGER NOT NULL DEFAULT 0 CHECK (is_secret IN (0, 1)),
            updated_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute(f"""
        CREATE TABLE IF NOT EXISTS communication_templates (
            id {pk_def},
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            category TEXT NOT NULL DEFAULT 'general',
            channel TEXT NOT NULL DEFAULT 'both' CHECK (channel IN ('email', 'sms', 'both')),
            subject TEXT,
            body TEXT NOT NULL,
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_by INTEGER REFERENCES users(id) ON DELETE SET NULL,
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
            updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    seed_comm_templates = [
        (
            "COM-TURNO",
            "Programación de turno / cuadrilla",
            "operacion",
            "both",
            "Programación operativa — {proyecto}",
            "Hola {nombre}, te confirmamos tu programación en {proyecto} (cuadrilla: {cuadrilla}). Por favor presentarte puntualmente con tu dotación completa. Cualquier novedad repórtala a {supervisor}.",
        ),
        (
            "COM-CORTE",
            "Recordatorio de cierre de corte / nómina",
            "rrhh",
            "both",
            "Cierre de corte de nómina — {fecha_hoy}",
            "Hola {nombre}, recuerda que hoy cierra el corte de nómina. Si tienes soportes pendientes de incapacidad, permisos o novedades, por favor entrégalos oportunamente a Talento Humano.",
        ),
        (
            "COM-SST",
            "Citación a jornada / capacitación SST",
            "sst",
            "both",
            "Citación obligatoria: Jornada SST — {empresa}",
            "Hola {nombre}, te esperamos en la jornada de Seguridad y Salud en el Trabajo (SST) programada para tu frente ({proyecto}). Recuerda que la asistencia es obligatoria.",
        ),
        (
            "COM-EPP",
            "Entrega de dotación y EPP",
            "sst",
            "both",
            "Entrega de dotación y EPP — {nombre_completo}",
            "Hola {nombre}, te informamos que tu dotación y elementos de protección personal (EPP) para el cargo de {cargo} ya están listos para entrega en oficina administrativa.",
        ),
        (
            "COM-CIRCULAR",
            "Comunicado general / Circular interna",
            "general",
            "email",
            "Comunicado institucional — {empresa}",
            "Estimado(a) {nombre_completo},\n\nDesde {empresa} compartimos la siguiente información importante para todo nuestro equipo:\n\n[Escribe aquí el detalle del comunicado]\n\nAgradecemos tu atención y compromiso.\n\nCordialmente,\n{remitente}\n{cargo_remitente}",
        ),
        (
            "COM-DOCS-RRHH",
            "Solicitud de documentos / actualización de expediente",
            "rrhh",
            "email",
            "Actualización de soportes laborales — {nombre_completo}",
            "Hola {nombre},\n\nPara mantener al día tu expediente laboral en {empresa} (C.C. {cedula}, cargo {cargo}), te solicitamos hacernos llegar los siguientes soportes actualizados:\n\n- [Documento requerido]\n\nPuedes responder directamente a este correo o entregarlos en gestión humana.\n\nSaludos,\n{remitente}",
        ),
        (
            "COM-COTIZACION",
            "Envío comercial de cotización a cliente",
            "comercial",
            "email",
            "Propuesta comercial — {empresa}",
            "Estimado(a) {nombre_completo},\n\nReciba un cordial saludo de parte de {empresa} ({nit_empresa}).\n\nAdjunto remitimos nuestra propuesta técnica y económica conforme a su requerimiento. Quedamos atentos a sus comentarios o aprobación para coordinar el inicio de actividades.\n\nAtentamente,\n{remitente}\n{cargo_remitente}\n{empresa}",
        ),
        (
            "COM-FACTURA",
            "Radicación / seguimiento de factura o acta a cliente",
            "contable",
            "email",
            "Soporte de facturación / acta de avance — {empresa}",
            "Estimado(a) {nombre_completo},\n\nAdjunto enviamos los soportes correspondientes para revisión y trámite contable por parte de su equipo.\n\nAgradecemos confirmar recibido por este medio.\n\nCordialmente,\n{remitente}\n{empresa} · {nit_empresa}",
        ),
        (
            "COM-REUNION",
            "Citación a reunión operativa o administrativa",
            "general",
            "both",
            "Citación a reunión — {fecha_hoy}",
            "Hola {nombre}, te citamos a reunión en oficina administrativa para revisar temas operativos de {proyecto}. Por favor confirmar recibido.",
        ),
    ]
    for t_code, t_name, t_cat, t_ch, t_subj, t_body in seed_comm_templates:
        db.execute(
            """
            INSERT INTO communication_templates (code, name, category, channel, subject, body, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, 1)
            ON CONFLICT (code) DO NOTHING
            """,
            (t_code, t_name, t_cat, t_ch, t_subj, t_body),
        )
    seed_catalog = [
        ("MANT-01", "Poda técnica y limpieza integral de zonas verdes (incluye barrido y acopio)", "servicio", "m²", 2500, 19),
        ("MANT-02", "Corte y perfilado de césped con guadaña y bordeadora", "servicio", "m²", 1800, 19),
        ("PAIS-01", "Diseño y siembra de jardinería ornamental tropical", "obra", "m²", 48000, 19),
        ("ARB-01", "Poda fitosanitaria y de formación de árboles menores a 3 m", "servicio", "Unid", 65000, 19),
        ("INS-01", "Suministro y aplicación de abono orgánico certificado", "insumo", "Bulto", 45000, 5),
        ("INS-02", "Suministro de tierra negra abonada para jardinería", "insumo", "m³", 95000, 5),
        ("RIE-01", "Revisión y mantenimiento preventivo de sistema de riego", "servicio", "Global", 280000, 19),
        ("ASEO-01", "Cargue, retiro y disposición final de residuos vegetales", "servicio", "Viaje", 220000, 19),
    ]
    for c_code, c_desc, c_cat, c_unit, c_price, c_iva in seed_catalog:
        db.execute(
            """
            INSERT INTO quotation_catalog_items (code, description, category, unit, unit_price, iva_pct, is_active)
            VALUES (%s, %s, %s, %s, %s, %s, 1)
            ON CONFLICT (code) DO NOTHING
            """,
            (c_code, c_desc, c_cat, c_unit, c_price, c_iva),
        )
    db.execute("""
        INSERT INTO job_functions (code, area, name, description) VALUES
            ('op.asistencia', 'Operación', 'Toma de asistencia en campo', 'Registro diario de asistencia, retardos y ausencias por cuadrilla'),
            ('op.avance_obra', 'Operación', 'Registro de avances de obra', 'Actualización de cantidades ejecutadas o tiempo pactado por frente'),
            ('op.supervision_cuadrillas', 'Operación', 'Supervisión de cuadrillas y frentes', 'Asignación diaria de personal en obra y seguimiento operativo'),
            ('op.materiales', 'Operación', 'Control de materiales e inventario', 'Entregas, devoluciones y verificación de existencias en bodega'),
            ('op.maquinaria', 'Operación', 'Control de maquinaria y equipos', 'Seguimiento de guadañas, motosierras, vehículos y mantenimientos'),
            ('hr.soportes', 'Talento Humano', 'Carga de soportes documentales', 'Digitalización y cargue de incapacidades, permisos y cartas'),
            ('hr.consolidado_corte', 'Talento Humano', 'Consolidación de novedades por corte', 'Recopilación de horas extra, vacaciones, reembolsos e ingresos'),
            ('hr.nomina', 'Talento Humano', 'Liquidación y control de nómina', 'Cálculo de planillas, seguridad social y volantes de pago'),
            ('hr.certificados', 'Talento Humano', 'Emisión de certificados y contratos', 'Generación de certificados laborales y documentación del empleado'),
            ('sst.incapacidades', 'SST / HSE', 'Validación técnica de incapacidades', 'Revisión de soportes médicos y seguimiento de ausentismo SST'),
            ('sst.inspecciones', 'SST / HSE', 'Inspecciones SST en campo', 'Evaluación de cumplimiento de seguridad y salud en obras'),
            ('sst.novedades', 'SST / HSE', 'Gestión y cierre de novedades/incidentes', 'Investigación de incidentes, fallas y eventos viales u operativos'),
            ('dir.vacaciones', 'Dirección', 'Aprobación de vacaciones y reemplazos', 'Validación de fechas, cartas y cobertura operativa en campo'),
            ('dir.retiros', 'Dirección', 'Validación de renuncias y retiros', 'Autorización manual del proceso de retiro y paz y salvo'),
            ('fin.contabilidad', 'Finanzas', 'Causación y cierre contable', 'Registro de comprobantes, partida doble y reportes financieros')
        ON CONFLICT DO NOTHING
    """)
    db.execute("""
        INSERT INTO accounting_accounts (code, name, account_type) VALUES
            ('111005', 'Bancos moneda nacional', 'asset'),
            ('143005', 'Inventario de materiales y suministros', 'asset'),
            ('220505', 'Proveedores nacionales / Cuentas por pagar', 'liability'),
            ('237005', 'Aportes a entidades promotoras de salud (EPS)', 'liability'),
            ('237010', 'Aportes a ARL y Caja de Compensación', 'liability'),
            ('237025', 'Retenciones y deducciones de nómina por pagar', 'liability'),
            ('238030', 'Fondos de pensiones y cesantías', 'liability'),
            ('250505', 'Salarios por pagar', 'liability'),
            ('510506', 'Sueldos y devengos de personal', 'expense'),
            ('510568', 'Aportes a ARL', 'expense'),
            ('510569', 'Aportes a EPS', 'expense'),
            ('510570', 'Aportes a fondos de pensiones', 'expense'),
            ('510572', 'Aportes a cajas de compensación familiar', 'expense'),
            ('514525', 'Mantenimiento y reparaciones de maquinaria y equipo', 'expense'),
            ('613505', 'Costo de materiales consumidos en obra', 'cost')
        ON CONFLICT DO NOTHING
    """)


@click.command("init-db")
def init_db_command():
    """Crea o actualiza las tablas del ERP."""
    init_db()
    click.echo("Base de datos inicializada.")


@click.command("backup-db")
@click.option("--destination", type=click.Path(file_okay=False, dir_okay=True), default=None)
def backup_db_command(destination):
    """Crea una copia de respaldo consistente (pg_dump en PostgreSQL o backup API en SQLite)."""
    uri = get_db_uri()
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    if is_postgres_uri(uri):
        local_pg_dump = Path.home() / "PostgreSQL" / "pgsql" / "bin" / ("pg_dump.exe" if os.name == "nt" else "pg_dump")
        pg_dump = shutil.which("pg_dump") or (str(local_pg_dump) if local_pg_dump.exists() else None)
        if not pg_dump:
            raise click.ClickException("No se encontró 'pg_dump' en el PATH para respaldar PostgreSQL.")
        destination_dir = Path(destination) if destination else Path(current_app.instance_path) / "backups"
        destination_dir.mkdir(parents=True, exist_ok=True)
        backup_path = destination_dir / f"jardines_pg_{stamp}.sql"
        result = subprocess.run(
            [pg_dump, "--dbname", uri, "--format=plain", "--no-owner", "--no-privileges", "--file", str(backup_path)],
            capture_output=True,
            text=True,
        )
        if result.returncode != 0:
            raise click.ClickException(f"Error al ejecutar pg_dump: {result.stderr.strip()}")
        click.echo(f"Backup PostgreSQL creado: {backup_path}")
        return

    source_path = Path(uri)
    if not source_path.exists():
        raise click.ClickException("La base de datos todavía no existe.")
    destination_dir = Path(destination) if destination else source_path.parent / "backups"
    destination_dir.mkdir(parents=True, exist_ok=True)
    backup_path = destination_dir / f"{source_path.stem}_{stamp}.db"
    source = sqlite3.connect(source_path)
    target = sqlite3.connect(backup_path)
    try:
        source.backup(target)
    finally:
        target.close()
        source.close()
    click.echo(f"Backup creado: {backup_path}")


def init_app(app):
    app.teardown_appcontext(close_db)
    app.cli.add_command(init_db_command)
    app.cli.add_command(backup_db_command)
    from .notifications import check_notifications_command

    app.cli.add_command(check_notifications_command)


def fetch_one(query, args=()):
    return get_db().execute(query, args).fetchone()


def fetch_all(query, args=()):
    return get_db().execute(query, args).fetchall()


def execute(query, args=()):
    db = get_db()
    cursor = db.execute(query, args)
    if not g.get("transaction_depth"):
        db.commit()
    return cursor


@contextmanager
def transaction():
    """Atomic application transaction; audit events can join the same transaction."""
    db = get_db()
    depth = g.get("transaction_depth", 0)
    savepoint = f"sp_erp_{depth}"
    if depth == 0:
        if db.backend == "sqlite":
            db.execute("BEGIN")
        else:
            # psycopg con autocommit=False abre transacción implícita en el primer SQL;
            # solo emitimos BEGIN si la conexión está IDLE.
            if db.raw.info.transaction_status == psycopg.pq.TransactionStatus.IDLE:
                db.raw.execute("BEGIN")
    else:
        db.raw.execute(f"SAVEPOINT {savepoint}")
    g.transaction_depth = depth + 1
    try:
        yield db
        g.transaction_depth -= 1
        if depth == 0:
            db.commit()
        else:
            db.raw.execute(f"RELEASE SAVEPOINT {savepoint}")
    except Exception:
        g.transaction_depth = depth
        if depth == 0:
            db.rollback()
        else:
            db.raw.execute(f"ROLLBACK TO SAVEPOINT {savepoint}")
        raise
