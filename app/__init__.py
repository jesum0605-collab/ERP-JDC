from datetime import timedelta
from decimal import Decimal
import os
from pathlib import Path
import secrets

from dotenv import load_dotenv
from flask import Flask, g, jsonify, render_template, request
from flask.json.provider import DefaultJSONProvider
from werkzeug.middleware.proxy_fix import ProxyFix

from .db import init_app, init_db, is_postgres_uri, normalize_db_uri
from .utils import audit_event, csrf_token, has_function, has_permission, validate_csrf


class ErpJSONProvider(DefaultJSONProvider):
    @staticmethod
    def default(obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return DefaultJSONProvider.default(obj)


DEFAULT_SECRET_KEY = "dev-change-me"
PRODUCTION_ENVIRONMENTS = {"production", "prod"}


class _TrustedProxyMiddleware:
    """Aplica ProxyFix únicamente cuando la conexión TCP proviene de un proxy confiable."""

    def __init__(self, app, trusted_ips: set[str]):
        self._raw_app = app
        self._proxy_app = ProxyFix(app, x_for=1, x_proto=1, x_host=1)
        self._trusted_ips = trusted_ips

    def __call__(self, environ, start_response):
        peer = (environ.get("REMOTE_ADDR") or "").strip()
        # test_client() usa 127.0.0.1 o vacío; cloudflared / nginx local usan 127.0.0.1 o ::1
        if "*" in self._trusted_ips or not peer or peer in self._trusted_ips:
            environ["raiz.trusted_proxy"] = True
            return self._proxy_app(environ, start_response)
        environ["raiz.trusted_proxy"] = False
        return self._raw_app(environ, start_response)


def create_app(test_config=None):
    load_dotenv()
    app = Flask(__name__, instance_relative_config=True)
    app.json = ErpJSONProvider(app)
    supplied_config = test_config or {}
    environment = str(
        supplied_config.get("APP_ENV")
        or os.getenv("APP_ENV")
        or os.getenv("FLASK_ENV")
        or "development"
    ).strip().lower()
    is_production = environment in PRODUCTION_ENVIRONMENTS
    secret_key = str(
        supplied_config.get("SECRET_KEY")
        if "SECRET_KEY" in supplied_config
        else os.getenv("SECRET_KEY", "")
    ).strip()
    if is_production and (not secret_key or secret_key == DEFAULT_SECRET_KEY):
        raise RuntimeError("SECRET_KEY debe estar configurada con un valor seguro en producción.")
    if not secret_key or secret_key == DEFAULT_SECRET_KEY:
        # Nunca firmar sesiones con una constante pública predecible
        secret_key = secrets.token_urlsafe(48)
    default_db_uri = normalize_db_uri(
        os.getenv("DATABASE_URL")
        or os.getenv("DATABASE")
        or str(Path(app.instance_path) / "jardines.db")
    )
    app.config.from_mapping(
        APP_ENV=environment,
        SECRET_KEY=secret_key,
        DATABASE_URL=os.getenv("DATABASE_URL", ""),
        DATABASE=default_db_uri,
        TELEMETRY_API_KEY=os.getenv("TELEMETRY_API_KEY", ""),
        ERP_WEBHOOK_SECRET=os.getenv("ERP_WEBHOOK_SECRET", ""),
        DEBUG=False if is_production else os.getenv("FLASK_DEBUG", "0") == "1",
        SESSION_COOKIE_HTTPONLY=True,
        SESSION_COOKIE_SAMESITE="Lax",
        SESSION_COOKIE_SECURE=True if is_production else os.getenv("SESSION_COOKIE_SECURE", "0") == "1",
        PERMANENT_SESSION_LIFETIME=timedelta(hours=int(os.getenv("SESSION_LIFETIME_HOURS", "8"))),
        MAX_CONTENT_LENGTH=int(os.getenv("MAX_UPLOAD_MB", "25")) * 1024 * 1024,
    )
    trust_proxy_cfg = supplied_config.get("TRUST_PROXY")
    trust_proxy = (os.getenv("TRUST_PROXY", "1") == "1") if trust_proxy_cfg is None else bool(trust_proxy_cfg)
    app.config["TRUST_PROXY"] = trust_proxy
    if trust_proxy:
        raw_trusted = os.getenv("TRUSTED_PROXY_IPS", "127.0.0.1,::1").strip()
        trusted_ips = {ip.strip() for ip in raw_trusted.split(",") if ip.strip()} or {"127.0.0.1", "::1"}
        app.wsgi_app = _TrustedProxyMiddleware(app.wsgi_app, trusted_ips)
    if test_config:
        app.config.update(test_config)
        if "DATABASE" in test_config and "DATABASE_URL" not in test_config:
            app.config["DATABASE_URL"] = ""

    # Los NULL de la base de datos deben mostrarse como campos vacíos, nunca como el texto "None".
    app.jinja_env.finalize = lambda value: "" if value is None else value

    Path(app.instance_path).mkdir(parents=True, exist_ok=True)
    configured_uri = app.config.get("DATABASE_URL") or app.config.get("DATABASE")
    if configured_uri and not is_postgres_uri(configured_uri):
        Path(configured_uri).parent.mkdir(parents=True, exist_ok=True)

    init_app(app)
    with app.app_context():
        init_db()

    # CSRF se aplica a formularios y endpoints de sesión. La telemetría usa API key.
    @app.before_request
    def protect_forms():
        if request.method in {"POST", "PUT", "PATCH", "DELETE"}:
            if request.endpoint in {"sst.receive_telemetry", "sst.receive_incident", "api.v1_webhook_inbound"}:
                return None
            if not validate_csrf():
                try:
                    audit_event("csrf_rejected", "security", "requests", result="rejected", reason="Token CSRF inválido o ausente", metadata={"path": request.path, "method": request.method})
                except Exception:
                    pass
                if request.is_json or request.path.startswith("/api/"):
                    return jsonify(error="CSRF token inválido"), 400
                return render_template("error.html", code=400, message="La solicitud de seguridad no es válida."), 400
        return None

    ROLE_LABELS = {
        "admin": "Administrador",
        "gerencia": "Gerencia",
        "contabilidad": "Contabilidad",
        "rrhh": "Recursos Humanos",
        "asistente_administrativa": "Asistente Administrativo/a",
        "coordinador_operativo": "Coordinador Operativo",
        "supervisor_operaciones": "Supervisor de Operaciones",
        "supervisor_sst": "Supervisor SST",
        "sst": "SST / HSE",
        "conductor": "Conductor",
        "jardinero": "Operario de Campo",
    }

    @app.context_processor
    def inject_helpers():
        def has_role(*roles):
            current = {row["name"] for row in g.get("user_roles", [])}
            if "admin" in current:
                return True
            if "operaciones" in roles:
                if current.intersection({"gerencia", "supervisor_operaciones", "coordinador_operativo"}):
                    current.add("operaciones")
            if "sst" in roles:
                if current.intersection({"supervisor_sst"}):
                    current.add("sst")
            return bool(current.intersection(roles))

        user_role_names = [row["name"] for row in g.get("user_roles", [])]
        primary_label = "Usuario del sistema"
        primary_key = None
        for key in ROLE_LABELS:
            if key in user_role_names:
                primary_key = key
                primary_label = ROLE_LABELS[key]
                break

        if primary_key == "asistente_administrativa" and g.get("user"):
            from .db import fetch_one as _fetch_one
            emp_row = None
            if g.user["employee_id"]:
                emp_row = _fetch_one("SELECT sex FROM employees WHERE id = %s AND deleted_at IS NULL", (g.user["employee_id"],))
            elif g.user["username"]:
                emp_row = _fetch_one("SELECT sex FROM employees WHERE identification_number = %s AND deleted_at IS NULL", (g.user["username"],))
            emp_sex = (emp_row["sex"] or "").strip().upper() if emp_row and "sex" in emp_row.keys() else ""
            if emp_sex == "M":
                primary_label = "Asistente Administrativo"
            elif emp_sex == "F":
                primary_label = "Asistente Administrativa"
            else:
                primary_label = "Asistente Administrativo/a"

        from .notifications import get_unread_notifications_count
        return {
            "csrf_token": csrf_token,
            "is_admin": bool(g.get("user") and "admin" in user_role_names),
            "primary_role_label": primary_label,
            "has_role": has_role,
            "has_permission": has_permission,
            "has_function": has_function,
            "unread_notifications_count": get_unread_notifications_count() if g.get("user") else 0,
        }

    from .auth import bp as auth_bp, register_cli
    from .main import bp as main_bp
    from .employees import bp as employees_bp
    from .hr import bp as hr_bp
    from .admin import bp as admin_bp
    from .projects import bp as projects_bp
    from .resources import bp as resources_bp
    from .sst import bp as sst_bp
    from .api import bp as api_bp
    from .documents import bp as documents_bp
    from .accounting import bp as accounting_bp
    from .notifications import bp as notifications_bp
    from .attendance import bp as attendance_bp
    from .communications import bp as communications_bp

    app.register_blueprint(auth_bp)
    app.register_blueprint(main_bp)
    app.register_blueprint(employees_bp)
    app.register_blueprint(hr_bp)
    app.register_blueprint(admin_bp)
    app.register_blueprint(projects_bp)
    app.register_blueprint(resources_bp)
    app.register_blueprint(sst_bp)
    app.register_blueprint(api_bp)
    app.register_blueprint(documents_bp)
    app.register_blueprint(accounting_bp)
    app.register_blueprint(notifications_bp)
    app.register_blueprint(attendance_bp)
    app.register_blueprint(communications_bp)
    register_cli(app)

    @app.after_request
    def apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault("Permissions-Policy", "geolocation=(), microphone=(), camera=()")
        trusted_proxy = bool(request.environ.get("raiz.trusted_proxy"))
        is_https = request.is_secure or (trusted_proxy and request.headers.get("X-Forwarded-Proto", "").lower() == "https")
        if is_https:
            response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
        if request.endpoint != "static" and g.get("user"):
            response.headers.setdefault("Cache-Control", "no-store, max-age=0")
            response.headers.setdefault("Pragma", "no-cache")
        return response

    def _wants_json_error():
        return request.path.startswith("/api/") or request.is_json

    @app.errorhandler(400)
    def bad_request(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="bad_request", error="Solicitud inválida."), 400
        return render_template("error.html", code=400, message="La solicitud no es válida."), 400

    @app.errorhandler(401)
    def unauthorized(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="unauthorized", error="Autenticación requerida."), 401
        return render_template("error.html", code=401, message="Debes iniciar sesión para continuar."), 401

    @app.errorhandler(404)
    def not_found(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="not_found", error="Recurso no encontrado."), 404
        return render_template("error.html", code=404, message="La página solicitada no existe."), 404

    @app.errorhandler(403)
    def forbidden(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="forbidden", error="No tienes permisos para realizar esta acción."), 403
        return render_template("error.html", code=403, message="No tienes permisos para realizar esta acción."), 403

    @app.errorhandler(405)
    def method_not_allowed(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="method_not_allowed", error="Método HTTP no permitido."), 405
        return render_template("error.html", code=405, message="Método no permitido."), 405

    @app.errorhandler(413)
    def request_too_large(_error):
        if _wants_json_error():
            return jsonify(ok=False, code="payload_too_large", error="La solicitud supera el tamaño máximo permitido (25 MB)."), 413
        return render_template("error.html", code=413, message="El archivo supera el tamaño máximo permitido (25 MB)."), 413

    @app.errorhandler(500)
    def internal_server_error(error):
        app.logger.exception("Error interno no controlado: %s", error)
        if _wants_json_error():
            return jsonify(ok=False, code="internal_error", error="Error interno del servidor."), 500
        return render_template("error.html", code=500, message="Ocurrió un error interno. Intenta nuevamente."), 500

    return app
