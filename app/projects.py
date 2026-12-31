from datetime import date
from pathlib import Path
import uuid

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

from .db import IntegrityError, execute, fetch_all, fetch_one
from .utils import audit_event, delete_confirmation, login_required, roles_required, soft_delete_entity

bp = Blueprint("projects", __name__, url_prefix="/proyectos")

PROJECT_DOC_CATEGORIES = {
    "factura": "Facturas",
    "acta": "Actas",
    "dossier": "Dossieres",
    "contrato": "Contratos y otrosíes",
    "informe": "Informes",
    "plano": "Planos y diseños",
    "soporte_sst": "Soportes SST",
    "otro": "Otros",
}
PROJECT_DOC_ALLOWED_EXT = {".pdf", ".png", ".jpg", ".jpeg", ".webp", ".xlsx", ".xls", ".csv", ".doc", ".docx", ".zip"}
PROJECT_DOC_UPLOAD_ROLES = ("admin", "gerencia", "coordinador_operativo", "asistente_administrativa", "rrhh", "contabilidad", "sst", "supervisor_sst")
PROJECT_DOC_GLOBAL_ACCESS_ROLES = set(PROJECT_DOC_UPLOAD_ROLES)
PROJECT_DOC_DOWNLOAD_ROLES = tuple(sorted(PROJECT_DOC_GLOBAL_ACCESS_ROLES | {"supervisor_operaciones", "conductor"}))


def _check_project_scope_access(project_id: int) -> tuple[bool, str]:
    """Valida si el usuario autenticado tiene alcance sobre el proyecto indicado."""
    roles = {row["name"] for row in g.get("user_roles", [])}
    if roles.intersection(PROJECT_DOC_GLOBAL_ACCESS_ROLES):
        return True, ""
    employee = fetch_one(
        "SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL",
        (g.user["username"],),
    )
    employee_id = employee["id"] if employee else -1
    if "supervisor_operaciones" in roles:
        allowed = fetch_one(
            "SELECT 1 FROM crews WHERE project_id=%s AND supervisor_employee_id=%s AND deleted_at IS NULL",
            (project_id, employee_id),
        )
        if allowed is not None:
            return True, ""
        return False, "Este proyecto no está asignado a tus cuadrillas."
    if roles.intersection({"conductor", "jardinero"}):
        allowed = fetch_one(
            """
            SELECT 1 WHERE EXISTS (
                SELECT 1 FROM project_assignments WHERE project_id=%s AND employee_id=%s
            ) OR EXISTS (
                SELECT 1 FROM crews c
                JOIN crew_members cm ON cm.crew_id=c.id
                WHERE c.project_id=%s AND cm.employee_id=%s AND c.deleted_at IS NULL
            )
            """,
            (project_id, employee_id, project_id, employee_id),
        )
        if allowed is not None:
            return True, ""
        return False, "Este proyecto no está asignado a tu operación."
    return False, "No tienes permiso para acceder a este proyecto."


def _project_docs_folder() -> Path:
    folder = Path(current_app.instance_path) / "project_documents"
    folder.mkdir(parents=True, exist_ok=True)
    return folder

PROGRESS_MODES = {
    "quantity": "Cantidades ejecutadas",
    "time": "Tiempo pactado",
}

CONTRACT_TYPES = {
    "main": "Contrato principal",
    "addendum": "Otrosí / Adición",
    "maintenance": "Mantenimiento",
    "obra": "Obra",
}

CONTRACT_STATUSES = {
    "draft": "Borrador",
    "active": "Activo",
    "paused": "En pausa",
    "completed": "Completado",
    "cancelled": "Cancelado",
}


def _next_project_code() -> str:
    year = date.today().year
    prefix = f"JDC-PRY-{year}-"
    row = fetch_one("SELECT COUNT(*) AS c FROM projects WHERE code LIKE %s", (f"{prefix}%",))
    seq = int(row["c"] if row else 0) + 1
    while True:
        cand = f"{prefix}{seq:03d}"
        if fetch_one("SELECT 1 FROM projects WHERE code = %s", (cand,)) is None:
            return cand
        seq += 1


def _next_contract_code(contract_type: str = "main") -> str:
    year = date.today().year
    tag = "OTR" if contract_type == "addendum" else "CTR"
    prefix = f"JDC-{tag}-{year}-"
    row = fetch_one("SELECT COUNT(*) AS c FROM project_contracts WHERE contract_number LIKE %s", (f"{prefix}%",))
    seq = int(row["c"] if row else 0) + 1
    while True:
        cand = f"{prefix}{seq:03d}"
        if fetch_one("SELECT 1 FROM project_contracts WHERE contract_number = %s", (cand,)) is None:
            return cand
        seq += 1


def _is_admin_user():
    return "admin" in {row["name"] for row in g.get("user_roles", [])}


def _normalize_progress_mode(raw):
    value = (raw or "quantity").strip().lower()
    return value if value in PROGRESS_MODES else "quantity"


def _resolve_client(data):
    """Resuelve o crea un registro en clients y retorna (client_id, client_name, client_contact)."""
    raw_client_id = (data.get("client_id") or "").strip()
    raw_name = (data.get("client_name") or "").strip()
    raw_contact = (data.get("client_contact") or "").strip() or None

    if raw_client_id:
        client = fetch_one("SELECT * FROM clients WHERE id = %s AND deleted_at IS NULL", (raw_client_id,))
        if client:
            contact = raw_contact or client["contact_phone"] or client["contact_name"]
            return client["id"], client["name"], contact

    if raw_name:
        existing = fetch_one(
            "SELECT * FROM clients WHERE LOWER(TRIM(name)) = LOWER(%s) AND deleted_at IS NULL LIMIT 1",
            (raw_name,),
        )
        if existing:
            contact = raw_contact or existing["contact_phone"] or existing["contact_name"]
            return existing["id"], existing["name"], contact
        client_id = execute(
            "INSERT INTO clients (name, contact_phone) VALUES (%s, %s) RETURNING id",
            (raw_name, raw_contact),
        ).lastrowid
        audit_event("create", "projects", "clients", client_id, after={"name": raw_name})
        return client_id, raw_name, raw_contact

    default_name = "Cliente por definir"
    existing = fetch_one(
        "SELECT * FROM clients WHERE LOWER(TRIM(name)) = LOWER(%s) AND deleted_at IS NULL LIMIT 1",
        (default_name,),
    )
    if existing:
        return existing["id"], existing["name"], raw_contact
    client_id = execute(
        "INSERT INTO clients (name, contact_phone) VALUES (%s, %s) RETURNING id",
        (default_name, raw_contact),
    ).lastrowid
    return client_id, default_name, raw_contact


def _get_primary_contract(project_id):
    return fetch_one(
        """
        SELECT * FROM project_contracts
        WHERE project_id = %s AND deleted_at IS NULL
        ORDER BY CASE contract_type WHEN 'main' THEN 0 ELSE 1 END, id ASC
        LIMIT 1
        """,
        (project_id,),
    )


def _compute_time_progress(planned_start, planned_end, executed_days=None):
    """Calcula avance por tiempo pactado: fechas pactadas y días ejecutados o transcurridos."""
    if not planned_start or not planned_end:
        raise ValueError("En proyectos por tiempo pactado debes indicar fecha de inicio y fecha fin pactadas.")
    start_d = date.fromisoformat(str(planned_start).strip())
    end_d = date.fromisoformat(str(planned_end).strip())
    if end_d < start_d:
        raise ValueError("La fecha fin pactada no puede ser anterior a la fecha de inicio.")
    planned_days = max(1, (end_d - start_d).days + 1)
    if executed_days is not None and str(executed_days).strip() != "":
        exec_d = float(executed_days)
        if exec_d < 0:
            raise ValueError("Los días ejecutados no pueden ser negativos.")
    else:
        today = date.today()
        if today < start_d:
            exec_d = 0.0
        elif today >= end_d:
            exec_d = float(planned_days)
        else:
            exec_d = float((today - start_d).days + 1)
    progress = min(100.0, max(0.0, (exec_d / planned_days) * 100.0))
    return progress, float(planned_days), exec_d


# ── CLIENTES (Nivel 1: Cliente -> Proyecto -> Contrato -> Fases/Frentes) ──────

@bp.get("/clientes")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "asistente_administrativa")
def clients_list():
    clients = fetch_all(
        """
        SELECT c.*,
               (SELECT COUNT(*) FROM projects p WHERE p.client_id = c.id AND p.deleted_at IS NULL) AS project_count,
               (SELECT COUNT(*) FROM project_contracts pc
                JOIN projects p ON p.id = pc.project_id
                WHERE p.client_id = c.id AND p.deleted_at IS NULL AND pc.deleted_at IS NULL) AS contract_count,
               COALESCE((SELECT SUM(pc.contract_value) FROM project_contracts pc
                JOIN projects p ON p.id = pc.project_id
                WHERE p.client_id = c.id AND p.deleted_at IS NULL AND pc.deleted_at IS NULL), 0) AS total_contract_value
        FROM clients c
        WHERE c.deleted_at IS NULL
        ORDER BY c.name
        """
    )
    return render_template("projects/clients.html", clients=clients)


@bp.post("/clientes")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def client_create():
    data = request.form
    name = (data.get("name") or "").strip()
    if not name:
        flash("El nombre o razón social del cliente es obligatorio.", "danger")
        return redirect(url_for("projects.clients_list"))
    try:
        client_id = execute(
            """
            INSERT INTO clients (name, tax_id, contact_name, contact_phone, contact_email, address, status, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                name,
                (data.get("tax_id") or "").strip() or None,
                (data.get("contact_name") or "").strip() or None,
                (data.get("contact_phone") or "").strip() or None,
                (data.get("contact_email") or "").strip() or None,
                (data.get("address") or "").strip() or None,
                data.get("status") if data.get("status") in {"active", "inactive"} else "active",
                (data.get("notes") or "").strip() or None,
            ),
        ).lastrowid
        audit_event("create", "projects", "clients", client_id, after={"name": name, "tax_id": data.get("tax_id")})
        flash("Cliente registrado correctamente.", "success")
    except IntegrityError:
        flash("Ya existe un cliente registrado con ese nombre.", "danger")
    return redirect(url_for("projects.clients_list"))


@bp.post("/clientes/<int:client_id>/editar")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def client_edit(client_id):
    client = fetch_one("SELECT * FROM clients WHERE id = %s AND deleted_at IS NULL", (client_id,))
    if client is None:
        return render_template("error.html", code=404, message="Cliente no encontrado."), 404
    data = request.form
    name = (data.get("name") or "").strip()
    if not name:
        flash("El nombre o razón social del cliente es obligatorio.", "danger")
        return redirect(url_for("projects.clients_list"))
    contact_phone = (data.get("contact_phone") or "").strip() or None
    contact_name = (data.get("contact_name") or "").strip() or None
    try:
        execute(
            """
            UPDATE clients
            SET name = %s, tax_id = %s, contact_name = %s, contact_phone = %s,
                contact_email = %s, address = %s, status = %s, notes = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (
                name,
                (data.get("tax_id") or "").strip() or None,
                contact_name,
                contact_phone,
                (data.get("contact_email") or "").strip() or None,
                (data.get("address") or "").strip() or None,
                data.get("status") if data.get("status") in {"active", "inactive"} else "active",
                (data.get("notes") or "").strip() or None,
                client_id,
            ),
        )
        # Mantener sincronizado client_name en proyectos vinculados (compatibilidad)
        execute(
            "UPDATE projects SET client_name = %s, client_contact = COALESCE(%s, client_contact) WHERE client_id = %s",
            (name, contact_phone or contact_name, client_id),
        )
        audit_event("update", "projects", "clients", client_id, after={"name": name})
        flash("Cliente actualizado correctamente.", "success")
    except IntegrityError:
        flash("Ya existe otro cliente con ese nombre.", "danger")
    return redirect(url_for("projects.clients_list"))


# ── PROYECTOS (Nivel 2) ───────────────────────────────────────────────────────

@bp.get("")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "asistente_administrativa", "conductor")
def project_list():
    roles = {row["name"] for row in g.get("user_roles", [])}
    scope = ""
    args = []
    if "supervisor_operaciones" in roles and not roles.intersection({"admin", "gerencia", "coordinador_operativo"}):
        employee = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        scope = """ AND EXISTS (SELECT 1 FROM crews c
                         WHERE c.project_id=p.id AND c.supervisor_employee_id=%s AND c.deleted_at IS NULL)"""
        args = [employee["id"] if employee else -1]
    elif roles.intersection({"conductor", "jardinero"}):
        scope = """ AND (EXISTS (SELECT 1 FROM project_assignments pa WHERE pa.project_id=p.id AND pa.employee_id=%s)
                         OR EXISTS (SELECT 1 FROM crews c JOIN crew_members cm ON cm.crew_id=c.id
                                    WHERE c.project_id=p.id AND cm.employee_id=%s AND c.deleted_at IS NULL))"""
        employee = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        employee_id = employee["id"] if employee else -1
        args = [employee_id, employee_id]

    client_filter = (request.args.get("client_id") or "").strip()
    if client_filter.isdigit():
        scope += " AND p.client_id = %s"
        args.append(int(client_filter))

    projects = fetch_all(
        """
        SELECT p.*,
               COALESCE(cl.name, p.client_name) AS client_display_name,
               e.first_name || ' ' || e.last_name AS manager_name,
               (SELECT COUNT(*) FROM project_contracts pc WHERE pc.project_id = p.id AND pc.deleted_at IS NULL) AS contract_count,
               (SELECT COUNT(*) FROM project_phases ph WHERE ph.project_id = p.id) AS phase_count,
               COALESCE((SELECT SUM(pc.contract_value) FROM project_contracts pc WHERE pc.project_id = p.id AND pc.deleted_at IS NULL), p.budget, 0) AS total_contract_value,
               COALESCE((SELECT CASE WHEN SUM(ph.planned_value) > 0
                   THEN SUM(COALESCE(ph.executed_value, 0)) * 100.0 / SUM(ph.planned_value)
                   ELSE AVG(ph.progress_percent) END
                 FROM project_phases ph WHERE ph.project_id = p.id), 0) AS progress
        FROM projects p
        LEFT JOIN clients cl ON cl.id = p.client_id
        LEFT JOIN employees e ON e.id = p.project_manager_employee_id
        WHERE p.deleted_at IS NULL
        """ + scope + """
        ORDER BY CASE p.status WHEN 'active' THEN 0 WHEN 'planning' THEN 1 ELSE 2 END, p.planned_end_date
        """, args
    )
    clients = fetch_all("SELECT id, name FROM clients WHERE deleted_at IS NULL ORDER BY name")
    return render_template(
        "projects/list.html",
        projects=projects,
        clients=clients,
        selected_client_id=int(client_filter) if client_filter.isdigit() else None,
    )


@bp.route("/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def project_create():
    if request.method == "POST":
        data = request.form
        code = (data.get("code") or "").strip().upper() or _next_project_code()
        if not data.get("name", "").strip():
            flash("El nombre del proyecto u obra es obligatorio.", "danger")
        else:
            try:
                progress_mode = _normalize_progress_mode(data.get("progress_mode"))
                client_id, client_name, client_contact = _resolve_client(data)
                name = data["name"].strip()
                start_date = data.get("start_date") or None
                planned_end_date = data.get("planned_end_date") or None
                budget = data.get("budget") or 0
                status = data.get("status", "planning")

                project_id = execute(
                    """
                    INSERT INTO projects
                    (client_id, code, name, client_name, client_contact, description, location, start_date,
                     planned_end_date, budget, status, progress_mode, project_manager_employee_id)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        client_id, code, name, client_name, client_contact,
                        data.get("description", "").strip() or None,
                        data.get("location", "").strip() or None,
                        start_date, planned_end_date, budget, status, progress_mode,
                        data.get("project_manager_employee_id") or None,
                    ),
                ).lastrowid

                # Crear contrato inicial vinculado al proyecto (Cliente -> Proyecto -> Contrato)
                contract_type = data.get("initial_contract_type") if data.get("initial_contract_type") in CONTRACT_TYPES else "main"
                contract_number = (data.get("initial_contract_number") or "").strip().upper() or _next_contract_code(contract_type)
                contract_name = (data.get("initial_contract_name") or "").strip() or f"Contrato principal · {name}"
                contract_status = "draft" if status == "planning" else status
                contract_id = execute(
                    """
                    INSERT INTO project_contracts
                        (project_id, contract_number, name, contract_type, progress_mode,
                         start_date, planned_end_date, contract_value, status)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                    RETURNING id
                    """,
                    (
                        project_id, contract_number, contract_name, contract_type, progress_mode,
                        start_date, planned_end_date, budget, contract_status,
                    ),
                ).lastrowid

                audit_event(
                    "create",
                    "projects",
                    "projects",
                    project_id,
                    after={
                        "client_id": client_id,
                        "code": code,
                        "name": name,
                        "status": status,
                        "progress_mode": progress_mode,
                        "initial_contract_id": contract_id,
                    },
                )
                flash("Proyecto y contrato inicial creados correctamente.", "success")
                return redirect(url_for("projects.project_detail", project_id=project_id))
            except IntegrityError:
                flash("El código ya existe o los datos no son válidos.", "danger")
    managers = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    clients = fetch_all("SELECT id, name, tax_id, contact_phone FROM clients WHERE deleted_at IS NULL ORDER BY name")
    return render_template(
        "projects/form.html",
        project=None,
        managers=managers,
        clients=clients,
        contract_types=CONTRACT_TYPES,
        suggested_code=_next_project_code(),
        suggested_contract=_next_contract_code("main"),
    )


@bp.route("/<int:project_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def project_edit(project_id):
    project = fetch_one("SELECT * FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    if request.method == "POST":
        data = request.form
        current_mode = project["progress_mode"] if "progress_mode" in project.keys() and project["progress_mode"] else "quantity"
        requested_mode = data.get("progress_mode")
        new_mode = current_mode
        if requested_mode and requested_mode != current_mode:
            if not _is_admin_user():
                audit_event(
                    "progress_mode_change_rejected",
                    "security",
                    "projects",
                    project_id,
                    result="rejected",
                    reason="Solo el administrador puede cambiar el método de avance del proyecto",
                    metadata={"current_mode": current_mode, "requested_mode": requested_mode},
                )
                return render_template("error.html", code=403, message="Solo el administrador puede cambiar el método de avance de un proyecto."), 403
            new_mode = _normalize_progress_mode(requested_mode)
        try:
            client_id, client_name, client_contact = _resolve_client(data)
            execute(
                """
                UPDATE projects SET client_id=%s, code=%s, name=%s, client_name=%s, client_contact=%s, description=%s, location=%s,
                    start_date=%s, planned_end_date=%s, actual_end_date=%s, budget=%s, status=%s,
                    progress_mode=%s, project_manager_employee_id=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id = %s AND deleted_at IS NULL
                """,
                (
                    client_id, data["code"].strip(), data["name"].strip(), client_name, client_contact,
                    data.get("description", "").strip() or None,
                    data.get("location", "").strip() or None, data.get("start_date") or None,
                    data.get("planned_end_date") or None, data.get("actual_end_date") or None,
                    data.get("budget") or 0, data.get("status", "planning"), new_mode,
                    data.get("project_manager_employee_id") or None, project_id,
                ),
            )
            audit_event("update", "projects", "projects", project_id, after={"client_id": client_id, "name": data.get("name"), "status": data.get("status"), "budget": data.get("budget"), "progress_mode": new_mode, "manager": data.get("project_manager_employee_id")})
            flash("Proyecto actualizado.", "success")
            return redirect(url_for("projects.project_detail", project_id=project_id))
        except IntegrityError:
            flash("El código ya existe o los datos no son válidos.", "danger")
    managers = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    clients = fetch_all("SELECT id, name, tax_id, contact_phone FROM clients WHERE deleted_at IS NULL ORDER BY name")
    return render_template(
        "projects/form.html",
        project=project,
        managers=managers,
        clients=clients,
        contract_types=CONTRACT_TYPES,
    )


@bp.get("/<int:project_id>")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "asistente_administrativa", "conductor")
def project_detail(project_id):
    project = fetch_one(
        """
        SELECT p.*,
               COALESCE(cl.name, p.client_name) AS client_display_name,
               cl.tax_id AS client_tax_id,
               cl.contact_name AS client_contact_name,
               cl.contact_phone AS client_contact_phone,
               e.first_name || ' ' || e.last_name AS manager_name
        FROM projects p
        LEFT JOIN clients cl ON cl.id = p.client_id
        LEFT JOIN employees e ON e.id = p.project_manager_employee_id
        WHERE p.id = %s AND p.deleted_at IS NULL
        """,
        (project_id,),
    )
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    allowed, deny_message = _check_project_scope_access(project_id)
    if not allowed:
        return render_template("error.html", code=403, message=deny_message), 403

    raw_contracts = fetch_all(
        """
        SELECT * FROM project_contracts
        WHERE project_id = %s AND deleted_at IS NULL
        ORDER BY CASE contract_type WHEN 'main' THEN 0 ELSE 1 END, id ASC
        """,
        (project_id,),
    )
    phases = fetch_all(
        "SELECT * FROM project_phases WHERE project_id = %s ORDER BY contract_id, sequence",
        (project_id,),
    )

    phases_by_contract = {}
    unassigned_phases = []
    for ph in phases:
        cid = ph["contract_id"] if "contract_id" in ph.keys() else None
        if cid is not None:
            phases_by_contract.setdefault(cid, []).append(ph)
        else:
            unassigned_phases.append(ph)

    contracts = []
    total_contract_value = 0.0
    for c in raw_contracts:
        c_dict = dict(c)
        c_phases = phases_by_contract.get(c["id"], [])
        if c_phases:
            c_dict["progress"] = round(sum(float(p["progress_percent"] or 0) for p in c_phases) / len(c_phases), 1)
        else:
            c_dict["progress"] = 0.0
        c_dict["phases"] = c_phases
        total_contract_value += float(c["contract_value"] or 0)
        contracts.append(c_dict)

    assignments = fetch_all(
        """
        SELECT pa.role, pa.assigned_from, pa.assigned_to,
               CASE WHEN pa.employee_id IS NOT NULL THEN e.first_name || ' ' || e.last_name
                    WHEN pa.contractor_id IS NOT NULL THEN c.legal_name
                    WHEN pa.crew_id IS NOT NULL THEN cr.name END AS resource_name
        FROM project_assignments pa
        LEFT JOIN employees e ON e.id = pa.employee_id
        LEFT JOIN contractors c ON c.id = pa.contractor_id
        LEFT JOIN crews cr ON cr.id = pa.crew_id
        WHERE pa.project_id = %s
        ORDER BY pa.id DESC
        """,
        (project_id,),
    )
    project_crews = fetch_all(
        """
        SELECT c.id, c.name, c.project_phase_id, c.status,
               e.first_name || ' ' || e.last_name AS supervisor_name,
               (SELECT COUNT(*) FROM crew_members cm WHERE cm.crew_id = c.id) AS member_count
        FROM crews c
        LEFT JOIN employees e ON e.id = c.supervisor_employee_id
        WHERE c.project_id = %s AND c.deleted_at IS NULL
        ORDER BY c.name
        """,
        (project_id,),
    )
    crews_by_phase = {}
    for cr in project_crews:
        pid = cr["project_phase_id"] if "project_phase_id" in cr.keys() else None
        if pid is not None:
            crews_by_phase.setdefault(pid, []).append(cr)

    employees = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    contractors = fetch_all("SELECT id, legal_name AS name FROM contractors WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    crews = fetch_all("SELECT id, name FROM crews WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    project_documents = fetch_all(
        """
        SELECT d.*, u.full_name AS uploader_name
        FROM project_documents d
        LEFT JOIN users u ON u.id = d.uploaded_by
        WHERE d.project_id = %s AND d.deleted_at IS NULL
        ORDER BY COALESCE(d.doc_date, d.created_at) DESC, d.id DESC
        """,
        (project_id,),
    )
    return render_template(
        "projects/detail.html",
        project=project,
        contracts=contracts,
        unassigned_phases=unassigned_phases,
        phases=phases,
        crews_by_phase=crews_by_phase,
        total_contract_value=total_contract_value,
        assignments=assignments,
        employees=employees,
        contractors=contractors,
        crews=crews,
        project_documents=project_documents,
        doc_categories=PROJECT_DOC_CATEGORIES,
        today_iso=date.today().isoformat(),
        progress_modes=PROGRESS_MODES,
        contract_types=CONTRACT_TYPES,
        contract_statuses=CONTRACT_STATUSES,
        project_progress_mode=(project["progress_mode"] if "progress_mode" in project.keys() and project["progress_mode"] else "quantity"),
    )


# ── DOCUMENTACIÓN DEL PROYECTO (Facturas, Actas, Dossieres, Planos, etc.) ─────

@bp.post("/<int:project_id>/documentos")
@login_required
@roles_required(*PROJECT_DOC_UPLOAD_ROLES)
def project_document_upload(project_id):
    allowed, deny_message = _check_project_scope_access(project_id)
    if not allowed:
        audit_event(
            "authorization_denied",
            "security",
            "project_documents",
            project_id,
            result="rejected",
            reason=deny_message,
            metadata={"project_id": project_id, "path": request.path, "method": request.method},
        )
        return render_template("error.html", code=403, message=deny_message), 403
    project = fetch_one("SELECT id, code FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    file_obj = request.files.get("document_file")
    if not file_obj or not file_obj.filename:
        flash("Selecciona un archivo para subir al proyecto.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id) + "#documentacion")

    original_name = secure_filename(file_obj.filename) or "documento.pdf"
    ext = Path(original_name).suffix.lower()
    if ext not in PROJECT_DOC_ALLOWED_EXT:
        flash("Tipo de archivo no permitido. Usa PDF, imagen, Excel, Word, CSV o ZIP.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id) + "#documentacion")

    category = (request.form.get("category") or "otro").strip().lower()
    if category not in PROJECT_DOC_CATEGORIES:
        category = "otro"
    title = (request.form.get("title") or "").strip() or Path(original_name).stem.replace("_", " ")
    reference_code = (request.form.get("reference_code") or "").strip() or None
    doc_date = (request.form.get("doc_date") or "").strip() or date.today().isoformat()
    notes = (request.form.get("notes") or "").strip() or None

    stored_name = f"pry_{project_id}_{category}_{uuid.uuid4().hex[:10]}{ext}"
    dest = _project_docs_folder() / stored_name
    file_obj.save(dest)
    file_size = dest.stat().st_size if dest.exists() else 0

    created = execute(
        """
        INSERT INTO project_documents
            (project_id, category, title, reference_code, doc_date, notes,
             original_name, stored_name, mime_type, file_size, uploaded_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            project_id, category, title, reference_code, doc_date, notes,
            original_name, stored_name, file_obj.mimetype or "application/octet-stream",
            file_size, g.user["id"],
        ),
    )
    audit_event(
        "upload_project_document",
        "projects",
        "project_documents",
        created.lastrowid,
        after={"project_id": project_id, "category": category, "title": title, "reference_code": reference_code},
    )
    flash(f"Documento '{title}' guardado en {PROJECT_DOC_CATEGORIES[category]}.", "success")
    return redirect(url_for("projects.project_detail", project_id=project_id) + "#documentacion")


@bp.get("/<int:project_id>/documentos/<int:doc_id>/descargar")
@login_required
@roles_required(*PROJECT_DOC_DOWNLOAD_ROLES)
def project_document_download(project_id, doc_id):
    allowed, deny_message = _check_project_scope_access(project_id)
    if not allowed:
        audit_event(
            "authorization_denied",
            "security",
            "project_documents",
            doc_id,
            result="rejected",
            reason=deny_message,
            metadata={"project_id": project_id, "path": request.path, "method": request.method},
        )
        return render_template("error.html", code=403, message=deny_message), 403
    doc = fetch_one(
        """
        SELECT d.*
        FROM project_documents d
        JOIN projects p ON p.id = d.project_id
        WHERE d.id = %s AND d.project_id = %s
          AND d.deleted_at IS NULL AND p.deleted_at IS NULL
        """,
        (doc_id, project_id),
    )
    if doc is None:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    safe_inline_mimes = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    ext = Path(doc["stored_name"] or "").suffix.lower()
    safe_mime = safe_inline_mimes.get(ext)
    return send_from_directory(
        _project_docs_folder(),
        doc["stored_name"],
        as_attachment=safe_mime is None,
        download_name=doc["original_name"],
        mimetype=safe_mime or "application/octet-stream",
    )


@bp.post("/<int:project_id>/documentos/<int:doc_id>/eliminar")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "asistente_administrativa", "rrhh")
def project_document_delete(project_id, doc_id):
    doc = fetch_one(
        "SELECT * FROM project_documents WHERE id = %s AND project_id = %s AND deleted_at IS NULL",
        (doc_id, project_id),
    )
    if doc is None:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    execute("UPDATE project_documents SET deleted_at = CURRENT_TIMESTAMP WHERE id = %s", (doc_id,))
    audit_event(
        "delete_project_document",
        "projects",
        "project_documents",
        doc_id,
        before={"project_id": project_id, "title": doc["title"], "category": doc["category"]},
    )
    flash("Documento retirado del expediente del proyecto.", "success")
    return redirect(url_for("projects.project_detail", project_id=project_id) + "#documentacion")


# ── CONTRATOS (Nivel 3) ───────────────────────────────────────────────────────

@bp.post("/<int:project_id>/contratos")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def contract_create(project_id):
    project = fetch_one("SELECT id, progress_mode FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    data = request.form
    contract_type = data.get("contract_type") if data.get("contract_type") in CONTRACT_TYPES else "main"
    contract_number = (data.get("contract_number") or "").strip().upper() or _next_contract_code(contract_type)
    name = (data.get("name") or "").strip()
    if not name:
        flash("El nombre o alcance del contrato es obligatorio.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))

    status = data.get("status") if data.get("status") in CONTRACT_STATUSES else "active"
    progress_mode = _normalize_progress_mode(data.get("progress_mode") or project["progress_mode"])
    try:
        contract_value = float(data.get("contract_value") or 0)
        if contract_value < 0:
            raise ValueError("El valor del contrato no puede ser negativo.")
        contract_id = execute(
            """
            INSERT INTO project_contracts
                (project_id, contract_number, name, contract_type, progress_mode,
                 start_date, planned_end_date, contract_value, status, notes)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                project_id,
                contract_number,
                name,
                contract_type,
                progress_mode,
                data.get("start_date") or None,
                data.get("planned_end_date") or None,
                contract_value,
                status,
                (data.get("notes") or "").strip() or None,
            ),
        ).lastrowid
        audit_event(
            "create",
            "projects",
            "project_contracts",
            contract_id,
            after={
                "project_id": project_id,
                "contract_number": contract_number,
                "contract_type": contract_type,
                "progress_mode": progress_mode,
                "contract_value": contract_value,
            },
        )
        flash(f"Contrato {contract_number} agregado al proyecto.", "success")
    except (IntegrityError, ValueError) as exc:
        flash(f"No se pudo crear el contrato: {exc}", "danger")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/contratos/<int:contract_id>/metodo-avance")
@login_required
def contract_progress_mode_update(project_id, contract_id):
    if not _is_admin_user():
        audit_event(
            "progress_mode_change_rejected",
            "security",
            "project_contracts",
            contract_id,
            result="rejected",
            reason="Solo el administrador puede cambiar el método de avance del contrato",
            metadata={"project_id": project_id},
        )
        return render_template("error.html", code=403, message="Solo el administrador puede cambiar el método de avance de un contrato."), 403

    contract = fetch_one(
        "SELECT id, progress_mode FROM project_contracts WHERE id = %s AND project_id = %s AND deleted_at IS NULL",
        (contract_id, project_id),
    )
    if contract is None:
        return render_template("error.html", code=404, message="Contrato no encontrado."), 404

    requested = (request.form.get("progress_mode") or "").strip().lower()
    if requested not in PROGRESS_MODES:
        flash("Selecciona un método de avance válido (Cantidades ejecutadas o Tiempo pactado).", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))

    before_mode = contract["progress_mode"] or "quantity"
    execute(
        "UPDATE project_contracts SET progress_mode = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (requested, contract_id),
    )
    audit_event(
        "change_progress_mode",
        "projects",
        "project_contracts",
        contract_id,
        metadata={"project_id": project_id, "before": before_mode, "after": requested},
    )
    flash(f"Método de avance del contrato actualizado a: {PROGRESS_MODES[requested]}.", "success")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/metodo-avance")
@login_required
def project_progress_mode_update(project_id):
    if not _is_admin_user():
        audit_event(
            "progress_mode_change_rejected",
            "security",
            "projects",
            project_id,
            result="rejected",
            reason="Solo el administrador puede cambiar el método de avance del proyecto",
        )
        return render_template("error.html", code=403, message="Solo el administrador puede cambiar el método de avance de un proyecto."), 403

    project = fetch_one("SELECT id, progress_mode FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404

    requested = (request.form.get("progress_mode") or "").strip().lower()
    if requested not in PROGRESS_MODES:
        flash("Selecciona un método de avance válido (Cantidades ejecutadas o Tiempo pactado).", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))

    before_mode = project["progress_mode"] or "quantity"
    execute(
        "UPDATE projects SET progress_mode = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (requested, project_id),
    )
    execute(
        "UPDATE project_contracts SET progress_mode = %s, updated_at = CURRENT_TIMESTAMP WHERE project_id = %s AND deleted_at IS NULL",
        (requested, project_id),
    )
    audit_event(
        "change_progress_mode",
        "projects",
        "projects",
        project_id,
        metadata={"before": before_mode, "after": requested},
    )
    flash(f"Método de avance cambiado a: {PROGRESS_MODES[requested]}.", "success")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/eliminar")
@login_required
@roles_required("admin", "gerencia")
def project_delete(project_id):
    if not delete_confirmation(request):
        flash("Debes confirmar la eliminación.", "warning")
    elif soft_delete_entity("projects", project_id):
        flash("Proyecto eliminado de forma lógica.", "success")
    else:
        flash("El proyecto no existe o ya fue eliminado.", "warning")
    return redirect(url_for("projects.project_list"))


# ── FASES / FRENTES (Nivel 4) ─────────────────────────────────────────────────

@bp.post("/<int:project_id>/fases")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def phase_create(project_id):
    project = fetch_one("SELECT id, progress_mode FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    data = request.form

    # Determinar contrato destino (explicito o contrato principal del proyecto)
    raw_contract_id = (data.get("contract_id") or "").strip()
    if raw_contract_id:
        contract = fetch_one(
            "SELECT * FROM project_contracts WHERE id = %s AND project_id = %s AND deleted_at IS NULL",
            (raw_contract_id, project_id),
        )
        if contract is None:
            flash("El contrato seleccionado no pertenece a este proyecto.", "danger")
            return redirect(url_for("projects.project_detail", project_id=project_id))
    else:
        contract = _get_primary_contract(project_id)

    contract_id = contract["id"] if contract else None
    mode = (
        contract["progress_mode"]
        if contract and contract["progress_mode"] in PROGRESS_MODES
        else (project["progress_mode"] if "progress_mode" in project.keys() and project["progress_mode"] else "quantity")
    )

    requested_method = (data.get("progress_method") or mode).strip().lower()
    if requested_method != mode:
        flash(
            f"Este contrato/proyecto solo permite registrar avance por '{PROGRESS_MODES[mode]}'. No se pueden combinar ambos métodos.",
            "danger",
        )
        return redirect(url_for("projects.project_detail", project_id=project_id))

    try:
        name = data.get("name", "").strip()
        if not name:
            raise ValueError("El nombre de la fase o frente es obligatorio.")

        if mode == "quantity":
            planned_quantity = float(data.get("planned_quantity") or 0)
            executed_quantity = float(data.get("executed_quantity") or 0)
            unit = data.get("unit", "").strip() or "und"
            if planned_quantity <= 0 or executed_quantity < 0:
                raise ValueError("La cantidad contratada debe ser mayor que cero y la ejecutada no puede ser negativa.")
            progress = min(100.0, max(0.0, (executed_quantity / planned_quantity) * 100.0))
            planned_start = data.get("planned_start") or None
            planned_end = data.get("planned_end") or None
        else:
            planned_start = data.get("planned_start") or None
            planned_end = data.get("planned_end") or None
            progress, planned_quantity, executed_quantity = _compute_time_progress(
                planned_start, planned_end, data.get("executed_days")
            )
            unit = "días"

        next_seq_row = fetch_one(
            "SELECT COALESCE(MAX(sequence), 0) + 1 AS next_seq FROM project_phases WHERE project_id = %s",
            (project_id,),
        )
        default_seq = int(next_seq_row["next_seq"]) if next_seq_row else 1
        raw_seq = (data.get("sequence") or "").strip()
        sequence = int(raw_seq) if raw_seq.isdigit() and int(raw_seq) > 0 else default_seq
        if fetch_one("SELECT 1 FROM project_phases WHERE project_id = %s AND sequence = %s", (project_id, sequence)):
            sequence = default_seq

        phase_id = execute(
            """
            INSERT INTO project_phases
            (project_id, contract_id, name, sequence, planned_start, planned_end, progress_percent, status,
             progress_method, unit, planned_quantity, executed_quantity, planned_value, executed_value)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, NULL, NULL)
            RETURNING id
            """,
            (
                project_id, contract_id, name, sequence,
                planned_start, planned_end,
                round(progress, 2), "completed" if progress >= 100 else data.get("status", "in_progress"),
                mode, unit,
                planned_quantity, executed_quantity,
            ),
        ).lastrowid
        audit_event(
            "create",
            "projects",
            "project_phases",
            phase_id,
            metadata={
                "project_id": project_id,
                "contract_id": contract_id,
                "progress_method": mode,
                "progress_percent": round(progress, 2),
            },
        )
        flash("Fase/frente y avance registrados correctamente.", "success")
    except (IntegrityError, ValueError) as exc:
        flash(f"No se pudo agregar la fase: {exc}", "danger")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/fases/<int:phase_id>/avance")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def phase_update_progress(project_id, phase_id):
    project = fetch_one("SELECT id, progress_mode FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,))
    phase = fetch_one("SELECT * FROM project_phases WHERE id = %s AND project_id = %s", (phase_id, project_id))
    if project is None or phase is None:
        return render_template("error.html", code=404, message="Proyecto o fase no encontrados."), 404

    contract = None
    if "contract_id" in phase.keys() and phase["contract_id"]:
        contract = fetch_one("SELECT progress_mode FROM project_contracts WHERE id = %s AND deleted_at IS NULL", (phase["contract_id"],))

    mode = (
        contract["progress_mode"]
        if contract and contract["progress_mode"] in PROGRESS_MODES
        else (project["progress_mode"] if "progress_mode" in project.keys() and project["progress_mode"] else "quantity")
    )
    data = request.form
    try:
        if mode == "quantity":
            planned_quantity = float(data.get("planned_quantity") or phase["planned_quantity"] or 0)
            executed_quantity = float(data.get("executed_quantity") or 0)
            if planned_quantity <= 0 or executed_quantity < 0:
                raise ValueError("La cantidad contratada debe ser mayor que cero y la ejecutada no puede ser negativa.")
            progress = min(100.0, max(0.0, (executed_quantity / planned_quantity) * 100.0))
            execute(
                """
                UPDATE project_phases
                SET progress_method = 'quantity', planned_quantity = %s, executed_quantity = %s,
                    progress_percent = %s, status = %s
                WHERE id = %s
                """,
                (planned_quantity, executed_quantity, round(progress, 2), "completed" if progress >= 100 else "in_progress", phase_id),
            )
        else:
            planned_start = data.get("planned_start") or phase["planned_start"]
            planned_end = data.get("planned_end") or phase["planned_end"]
            progress, planned_days, exec_days = _compute_time_progress(
                planned_start, planned_end, data.get("executed_days")
            )
            execute(
                """
                UPDATE project_phases
                SET progress_method = 'time', planned_start = %s, planned_end = %s,
                    unit = 'días', planned_quantity = %s, executed_quantity = %s,
                    progress_percent = %s, status = %s
                WHERE id = %s
                """,
                (planned_start, planned_end, planned_days, exec_days, round(progress, 2), "completed" if progress >= 100 else "in_progress", phase_id),
            )
        audit_event(
            "update_progress",
            "projects",
            "project_phases",
            phase_id,
            metadata={"project_id": project_id, "progress_method": mode, "progress_percent": round(progress, 2)},
        )
        flash("Avance actualizado correctamente.", "success")
    except ValueError as exc:
        flash(f"No se pudo actualizar el avance: {exc}", "danger")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/fases/<int:phase_id>/vincular-cuadrilla")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def phase_assign_crew(project_id, phase_id):
    phase = fetch_one(
        """
        SELECT ph.id, ph.name, ph.project_id
        FROM project_phases ph
        JOIN projects p ON p.id = ph.project_id AND p.deleted_at IS NULL
        WHERE ph.id = %s AND ph.project_id = %s
        """,
        (phase_id, project_id),
    )
    if phase is None:
        return render_template("error.html", code=404, message="Frente o proyecto no encontrado."), 404
    crew_id = (request.form.get("crew_id") or "").strip()
    crew = fetch_one("SELECT id, name FROM crews WHERE id = %s AND status = 'active' AND deleted_at IS NULL", (crew_id,)) if crew_id.isdigit() else None
    if crew is None:
        flash("Selecciona una cuadrilla activa válida.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))
    execute(
        "UPDATE crews SET project_id = %s, project_phase_id = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (project_id, phase_id, crew["id"]),
    )
    audit_event(
        "assign_crew_phase",
        "projects",
        "crews",
        crew["id"],
        after={"project_id": project_id, "project_phase_id": phase_id, "phase_name": phase["name"]},
    )
    flash(f"Cuadrilla '{crew['name']}' vinculada al frente '{phase['name']}'.", "success")
    return redirect(url_for("projects.project_detail", project_id=project_id))


@bp.post("/<int:project_id>/asignaciones")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def assignment_create(project_id):
    project = fetch_one("SELECT id FROM projects WHERE id=%s AND deleted_at IS NULL", (project_id,))
    if project is None:
        return render_template("error.html", code=404, message="Proyecto no encontrado."), 404
    resource_type = request.form.get("resource_type")
    resource_id = request.form.get("resource_id")
    if resource_type not in {"employee", "contractor", "crew"} or not resource_id:
        flash("Selecciona un recurso válido.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))
    column = {"employee": "employee_id", "contractor": "contractor_id", "crew": "crew_id"}[resource_type]
    source_table = {"employee": "employees", "contractor": "contractors", "crew": "crews"}[resource_type]
    resource = fetch_one(
        f"SELECT id FROM {source_table} WHERE id=%s AND status='active' AND deleted_at IS NULL",
        (resource_id,),
    )
    if resource is None:
        flash("El recurso seleccionado no está activo o no corresponde al tipo indicado.", "danger")
        return redirect(url_for("projects.project_detail", project_id=project_id))
    try:
        assignment_id = execute(
            f"INSERT INTO project_assignments (project_id, {column}, role, assigned_from, assigned_to) VALUES (%s, %s, %s, %s, %s) RETURNING id",
            (
                project_id, resource_id, request.form.get("role", "").strip() or None,
                request.form.get("assigned_from") or None, request.form.get("assigned_to") or None,
            ),
        ).lastrowid
        audit_event("create", "projects", "project_assignments", assignment_id, metadata={"project_id": project_id, "resource_type": resource_type})
        flash("Recurso asignado al proyecto.", "success")
    except IntegrityError:
        flash("No se pudo asignar el recurso. Verifica los datos.", "danger")
    return redirect(url_for("projects.project_detail", project_id=project_id))
