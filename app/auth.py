from collections import defaultdict
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import re
from threading import Lock
from urllib.parse import urljoin, urlparse

import click
from flask import Blueprint, current_app, flash, g, redirect, render_template, request, session, url_for
from werkzeug.security import check_password_hash, generate_password_hash

from .db import execute, fetch_all, fetch_one
from .utils import MIN_PASSWORD_LENGTH, audit_event, login_required

bp = Blueprint("auth", __name__)

# Limitador local, sin dependencias externas. En producción distribuida debe
# complementarse con un límite en el proxy/WAF para compartir estado entre nodos.
_LOGIN_LIMIT_LOCK = Lock()
_LOGIN_FAILURES = defaultdict(list)
_LOGIN_FAILURES_MAX_IPS = 10_000
_DUMMY_PASSWORD_HASH = generate_password_hash("invalid-login-password")


def _password_fingerprint(password_hash: str) -> str:
    return hashlib.sha256((password_hash or "").encode("utf-8")).hexdigest()[:16]


def _login_key():
    if request.environ.get("raiz.trusted_proxy"):
        cf_ip = (request.headers.get("CF-Connecting-IP") or "").strip()
        if cf_ip:
            return cf_ip
    return request.remote_addr or "unknown"


def _ip_is_limited(now):
    key = _login_key()
    window = now.timestamp() - 900
    with _LOGIN_LIMIT_LOCK:
        failures = [stamp for stamp in _LOGIN_FAILURES.get(key, []) if stamp > window]
        if failures:
            _LOGIN_FAILURES[key] = failures
        else:
            _LOGIN_FAILURES.pop(key, None)
        return len(failures) >= 20


def _record_ip_failure(now):
    key = _login_key()
    with _LOGIN_LIMIT_LOCK:
        if key not in _LOGIN_FAILURES and len(_LOGIN_FAILURES) >= _LOGIN_FAILURES_MAX_IPS:
            # Mantiene acotada la memoria ante intentos desde muchas IPs distintas.
            _LOGIN_FAILURES.pop(next(iter(_LOGIN_FAILURES)))
        _LOGIN_FAILURES[key] = [stamp for stamp in _LOGIN_FAILURES[key] if stamp > now.timestamp() - 900]
        _LOGIN_FAILURES[key].append(now.timestamp())


@bp.before_app_request
def load_logged_in_user():
    if request.endpoint == "static":
        g.user = None
        g.user_roles = []
        return
    user_id = session.get("user_id")
    user = fetch_one("SELECT * FROM users WHERE id = %s AND is_active = 1", (user_id,)) if user_id else None
    if user is not None:
        sess_fp = session.get("pwd_fp")
        expected_fp = _password_fingerprint(user["password_hash"])
        if sess_fp is not None:
            if not hmac.compare_digest(str(sess_fp), expected_fp):
                session.clear()
                user = None
        elif not current_app.config.get("TESTING"):
            session.clear()
            user = None
    g.user = user
    g.user_roles = fetch_all(
        """
        SELECT r.name FROM roles r
        JOIN user_roles ur ON ur.role_id = r.id
        WHERE ur.user_id = %s
        """,
        (user["id"],),
    ) if user else []
    if g.user and g.user["must_change_password"]:
        allowed = {"auth.change_password", "auth.logout", "static", "main.healthz"}
        if request.endpoint not in allowed:
            if request.is_json or request.path.startswith("/api/"):
                from flask import jsonify
                return jsonify(error="Debes cambiar tu contraseña provisional antes de continuar."), 403
            return redirect(url_for("auth.change_password"))


def is_safe_redirect(target):
    if not target:
        return False
    ref_url = urlparse(request.host_url)
    test_url = urlparse(urljoin(request.host_url, target))
    return test_url.scheme in {"http", "https"} and ref_url.netloc == test_url.netloc


def default_home_for(user_id):
    roles = {row["name"] for row in fetch_all("SELECT r.name FROM roles r JOIN user_roles ur ON ur.role_id=r.id WHERE ur.user_id=%s", (user_id,))}
    if "conductor" in roles and not (roles & {"admin", "gerencia"}):
        return url_for("main.driver_home")
    if not roles or roles <= {"jardinero"}:
        return url_for("main.worker_dashboard")
    return url_for("main.dashboard")


@bp.route("/login", methods=("GET", "POST"))
def login():
    if g.user:
        return redirect(default_home_for(g.user["id"]))

    if request.method == "POST":
        now = datetime.now(timezone.utc)
        if _ip_is_limited(now):
            flash("Demasiados intentos. Espera unos minutos e inténtalo nuevamente.", "danger")
            return render_template("auth/login.html"), 429

        email = request.form.get("email", "").strip().lower()
        normalized_doc = re.sub(r"[\s.,\-]+", "", email) if "@" not in email else email
        password = request.form.get("password", "")
        user = fetch_one(
            "SELECT * FROM users WHERE (LOWER(email) = LOWER(%s) OR LOWER(username) = LOWER(%s) OR LOWER(username) = LOWER(%s)) AND is_active = 1",
            (email, email, normalized_doc),
        )
        error = None
        locked = False
        password_ok = check_password_hash(user["password_hash"] if user else _DUMMY_PASSWORD_HASH, password)
        if user and user["locked_until"]:
            try:
                locked = datetime.fromisoformat(user["locked_until"]) > now
            except ValueError:
                locked = False
        if locked:
            error = "La cuenta está bloqueada temporalmente. Intenta de nuevo más tarde."
            audit_event("login_locked", "security", "users", user["id"] if user else None, result="rejected", reason="Cuenta bloqueada temporalmente", metadata={"identifier": email, "ip": _login_key()})
        elif user is None or not password_ok:
            error = "Documento, correo o contraseña incorrectos."
            _record_ip_failure(now)
            if user:
                attempts = int(user["failed_login_attempts"] or 0) + 1
                locked_until = None
                if attempts >= 5:
                    locked_until = (now + timedelta(minutes=15)).isoformat()
                execute(
                    "UPDATE users SET failed_login_attempts=%s, locked_until=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                    (attempts, locked_until, user["id"]),
                )
            audit_event("login_failed", "security", "users", user["id"] if user else None, result="rejected", reason="Credenciales inválidas", metadata={"identifier": email, "ip": _login_key()})
        if error is None:
            session.clear()
            session.permanent = True
            session["user_id"] = user["id"]
            session["pwd_fp"] = _password_fingerprint(user["password_hash"])
            g.user = user
            execute(
                "UPDATE users SET last_login_at = %s, failed_login_attempts=0, locked_until=NULL, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (now.isoformat(), user["id"]),
            )
            audit_event("login_success", "security", "users", user["id"], result="success", metadata={"ip": _login_key()})
            if user["must_change_password"]:
                flash("Tu contraseña es provisional. Debes cambiarla para continuar.", "warning")
                return redirect(url_for("auth.change_password"))
            next_url = request.args.get("next") or request.form.get("next")
            return redirect(next_url if is_safe_redirect(next_url) else default_home_for(user["id"]))
        flash(error, "danger")

    return render_template("auth/login.html")


@bp.post("/logout")
@login_required
def logout():
    audit_event("logout", "security", "users", g.user["id"], result="success", metadata={"ip": _login_key()})
    session.clear()
    flash("Sesión cerrada.", "success")
    return redirect(url_for("auth.login"))


@bp.route("/mi-cuenta/contraseña", methods=("GET", "POST"))
@login_required
def change_password():
    if request.method == "POST":
        current_password = request.form.get("current_password", "")
        new_password = request.form.get("new_password", "")
        confirmation = request.form.get("confirmation", "")
        if not check_password_hash(g.user["password_hash"], current_password):
            flash("La contraseña actual no coincide.", "danger")
        elif len(new_password) < MIN_PASSWORD_LENGTH:
            flash(f"La nueva contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.", "danger")
        elif new_password != confirmation:
            flash("Las contraseñas nuevas no coinciden.", "danger")
        elif check_password_hash(g.user["password_hash"], new_password):
            flash("La nueva contraseña debe ser diferente a la contraseña actual.", "danger")
        elif new_password.strip().lower() in {
            (g.user["username"] or "").strip().lower(),
            (g.user["email"] or "").strip().lower(),
        } - {""}:
            flash("La contraseña no puede ser igual a tu usuario, cédula o correo.", "danger")
        else:
            new_hash = generate_password_hash(new_password)
            execute(
                "UPDATE users SET password_hash = %s, must_change_password = 0, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (new_hash, g.user["id"]),
            )
            session["pwd_fp"] = _password_fingerprint(new_hash)
            audit_event("password_changed", "security", "users", g.user["id"], result="success", metadata={"ip": _login_key()})
            flash("Contraseña actualizada correctamente.", "success")
            return redirect(default_home_for(g.user["id"]))
    return render_template("auth/change_password.html")


@click.command("create-admin")
@click.option("--email", prompt="Correo del administrador")
@click.option("--name", prompt="Nombre completo")
@click.option("--password", prompt=True, hide_input=True, confirmation_prompt=True)
def create_admin_command(email, name, password):
    """Crea un usuario administrador inicial."""
    email = email.strip().lower()
    if len(password) < 12:
        raise click.ClickException("La contraseña debe tener al menos 12 caracteres.")
    if fetch_one("SELECT id FROM users WHERE LOWER(email) = LOWER(%s)", (email,)):
        raise click.ClickException("Ya existe un usuario con ese correo.")
    user_id = execute(
        "INSERT INTO users (email, password_hash, full_name) VALUES (%s, %s, %s) RETURNING id",
        (email, generate_password_hash(password), name.strip()),
    ).lastrowid
    role_id = fetch_one("SELECT id FROM roles WHERE name = 'admin'")["id"]
    execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
    click.echo(f"Administrador creado: {email}")


def register_cli(app):
    app.cli.add_command(create_admin_command)
