import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path

import click
from flask import current_app, g


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(current_app.config["DATABASE"])
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
    return g.db


def close_db(_error=None):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def init_db():
    db = get_db()
    schema_path = Path(current_app.root_path).parent / "schema.sql"
    db.executescript(schema_path.read_text(encoding="utf-8"))
    apply_schema_extensions(db)
    from .reference_data import seed_reference_data
    seed_reference_data(db)
    db.commit()


def apply_schema_extensions(db):
    """Aplica cambios aditivos para instalaciones que ya tienen la base creada."""
    user_info = db.execute("PRAGMA table_info(users)").fetchall()
    user_columns = {row["name"] for row in user_info}
    if "username" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN username TEXT")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username) WHERE username IS NOT NULL")
    if "failed_login_attempts" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN failed_login_attempts INTEGER NOT NULL DEFAULT 0")
    if "locked_until" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN locked_until TEXT")
    if "employee_id" not in user_columns:
        db.execute("ALTER TABLE users ADD COLUMN employee_id INTEGER REFERENCES employees(id) ON DELETE SET NULL")
    # Las cuentas de colaboradores pueden autenticarse únicamente con documento.
    # Instalaciones antiguas tenían email NOT NULL; reconstruimos solo esa tabla,
    # conservando IDs, roles, auditoría y contraseñas.
    email_column = next((row for row in user_info if row["name"] == "email"), None)
    if email_column and email_column["notnull"]:
        db.commit()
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
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            )
        """)
        db.execute("""
            INSERT INTO users_optional_email
            (id, username, email, password_hash, full_name, employee_id, is_active,
             last_login_at, failed_login_attempts, locked_until, created_at, updated_at)
            SELECT id, username, email, password_hash, full_name, employee_id, is_active,
                   last_login_at, failed_login_attempts, locked_until, created_at, updated_at
            FROM users
        """)
        db.execute("DROP TABLE users")
        db.execute("ALTER TABLE users_optional_email RENAME TO users")
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username) WHERE username IS NOT NULL")
        db.commit()
        db.execute("PRAGMA foreign_keys=ON")
    crew_columns = {row["name"] for row in db.execute("PRAGMA table_info(crews)").fetchall()}
    if "project_id" not in crew_columns:
        db.execute("ALTER TABLE crews ADD COLUMN project_id INTEGER REFERENCES projects(id) ON DELETE SET NULL")

    employee_columns = {row["name"] for row in db.execute("PRAGMA table_info(employees)").fetchall()}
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
        "profile_photo": "TEXT",
    }
    for name, definition in additions.items():
        if name not in employee_columns:
            db.execute(f"ALTER TABLE employees ADD COLUMN {name} {definition}")
    db.execute("""
        UPDATE users SET employee_id=(
            SELECT e.id FROM employees e
            WHERE e.identification_number=users.username
              AND e.deleted_at IS NULL
        )
        WHERE employee_id IS NULL AND username IS NOT NULL
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS payroll_documents (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    db.execute("""
        CREATE TABLE IF NOT EXISTS performance_evaluation_answers (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            evaluation_id INTEGER NOT NULL REFERENCES performance_evaluations(id) ON DELETE CASCADE,
            question_number INTEGER NOT NULL CHECK (question_number BETWEEN 1 AND 10),
            answer_score INTEGER NOT NULL CHECK (answer_score BETWEEN 1 AND 3),
            UNIQUE (evaluation_id, question_number)
        )
    """)


    db.execute("""
        CREATE TABLE IF NOT EXISTS accounting_accounts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            code TEXT NOT NULL UNIQUE,
            name TEXT NOT NULL,
            account_type TEXT NOT NULL CHECK (account_type IN ('asset', 'liability', 'equity', 'income', 'expense', 'cost')),
            is_active INTEGER NOT NULL DEFAULT 1 CHECK (is_active IN (0, 1)),
            created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
        )
    """)
    db.execute("""
        CREATE TABLE IF NOT EXISTS accounting_entries (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    db.execute("""
        CREATE TABLE IF NOT EXISTS accounting_entry_lines (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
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
    db.execute("""
        CREATE TABLE IF NOT EXISTS notifications (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            user_id INTEGER REFERENCES users(id) ON DELETE CASCADE,
            target_role TEXT,
            category TEXT NOT NULL CHECK (category IN ('payroll', 'sst', 'equipment', 'inventory', 'projects', 'accounting', 'system')),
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
    db.execute("""
        INSERT OR IGNORE INTO accounting_accounts (code, name, account_type) VALUES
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
    """)


@click.command("init-db")
def init_db_command():
    """Crea o actualiza las tablas del ERP."""
    init_db()
    click.echo("Base de datos inicializada.")


@click.command("backup-db")
@click.option("--destination", type=click.Path(file_okay=False, dir_okay=True), default=None)
def backup_db_command(destination):
    """Crea una copia consistente de SQLite usando el backup API."""
    source_path = Path(current_app.config["DATABASE"])
    if not source_path.exists():
        raise click.ClickException("La base de datos todavía no existe.")
    destination_dir = Path(destination) if destination else source_path.parent / "backups"
    destination_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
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
    if depth == 0:
        db.execute("BEGIN")
    g.transaction_depth = depth + 1
    try:
        yield db
        g.transaction_depth -= 1
        if depth == 0:
            db.commit()
    except Exception:
        g.transaction_depth = depth
        if depth == 0:
            db.rollback()
        raise
