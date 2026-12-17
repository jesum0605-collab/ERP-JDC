from decimal import Decimal
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import psycopg

from app import ErpJSONProvider, create_app
from app.db import (
    PostgresConnectionWrapper,
    _has_dml_returning,
    _translate_sql_for_sqlite,
    is_postgres_uri,
    normalize_db_uri,
    split_sql_statements,
    transaction,
)
from scripts.migrate_sqlite_to_postgres import TABLES_IN_ORDER, migrate_sqlite_to_postgres

ROOT = Path(__file__).resolve().parent.parent


class _FakePgCursor:
    def __init__(self, row=None, rowcount=1):
        self._row = row
        self.rowcount = rowcount

    def fetchone(self):
        return self._row

    def fetchall(self):
        return [self._row] if self._row is not None else []


class _FakePgInfo:
    def __init__(self, status=psycopg.pq.TransactionStatus.IDLE):
        self.transaction_status = status


class _FakePgConnection:
    def __init__(self, returning_id=42):
        self.queries = []
        self.commits = 0
        self.rollbacks = 0
        self.returning_id = returning_id
        self.info = _FakePgInfo()

    def execute(self, query, params=None):
        self.queries.append((query, params))
        upper = query.lstrip().upper()
        if upper.startswith("BEGIN"):
            self.info.transaction_status = psycopg.pq.TransactionStatus.INTRANS
        if "RETURNING" in upper:
            return _FakePgCursor(row={"id": self.returning_id}, rowcount=1)
        return _FakePgCursor(row=None, rowcount=1)

    def cursor(self):
        return _FakeExecutemanyCursor(self)

    def commit(self):
        self.commits += 1
        self.info.transaction_status = psycopg.pq.TransactionStatus.IDLE

    def rollback(self):
        self.rollbacks += 1
        self.info.transaction_status = psycopg.pq.TransactionStatus.IDLE

    def close(self):
        pass


class _FakeExecutemanyCursor:
    def __init__(self, conn):
        self.conn = conn

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def executemany(self, query, payload):
        self.conn.queries.append((query, payload))


class PostgresMigrationTestCase(unittest.TestCase):
    def test_uri_helpers_and_json_decimal(self):
        self.assertTrue(is_postgres_uri("postgresql://user:pass@localhost:5432/db"))
        self.assertTrue(is_postgres_uri("postgres://user:pass@localhost:5432/db"))
        self.assertFalse(is_postgres_uri("instance/jardines.db"))
        self.assertEqual(
            normalize_db_uri("postgres://u:p@h:5432/d"),
            "postgresql://u:p@h:5432/d",
        )
        encoded = json.dumps({"amount": Decimal("1234.50")}, default=ErpJSONProvider.default)
        self.assertEqual(json.loads(encoded)["amount"], 1234.5)

    def test_sql_translation_preserves_literals_and_detects_returning(self):
        sql = "SELECT * FROM users WHERE note = '%s ILIKE literal' AND full_name ILIKE %s"
        translated = _translate_sql_for_sqlite(sql)
        self.assertEqual(
            translated,
            "SELECT * FROM users WHERE note = '%s ILIKE literal' AND full_name LIKE ?",
        )
        self.assertTrue(_has_dml_returning("INSERT INTO users (email) VALUES (%s) RETURNING id"))
        self.assertFalse(_has_dml_returning("SELECT 'RETURNING id' AS txt"))
        self.assertFalse(_has_dml_returning("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)"))

    def test_postgres_schema_valid_and_topologically_ordered(self):
        schema_sql = (ROOT / "schema_postgres.sql").read_text(encoding="utf-8")
        for forbidden in ("AUTOINCREMENT", "PRAGMA", "INSERT OR ", "COLLATE NOCASE"):
            self.assertNotIn(forbidden, schema_sql)
        self.assertNotIn("IS NOT NULL) + (", schema_sql)

        statements = split_sql_statements(schema_sql)
        created_tables = []
        for stmt in statements:
            match = re.search(r"CREATE\s+TABLE\s+IF\s+NOT\s+EXISTS\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\((.*)\)", stmt, re.S | re.I)
            if not match:
                continue
            table_name = match.group(1)
            body = match.group(2)
            created_tables.append(table_name)
            refs = re.findall(r"REFERENCES\s+([a-zA-Z_][a-zA-Z0-9_]*)\s*\(", body, re.I)
            for ref in refs:
                self.assertIn(
                    ref,
                    created_tables,
                    f"Tabla '{table_name}' referencia '{ref}' antes de que '{ref}' sea creada.",
                )

        self.assertEqual(set(created_tables), set(TABLES_IN_ORDER))

    def test_app_modules_have_no_sqlite_only_sql(self):
        app_dir = ROOT / "app"
        for py_file in app_dir.glob("*.py"):
            if py_file.name == "db.py":
                continue
            text = py_file.read_text(encoding="utf-8")
            self.assertNotIn("import sqlite3", text, f"{py_file.name} todavía importa sqlite3")
            self.assertNotIn("sqlite3.IntegrityError", text, f"{py_file.name} todavía usa sqlite3.IntegrityError")
            self.assertNotIn("INSERT OR ", text, f"{py_file.name} todavía usa INSERT OR")
            self.assertNotIn("GROUP_CONCAT", text, f"{py_file.name} todavía usa GROUP_CONCAT")
            self.assertNotIn("date('now'", text, f"{py_file.name} todavía usa date('now')")
            self.assertNotIn("datetime('now'", text, f"{py_file.name} todavía usa datetime('now')")
            self.assertNotIn("instr(", text, f"{py_file.name} todavía usa instr()")

    def test_postgres_wrapper_returning_and_nested_transaction(self):
        fake_conn = _FakePgConnection(returning_id=77)
        wrapper = PostgresConnectionWrapper(fake_conn)
        res = wrapper.execute("INSERT INTO projects (code, name) VALUES (%s, %s) RETURNING id", ("P1", "Obra"))
        self.assertEqual(res.lastrowid, 77)

        with tempfile.TemporaryDirectory() as tmp:
            app = create_app({"TESTING": True, "DATABASE": str(Path(tmp) / "dummy.db"), "SECRET_KEY": "k"})
            with app.app_context():
                from flask import g

                g.db = wrapper
                with transaction():
                    wrapper.execute("INSERT INTO roles (name) VALUES (%s)", ("r1",))
                    with transaction():
                        wrapper.execute("INSERT INTO roles (name) VALUES (%s)", ("r2",))
                g.pop("db", None)

        sql_log = [q for q, _ in fake_conn.queries]
        self.assertIn("BEGIN", sql_log)
        self.assertTrue(any(q.startswith("SAVEPOINT sp_erp_1") for q in sql_log))
        self.assertTrue(any(q.startswith("RELEASE SAVEPOINT sp_erp_1") for q in sql_log))
        self.assertEqual(fake_conn.commits, 1)

    def test_create_app_with_postgres_url_does_not_create_url_directory(self):
        with patch("app.init_db") as mock_init_db:
            app = create_app(
                {
                    "TESTING": True,
                    "DATABASE_URL": "postgresql://user:pass@localhost:5432/jardines",
                    "SECRET_KEY": "test-secret",
                }
            )
            mock_init_db.assert_called_once()
            self.assertEqual(app.config["DATABASE_URL"], "postgresql://user:pass@localhost:5432/jardines")
            self.assertFalse((ROOT / "postgresql:").exists())

    def test_migration_script_copies_sqlite_rows_in_order(self):
        with tempfile.TemporaryDirectory() as tmp:
            sqlite_path = Path(tmp) / "legacy.db"
            app = create_app({"TESTING": True, "DATABASE": str(sqlite_path), "SECRET_KEY": "test-secret"})
            with app.app_context():
                from app.db import execute

                execute(
                    "INSERT INTO employees (identification_number, first_name, last_name, status) VALUES (%s, %s, %s, 'active')",
                    ("555", "Juan", "Pérez"),
                )

            fake_pg = _FakePgConnection()
            schema_cols = {}
            src = sqlite3.connect(sqlite_path)
            for tbl in TABLES_IN_ORDER:
                schema_cols[tbl] = [r[1] for r in src.execute(f"PRAGMA table_info({tbl})").fetchall()]
            src.close()

            with (
                patch("scripts.migrate_sqlite_to_postgres.psycopg.connect", return_value=fake_pg),
                patch("scripts.migrate_sqlite_to_postgres.apply_schema_extensions"),
                patch("scripts.migrate_sqlite_to_postgres.seed_reference_data"),
                patch("scripts.migrate_sqlite_to_postgres._pg_columns", side_effect=lambda _conn, t: schema_cols[t]),
            ):
                counts = migrate_sqlite_to_postgres(sqlite_path, "postgresql://u:p@localhost:5432/jardines")

            self.assertEqual(counts["employees"], 1)
            self.assertGreaterEqual(counts["roles"], 9)
            self.assertEqual(fake_pg.commits, 2)
            self.assertTrue(any("pg_get_serial_sequence" in q for q, _ in fake_pg.queries))
