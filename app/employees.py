import csv
from io import StringIO
import re
from pathlib import Path
import uuid

from flask import Blueprint, Response, current_app, flash, g, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

from .db import IntegrityError, execute, fetch_all, fetch_one, transaction
from .utils import access_required, audit_event, csv_safe_row, delete_confirmation, has_permission, login_required, roles_required, soft_delete_entity

bp = Blueprint("employees", __name__, url_prefix="/rrhh")


MANAGER_ROLES = {"admin", "gerencia", "rrhh", "asistente_administrativa"}
DELETE_ROLES = {"admin", "gerencia"}
SALARY_VIEW_ROLES = {"admin", "gerencia", "rrhh", "asistente_administrativa", "contabilidad"}
CREW_VIEW_ROLES = {"admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "asistente_administrativa", "rrhh", "conductor"}
CREW_MANAGE_ROLES = {"admin", "gerencia", "coordinador_operativo"}
VIEW_ALL_ROLES = MANAGER_ROLES | {"coordinador_operativo", "sst", "supervisor_sst", "contabilidad"}


def _user_role_set():
    return {row["name"] for row in g.get("user_roles", [])}


def can_manage_people():
    return bool(_user_role_set() & MANAGER_ROLES)


def can_delete_people():
    return bool(_user_role_set() & DELETE_ROLES) or has_permission("entities.delete")


def can_view_salary():
    return bool(_user_role_set() & SALARY_VIEW_ROLES)


def can_view_crews():
    return bool(_user_role_set() & CREW_VIEW_ROLES)


def can_manage_crews():
    return bool(_user_role_set() & CREW_MANAGE_ROLES)


def can_view_all_people():
    return bool(_user_role_set() & VIEW_ALL_ROLES)


def current_employee():
    username = (g.user["username"] or "").strip() if g.get("user") else ""
    return fetch_one("SELECT * FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (username,)) if username else None


def reference_id(catalog, value):
    if not value:
        return None
    row = fetch_one("SELECT id FROM reference_items WHERE catalog_code=%s AND (code=%s OR name=%s) AND is_active=1", (catalog, value.strip(), value.strip()))
    return row["id"] if row else None


@bp.get("/empleados")
@login_required
def employee_list():
    from .hr import _sync_expired_vacations
    from .utils import has_permission
    _sync_expired_vacations()
    if not can_view_all_people():
        return redirect(url_for("employees.my_profile"))
    search = request.args.get("q", "").strip()
    query = """
        SELECT e.*, COALESCE(eps_ref.name, e.eps) AS eps_display,
               COALESCE(arl_ref.name, e.arl) AS arl_display,
               COALESCE(pension_ref.name, e.pension_fund) AS pension_display
        FROM employees e
        LEFT JOIN reference_items eps_ref ON eps_ref.id=e.eps_reference_id
        LEFT JOIN reference_items arl_ref ON arl_ref.id=e.arl_reference_id
        LEFT JOIN reference_items pension_ref ON pension_ref.id=e.pension_fund_reference_id
        WHERE e.deleted_at IS NULL
    """
    args = []
    if search:
        like = f"%{search}%"
        query += " AND (e.identification_number ILIKE %s OR e.first_name ILIKE %s OR e.last_name ILIKE %s)"
        args = [like, like, like]
    query += " ORDER BY e.first_name, e.last_name"
    employees = fetch_all(query, args)

    pending_status_changes = [
        dict(r)
        for r in fetch_all(
            """
            SELECT cn.id, 'cutoff' AS origin, cn.novelty_type, cn.start_date, cn.end_date, cn.quantity,
                   cn.notes, cn.support_document_name, cn.support_stored_name,
                   e.id AS employee_id, e.identification_number,
                   e.first_name || ' ' || e.last_name AS employee_name, e.status AS current_status
            FROM hr_cutoff_novelties cn
            JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
            WHERE cn.novelty_type IN ('vacaciones', 'incapacidad', 'suspension', 'renuncia', 'reintegro')
              AND cn.status = 'pending'
            ORDER BY cn.created_at DESC, cn.id DESC LIMIT 40
            """
        )
    ] + [
        dict(r)
        for r in fetch_all(
            """
            SELECT ar.id, 'attendance' AS origin, 'incapacidad' AS novelty_type,
                   ar.attendance_date AS start_date, ar.attendance_date AS end_date, 1.0 AS quantity,
                   ar.notes, ar.support_document_name, ar.support_stored_name,
                   e.id AS employee_id, e.identification_number,
                   e.first_name || ' ' || e.last_name AS employee_name, e.status AS current_status
            FROM attendance_records ar
            JOIN employees e ON e.id = ar.employee_id AND e.deleted_at IS NULL
            WHERE ar.status = 'incapacity' AND ar.validation_status = 'pending'
            ORDER BY ar.attendance_date DESC LIMIT 20
            """
        )
    ]

    return render_template(
        "employees/list.html",
        employees=employees,
        pending_status_changes=pending_status_changes,
        today_iso=date.today().isoformat() if "date" in globals() else __import__("datetime").date.today().isoformat(),
        search=search,
        mode="employees",
        can_manage=can_manage_people(),
        can_delete=can_delete_people(),
        can_manage_crews=can_manage_crews(),
        can_view_all=can_view_all_people(),
        can_view_crews=can_view_crews(),
        can_request_status=bool(_user_role_set() & {"admin", "gerencia", "rrhh", "asistente_administrativa", "coordinador_operativo", "sst", "supervisor_sst"}),
        can_validate_vacation=has_permission("hr.validate_vacations"),
        can_validate_suspension=has_permission("hr.validate_suspensions"),
        can_validate_resignation=has_permission("hr.validate_resignations"),
        can_validate_incapacity=has_permission("sst.validate_incapacities"),
    )


@bp.post("/empleados/<int:employee_id>/estado")
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa", "coordinador_operativo", "sst", "supervisor_sst")
def employee_status_update(employee_id):
    from datetime import date
    import uuid

    status_to_novelty = {
        "vacation": ("vacaciones", "En vacaciones", "días"),
        "incapacitated": ("incapacidad", "Incapacitado", "días"),
        "suspended": ("suspension", "Suspendido", "días"),
        "inactive": ("renuncia", "Inactivo / Retiro", "registro"),
        "active": ("reintegro", "Activo / Reintegro", "registro"),
    }
    new_status = (request.form.get("status") or "").strip().lower()
    employee = fetch_one("SELECT id, first_name, last_name, status FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if employee is None:
        flash("Colaborador no encontrado.", "danger")
        return redirect(url_for("employees.employee_list"))
    if new_status not in status_to_novelty:
        flash("Estado laboral no válido.", "danger")
        return redirect(url_for("employees.employee_list"))
    if new_status == employee["status"]:
        flash("El colaborador ya se encuentra en ese estatus.", "info")
        return redirect(url_for("employees.employee_list"))

    file_obj = request.files.get("support_file")
    has_file = bool(file_obj and file_obj.filename)
    if new_status != "active" and not has_file:
        flash("Todo cambio de estatus debe ir acompañado de su documento soporte (PDF o imagen) y pasar por validación.", "warning")
        return redirect(url_for("employees.employee_list"))

    original_name = None
    stored_name = None
    if has_file:
        original_name = secure_filename(file_obj.filename)
        ext = Path(original_name).suffix.lower()
        if ext not in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
            flash("El documento soporte debe estar en formato PDF, PNG o JPG.", "danger")
            return redirect(url_for("employees.employee_list"))

    novelty_type, status_label, unit = status_to_novelty[new_status]
    start_date = (request.form.get("start_date") or "").strip() or date.today().isoformat()
    end_date = (request.form.get("end_date") or "").strip() or start_date
    if end_date < start_date:
        end_date = start_date
    try:
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        qty = float((d2 - d1).days + 1) if unit == "días" else 1.0
    except ValueError:
        flash("Verifica las fechas indicadas para el cambio de estatus.", "danger")
        return redirect(url_for("employees.employee_list"))

    if has_file:
        folder = Path(current_app.instance_path) / "support_documents"
        folder.mkdir(parents=True, exist_ok=True)
        stored_name = f"status_{employee_id}_{uuid.uuid4().hex[:10]}{ext}"
        file_obj.save(folder / stored_name)
    notes = (request.form.get("notes") or "").strip() or f"Solicitud de cambio a '{status_label}' desde directorio de personal"

    nov_id = execute(
        """
        INSERT INTO hr_cutoff_novelties
            (employee_id, novelty_type, start_date, end_date, quantity, unit, amount,
             status, notes, support_document_name, support_stored_name, created_by_user_id)
        VALUES (%s, %s, %s, %s, %s, %s, 0, 'pending', %s, %s, %s, %s)
        RETURNING id
        """,
        (employee_id, novelty_type, start_date, end_date, qty, unit, notes, original_name, stored_name, g.user["id"]),
    ).lastrowid
    audit_event(
        "request_status_change",
        "rrhh",
        "hr_cutoff_novelties",
        nov_id,
        before={"employee_status": employee["status"]},
        after={"requested_status": new_status, "novelty_type": novelty_type, "support_file": original_name},
    )
    flash(
        f"Solicitud de cambio a '{status_label}' registrada"
        + (f" con soporte '{original_name}'." if original_name else ".")
        + " Pendiente de validación.",
        "success",
    )
    return redirect(url_for("employees.employee_list"))


@bp.route("/empleados/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def employee_create():
    if request.method == "POST":
        data = request.form
        required = [data.get("identification_number", "").strip(), data.get("first_name", "").strip(), data.get("last_name", "").strip()]
        if not all(required):
            flash("Identificación, nombres y apellidos son obligatorios.", "danger")
        else:
            try:
                created_employee_id = execute(
                    """
                    INSERT INTO employees
                    (identification_number, first_name, last_name, email, phone, position,
                     hire_date, salary_type, pay_frequency, base_salary, eps, pension_fund, arl, document_type, blood_type,
                     eps_reference_id, pension_fund_reference_id, arl_reference_id, bank_name, bank_account,
                     bank_reference_id, emergency_contact_name, emergency_contact_phone, emergency_contact_relationship,
                     education_level, marital_status, sex, status, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        data["identification_number"].strip(), data["first_name"].strip(), data["last_name"].strip(),
                        data.get("email", "").strip() or None, data.get("phone", "").strip() or None,
                        data.get("position", "").strip() or None, data.get("hire_date") or None,
                        data.get("salary_type") or None, data.get("pay_frequency") or "biweekly", data.get("base_salary") or 0,
                        data.get("eps", "").strip() or None, data.get("pension_fund", "").strip() or None,
                        data.get("arl", "").strip() or None, data.get("document_type", "").strip() or None,
                        data.get("blood_type", "").strip() or None, reference_id("eps", data.get("eps", "")),
                        reference_id("pension_fund", data.get("pension_fund", "")), reference_id("arl", data.get("arl", "")),
                        data.get("bank_name", "").strip() or None, data.get("bank_account", "").strip() or None,
                        reference_id("bank", data.get("bank_name", "")), data.get("emergency_contact_name", "").strip() or None,
                        data.get("emergency_contact_phone", "").strip() or None, data.get("emergency_contact_relationship", "").strip() or None,
                        data.get("education_level", "").strip() or None, data.get("marital_status", "").strip() or None,
                        data.get("sex") if data.get("sex") in {"M", "F"} else None,
                        data.get("status", "active"),
                        data.get("notes", "").strip() or None,
                    ),
                ).lastrowid
                # Vincula automáticamente una cuenta existente cuyo usuario sea
                # el documento del nuevo colaborador.
                execute("UPDATE users SET employee_id=%s WHERE username=%s AND employee_id IS NULL", (created_employee_id, data["identification_number"].strip()))
                audit_event("create", "rrhh", "employees", created_employee_id, after={"identification_number": data.get("identification_number"), "position": data.get("position"), "status": data.get("status", "active")})
                flash("Empleado creado correctamente.", "success")
                return redirect(url_for("employees.employee_list"))
            except IntegrityError:
                flash("La identificación ya existe o los datos no son válidos.", "danger")
    return render_template("employees/form.html", employee=None, mode="employee")


@bp.route("/empleados/<int:employee_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def employee_edit(employee_id):
    employee = fetch_one("SELECT * FROM employees WHERE id = %s AND deleted_at IS NULL", (employee_id,))
    if employee is None:
        return render_template("error.html", code=404, message="Empleado no encontrado."), 404
    if request.method == "POST":
        data = request.form
        requested_status = (data.get("status") or employee["status"]).strip()
        preserved_status = employee["status"]
        try:
            with transaction():
                execute(
                    """
                UPDATE employees SET identification_number=%s, first_name=%s, last_name=%s, email=%s, phone=%s,
                    position=%s, hire_date=%s, contract_end_date=%s, salary_type=%s, pay_frequency=%s, base_salary=%s, eps=%s, pension_fund=%s, arl=%s,
                    document_type=%s, blood_type=%s, eps_reference_id=%s, pension_fund_reference_id=%s, arl_reference_id=%s,
                    bank_name=%s, bank_account=%s, bank_reference_id=%s, emergency_contact_name=%s, emergency_contact_phone=%s,
                    emergency_contact_relationship=%s, education_level=%s, marital_status=%s, sex=%s, status=%s, notes=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id = %s AND deleted_at IS NULL
                    """,
                    (
                    data["identification_number"].strip(), data["first_name"].strip(), data["last_name"].strip(),
                    data.get("email", "").strip() or None, data.get("phone", "").strip() or None,
                    data.get("position", "").strip() or None, data.get("hire_date") or None,
                    data.get("contract_end_date") or None, data.get("salary_type") or None,
                    data.get("pay_frequency") or "biweekly", data.get("base_salary") or 0, data.get("eps", "").strip() or None,
                    data.get("pension_fund", "").strip() or None, data.get("arl", "").strip() or None,
                    data.get("document_type", "").strip() or None, data.get("blood_type", "").strip() or None,
                    reference_id("eps", data.get("eps", "")), reference_id("pension_fund", data.get("pension_fund", "")),
                    reference_id("arl", data.get("arl", "")), data.get("bank_name", "").strip() or None,
                    data.get("bank_account", "").strip() or None, reference_id("bank", data.get("bank_name", "")),
                    data.get("emergency_contact_name", "").strip() or None, data.get("emergency_contact_phone", "").strip() or None,
                    data.get("emergency_contact_relationship", "").strip() or None, data.get("education_level", "").strip() or None,
                    data.get("marital_status", "").strip() or None,
                    data.get("sex") if data.get("sex") in {"M", "F"} else None,
                    preserved_status,
                    data.get("notes", "").strip() or None, employee_id,
                    ),
                )
                audit_event("update", "rrhh", "employees", employee_id, after={"position": data.get("position"), "status": preserved_status, "base_salary": data.get("base_salary"), "eps": data.get("eps"), "arl": data.get("arl"), "pension_fund": data.get("pension_fund"), "bank": data.get("bank_name")})
                execute("UPDATE users SET employee_id=%s, username=%s WHERE employee_id=%s OR username=%s", (employee_id, data["identification_number"].strip(), employee_id, employee["identification_number"]))
            if requested_status != preserved_status:
                flash("Ficha actualizada. Recuerda que todo cambio de estatus laboral debe solicitarse con documento soporte para validación.", "info")
            else:
                flash("Empleado actualizado.", "success")
            return redirect(url_for("employees.employee_list"))
        except IntegrityError:
            flash("La identificación ya existe o los datos no son válidos.", "danger")
    return render_template("employees/form.html", employee=employee, mode="employee")


@bp.get("/empleados/<int:employee_id>")
@login_required
def employee_profile(employee_id):
    employee = fetch_one(
        """SELECT e.*, COALESCE(eps_ref.name, e.eps) AS eps_display,
                  COALESCE(arl_ref.name, e.arl) AS arl_display,
                  COALESCE(pension_ref.name, e.pension_fund) AS pension_display,
                  COALESCE(bank_ref.name, e.bank_name) AS bank_display
           FROM employees e
           LEFT JOIN reference_items eps_ref ON eps_ref.id=e.eps_reference_id
           LEFT JOIN reference_items arl_ref ON arl_ref.id=e.arl_reference_id
           LEFT JOIN reference_items pension_ref ON pension_ref.id=e.pension_fund_reference_id
           LEFT JOIN reference_items bank_ref ON bank_ref.id=e.bank_reference_id
           WHERE e.id=%s AND e.deleted_at IS NULL""", (employee_id,)
    )
    if employee is None:
        return render_template("error.html", code=404, message="Empleado no encontrado."), 404
    is_own_profile = employee["identification_number"] == g.user["username"]
    if not can_view_all_people() and not is_own_profile:
        return render_template("error.html", code=403, message="Solo puedes consultar tu propio perfil."), 403
    show_salary = can_view_salary() or is_own_profile
    documents = (
        fetch_all(
            """
            SELECT pd.*, pp.period_start, pp.period_end
            FROM payroll_documents pd LEFT JOIN payroll_periods pp ON pp.id=pd.payroll_period_id
            WHERE pd.employee_id=%s AND pd.document_type='pay_stub'
            ORDER BY pd.uploaded_at DESC
            """,
            (employee_id,),
        )
        if show_salary
        else []
    )
    from .utils import get_employee_functions, has_function
    assigned_functions = get_employee_functions(employee["id"])
    can_manage_history = can_manage_people() or has_function("hr.soportes")
    history_docs = fetch_all(
        """
        SELECT d.*, u.full_name AS uploaded_by_name
        FROM employee_history_documents d
        LEFT JOIN users u ON u.id=d.uploaded_by
        WHERE d.employee_id=%s AND d.deleted_at IS NULL
        ORDER BY COALESCE(d.doc_date, d.created_at) DESC, d.id DESC
        """,
        (employee_id,),
    )
    return render_template(
        "employees/profile.html",
        employee=employee,
        documents=documents,
        history_docs=history_docs,
        history_categories=HISTORY_DOC_CATEGORIES,
        history_cat_labels=HISTORY_DOC_LABELS,
        can_manage_history=can_manage_history,
        assigned_functions=assigned_functions,
        can_manage=can_manage_people(),
        can_view_all=can_view_all_people(),
        can_view_salary=show_salary,
        can_edit_photo=(can_manage_people() or is_own_profile),
        is_own_profile=is_own_profile,
    )


@bp.get("/api/empleados/<int:employee_id>/contexto")
@login_required
def employee_context_api(employee_id):
    employee = fetch_one("""SELECT e.id, e.identification_number, e.first_name, e.last_name,
        e.document_type, e.position, e.hire_date, e.base_salary, e.pay_frequency,
        e.contract_end_date, e.status, COALESCE(eps.name, e.eps) AS eps,
        COALESCE(arl.name, e.arl) AS arl, COALESCE(pension.name, e.pension_fund) AS pension
        FROM employees e LEFT JOIN reference_items eps ON eps.id=e.eps_reference_id
        LEFT JOIN reference_items arl ON arl.id=e.arl_reference_id
        LEFT JOIN reference_items pension ON pension.id=e.pension_fund_reference_id
        WHERE e.id=%s AND e.deleted_at IS NULL""", (employee_id,))
    if employee is None:
        return jsonify(error="Colaborador no encontrado"), 404
    is_own = employee["identification_number"] == g.user["username"]
    if not can_view_all_people() and not is_own:
        return jsonify(error="No autorizado"), 403
    payload = dict(employee)
    if not (can_view_salary() or is_own):
        payload["base_salary"] = None
        payload["pay_frequency"] = None
    return jsonify(payload)


@bp.get("/mi-perfil")
@login_required
def my_profile():
    employee = current_employee()
    if employee is None:
        # Los usuarios administrativos o de gestión pueden existir sin ser colaboradores
        # de nómina; deben tener igualmente un perfil de acceso funcional.
        system_roles = {"admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst"}
        if g.user and (_user_role_set() & system_roles):
            return render_template("employees/system_profile.html", user=g.user)
        return render_template("error.html", code=404, message="Tu usuario todavía no está vinculado a un perfil de colaborador."), 404
    return redirect(url_for("employees.employee_profile", employee_id=employee["id"]))


HISTORY_DOC_CATEGORIES = [
    ("historia_laboral", "Historia laboral (Colpensiones / fondo)"),
    ("hoja_de_vida", "Hoja de vida"),
    ("contrato", "Contratos y otrosíes"),
    ("certificado", "Certificados laborales"),
    ("estudios", "Estudios y cursos"),
    ("seguridad_social", "Soportes seguridad social"),
    ("examen_medico", "Exámenes médicos"),
    ("otro", "Otros"),
]
HISTORY_DOC_LABELS = dict(HISTORY_DOC_CATEGORIES)
HISTORY_ALLOWED_EXT = {"pdf", "png", "jpg", "jpeg", "doc", "docx", "xls", "xlsx"}


def _history_folder() -> Path:
    folder = Path(current_app.instance_path) / "employee_history"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


@bp.post("/empleados/<int:employee_id>/historia-laboral")
@login_required
def employee_history_upload(employee_id):
    from .utils import has_function
    if not (can_manage_people() or has_function("hr.soportes")):
        return render_template("error.html", code=403, message="No tienes permiso para cargar documentos en la historia laboral."), 403
    employee = fetch_one("SELECT id, first_name, last_name FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if not employee:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    upload = request.files.get("document")
    if not upload or not upload.filename:
        flash("Selecciona un archivo para cargar.", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    ext = Path(upload.filename).suffix.lower().lstrip(".")
    if ext not in HISTORY_ALLOWED_EXT:
        flash("Formato no permitido. Usa PDF, imagen (JPG/PNG), Word o Excel.", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    category = (request.form.get("category") or "historia_laboral").strip()
    if category not in HISTORY_DOC_LABELS:
        category = "otro"
    title = (request.form.get("title") or "").strip() or Path(upload.filename).stem.replace("_", " ").replace("-", " ")[:120]
    doc_date = (request.form.get("doc_date") or "").strip() or None
    notes = (request.form.get("notes") or "").strip() or None

    stored = f"hl_{employee_id}_{uuid.uuid4().hex[:12]}.{ext}"
    dest = _history_folder() / stored
    upload.save(dest)
    file_size = dest.stat().st_size if dest.exists() else 0
    if file_size > 20 * 1024 * 1024:
        dest.unlink(missing_ok=True)
        flash("El archivo supera el límite máximo de 20 MB.", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    try:
        with transaction():
            created = execute(
                """
                INSERT INTO employee_history_documents
                    (employee_id, category, title, doc_date, notes, original_name, stored_name, mime_type, file_size, uploaded_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (employee_id, category, title, doc_date, notes, upload.filename, stored, upload.mimetype or "application/octet-stream", file_size, g.user["id"]),
            )
            audit_event("upload_history_doc", "employees", "employee_history_documents", created.lastrowid,
                        after={"employee_id": employee_id, "category": category, "title": title, "original_name": upload.filename})
    except Exception:
        dest.unlink(missing_ok=True)
        raise
    flash(f"Documento «{title}» cargado en la historia laboral.", "success")
    return redirect(url_for("employees.employee_profile", employee_id=employee_id))


@bp.get("/empleados/<int:employee_id>/historia-laboral/<int:doc_id>")
@login_required
def employee_history_download(employee_id, doc_id):
    employee = fetch_one("SELECT id, identification_number FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if not employee:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    is_own = employee["identification_number"] == g.user["username"]
    if not (can_view_all_people() or is_own):
        return render_template("error.html", code=403, message="No autorizado para ver este documento."), 403
    doc = fetch_one(
        "SELECT * FROM employee_history_documents WHERE id=%s AND employee_id=%s AND deleted_at IS NULL",
        (doc_id, employee_id),
    )
    if not doc:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    safe_inline_mimes = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }
    ext = Path(doc["stored_name"] or "").suffix.lower()
    safe_mime = safe_inline_mimes.get(ext)
    as_att = (request.args.get("download") == "1") or (safe_mime is None)
    return send_from_directory(
        _history_folder(),
        doc["stored_name"],
        as_attachment=as_att,
        download_name=doc["original_name"],
        mimetype=safe_mime or "application/octet-stream",
    )


@bp.post("/empleados/<int:employee_id>/historia-laboral/<int:doc_id>/eliminar")
@login_required
def employee_history_delete(employee_id, doc_id):
    from .utils import has_function
    if not (can_manage_people() or has_function("hr.soportes")):
        return render_template("error.html", code=403, message="No tienes permiso para eliminar documentos."), 403
    doc = fetch_one(
        "SELECT * FROM employee_history_documents WHERE id=%s AND employee_id=%s AND deleted_at IS NULL",
        (doc_id, employee_id),
    )
    if not doc:
        flash("Documento no encontrado.", "warning")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    with transaction():
        execute("UPDATE employee_history_documents SET deleted_at=CURRENT_TIMESTAMP WHERE id=%s", (doc_id,))
        audit_event("delete_history_doc", "employees", "employee_history_documents", doc_id,
                    before={"employee_id": employee_id, "title": doc["title"], "original_name": doc["original_name"]})
    flash(f"Documento «{doc['title']}» retirado de la historia laboral.", "success")
    return redirect(url_for("employees.employee_profile", employee_id=employee_id))


@bp.post("/empleados/<int:employee_id>/foto")
@login_required
def employee_photo_upload(employee_id):
    employee = fetch_one("SELECT id, identification_number FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if employee is None:
        return render_template("error.html", code=404, message="Empleado no encontrado."), 404
    if not can_manage_people() and employee["identification_number"] != g.user["username"]:
        return render_template("error.html", code=403, message="Solo puedes actualizar tu propia foto."), 403
    upload = request.files.get("photo")
    allowed = {"jpg", "jpeg", "png", "webp"}
    extension = (upload.filename.rsplit(".", 1)[-1].lower() if upload and upload.filename and "." in upload.filename else "")
    if not upload or extension not in allowed:
        flash("La foto debe estar en formato JPG, PNG o WEBP.", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    folder = Path(current_app.instance_path) / "uploads" / "profiles"
    folder.mkdir(parents=True, exist_ok=True)
    filename = f"employee-{employee_id}.{extension}"
    upload.save(folder / secure_filename(filename))
    execute("UPDATE employees SET profile_photo=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (filename, employee_id))
    audit_event("update_photo", "rrhh", "employees", employee_id, metadata={"filename": filename})
    flash("Foto de perfil actualizada.", "success")
    return redirect(url_for("employees.employee_profile", employee_id=employee_id))


@bp.get("/empleados/<int:employee_id>/foto")
@login_required
def employee_photo(employee_id):
    employee = fetch_one("SELECT identification_number, profile_photo FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if employee is None or not employee["profile_photo"]:
        return render_template("error.html", code=404, message="Foto no encontrada."), 404
    if not can_view_all_people() and employee["identification_number"] != g.user["username"]:
        return render_template("error.html", code=403, message="No autorizado."), 403
    instance_file = Path(current_app.instance_path) / "uploads" / "profiles" / employee["profile_photo"]
    if instance_file.exists():
        return send_from_directory(instance_file.parent, instance_file.name)
    legacy_file = Path(current_app.root_path) / "static" / "uploads" / "profiles" / employee["profile_photo"]
    if legacy_file.exists():
        return send_from_directory(legacy_file.parent, legacy_file.name)
    return render_template("error.html", code=404, message="Foto no encontrada."), 404


@bp.post("/empleados/<int:employee_id>/eliminar")
@login_required
@access_required(roles=("admin", "gerencia"), permissions=("entities.delete",))
def employee_delete(employee_id):
    if not delete_confirmation(request):
        flash("Debes confirmar la eliminación.", "warning")
    elif soft_delete_entity("employees", employee_id):
        flash("Empleado eliminado de forma lógica.", "success")
    else:
        flash("El empleado no existe o ya fue eliminado.", "warning")
    return redirect(url_for("employees.employee_list"))


@bp.get("/contratistas")
@login_required
def contractor_list():
    if not can_manage_people():
        return redirect(url_for("employees.my_profile"))
    contractors = fetch_all(
        "SELECT * FROM contractors WHERE deleted_at IS NULL ORDER BY legal_name"
    )
    return render_template(
        "employees/list.html",
        contractors=contractors,
        mode="contractors",
        can_manage=can_manage_people(),
        can_delete=can_delete_people(),
        can_manage_crews=can_manage_crews(),
        can_view_all=can_view_all_people(),
        can_view_crews=can_view_crews(),
    )


@bp.route("/contratistas/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def contractor_create():
    if request.method == "POST":
        data = request.form
        if not data.get("legal_name", "").strip() or not data.get("tax_id", "").strip():
            flash("Razón social y NIT son obligatorios.", "danger")
        else:
            try:
                execute(
                    """
                    INSERT INTO contractors (legal_name, tax_id, contact_name, email, phone,
                        service_type, contract_start_date, contract_end_date, status, notes)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    """,
                    (
                        data["legal_name"].strip(), data["tax_id"].strip(), data.get("contact_name", "").strip() or None,
                        data.get("email", "").strip() or None, data.get("phone", "").strip() or None,
                        data.get("service_type", "").strip() or None, data.get("contract_start_date") or None,
                        data.get("contract_end_date") or None, data.get("status", "active"), data.get("notes", "").strip() or None,
                    ),
                )
                flash("Contratista creado correctamente.", "success")
                return redirect(url_for("employees.contractor_list"))
            except IntegrityError:
                flash("El NIT ya existe o los datos no son válidos.", "danger")
    return render_template("employees/form.html", contractor=None, mode="contractor")


@bp.route("/contratistas/<int:contractor_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def contractor_edit(contractor_id):
    contractor = fetch_one("SELECT * FROM contractors WHERE id = %s AND deleted_at IS NULL", (contractor_id,))
    if contractor is None:
        return render_template("error.html", code=404, message="Contratista no encontrado."), 404
    if request.method == "POST":
        data = request.form
        try:
            execute(
                """
                UPDATE contractors SET legal_name=%s, tax_id=%s, contact_name=%s, email=%s, phone=%s, service_type=%s,
                    contract_start_date=%s, contract_end_date=%s, status=%s, notes=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id = %s AND deleted_at IS NULL
                """,
                (
                    data["legal_name"].strip(), data["tax_id"].strip(), data.get("contact_name", "").strip() or None,
                    data.get("email", "").strip() or None, data.get("phone", "").strip() or None,
                    data.get("service_type", "").strip() or None, data.get("contract_start_date") or None,
                    data.get("contract_end_date") or None, data.get("status", "active"),
                    data.get("notes", "").strip() or None, contractor_id,
                ),
            )
            flash("Contratista actualizado.", "success")
            return redirect(url_for("employees.contractor_list"))
        except IntegrityError:
            flash("El NIT ya existe o los datos no son válidos.", "danger")
    return render_template("employees/form.html", contractor=contractor, mode="contractor")


@bp.post("/contratistas/<int:contractor_id>/eliminar")
@login_required
@access_required(roles=("admin", "gerencia"), permissions=("entities.delete",))
def contractor_delete(contractor_id):
    if delete_confirmation(request) and soft_delete_entity("contractors", contractor_id):
        flash("Contratista eliminado de forma lógica.", "success")
    else:
        flash("Confirma la eliminación o verifica que el contratista exista.", "warning")
    return redirect(url_for("employees.contractor_list"))


def _resolve_crew_project_and_phase(raw_project_id, raw_phase_id):
    """Valida consistencia entre proyecto y frente (project_phase_id) para una cuadrilla."""
    project_id = int(raw_project_id) if str(raw_project_id or "").strip().isdigit() else None
    phase_id = int(raw_phase_id) if str(raw_phase_id or "").strip().isdigit() else None
    if phase_id is not None:
        phase = fetch_one(
            """
            SELECT ph.id, ph.project_id
            FROM project_phases ph
            JOIN projects p ON p.id = ph.project_id AND p.deleted_at IS NULL
            WHERE ph.id = %s
            """,
            (phase_id,),
        )
        if phase is None:
            raise ValueError("El frente seleccionado no existe o su proyecto no está activo.")
        if project_id is not None and int(phase["project_id"]) != project_id:
            raise ValueError("El frente seleccionado no pertenece al proyecto indicado.")
        project_id = int(phase["project_id"])
    return project_id, phase_id


def _load_crew_form_phases():
    return fetch_all(
        """
        SELECT ph.id, ph.project_id, ph.sequence, ph.name,
               pc.contract_number
        FROM project_phases ph
        JOIN projects p ON p.id = ph.project_id AND p.deleted_at IS NULL
        LEFT JOIN project_contracts pc ON pc.id = ph.contract_id
        ORDER BY ph.project_id, ph.contract_id, ph.sequence
        """
    )


@bp.get("/cuadrillas")
@login_required
def crew_list():
    user_roles = _user_role_set()
    if not can_view_crews():
        return redirect(url_for("employees.my_profile"))
    global_crew_roles = {"admin", "gerencia", "coordinador_operativo", "asistente_administrativa", "rrhh"}
    scope = ""
    args = []
    if "supervisor_operaciones" in user_roles and not (user_roles & global_crew_roles):
        supervisor = current_employee()
        scope = " AND c.supervisor_employee_id=%s"
        args = [supervisor["id"] if supervisor else -1]
    elif "conductor" in user_roles and not (user_roles & (global_crew_roles | {"supervisor_operaciones"})):
        employee = current_employee()
        employee_id = employee["id"] if employee else -1
        scope = " AND EXISTS (SELECT 1 FROM crew_members cm2 WHERE cm2.crew_id=c.id AND cm2.employee_id=%s)"
        args = [employee_id]
    crews = fetch_all(
        """
        SELECT c.*, e.first_name || ' ' || e.last_name AS supervisor_name,
               p.name AS project_name, p.code AS project_code,
               ph.name AS phase_name, ph.sequence AS phase_sequence,
               pc.contract_number,
               (SELECT COUNT(*) FROM crew_members cm WHERE cm.crew_id = c.id) AS member_count
        FROM crews c
        LEFT JOIN employees e ON e.id = c.supervisor_employee_id
        LEFT JOIN projects p ON p.id = c.project_id
        LEFT JOIN project_phases ph ON ph.id = c.project_phase_id
        LEFT JOIN project_contracts pc ON pc.id = ph.contract_id
        WHERE c.deleted_at IS NULL""" + scope + " ORDER BY c.name", args
    )
    return render_template(
        "employees/list.html",
        crews=crews,
        mode="crews",
        can_manage=can_manage_people(),
        can_delete=can_delete_people(),
        can_manage_crews=can_manage_crews(),
        can_view_all=can_view_all_people(),
        can_view_crews=can_view_crews(),
    )


@bp.route("/cuadrillas/nueva", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def crew_create():
    if request.method == "POST":
        name = request.form.get("name", "").strip()
        if not name:
            flash("El nombre de la cuadrilla es obligatorio.", "danger")
        else:
            try:
                project_id, phase_id = _resolve_crew_project_and_phase(
                    request.form.get("project_id"), request.form.get("project_phase_id")
                )
                with transaction():
                    crew_id = execute(
                        "INSERT INTO crews (name, supervisor_employee_id, project_id, project_phase_id, status, notes) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                        (
                            name,
                            request.form.get("supervisor_employee_id") or None,
                            project_id,
                            phase_id,
                            request.form.get("status", "active"),
                            request.form.get("notes", "").strip() or None,
                        ),
                    ).lastrowid
                    for employee_id in request.form.getlist("employee_ids"):
                        execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (crew_id, employee_id))
                    audit_event(
                        "create",
                        "rrhh",
                        "crews",
                        crew_id,
                        after={
                            "name": name,
                            "supervisor_employee_id": request.form.get("supervisor_employee_id"),
                            "project_id": project_id,
                            "project_phase_id": phase_id,
                            "member_count": len(request.form.getlist("employee_ids")),
                        },
                    )
                flash("Cuadrilla creada correctamente.", "success")
                return redirect(url_for("employees.crew_list"))
            except ValueError as exc:
                flash(str(exc), "danger")
            except IntegrityError:
                flash("El nombre de la cuadrilla ya existe o el supervisor no es válido.", "danger")
    supervisors = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    projects = fetch_all("SELECT id, name, code FROM projects WHERE deleted_at IS NULL ORDER BY name")
    phases = _load_crew_form_phases()
    employees = fetch_all("SELECT id, first_name || ' ' || last_name AS name, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    return render_template("employees/crew_form.html", crew=None, supervisors=supervisors, projects=projects, phases=phases, employees=employees, members=[], mode="crew")


@bp.route("/cuadrillas/<int:crew_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def crew_edit(crew_id):
    crew = fetch_one("SELECT * FROM crews WHERE id = %s AND deleted_at IS NULL", (crew_id,))
    if crew is None:
        return render_template("error.html", code=404, message="Cuadrilla no encontrada."), 404
    if request.method == "POST":
        try:
            project_id, phase_id = _resolve_crew_project_and_phase(
                request.form.get("project_id"), request.form.get("project_phase_id")
            )
            with transaction():
                execute(
                    "UPDATE crews SET name=%s, supervisor_employee_id=%s, project_id=%s, project_phase_id=%s, status=%s, notes=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s AND deleted_at IS NULL",
                    (
                        request.form.get("name", "").strip(),
                        request.form.get("supervisor_employee_id") or None,
                        project_id,
                        phase_id,
                        request.form.get("status", "active"),
                        request.form.get("notes", "").strip() or None,
                        crew_id,
                    ),
                )
                execute("DELETE FROM crew_members WHERE crew_id=%s", (crew_id,))
                for employee_id in request.form.getlist("employee_ids"):
                    execute("INSERT INTO crew_members (crew_id, employee_id) VALUES (%s, %s) ON CONFLICT DO NOTHING", (crew_id, employee_id))
                audit_event(
                    "update",
                    "rrhh",
                    "crews",
                    crew_id,
                    after={
                        "name": request.form.get("name"),
                        "supervisor_employee_id": request.form.get("supervisor_employee_id"),
                        "project_id": project_id,
                        "project_phase_id": phase_id,
                        "member_count": len(request.form.getlist("employee_ids")),
                    },
                )
            flash("Cuadrilla actualizada.", "success")
            return redirect(url_for("employees.crew_list"))
        except ValueError as exc:
            flash(str(exc), "danger")
        except IntegrityError:
            flash("El nombre ya existe o el supervisor no es válido.", "danger")
    supervisors = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    projects = fetch_all("SELECT id, name, code FROM projects WHERE deleted_at IS NULL ORDER BY name")
    phases = _load_crew_form_phases()
    employees = fetch_all("SELECT id, first_name || ' ' || last_name AS name, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    members = fetch_all("SELECT employee_id FROM crew_members WHERE crew_id=%s AND employee_id IS NOT NULL", (crew_id,))
    return render_template("employees/crew_form.html", crew=crew, supervisors=supervisors, projects=projects, phases=phases, employees=employees, members=members, mode="crew")


@bp.post("/cuadrillas/<int:crew_id>/eliminar")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def crew_delete(crew_id):
    if delete_confirmation(request) and soft_delete_entity("crews", crew_id):
        flash("Cuadrilla eliminada de forma lógica.", "success")
    else:
        flash("Confirma la eliminación o verifica que la cuadrilla exista.", "warning")
    return redirect(url_for("employees.crew_list"))


_CONTACT_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
_CONTACT_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")


def _clean_contact_phone(raw: str) -> str | None:
    cleaned = re.sub(r"[\s\-().]+", "", (raw or "").strip())
    if not cleaned:
        return None
    if not _CONTACT_PHONE_RE.match(cleaned):
        return "__invalid__"
    return cleaned


def _clean_contact_email(raw: str) -> str | None:
    cleaned = (raw or "").strip().lower()
    if not cleaned:
        return None
    if not _CONTACT_EMAIL_RE.match(cleaned):
        return "__invalid__"
    return cleaned


@bp.route("/empleados/contactos", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def employee_contacts_bulk():
    """Directorio rápido y carga masiva (tabla o CSV/Excel) de correos y celulares de colaboradores."""
    employees = fetch_all(
        """
        SELECT id, identification_number, first_name, last_name, position, status, email, phone
        FROM employees
        WHERE deleted_at IS NULL
        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, last_name, first_name
        """
    )

    if request.method == "POST":
        action_mode = (request.form.get("mode") or "table").strip()
        updated_count = 0
        errors = []

        if action_mode == "import":
            raw_text = (request.form.get("paste_rows") or "").strip()
            upload = request.files.get("contacts_csv")
            if upload and upload.filename:
                raw_bytes = upload.read()
                try:
                    file_text = raw_bytes.decode("utf-8-sig")
                except UnicodeDecodeError:
                    file_text = raw_bytes.decode("latin-1", errors="ignore")
                raw_text = (file_text + "\n" + raw_text).strip()

            if not raw_text:
                flash("Pega filas desde Excel o selecciona un archivo CSV para importar.", "warning")
                return redirect(url_for("employees.employee_contacts_bulk"))

            by_doc = {
                re.sub(r"[.\s\-]", "", str(e["identification_number"] or "")): dict(e)
                for e in employees
            }
            with transaction():
                for line_no, raw_line in enumerate(raw_text.splitlines(), 1):
                    line = raw_line.strip()
                    if not line:
                        continue
                    delimiter = "\t" if "\t" in line else (";" if ";" in line else ",")
                    parts = [p.strip().strip('"').strip("'").lstrip("'") for p in next(csv.reader([line], delimiter=delimiter))]
                    if not parts:
                        continue
                    doc_clean = re.sub(r"[.\s\-]", "", parts[0])
                    if line_no == 1 and doc_clean.lower() in {"cedula", "cédula", "documento", "identificacion", "identificación", "cc"}:
                        continue
                    emp = by_doc.get(doc_clean)
                    if not emp:
                        errors.append(f"Línea {line_no}: documento '{parts[0]}' no coincide con ningún colaborador.")
                        continue
                    raw_email = parts[1] if len(parts) > 1 else ""
                    raw_phone = parts[2] if len(parts) > 2 else ""
                    # Si la línea trae Nombre en col 2 (plantilla exportada: Cédula, Nombre, Cargo, Correo, Celular)
                    if len(parts) >= 5 and "@" not in raw_email and not raw_email.isdigit():
                        raw_email = parts[3]
                        raw_phone = parts[4]
                    new_email = _clean_contact_email(raw_email) if raw_email != "" else (emp["email"] or None)
                    new_phone = _clean_contact_phone(raw_phone) if raw_phone != "" else (emp["phone"] or None)
                    if new_email == "__invalid__":
                        errors.append(f"Línea {line_no} ({emp['first_name']} {emp['last_name']}): correo inválido '{raw_email}'.")
                        continue
                    if new_phone == "__invalid__":
                        errors.append(f"Línea {line_no} ({emp['first_name']} {emp['last_name']}): celular inválido '{raw_phone}'.")
                        continue
                    if (new_email or None) != (emp["email"] or None) or (new_phone or None) != (emp["phone"] or None):
                        execute(
                            "UPDATE employees SET email=%s, phone=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                            (new_email, new_phone, emp["id"]),
                        )
                        emp["email"] = new_email
                        emp["phone"] = new_phone
                        updated_count += 1
                if updated_count:
                    audit_event(
                        "bulk_import_employee_contacts",
                        "rrhh",
                        "employees",
                        metadata={"updated": updated_count, "errors": len(errors)},
                    )
        else:
            with transaction():
                for emp in employees:
                    eid = emp["id"]
                    if f"email_{eid}" not in request.form and f"phone_{eid}" not in request.form:
                        continue
                    raw_email = request.form.get(f"email_{eid}", "")
                    raw_phone = request.form.get(f"phone_{eid}", "")
                    new_email = _clean_contact_email(raw_email)
                    new_phone = _clean_contact_phone(raw_phone)
                    if new_email == "__invalid__":
                        errors.append(f"{emp['first_name']} {emp['last_name']}: correo inválido '{raw_email}'.")
                        continue
                    if new_phone == "__invalid__":
                        errors.append(f"{emp['first_name']} {emp['last_name']}: celular inválido '{raw_phone}'.")
                        continue
                    if (new_email or None) != (emp["email"] or None) or (new_phone or None) != (emp["phone"] or None):
                        execute(
                            "UPDATE employees SET email=%s, phone=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
                            (new_email, new_phone, eid),
                        )
                        updated_count += 1
                if updated_count:
                    audit_event(
                        "bulk_update_employee_contacts",
                        "rrhh",
                        "employees",
                        metadata={"updated": updated_count, "errors": len(errors)},
                    )

        if updated_count:
            flash(f"Se actualizaron los datos de contacto de {updated_count} colaborador(es). Ya están disponibles en Comunicaciones.", "success")
        elif not errors:
            flash("No hubo cambios nuevos que guardar.", "info")
        if errors:
            preview = " · ".join(errors[:4]) + (f" (+{len(errors) - 4} más)" if len(errors) > 4 else "")
            flash(f"Revisa {len(errors)} fila(s): {preview}", "warning")
        return redirect(url_for("employees.employee_contacts_bulk"))

    active_emps = [e for e in employees if e["status"] == "active"]
    stats = {
        "total": len(employees),
        "active": len(active_emps),
        "with_email": sum(1 for e in active_emps if (e["email"] or "").strip() and "@" in (e["email"] or "")),
        "with_phone": sum(1 for e in active_emps if (e["phone"] or "").strip()),
    }
    return render_template("employees/contacts.html", employees=employees, stats=stats)


@bp.post("/empleados/<int:employee_id>/mi-contacto")
@login_required
def employee_self_contact_update(employee_id):
    """Permite al colaborador registrar/actualizar su propio correo y celular (o a RR.HH./admin)."""
    employee = fetch_one(
        "SELECT id, identification_number, first_name, last_name, email, phone FROM employees WHERE id=%s AND deleted_at IS NULL",
        (employee_id,),
    )
    if employee is None:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    is_own = employee["identification_number"] == g.user["username"] or (
        g.user["employee_id"] and int(g.user["employee_id"]) == int(employee["id"])
    )
    if not is_own and not can_manage_people():
        return render_template("error.html", code=403, message="Solo puedes actualizar tus propios datos de contacto."), 403

    raw_email = request.form.get("email", "")
    raw_phone = request.form.get("phone", "")
    new_email = _clean_contact_email(raw_email)
    new_phone = _clean_contact_phone(raw_phone)
    if new_email == "__invalid__":
        flash("Escribe un correo electrónico válido (ejemplo: nombre@correo.com).", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))
    if new_phone == "__invalid__":
        flash("Escribe un número de celular válido (solo dígitos, entre 7 y 15).", "danger")
        return redirect(url_for("employees.employee_profile", employee_id=employee_id))

    with transaction():
        execute(
            "UPDATE employees SET email=%s, phone=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s",
            (new_email, new_phone, employee_id),
        )
        audit_event(
            "update_contact",
            "rrhh",
            "employees",
            employee_id,
            before={"email": employee["email"], "phone": employee["phone"]},
            after={"email": new_email, "phone": new_phone, "self_service": bool(is_own)},
        )
    flash("Tu correo y número de celular fueron actualizados. Ya aparecen reflejados en Comunicaciones.", "success")
    return redirect(url_for("employees.employee_profile", employee_id=employee_id))


@bp.get("/empleados/contactos.csv")
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def employee_contacts_csv():
    """Descarga plantilla CSV con los colaboradores actuales para completar correos y celulares en Excel."""
    rows = fetch_all(
        """
        SELECT identification_number, first_name || ' ' || last_name AS full_name,
               COALESCE(position, '') AS position, COALESCE(email, '') AS email, COALESCE(phone, '') AS phone
        FROM employees
        WHERE deleted_at IS NULL
        ORDER BY CASE status WHEN 'active' THEN 0 ELSE 1 END, last_name, first_name
        """
    )
    buf = StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["Cedula", "Colaborador", "Cargo", "Correo", "Celular"])
    for r in rows:
        writer.writerow(csv_safe_row([r["identification_number"], r["full_name"], r["position"], r["email"], r["phone"]]))
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=plantilla_contactos_colaboradores.csv"},
    )
