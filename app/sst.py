import csv
import hmac
import io
import json
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, Response, current_app, flash, g, jsonify, redirect, render_template, request, url_for

from .db import IntegrityError, execute, fetch_all, fetch_one
from .utils import access_required, audit_event, login_required, roles_required

bp = Blueprint("sst", __name__)

REPORT_TYPES = {
    "sst_incident": "Incidente SST",
    "near_miss": "Casi accidente",
    "vehicle": "Novedad del vehículo",
    "maintenance": "Mantenimiento o falla mecánica",
    "traffic": "Novedad vial o de tránsito",
    "documentation": "Documentación o vencimiento",
    "operational": "Novedad operativa",
    "personnel": "Novedad con personal",
    "other": "Otra novedad",
}


def dashboard_data():
    compliance = float(
        fetch_one(
            "SELECT ROUND(COALESCE(AVG(compliance_percent), 0), 1) AS value FROM sst_inspections"
        )["value"]
        or 0
    )
    cutoff_dt = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    cutoff_date = (date.today() - timedelta(days=30)).isoformat()
    return {
        "compliance_percent": compliance,
        "open_incidents": fetch_one("SELECT COUNT(*) AS value FROM sst_incidents WHERE status <> 'closed'")["value"],
        "critical_events_30d": fetch_one(
            """
            SELECT COUNT(*) AS value FROM telemetry_events
            WHERE severity IN ('high', 'critical') AND occurred_at >= %s
            """,
            (cutoff_dt,),
        )["value"],
        "inspections_30d": fetch_one(
            "SELECT COUNT(*) AS value FROM sst_inspections WHERE inspection_date >= %s",
            (cutoff_date,),
        )["value"],
        "recent_events": [dict(row) for row in fetch_all(
            """
            SELECT id, source_type, device_id, event_type, severity, occurred_at, received_at
            FROM telemetry_events ORDER BY received_at DESC LIMIT 12
            """
        )],
        "recent_inspections": [dict(row) for row in fetch_all(
            """
            SELECT si.id, si.inspection_date, si.compliance_percent, si.status,
                   p.code AS project_code, u.full_name AS inspector_name
            FROM sst_inspections si
            LEFT JOIN projects p ON p.id = si.project_id
            LEFT JOIN users u ON u.id = si.inspector_user_id
            ORDER BY si.inspection_date DESC, si.id DESC LIMIT 6
            """
        )],
        "recent_incidents": [dict(row) for row in fetch_all(
            """
            SELECT si.id, si.report_type, si.incident_type, si.severity, si.occurred_at, si.status,
                   p.code AS project_code
            FROM sst_incidents si LEFT JOIN projects p ON p.id = si.project_id
            ORDER BY si.occurred_at DESC, si.id DESC LIMIT 6
            """
        )],
        "pending_incapacities": (
            [dict(row) for row in fetch_all(
                """
                SELECT ar.id, 'attendance' AS origin, ar.attendance_date AS event_date,
                       ar.notes, ar.support_document_name, ar.support_stored_name,
                       e.identification_number, e.first_name || ' ' || e.last_name AS employee_name
                FROM attendance_records ar
                JOIN employees e ON e.id = ar.employee_id AND e.deleted_at IS NULL
                WHERE ar.status = 'incapacity' AND ar.validation_status = 'pending'
                ORDER BY ar.attendance_date DESC LIMIT 30
                """
            )]
            + [dict(row) for row in fetch_all(
                """
                SELECT cn.id, 'cutoff' AS origin, cn.start_date AS event_date,
                       cn.notes, cn.support_document_name, cn.support_stored_name,
                       e.identification_number, e.first_name || ' ' || e.last_name AS employee_name
                FROM hr_cutoff_novelties cn
                JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
                WHERE cn.novelty_type = 'incapacidad' AND cn.status = 'pending'
                ORDER BY cn.start_date DESC LIMIT 30
                """
            )]
        ),
        "pending_resignations": [dict(row) for row in fetch_all(
            """
            SELECT cn.id, cn.start_date AS event_date, cn.notes,
                   cn.support_document_name, cn.support_stored_name,
                   e.identification_number, e.first_name || ' ' || e.last_name AS employee_name,
                   e.position
            FROM hr_cutoff_novelties cn
            JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
            WHERE cn.novelty_type = 'renuncia' AND cn.status = 'pending'
            ORDER BY cn.start_date DESC LIMIT 30
            """
        )],
    }


SEVERITY_LABELS = {
    "critical": "Crítica",
    "high": "Alta",
    "medium": "Media",
    "low": "Baja",
}

STATUS_LABELS = {
    "open": "Abierta",
    "investigating": "En gestión",
    "closed": "Cerrada",
}


def _novedades_scope_sql():
    roles = {row["name"] for row in g.get("user_roles", [])}
    full_roles = {"admin", "gerencia", "coordinador_operativo", "sst", "supervisor_sst", "asistente_administrativa", "rrhh"}
    if roles & full_roles:
        return "", []
    if "supervisor_operaciones" in roles:
        emp = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        emp_id = emp["id"] if emp else -1
        return (
            " AND (si.reported_by_user_id = %s OR si.project_id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id = %s AND c.deleted_at IS NULL))",
            [g.user["id"], emp_id],
        )
    return " AND si.reported_by_user_id = %s", [g.user["id"]]


@bp.get("/novedades")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst", "asistente_administrativa", "rrhh", "conductor")
def novedades_panel():
    scope_sql, args = _novedades_scope_sql()
    status_filter = (request.args.get("status") or "").strip()
    severity_filter = (request.args.get("severity") or "").strip()
    type_filter = (request.args.get("report_type") or "").strip()
    project_filter = (request.args.get("project_id") or "").strip()

    filters_sql = ""
    filter_args = list(args)
    if status_filter in STATUS_LABELS:
        filters_sql += " AND si.status = %s"
        filter_args.append(status_filter)
    if severity_filter in SEVERITY_LABELS:
        filters_sql += " AND si.severity = %s"
        filter_args.append(severity_filter)
    if type_filter in REPORT_TYPES:
        filters_sql += " AND si.report_type = %s"
        filter_args.append(type_filter)
    if project_filter.isdigit():
        filters_sql += " AND si.project_id = %s"
        filter_args.append(int(project_filter))

    novedades = fetch_all(
        """
        SELECT si.*,
               p.code AS project_code, p.name AS project_name,
               e.first_name || ' ' || e.last_name AS employee_name,
               u_rep.full_name AS reporter_name,
               u_asg.full_name AS assignee_name,
               u_res.full_name AS resolver_name
        FROM sst_incidents si
        LEFT JOIN projects p ON p.id = si.project_id
        LEFT JOIN employees e ON e.id = si.employee_id
        LEFT JOIN users u_rep ON u_rep.id = si.reported_by_user_id
        LEFT JOIN users u_asg ON u_asg.id = si.assigned_to_user_id
        LEFT JOIN users u_res ON u_res.id = si.resolved_by_user_id
        WHERE 1=1
        """ + scope_sql + filters_sql + """
        ORDER BY CASE si.status WHEN 'open' THEN 0 WHEN 'investigating' THEN 1 ELSE 2 END,
                 CASE si.severity WHEN 'critical' THEN 0 WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
                 si.occurred_at DESC, si.id DESC
        LIMIT 120
        """,
        filter_args,
    )

    all_scoped = fetch_all(
        "SELECT si.status, si.severity, si.resolved_at, si.occurred_at FROM sst_incidents si WHERE 1=1" + scope_sql,
        args,
    )
    cutoff_30 = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    kpis = {
        "open_count": sum(1 for r in all_scoped if r["status"] == "open"),
        "investigating_count": sum(1 for r in all_scoped if r["status"] == "investigating"),
        "critical_active_count": sum(1 for r in all_scoped if r["status"] != "closed" and r["severity"] in {"critical", "high"}),
        "closed_30d_count": sum(1 for r in all_scoped if r["status"] == "closed" and (r["resolved_at"] or r["occurred_at"] or "") >= cutoff_30),
    }

    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    assignable_users = fetch_all(
        """
        SELECT DISTINCT u.id, u.full_name
        FROM users u
        JOIN user_roles ur ON ur.user_id = u.id
        JOIN roles r ON r.id = ur.role_id
        WHERE u.is_active = 1
          AND r.name IN ('admin', 'gerencia', 'coordinador_operativo', 'supervisor_operaciones', 'sst', 'supervisor_sst', 'rrhh')
        ORDER BY u.full_name
        """
    )
    can_manage_novedades = bool(
        {row["name"] for row in g.get("user_roles", [])}
        & {"admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst"}
    )
    return render_template(
        "sst/novedades.html",
        novedades=novedades,
        kpis=kpis,
        projects=projects,
        assignable_users=assignable_users,
        report_types=REPORT_TYPES,
        severity_labels=SEVERITY_LABELS,
        status_labels=STATUS_LABELS,
        can_manage_novedades=can_manage_novedades,
        filters={
            "status": status_filter,
            "severity": severity_filter,
            "report_type": type_filter,
            "project_id": project_filter,
        },
    )


@bp.post("/novedades/<int:incident_id>/gestionar")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def novedad_manage(incident_id):
    incident = fetch_one("SELECT * FROM sst_incidents WHERE id = %s", (incident_id,))
    if incident is None:
        return render_template("error.html", code=404, message="Novedad no encontrada."), 404
    status = request.form.get("status", incident["status"])
    if status not in STATUS_LABELS:
        flash("Estado de novedad no válido.", "danger")
        return redirect(url_for("sst.novedades_panel"))
    assigned_to = request.form.get("assigned_to_user_id") or None
    resolution_notes = (request.form.get("resolution_notes") or "").strip() or incident["resolution_notes"]
    resolved_at = datetime.now(timezone.utc).isoformat(timespec="minutes") if status == "closed" else None
    resolved_by = g.user["id"] if status == "closed" else None

    execute(
        """
        UPDATE sst_incidents
        SET status = %s, assigned_to_user_id = %s, resolution_notes = %s,
            resolved_at = CASE WHEN %s = 'closed' THEN COALESCE(%s, resolved_at) ELSE NULL END,
            resolved_by_user_id = CASE WHEN %s = 'closed' THEN COALESCE(%s, resolved_by_user_id) ELSE NULL END
        WHERE id = %s
        """,
        (status, assigned_to, resolution_notes, status, resolved_at, status, resolved_by, incident_id),
    )
    audit_event(
        "manage_novedad",
        "sst",
        "sst_incidents",
        incident_id,
        before={"status": incident["status"], "assigned_to_user_id": incident["assigned_to_user_id"]},
        after={"status": status, "assigned_to_user_id": assigned_to, "resolution_notes": resolution_notes},
    )
    flash("Gestión de la novedad actualizada.", "success")
    return redirect(url_for("sst.novedades_panel"))


@bp.get("/novedades/exportar.csv")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "sst", "supervisor_sst", "asistente_administrativa", "rrhh")
def novedades_export_csv():
    rows = fetch_all(
        """
        SELECT si.id, si.occurred_at, si.report_type, si.severity, si.status, si.description,
               si.resolution_notes, si.resolved_at,
               p.code AS project_code,
               e.first_name || ' ' || e.last_name AS employee_name,
               u_rep.full_name AS reporter_name,
               u_asg.full_name AS assignee_name
        FROM sst_incidents si
        LEFT JOIN projects p ON p.id = si.project_id
        LEFT JOIN employees e ON e.id = si.employee_id
        LEFT JOIN users u_rep ON u_rep.id = si.reported_by_user_id
        LEFT JOIN users u_asg ON u_asg.id = si.assigned_to_user_id
        ORDER BY si.occurred_at DESC, si.id DESC
        """
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["ID", "Fecha", "Tipo", "Severidad", "Estado", "Proyecto", "Colaborador", "Reportó", "Responsable", "Descripción", "Resolución", "Fecha cierre"])
    from .utils import csv_safe_row
    for r in rows:
        writer.writerow(csv_safe_row([
            r["id"], r["occurred_at"], REPORT_TYPES.get(r["report_type"], r["report_type"]),
            SEVERITY_LABELS.get(r["severity"], r["severity"]),
            STATUS_LABELS.get(r["status"], r["status"]),
            r["project_code"] or "", r["employee_name"] or "", r["reporter_name"] or "",
            r["assignee_name"] or "", r["description"] or "", r["resolution_notes"] or "",
            r["resolved_at"] or "",
        ]))
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=panel_novedades.csv"},
    )


@bp.get("/sst")
@login_required
@access_required(
    roles=("admin", "gerencia", "sst", "supervisor_sst", "operaciones", "coordinador_operativo", "asistente_administrativa"),
    permissions=("sst.validate_incapacities",),
    functions=("sst.incapacidades", "sst.novedades"),
)
def dashboard():
    from .utils import has_permission
    roles = {row["name"] for row in g.get("user_roles", [])}
    return render_template(
        "sst/dashboard.html",
        data=dashboard_data(),
        report_types=REPORT_TYPES,
        can_validate_incapacity=has_permission("sst.validate_incapacities"),
        can_upload_support=bool(roles & {"admin", "gerencia", "asistente_administrativa", "rrhh", "sst", "supervisor_sst", "coordinador_operativo"}),
    )


@bp.get("/api/sst/dashboard")
@login_required
@access_required(
    roles=("admin", "gerencia", "sst", "supervisor_sst", "operaciones", "coordinador_operativo"),
    permissions=("sst.validate_incapacities",),
    functions=("sst.incapacidades", "sst.novedades"),
)
def dashboard_api():
    return jsonify(dashboard_data())


@bp.route("/sst/inspecciones/nueva", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "sst", "supervisor_sst", "operaciones", "coordinador_operativo")
def inspection_create():
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    if request.method == "POST":
        try:
            compliance = float(request.form.get("compliance_percent") or 0)
            if not 0 <= compliance <= 100:
                raise ValueError
            created = execute(
                """
                INSERT INTO sst_inspections
                (project_id, inspection_date, inspector_user_id, compliance_percent, findings, status)
                VALUES (%s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    request.form.get("project_id") or None, request.form.get("inspection_date"),
                    g.user["id"], compliance, request.form.get("findings", "").strip() or None,
                    request.form.get("status", "open"),
                ),
            )
            audit_event("create", "sst", "sst_inspections", created.lastrowid, after={"project_id": request.form.get("project_id"), "compliance_percent": compliance})
            flash("Inspección SST registrada.", "success")
            return redirect(url_for("sst.dashboard"))
        except (TypeError, ValueError, IntegrityError):
            flash("Verifica la fecha, el porcentaje y los datos de la inspección.", "danger")
    return render_template("sst/inspection_form.html", projects=projects)


@bp.route("/sst/incidentes/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "sst", "supervisor_sst", "operaciones", "coordinador_operativo", "conductor", "jardinero")
def incident_create():
    roles = {row["name"] for row in g.get("user_roles", [])}
    is_field_only = bool(roles.intersection({"conductor", "jardinero"})) and not bool(
        roles.intersection({"admin", "gerencia", "sst", "supervisor_sst", "coordinador_operativo", "supervisor_operaciones"})
    )
    field_employee = (
        fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        if is_field_only
        else None
    )
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    if field_employee:
        projects = fetch_all("""
            SELECT DISTINCT p.id, p.code, p.name FROM projects p
            LEFT JOIN project_assignments pa ON pa.project_id=p.id AND pa.employee_id=%s
            LEFT JOIN crews c ON c.project_id=p.id AND c.deleted_at IS NULL
            LEFT JOIN crew_members cm ON cm.crew_id=c.id AND cm.employee_id=%s
            WHERE p.deleted_at IS NULL AND (pa.id IS NOT NULL OR cm.id IS NOT NULL) ORDER BY p.code
        """, (field_employee["id"], field_employee["id"]))
    employees = (
        fetch_all("SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE id=%s", (field_employee["id"],))
        if field_employee
        else fetch_all("SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    )
    back_url = (
        url_for("main.driver_home")
        if (is_field_only and "conductor" in roles)
        else (url_for("main.worker_dashboard") if is_field_only else url_for("sst.novedades_panel"))
    )
    default_occurred_at = datetime.now().strftime("%Y-%m-%dT%H:%M")
    if request.method == "POST":
        try:
            project_id = request.form.get("project_id") or None
            report_type = request.form.get("report_type", "sst_incident")
            if report_type not in REPORT_TYPES:
                raise ValueError("Tipo de reporte no válido.")
            if field_employee and project_id:
                allowed_project = fetch_one("""
                    SELECT 1 WHERE EXISTS (SELECT 1 FROM project_assignments WHERE project_id=%s AND employee_id=%s)
                    OR EXISTS (SELECT 1 FROM crews c JOIN crew_members cm ON cm.crew_id=c.id WHERE c.project_id=%s AND cm.employee_id=%s AND c.deleted_at IS NULL)
                """, (project_id, field_employee["id"], project_id, field_employee["id"]))
                if allowed_project is None:
                    raise ValueError("El proyecto no está asignado al colaborador.")
            occurred_at = request.form.get("occurred_at") or datetime.now(timezone.utc).isoformat(timespec="minutes")
            incident_type = request.form.get("incident_type") or ("near_miss" if report_type == "near_miss" else "unsafe_condition")
            created = execute(
                """
                INSERT INTO sst_incidents
                (project_id, employee_id, report_type, incident_type, severity, occurred_at, description, reported_by_user_id, status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'open')
                RETURNING id
                """,
                (
                    project_id,
                    field_employee["id"] if field_employee else request.form.get("employee_id") or None,
                    report_type,
                    incident_type, request.form.get("severity", "medium"),
                    occurred_at, request.form.get("description", "").strip(), g.user["id"],
                ),
            )
            audit_event("create", "sst", "sst_incidents", created.lastrowid, after={"report_type": report_type, "incident_type": incident_type, "severity": request.form.get("severity")})
            flash("Novedad registrada correctamente.", "success")
            return redirect(back_url)
        except (ValueError, IntegrityError):
            flash("Verifica el tipo, severidad y los datos del incidente.", "danger")
    return render_template(
        "sst/incident_form.html",
        projects=projects,
        employees=employees,
        report_types=REPORT_TYPES,
        back_url=back_url,
        is_field_only=is_field_only,
        default_occurred_at=default_occurred_at,
    )


@bp.post("/sst/incidentes/<int:incident_id>/estado")
@login_required
@roles_required("admin", "gerencia", "sst", "supervisor_sst", "operaciones", "coordinador_operativo")
def incident_status(incident_id):
    status = request.form.get("status", "investigating")
    if status not in {"open", "investigating", "closed"}:
        flash("Estado de incidente no válido.", "danger")
    else:
        before = fetch_one("SELECT status FROM sst_incidents WHERE id=%s", (incident_id,))
        execute("UPDATE sst_incidents SET status=%s WHERE id=%s", (status, incident_id))
        audit_event("change_status", "sst", "sst_incidents", incident_id, before=dict(before) if before else None, after={"status": status})
        flash("Estado del incidente actualizado.", "success")
    return redirect(url_for("sst.dashboard"))


def _valid_api_key_or_session():
    configured_key = current_app.config.get("TELEMETRY_API_KEY", "")
    provided_key = request.headers.get("X-API-Key", "")
    if configured_key:
        return bool(provided_key and hmac.compare_digest(configured_key, provided_key))
    return g.get("user") is not None


@bp.post("/api/sst/incidents")
def receive_incident():
    if not _valid_api_key_or_session():
        return jsonify(error="API key inválida"), 401
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="El cuerpo debe ser un objeto JSON"), 400
    required = ("severity", "occurred_at", "description")
    missing = [field for field in required if not payload.get(field)]
    if missing:
        return jsonify(error="Faltan campos obligatorios", fields=missing), 422
    report_type = payload.get("report_type", "sst_incident")
    if report_type not in REPORT_TYPES:
        return jsonify(error="report_type no válido"), 422
    incident_type = payload.get("incident_type", "unsafe_condition")
    if incident_type not in {"near_miss", "accident", "illness", "unsafe_condition"}:
        return jsonify(error="incident_type no válido"), 422
    if payload["severity"] not in {"low", "medium", "high", "critical"}:
        return jsonify(error="severity no válido"), 422
    try:
        incident_id = execute(
            """
            INSERT INTO sst_incidents
            (project_id, employee_id, report_type, incident_type, severity, occurred_at, description, status)
            VALUES (%s, %s, %s, %s, %s, %s, %s, 'open')
            RETURNING id
            """,
            (
                payload.get("project_id"), payload.get("employee_id"), report_type, incident_type,
                payload["severity"], payload["occurred_at"], payload["description"],
            ),
        ).lastrowid
        audit_event("create", "sst", "sst_incidents", incident_id, metadata={"source": "api"})
    except IntegrityError:
        return jsonify(error="project_id o employee_id no válidos"), 422
    return jsonify(id=incident_id, status="accepted"), 201


@bp.post("/api/telemetry")
def receive_telemetry():
    configured_key = current_app.config.get("TELEMETRY_API_KEY", "")
    provided_key = request.headers.get("X-API-Key", "")
    if configured_key:
        if not provided_key or not hmac.compare_digest(configured_key, provided_key):
            return jsonify(error="API key inválida"), 401
    elif g.get("user") is None:
        return jsonify(error="Configura TELEMETRY_API_KEY o autentica la solicitud"), 401

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify(error="El cuerpo debe ser un objeto JSON"), 400
    required = ("source_type", "event_type", "occurred_at")
    missing = [field for field in required if not payload.get(field)]
    if missing:
        return jsonify(error="Faltan campos obligatorios", fields=missing), 422
    if payload.get("severity", "info") not in {"info", "low", "medium", "high", "critical"}:
        return jsonify(error="severity no válido"), 422
    try:
        payload_json = json.dumps(payload.get("payload", payload), ensure_ascii=False)
        event_id = execute(
            """
            INSERT INTO telemetry_events
            (source_type, device_id, project_id, employee_id, event_type, severity,
             latitude, longitude, payload_json, occurred_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (
                payload["source_type"], payload.get("device_id"), payload.get("project_id"),
                payload.get("employee_id"), payload["event_type"], payload.get("severity", "info"),
                payload.get("latitude"), payload.get("longitude"), payload_json, payload["occurred_at"],
            ),
        ).lastrowid
        audit_event("receive", "sst", "telemetry_events", event_id, metadata={"source": "api", "event_type": payload.get("event_type")})
    except (TypeError, ValueError):
        return jsonify(error="El cuerpo JSON no es válido"), 400
    except IntegrityError:
        return jsonify(error="project_id o employee_id no válidos"), 422
    return jsonify(id=event_id, status="accepted"), 201
