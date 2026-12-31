import hmac
import json
import secrets
import uuid
from datetime import datetime, timezone
from functools import wraps

from flask import abort, g, redirect, request, session, url_for

from .db import get_db

MIN_PASSWORD_LENGTH = 12
_CSV_DANGEROUS_PREFIXES = ("=", "+", "-", "@", "\t", "\r", "\n")


def csv_safe(value):
    """Neutraliza inyección de fórmulas en Excel/Calc preservando números negativos reales."""
    if value is None or isinstance(value, (int, float, bool)):
        return value
    text = str(value)
    stripped = text.lstrip(" ")
    if stripped.startswith(_CSV_DANGEROUS_PREFIXES):
        # Permite solo números negativos reales como "-1250.50"; bloquea fórmulas y prefijos de control (\t, \r, \n, +).
        if stripped.startswith("-") and not any(ch in stripped for ch in ("\t", "\r", "\n")):
            try:
                float(stripped)
                return text
            except ValueError:
                pass
        return "'" + text
    return text


def csv_safe_row(row):
    return [csv_safe(item) for item in row]


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def validate_csrf():
    expected = session.get("csrf_token")
    supplied = request.form.get("csrf_token") or request.headers.get("X-CSRF-Token")
    return bool(expected and supplied and hmac.compare_digest(expected, supplied))


def login_required(view):
    @wraps(view)
    def wrapped_view(*args, **kwargs):
        if g.get("user") is None:
            if request.is_json or request.path.startswith("/api/"):
                abort(401)
            return redirect(url_for("auth.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped_view


def roles_required(*roles):
    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            current_roles = {row["name"] for row in g.get("user_roles", [])}
            if "admin" in current_roles:
                return view(*args, **kwargs)
            if "operaciones" in roles:
                if current_roles.intersection({"gerencia", "supervisor_operaciones", "coordinador_operativo"}):
                    current_roles.add("operaciones")
            if "sst" in roles:
                if current_roles.intersection({"supervisor_sst"}):
                    current_roles.add("sst")
            if not current_roles.intersection(roles):
                try:
                    audit_event(
                        "authorization_denied",
                        "security",
                        "routes",
                        result="rejected",
                        reason="Rol insuficiente para la acción",
                        metadata={"required_roles": list(roles), "path": request.path, "method": request.method},
                    )
                except Exception:
                    pass
                abort(403)
            return view(*args, **kwargs)

        return wrapped_view

    return decorator


DELETE_TARGETS = {
    "employees": ("employees", "id"),
    "contractors": ("contractors", "id"),
    "crews": ("crews", "id"),
    "projects": ("projects", "id"),
    "materials": ("materials", "id"),
    "equipment": ("equipment", "id"),
}


def delete_confirmation(request_data):
    if hasattr(request_data, "get_json"):
        if request_data.is_json:
            payload = request_data.get_json(silent=True) or {}
            return str(payload.get("confirm", "")) == "1"
        return str(request_data.form.get("confirm", "")) == "1"
    return str(request_data.get("confirm", "")) == "1"


def soft_delete_entity(resource, record_id):
    from flask import g

    from .db import execute

    target = DELETE_TARGETS.get(resource)
    if not target:
        return False
    table, key = target
    cursor = execute(
        f"UPDATE {table} SET deleted_at = CURRENT_TIMESTAMP, updated_at = CURRENT_TIMESTAMP WHERE {key} = %s AND deleted_at IS NULL",
        (record_id,),
    )
    if cursor.rowcount == 1:
        current_user = g.get("user")
        audit_event("soft_delete", "system", resource, record_id)
        return True
    return False


SENSITIVE_AUDIT_KEYS = {"password", "password_hash", "token", "secret", "api_key", "bank_account", "account_number"}


def _audit_safe(value):
    if isinstance(value, dict):
        return {str(k): ("[REDACTED]" if str(k).lower() in SENSITIVE_AUDIT_KEYS else _audit_safe(v)) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_audit_safe(item) for item in value]
    if isinstance(value, bytes):
        return "[BINARY]"
    return value


def audit_event(action, module, entity_type, entity_id=None, *, result="success", reason=None, before=None, after=None, correlation_id=None, metadata=None):
    """Write one sanitized audit event using the caller's current transaction."""
    current_user = g.get("user")
    correlation_id = correlation_id or g.get("audit_correlation_id") or str(uuid.uuid4())
    meta_payload = dict(metadata) if isinstance(metadata, dict) else ({} if metadata is None else {"value": metadata})
    if current_user:
        meta_payload.setdefault("actor_name", current_user["full_name"])
        if "username" in current_user.keys() and current_user["username"]:
            meta_payload.setdefault("actor_username", current_user["username"])
    else:
        meta_payload.setdefault("actor_name", "Sistema/API")
    db = get_db()
    db.execute(
        """INSERT INTO audit_log
        (user_id, action, module, entity_type, entity_id, result, reason,
         before_json, after_json, correlation_id, metadata_json, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
        (
            current_user["id"] if current_user else None,
            action, module, entity_type, entity_id, result, reason,
            json.dumps(_audit_safe(before), ensure_ascii=False, default=str) if before is not None else None,
            json.dumps(_audit_safe(after), ensure_ascii=False, default=str) if after is not None else None,
            correlation_id,
            json.dumps(_audit_safe(meta_payload), ensure_ascii=False, default=str),
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    # Fuera de una transacción explícita, el evento debe persistir junto con
    # la operación individual que acaba de ejecutarse. Dentro de transaction()
    # queda pendiente del mismo COMMIT/ROLLBACK empresarial.
    if not g.get("transaction_depth"):
        db.commit()
    return correlation_id


def has_permission(permission_code):
    current_roles = {row["name"] for row in g.get("user_roles", [])}
    if "admin" in current_roles:
        return True
    db = get_db()
    current_user = g.get("user")
    if current_user:
        override = db.execute(
            """
            SELECT up.effect
            FROM user_permissions up
            JOIN permissions p ON p.id = up.permission_id
            WHERE up.user_id = %s AND p.code = %s
            LIMIT 1
            """,
            (current_user["id"], permission_code),
        ).fetchone()
        if override is not None:
            return override["effect"] == "allow"
    if not current_roles:
        return False
    placeholders = ", ".join("%s" for _ in current_roles)
    row = db.execute(
        f"""
        SELECT 1
        FROM role_permissions rp
        JOIN roles r ON r.id = rp.role_id
        JOIN permissions p ON p.id = rp.permission_id
        WHERE p.code = %s AND r.name IN ({placeholders})
        LIMIT 1
        """,
        [permission_code, *sorted(current_roles)],
    ).fetchone()
    return row is not None


def permission_required(permission_code):
    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            if not has_permission(permission_code):
                try:
                    audit_event(
                        "permission_denied",
                        "security",
                        "permissions",
                        result="rejected",
                        reason=f"Falta permiso granular: {permission_code}",
                        metadata={"permission": permission_code, "path": request.path, "method": request.method},
                    )
                except Exception:
                    pass
                abort(403)
            return view(*args, **kwargs)

        return wrapped_view

    return decorator


def has_any_permission(*permission_codes):
    return any(has_permission(code) for code in permission_codes)


def has_function(function_code):
    current_roles = {row["name"] for row in g.get("user_roles", [])}
    if "admin" in current_roles:
        return True
    db = get_db()
    current_user = g.get("user")
    if not current_user:
        return False
    emp_id = current_user["employee_id"] if "employee_id" in current_user.keys() else None
    if emp_id:
        row = db.execute(
            """
            SELECT 1
            FROM employee_functions ef
            JOIN job_functions jf ON jf.id = ef.function_id
            WHERE ef.employee_id = %s AND jf.code = %s AND jf.is_active = 1
            LIMIT 1
            """,
            (emp_id, function_code),
        ).fetchone()
        if row is not None:
            return True
    if not current_roles:
        return False
    placeholders = ", ".join("%s" for _ in current_roles)
    row = db.execute(
        f"""
        SELECT 1
        FROM role_functions rf
        JOIN roles r ON r.id = rf.role_id
        JOIN job_functions jf ON jf.id = rf.function_id
        WHERE jf.code = %s AND jf.is_active = 1 AND r.name IN ({placeholders})
        LIMIT 1
        """,
        [function_code, *sorted(current_roles)],
    ).fetchone()
    return row is not None


def access_required(roles=(), permissions=(), functions=()):
    """Permite acceso si el usuario es admin o cumple al menos un rol, permiso granular o función."""
    allowed_roles = set(roles) | {"admin"}

    def decorator(view):
        @wraps(view)
        def wrapped_view(*args, **kwargs):
            current_roles = {row["name"] for row in g.get("user_roles", [])}
            if current_roles.intersection(allowed_roles):
                return view(*args, **kwargs)
            if permissions and any(has_permission(code) for code in permissions):
                return view(*args, **kwargs)
            if functions and any(has_function(code) for code in functions):
                return view(*args, **kwargs)
            try:
                audit_event(
                    "authorization_rejected",
                    "security",
                    "authorization",
                    result="rejected",
                    reason="Sin rol, permiso granular ni función habilitante",
                    metadata={
                        "required_roles": sorted(allowed_roles),
                        "required_permissions": list(permissions),
                        "required_functions": list(functions),
                        "path": request.path,
                        "method": request.method,
                    },
                )
            except Exception:
                pass
            abort(403)

        return wrapped_view

    return decorator


def get_employee_functions(employee_id):
    """Devuelve las funciones efectivas de un colaborador (asignación individual + heredadas por cargo/rol)."""
    if not employee_id:
        return []
    db = get_db()
    rows = db.execute(
        """
        SELECT f.id, f.code, f.area, f.name, f.description,
               MAX(CASE WHEN uf.employee_id IS NOT NULL THEN 1 ELSE 0 END) AS is_individual
        FROM job_functions f
        LEFT JOIN employee_functions uf
               ON uf.function_id = f.id AND uf.employee_id = %s
        LEFT JOIN users u
               ON u.employee_id = %s AND u.is_active = 1
        LEFT JOIN user_roles ur
               ON ur.user_id = u.id
        LEFT JOIN role_functions rf
               ON rf.function_id = f.id AND rf.role_id = ur.role_id
        WHERE f.is_active = 1
          AND (uf.employee_id IS NOT NULL OR rf.role_id IS NOT NULL)
        GROUP BY f.id, f.code, f.area, f.name, f.description
        ORDER BY f.area, f.name
        """,
        (employee_id, employee_id),
    ).fetchall()
    return [dict(r) for r in rows]
