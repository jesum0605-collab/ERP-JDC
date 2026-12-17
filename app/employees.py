from pathlib import Path

from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

from .db import IntegrityError, execute, fetch_all, fetch_one, transaction
from .utils import audit_event, delete_confirmation, login_required, roles_required, soft_delete_entity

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
    return bool(_user_role_set() & DELETE_ROLES)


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
    employees = fetch_all(
        query, args,
    )
    return render_template(
        "employees/list.html",
        employees=employees,
        search=search,
        mode="employees",
        can_manage=can_manage_people(),
        can_delete=can_delete_people(),
        can_manage_crews=can_manage_crews(),
        can_view_all=can_view_all_people(),
        can_view_crews=can_view_crews(),
    )


@bp.post("/empleados/<int:employee_id>/estado")
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
def employee_status_update(employee_id):
    allowed = {"active", "inactive", "suspended", "incapacitated", "vacation"}
    new_status = request.form.get("status", "").strip().lower()
    employee = fetch_one("SELECT id, status FROM employees WHERE id=%s AND deleted_at IS NULL", (employee_id,))
    if employee is None:
        flash("Colaborador no encontrado.", "danger")
    elif new_status not in allowed:
        flash("Estado laboral no válido.", "danger")
    else:
        execute("UPDATE users SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE employee_id=%s", (employee_id,)) if new_status == "inactive" else None
        execute("UPDATE employees SET status=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (new_status, employee_id))
        audit_event("change_status", "rrhh", "employees", employee_id, before={"status": employee["status"]}, after={"status": new_status})
        if new_status == "vacation":
            flash("Estatus actualizado a 'En vacaciones'. Registra las fechas de inicio/fin, reemplazo y carta soporte en Novedades por corte.", "info")
        else:
            flash("Estado del colaborador actualizado.", "success")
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
                    data.get("status", "active"),
                    data.get("notes", "").strip() or None, employee_id,
                    ),
                )
                audit_event("update", "rrhh", "employees", employee_id, after={"position": data.get("position"), "status": data.get("status"), "base_salary": data.get("base_salary"), "eps": data.get("eps"), "arl": data.get("arl"), "pension_fund": data.get("pension_fund"), "bank": data.get("bank_name")})
                execute("UPDATE users SET employee_id=%s, username=%s WHERE employee_id=%s OR username=%s", (employee_id, data["identification_number"].strip(), employee_id, employee["identification_number"]))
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
    return render_template(
        "employees/profile.html",
        employee=employee,
        documents=documents,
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
@roles_required("admin", "gerencia")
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
@roles_required("admin", "gerencia")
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
