import json
import os

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for
from werkzeug.security import generate_password_hash

from .db import IntegrityError, execute, fetch_all, fetch_one, transaction
from .utils import MIN_PASSWORD_LENGTH, access_required, audit_event, login_required, roles_required

bp = Blueprint("admin", __name__, url_prefix="/admin")


@bp.get("")
@login_required
@roles_required("admin")
def console():
    stats = {
        "active_users": fetch_one("SELECT COUNT(*) AS total FROM users WHERE is_active=1")["total"],
        "inactive_users": fetch_one("SELECT COUNT(*) AS total FROM users WHERE is_active=0")["total"],
        "roles": fetch_one("SELECT COUNT(*) AS total FROM roles")["total"],
        "audit_events": fetch_one("SELECT COUNT(*) AS total FROM audit_log")["total"],
        "pending_passwords": fetch_one("SELECT COUNT(*) AS total FROM users WHERE is_active=1 AND must_change_password=1")["total"],
        "active_sessions": fetch_one("SELECT COUNT(*) AS total FROM users WHERE is_active=1 AND last_login_at IS NOT NULL")["total"],
    }
    recent_events = fetch_all(
        """SELECT a.created_at, a.action, a.module, a.result, u.full_name AS actor_name
           FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
           ORDER BY a.created_at DESC LIMIT 8"""
    )
    return render_template("admin/console.html", stats=stats, recent_events=recent_events)


@bp.get("/auditoria")
@login_required
@access_required(roles=("admin", "gerencia"), permissions=("audit.view",))
def audit_list():
    result_filter = request.args.get("resultado", "").strip()
    where_sql = "WHERE a.result = %s" if result_filter in {"success", "failure", "rejected"} else ""
    args = (result_filter,) if where_sql else ()
    events = fetch_all(
        f"""
        SELECT a.id, a.created_at, a.action, a.module, a.entity_type, a.entity_id,
               a.result, a.reason, a.correlation_id, a.metadata_json,
               u.full_name AS actor_name, u.username AS actor_username
        FROM audit_log a LEFT JOIN users u ON u.id=a.user_id
        {where_sql}
        ORDER BY a.created_at DESC, a.id DESC LIMIT 250
        """,
        args,
    )
    return render_template("admin/audit.html", events=events, result_filter=result_filter)


@bp.route("/permisos", methods=("GET", "POST"))
@login_required
@roles_required("admin")
def permissions_matrix():
    roles = fetch_all("SELECT id, name, description FROM roles ORDER BY name")
    permissions = fetch_all("SELECT id, code, module, description FROM permissions ORDER BY module, code")
    if request.method == "POST":
        with transaction():
            for role in roles:
                if role["name"] == "admin":
                    continue
                selected_ids = [int(pid) for pid in request.form.getlist(f"perm_{role['id']}") if pid.isdigit()]
                execute("DELETE FROM role_permissions WHERE role_id = %s", (role["id"],))
                for pid in selected_ids:
                    execute(
                        "INSERT INTO role_permissions (role_id, permission_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (role["id"], pid),
                    )
            audit_event("update_permissions_matrix", "security", "role_permissions", metadata={"roles_updated": len(roles)})
        flash("Matriz de permisos granulares actualizada.", "success")
        return redirect(url_for("admin.permissions_matrix"))
    assigned = {(row["role_id"], row["permission_id"]) for row in fetch_all("SELECT role_id, permission_id FROM role_permissions")}
    active_users = fetch_all(
        """
        SELECT u.id, u.full_name, u.username, e.position,
               (SELECT COUNT(*) FROM user_permissions up WHERE up.user_id = u.id) AS override_count
        FROM users u
        LEFT JOIN employees e ON e.id = u.employee_id
        WHERE u.is_active = 1
        ORDER BY u.full_name
        """
    )
    selected_user_id_raw = (request.args.get("user_id") or "").strip()
    selected_user = None
    if selected_user_id_raw.isdigit():
        selected_user = fetch_one("SELECT id, full_name, username FROM users WHERE id = %s AND is_active = 1", (int(selected_user_id_raw),))
    elif active_users:
        selected_user = active_users[0]

    user_overrides = {}
    selected_user_role_perms = set()
    if selected_user:
        user_overrides = {
            row["permission_id"]: row["effect"]
            for row in fetch_all("SELECT permission_id, effect FROM user_permissions WHERE user_id = %s", (selected_user["id"],))
        }
        selected_user_role_perms = {
            row["permission_id"]
            for row in fetch_all(
                """
                SELECT DISTINCT rp.permission_id
                FROM user_roles ur
                JOIN role_permissions rp ON rp.role_id = ur.role_id
                WHERE ur.user_id = %s
                """,
                (selected_user["id"],),
            )
        }
    active_tab = "individual" if (request.args.get("tab") == "individual" or selected_user_id_raw.isdigit()) else "roles"
    return render_template(
        "admin/permissions.html",
        roles=roles,
        permissions=permissions,
        assigned=assigned,
        active_users=active_users,
        selected_user=selected_user,
        user_overrides=user_overrides,
        selected_user_role_perms=selected_user_role_perms,
        active_tab=active_tab,
    )


@bp.post("/permisos/usuario/<int:user_id>")
@login_required
@roles_required("admin")
def user_permissions_update(user_id):
    user = fetch_one("SELECT id, full_name FROM users WHERE id = %s AND is_active = 1", (user_id,))
    if user is None:
        return render_template("error.html", code=404, message="Usuario no encontrado."), 404
    permissions = fetch_all("SELECT id, code FROM permissions")
    before = {
        row["permission_id"]: row["effect"]
        for row in fetch_all("SELECT permission_id, effect FROM user_permissions WHERE user_id = %s", (user_id,))
    }
    after = {}
    with transaction():
        execute("DELETE FROM user_permissions WHERE user_id = %s", (user_id,))
        for perm in permissions:
            val = (request.form.get(f"uperm_{perm['id']}") or "inherit").strip()
            if val in {"allow", "deny"}:
                execute(
                    "INSERT INTO user_permissions (user_id, permission_id, effect, updated_by, updated_at) VALUES (%s, %s, %s, %s, CURRENT_TIMESTAMP)",
                    (user_id, perm["id"], val, g.user["id"]),
                )
                after[perm["id"]] = val
        audit_event(
            "update_user_permissions",
            "security",
            "user_permissions",
            user_id,
            before=before,
            after=after,
            metadata={"target_user": user["full_name"]},
        )
    flash(f"Permisos individuales de {user['full_name']} actualizados.", "success")
    return redirect(url_for("admin.permissions_matrix", user_id=user_id, tab="individual"))


@bp.route("/funciones", methods=("GET", "POST"))
@login_required
@roles_required("admin")
def functions_matrix():
    roles = fetch_all("SELECT id, name, description FROM roles ORDER BY id")
    functions = fetch_all("SELECT * FROM job_functions WHERE is_active = 1 ORDER BY area, name")
    if request.method == "POST":
        with transaction():
            execute("DELETE FROM role_functions")
            for role in roles:
                for func_id in request.form.getlist(f"func_{role['id']}"):
                    execute(
                        "INSERT INTO role_functions (role_id, function_id) VALUES (%s, %s) ON CONFLICT DO NOTHING",
                        (role["id"], func_id),
                    )
            audit_event("update_role_functions", "hr", "role_functions", metadata={"role_count": len(roles), "function_count": len(functions)})
        flash("Matriz de funciones por cargo actualizada.", "success")
        return redirect(url_for("admin.functions_matrix"))

    assigned_role_functions = {
        (row["role_id"], row["function_id"])
        for row in fetch_all("SELECT role_id, function_id FROM role_functions")
    }
    employees = fetch_all(
        """
        SELECT e.id, e.identification_number, e.first_name || ' ' || e.last_name AS name, e.position,
               (SELECT COUNT(*) FROM employee_functions ef WHERE ef.employee_id = e.id) AS fn_count
        FROM employees e
        WHERE e.deleted_at IS NULL AND e.status <> 'inactive'
        ORDER BY name
        """
    )
    selected_emp_raw = (request.args.get("employee_id") or "").strip()
    selected_employee = None
    if selected_emp_raw.isdigit():
        selected_employee = fetch_one(
            "SELECT id, identification_number, first_name || ' ' || last_name AS name, position FROM employees WHERE id = %s AND deleted_at IS NULL",
            (int(selected_emp_raw),),
        )
    elif employees:
        selected_employee = employees[0]

    assigned_emp_functions = set()
    if selected_employee:
        assigned_emp_functions = {
            row["function_id"]
            for row in fetch_all("SELECT function_id FROM employee_functions WHERE employee_id = %s", (selected_employee["id"],))
        }
    active_tab = "individual" if (request.args.get("tab") == "individual" or selected_emp_raw.isdigit()) else "roles"
    return render_template(
        "admin/functions.html",
        roles=roles,
        functions=functions,
        assigned_role_functions=assigned_role_functions,
        employees=employees,
        selected_employee=selected_employee,
        assigned_emp_functions=assigned_emp_functions,
        active_tab=active_tab,
    )


@bp.post("/funciones/nueva")
@login_required
@roles_required("admin")
def function_create():
    import re
    area = (request.form.get("area") or "Operación").strip()
    name = (request.form.get("name") or "").strip()
    description = (request.form.get("description") or "").strip() or None
    if not name:
        flash("El nombre de la función es obligatorio.", "danger")
        return redirect(url_for("admin.functions_matrix"))
    slug = re.sub(r"[^a-z0-9]+", "_", f"{area}_{name}".lower()).strip("_")[:48]
    try:
        fid = execute(
            "INSERT INTO job_functions (code, area, name, description) VALUES (%s, %s, %s, %s) RETURNING id",
            (slug, area, name, description),
        ).lastrowid
        audit_event("create", "hr", "job_functions", fid, after={"code": slug, "area": area, "name": name})
        flash(f"Función '{name}' agregada al catálogo.", "success")
    except IntegrityError:
        flash("Ya existe una función con un nombre/código similar.", "danger")
    return redirect(url_for("admin.functions_matrix"))


@bp.post("/funciones/colaborador/<int:employee_id>")
@login_required
@roles_required("admin")
def employee_functions_update(employee_id):
    emp = fetch_one("SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE id = %s AND deleted_at IS NULL", (employee_id,))
    if emp is None:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    selected_ids = [int(x) for x in request.form.getlist("function_ids") if str(x).isdigit()]
    with transaction():
        execute("DELETE FROM employee_functions WHERE employee_id = %s", (employee_id,))
        for fid in selected_ids:
            execute(
                "INSERT INTO employee_functions (employee_id, function_id, assigned_by, assigned_at) VALUES (%s, %s, %s, CURRENT_TIMESTAMP) ON CONFLICT DO NOTHING",
                (employee_id, fid, g.user["id"]),
            )
        audit_event(
            "update_employee_functions",
            "hr",
            "employee_functions",
            employee_id,
            after={"function_ids": selected_ids, "employee_name": emp["name"]},
        )
    flash(f"Funciones asignadas a {emp['name']} actualizadas ({len(selected_ids)} activas).", "success")
    return redirect(url_for("admin.functions_matrix", employee_id=employee_id, tab="individual"))


def _admin_role_id():
    role = fetch_one("SELECT id FROM roles WHERE name='admin'")
    return str(role["id"]) if role else None


def _is_last_active_admin(user_id):
    row = fetch_one(
        """
        SELECT COUNT(*) AS total
        FROM users u
        JOIN user_roles ur ON ur.user_id=u.id
        JOIN roles r ON r.id=ur.role_id
        WHERE u.is_active=1 AND r.name='admin'
        """
    )
    current = fetch_one(
        """
        SELECT 1
        FROM users u
        JOIN user_roles ur ON ur.user_id=u.id
        JOIN roles r ON r.id=ur.role_id
        WHERE u.id=%s AND u.is_active=1 AND r.name='admin'
        """,
        (user_id,),
    )
    return bool(current and row and row["total"] <= 1)


@bp.get("/usuarios")
@login_required
@roles_required("admin")
def users_list():
    search = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip()
    clauses = ["1=1"]
    args = []
    if status == "active":
        clauses.append("u.is_active = 1")
    elif status == "inactive":
        clauses.append("u.is_active = 0")
    if search:
        pattern = f"%{search}%"
        clauses.append(
            """(u.full_name ILIKE %s OR COALESCE(u.username, '') ILIKE %s OR COALESCE(u.email, '') ILIKE %s
                OR EXISTS (
                    SELECT 1 FROM user_roles ur2 JOIN roles r2 ON r2.id = ur2.role_id
                    WHERE ur2.user_id = u.id AND r2.name ILIKE %s
                ))"""
        )
        args.extend([pattern, pattern, pattern, pattern])
    user_rows = fetch_all(
        f"""
        SELECT u.id, u.username, u.email, u.full_name, u.is_active, u.last_login_at,
               u.failed_login_attempts, u.locked_until
        FROM users u
        WHERE {' AND '.join(clauses)}
        ORDER BY u.full_name
        """,
        args,
    )
    role_rows = fetch_all(
        """
        SELECT ur.user_id, r.name
        FROM user_roles ur JOIN roles r ON r.id = ur.role_id
        ORDER BY r.name
        """
    )
    roles_by_user = {}
    for role_row in role_rows:
        roles_by_user.setdefault(role_row["user_id"], []).append(role_row["name"])
    users = []
    for row in user_rows:
        item = dict(row)
        item["role_names"] = ", ".join(roles_by_user.get(item["id"], []))
        users.append(item)
    roles = fetch_all("SELECT id, name, description FROM roles ORDER BY name")
    return render_template("admin/users.html", users=users, roles=roles)


@bp.route("/usuarios/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin")
def user_create():
    roles = fetch_all("SELECT id, name, description FROM roles ORDER BY name")
    employees = fetch_all(
        """
        SELECT e.id, e.identification_number, e.first_name || ' ' || e.last_name AS name
        FROM employees e
        LEFT JOIN users u ON u.employee_id=e.id AND u.is_active=1
        WHERE e.status='active' AND e.deleted_at IS NULL AND u.id IS NULL
        ORDER BY e.last_name, e.first_name
        """
    )
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower() or None
        employee_id = request.form.get("employee_id") or None
        username = request.form.get("username", "").strip()
        full_name = request.form.get("full_name", "").strip()
        password = request.form.get("password", "")
        selected_roles = request.form.getlist("role_ids")
        employee = fetch_one("SELECT id, identification_number, first_name || ' ' || last_name AS name FROM employees WHERE id=%s AND status='active' AND deleted_at IS NULL", (employee_id,)) if employee_id else None
        if employee:
            username = employee["identification_number"]
            full_name = full_name or employee["name"]
        elif not username and email:
            # Las cuentas vinculadas a colaboradores usan documento; las cuentas
            # técnicas sin colaborador pueden conservar el correo como acceso.
            username = email
        if not username or not full_name or len(password) < 12:
            flash("Selecciona un colaborador o indica un usuario, nombre y una contraseña de mínimo 12 caracteres.", "danger")
        elif not selected_roles:
            flash("Selecciona al menos un rol.", "danger")
        else:
            try:
                with transaction():
                    user_id = execute(
                        "INSERT INTO users (employee_id, username, email, password_hash, full_name, must_change_password) VALUES (%s, %s, %s, %s, %s, 1) RETURNING id",
                        (employee["id"] if employee else None, username, email, generate_password_hash(password), full_name),
                    ).lastrowid
                    for role_id in selected_roles:
                        execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
                    audit_event("create", "users", "users", user_id, after={"full_name": full_name, "employee_id": employee_id, "roles": selected_roles})
                flash("Usuario creado correctamente.", "success")
                return redirect(url_for("admin.users_list"))
            except IntegrityError:
                flash("El usuario, correo o colaborador ya tiene una cuenta, o alguno de los roles no es válido.", "danger")
    return render_template("admin/user_form.html", roles=roles, employees=employees)


@bp.post("/usuarios/<int:user_id>/roles")
@login_required
@roles_required("admin")
def user_roles_update(user_id):
    if not fetch_one("SELECT id FROM users WHERE id=%s", (user_id,)):
        return render_template("error.html", code=404, message="Usuario no encontrado."), 404
    selected_roles = request.form.getlist("role_ids")
    if not selected_roles:
        flash("Cada usuario debe conservar al menos un rol.", "danger")
        return redirect(url_for("admin.users_list"))
    admin_role_id = _admin_role_id()
    if admin_role_id and admin_role_id not in selected_roles and _is_last_active_admin(user_id):
        flash("Debe existir al menos un administrador activo.", "warning")
        return redirect(url_for("admin.users_list"))
    before = [row["name"] for row in fetch_all("SELECT r.name FROM roles r JOIN user_roles ur ON ur.role_id=r.id WHERE ur.user_id=%s ORDER BY r.name", (user_id,))]
    with transaction():
        execute("DELETE FROM user_roles WHERE user_id=%s", (user_id,))
        for role_id in selected_roles:
            execute("INSERT INTO user_roles (user_id, role_id) VALUES (%s, %s)", (user_id, role_id))
        after = [row["name"] for row in fetch_all("SELECT r.name FROM roles r JOIN user_roles ur ON ur.role_id=r.id WHERE ur.user_id=%s ORDER BY r.name", (user_id,))]
        audit_event("update_roles", "users", "users", user_id, before={"roles": before}, after={"roles": after})
    flash("Roles actualizados.", "success")
    return redirect(url_for("admin.users_list"))


@bp.post("/usuarios/<int:user_id>/eliminar")
@login_required
@roles_required("admin")
def user_delete(user_id):
    if user_id == g.user["id"]:
        flash("No puedes eliminar tu propia cuenta.", "warning")
        return redirect(url_for("admin.users_list"))
    user = fetch_one("SELECT is_active FROM users WHERE id=%s", (user_id,))
    if user is None:
        return render_template("error.html", code=404, message="Usuario no encontrado."), 404
    if user["is_active"] and _is_last_active_admin(user_id):
        flash("Debe existir al menos un administrador activo.", "warning")
    else:
        execute("UPDATE users SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (user_id,))
        audit_event("deactivate", "users", "users", user_id, after={"is_active": 0})
        flash("Perfil eliminado de los accesos activos. El historial se conservó.", "success")
    return redirect(url_for("admin.users_list"))


@bp.route("/usuarios/<int:user_id>/restablecer-password", methods=("GET", "POST"))
@login_required
@roles_required("admin")
def user_password_reset(user_id):
    user = fetch_one("SELECT id, full_name, username FROM users WHERE id=%s AND is_active=1", (user_id,))
    if request.method == "GET":
        if user is None:
            return render_template("error.html", code=404, message="Usuario no encontrado."), 404
        return render_template("admin/password_reset.html", user=user)
    password = request.form.get("new_password", "")
    if user is None:
        return render_template("error.html", code=404, message="Usuario no encontrado."), 404
    if len(password) < MIN_PASSWORD_LENGTH:
        flash(f"La nueva contraseña debe tener al menos {MIN_PASSWORD_LENGTH} caracteres.", "danger")
    else:
        execute("UPDATE users SET password_hash=%s, must_change_password=1, failed_login_attempts=0, locked_until=NULL, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (generate_password_hash(password), user_id))
        audit_event("reset_password", "users", "users", user_id, metadata={"must_change_password": True})
        flash("Contraseña restablecida por un administrador.", "success")
    return redirect(url_for("admin.users_list"))


@bp.post("/usuarios/<int:user_id>/estado")
@login_required
@roles_required("admin")
def user_status_update(user_id):
    if user_id == g.user["id"]:
        flash("No puedes desactivar tu propia cuenta.", "warning")
    else:
        user = fetch_one("SELECT is_active FROM users WHERE id=%s", (user_id,))
        if user is None:
            return render_template("error.html", code=404, message="Usuario no encontrado."), 404
        if user["is_active"] and _is_last_active_admin(user_id):
            flash("Debe existir al menos un administrador activo.", "warning")
            return redirect(url_for("admin.users_list"))
        new_status = 0 if user["is_active"] else 1
        execute("UPDATE users SET is_active=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (new_status, user_id))
        audit_event("change_status", "users", "users", user_id, before={"is_active": user["is_active"]}, after={"is_active": new_status})
        flash("Estado del usuario actualizado.", "success")
    return redirect(url_for("admin.users_list"))


@bp.get("/integraciones")
@login_required
@roles_required("admin", "gerencia")
def integrations_panel():
    providers = {
        "smtp": bool(os.getenv("SMTP_HOST", "").strip()),
        "sms": bool(
            os.getenv("TWILIO_ACCOUNT_SID", "").strip()
            and os.getenv("TWILIO_AUTH_TOKEN", "").strip()
            and os.getenv("TWILIO_FROM_SMS", "").strip()
        ),
        "webhook_hmac": bool((current_app.config.get("ERP_WEBHOOK_SECRET") or os.getenv("ERP_WEBHOOK_SECRET", "")).strip()),
    }
    raw_webhooks = fetch_all(
        "SELECT id, name, target_url, event_types, is_active, created_at FROM api_webhooks ORDER BY id DESC"
    )
    webhooks = []
    for row in raw_webhooks:
        item = dict(row)
        try:
            item["event_types"] = json.loads(item["event_types"] or "[]")
        except Exception:
            item["event_types"] = []
        webhooks.append(item)
    recent_messages = fetch_all(
        """
        SELECT m.id, m.channel, m.recipient, m.subject, m.provider, m.status, m.created_at,
               u.full_name AS actor_name
        FROM api_outbound_messages m
        LEFT JOIN users u ON u.id = m.created_by
        ORDER BY m.id DESC LIMIT 20
        """
    )
    active_employees = fetch_all(
        """
        SELECT id, identification_number, first_name, last_name, position, email, phone
        FROM employees
        WHERE status = 'active' AND deleted_at IS NULL
        ORDER BY last_name, first_name
        """
    )
    projects = fetch_all(
        """
        SELECT id, code, name
        FROM projects
        WHERE deleted_at IS NULL AND status IN ('planning', 'active')
        ORDER BY code
        """
    )
    crews = fetch_all(
        """
        SELECT c.id, c.name, COALESCE(p.code, '') AS project_code
        FROM crews c
        LEFT JOIN projects p ON p.id = c.project_id
        WHERE c.deleted_at IS NULL AND c.status = 'active'
        ORDER BY c.name
        """
    )
    with_email = sum(1 for e in active_employees if (e["email"] or "").strip() and "@" in (e["email"] or ""))
    with_phone = sum(1 for e in active_employees if len("".join(ch for ch in (e["phone"] or "") if ch.isdigit())) >= 7)
    stats = {
        "active_employees": len(active_employees),
        "with_email": with_email,
        "with_phone": with_phone,
    }
    return render_template(
        "admin/integrations.html",
        providers=providers,
        webhooks=webhooks,
        recent_messages=recent_messages,
        active_employees=active_employees,
        projects=projects,
        crews=crews,
        stats=stats,
    )
