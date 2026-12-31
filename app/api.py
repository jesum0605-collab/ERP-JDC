import base64
import csv
import hashlib
import hmac
import ipaddress
import json
import os
import re
import smtplib
import uuid
from datetime import date, datetime, timezone
from email.message import EmailMessage
from io import BytesIO, StringIO
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from flask import Blueprint, current_app, g, jsonify, make_response, request, send_file

from .db import execute, fetch_all, fetch_one
from .utils import DELETE_TARGETS, audit_event, csv_safe, delete_confirmation, login_required, permission_required, roles_required, soft_delete_entity
from .reporting import build_sig_report

bp = Blueprint("api", __name__)


LOOKUP_QUERIES = {
    "employees": """
        SELECT e.id, e.first_name || ' ' || e.last_name AS label,
               e.identification_number AS code, e.position, e.email, e.phone
        FROM employees e
        WHERE e.status='active' AND e.deleted_at IS NULL
          AND (e.first_name || ' ' || e.last_name ILIKE %s
               OR e.identification_number ILIKE %s OR COALESCE(e.position, '') ILIKE %s)
        ORDER BY label LIMIT %s
    """,
    "contractors": """
        SELECT c.id, c.legal_name AS label, c.tax_id AS code,
               c.service_type, c.contact_name, c.email, c.phone
        FROM contractors c
        WHERE c.status='active' AND c.deleted_at IS NULL
          AND (c.legal_name ILIKE %s OR c.tax_id ILIKE %s
               OR COALESCE(c.service_type, '') ILIKE %s)
        ORDER BY label LIMIT %s
    """,
    "crews": """
        SELECT c.id, c.name AS label, c.status,
               e.first_name || ' ' || e.last_name AS supervisor_name
        FROM crews c LEFT JOIN employees e ON e.id=c.supervisor_employee_id
        WHERE c.status='active' AND c.deleted_at IS NULL
          AND (c.name ILIKE %s OR COALESCE(e.first_name || ' ' || e.last_name, '') ILIKE %s)
        ORDER BY label LIMIT %s
    """,
    "projects": """
        SELECT p.id, p.code, p.name AS label, p.client_name, p.location, p.status,
               e.first_name || ' ' || e.last_name AS manager_name,
               (SELECT COUNT(*) FROM project_assignments pa WHERE pa.project_id=p.id) AS assignment_count,
               (SELECT COUNT(*) FROM project_phases ph WHERE ph.project_id=p.id) AS phase_count
        FROM projects p LEFT JOIN employees e ON e.id=p.project_manager_employee_id
        WHERE p.deleted_at IS NULL
          AND (p.code ILIKE %s OR p.name ILIKE %s OR COALESCE(p.client_name, '') ILIKE %s
               OR COALESCE(p.location, '') ILIKE %s)
        ORDER BY CASE p.status WHEN 'active' THEN 0 WHEN 'planning' THEN 1 ELSE 2 END, p.code
        LIMIT %s
    """,
    "materials": """
        SELECT m.id, m.sku AS code, m.name AS label, m.unit, m.current_stock,
               m.minimum_stock, m.unit_cost, m.supplier
        FROM materials m
        WHERE m.status='active' AND m.deleted_at IS NULL
          AND (m.sku ILIKE %s OR m.name ILIKE %s OR COALESCE(m.supplier, '') ILIKE %s)
        ORDER BY label LIMIT %s
    """,
    "equipment": """
        SELECT e.id, e.asset_code AS code, e.name AS label, e.equipment_type,
               e.brand, e.model, e.status, e.location, p.code AS project_code
        FROM equipment e LEFT JOIN projects p ON p.id=e.project_id
        WHERE e.deleted_at IS NULL
          AND (e.asset_code ILIKE %s OR e.name ILIKE %s OR COALESCE(e.brand, '') ILIKE %s
               OR COALESCE(e.location, '') ILIKE %s)
        ORDER BY label LIMIT %s
    """,
}


@bp.get("/api/lookups/<resource>")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst", "conductor")
def lookup(resource):
    query = LOOKUP_QUERIES.get(resource)
    if query is None:
        return jsonify(error="Catálogo no disponible"), 404
    term = request.args.get("q", "").strip()
    pattern = f"%{term}%"
    try:
        limit = min(max(int(request.args.get("limit", 12)), 1), 30)
    except ValueError:
        limit = 12
    user_roles = {row["name"] for row in g.get("user_roles", [])}
    if resource == "employees" and "supervisor_operaciones" in user_roles and not (
        user_roles & {"admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "sst", "supervisor_sst"}
    ):
        sup = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        sup_id = sup["id"] if sup else -1
        scoped_query = """
            SELECT DISTINCT e.id, e.first_name || ' ' || e.last_name AS label,
                   e.identification_number AS code, e.position, e.email, e.phone
            FROM employees e
            JOIN crew_members cm ON cm.employee_id = e.id
            JOIN crews c ON c.id = cm.crew_id
            WHERE e.status='active' AND e.deleted_at IS NULL
              AND c.supervisor_employee_id = %s AND c.deleted_at IS NULL
              AND (e.first_name || ' ' || e.last_name ILIKE %s
                   OR e.identification_number ILIKE %s OR COALESCE(e.position, '') ILIKE %s)
            ORDER BY label LIMIT %s
        """
        return jsonify(items=[dict(row) for row in fetch_all(scoped_query, [sup_id, pattern, pattern, pattern, limit])])
    pattern_count = {"projects": 4, "equipment": 4, "crews": 2}.get(resource, 3)
    args = [pattern] * pattern_count
    args.append(limit)
    return jsonify(items=[dict(row) for row in fetch_all(query, args)])


@bp.get("/api/lookups/references/<catalog_code>")
@login_required
def reference_lookup(catalog_code):
    term = request.args.get("q", "").strip()
    try:
        limit = min(max(int(request.args.get("limit", 30)), 1), 60)
    except ValueError:
        limit = 30
    if term:
        pattern = f"%{term}%"
        rows = fetch_all(
            """SELECT id, code, name, metadata_json
               FROM reference_items
               WHERE catalog_code=%s AND is_active=1
                 AND (code ILIKE %s OR name ILIKE %s)
               ORDER BY sort_order, name LIMIT %s""",
            (catalog_code, pattern, pattern, limit),
        )
    else:
        rows = fetch_all(
            """SELECT id, code, name, metadata_json
               FROM reference_items
               WHERE catalog_code=%s AND is_active=1
               ORDER BY sort_order, name LIMIT %s""",
            (catalog_code, limit),
        )
    return jsonify(items=[dict(row) for row in rows])


@bp.get("/api/records/<resource>/<int:record_id>/context")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst", "conductor")
def record_context(resource, record_id):
    if resource == "project":
        project = fetch_one(
            """
            SELECT p.*, e.first_name || ' ' || e.last_name AS manager_name
            FROM projects p LEFT JOIN employees e ON e.id=p.project_manager_employee_id
            WHERE p.id=%s AND p.deleted_at IS NULL
            """, (record_id,)
        )
        if project is None:
            return jsonify(error="Registro no encontrado"), 404
        return jsonify(
            record=dict(project),
            phases=[dict(row) for row in fetch_all(
                "SELECT name, planned_start, planned_end, progress_percent, status FROM project_phases WHERE project_id=%s ORDER BY sequence LIMIT 8",
                (record_id,),
            )],
            resources=[dict(row) for row in fetch_all(
                """
                SELECT COALESCE(e.first_name || ' ' || e.last_name, c.legal_name, cr.name) AS name,
                       pa.role, pa.assigned_from, pa.assigned_to
                FROM project_assignments pa
                LEFT JOIN employees e ON e.id=pa.employee_id
                LEFT JOIN contractors c ON c.id=pa.contractor_id
                LEFT JOIN crews cr ON cr.id=pa.crew_id
                WHERE pa.project_id=%s ORDER BY pa.id DESC LIMIT 12
                """, (record_id,),
            )],
            equipment=[dict(row) for row in fetch_all(
                "SELECT asset_code, name, status, location FROM equipment WHERE project_id=%s AND deleted_at IS NULL ORDER BY name",
                (record_id,),
            )],
            materials=[dict(row) for row in fetch_all(
                """
                SELECT m.sku, m.name, m.unit,
                       SUM(CASE WHEN im.movement_type IN ('in','return') THEN im.quantity ELSE -im.quantity END) AS quantity
                FROM inventory_movements im JOIN materials m ON m.id=im.material_id
                WHERE im.project_id=%s GROUP BY m.id, m.sku, m.name, m.unit ORDER BY m.name
                """, (record_id,),
            )],
            sst=[dict(row) for row in fetch_all(
                """
                SELECT 'incident' AS record_type, incident_type AS type, severity, occurred_at AS record_date, status
                FROM sst_incidents WHERE project_id=%s
                UNION ALL
                SELECT 'inspection', 'inspection', CAST(compliance_percent AS TEXT), inspection_date, status
                FROM sst_inspections WHERE project_id=%s
                ORDER BY record_date DESC LIMIT 12
                """, (record_id, record_id),
            )],
        )
    if resource == "employee":
        user_roles = {row["name"] for row in g.get("user_roles", [])}
        if not (user_roles & {"admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst"}):
            return jsonify(error="No autorizado"), 403
        employee = fetch_one(
            """
            SELECT id, identification_number, first_name || ' ' || last_name AS name,
                   email, phone, position, hire_date, status, arl, eps, pension_fund
            FROM employees WHERE id=%s AND deleted_at IS NULL
            """, (record_id,)
        )
        if employee is None:
            return jsonify(error="Registro no encontrado"), 404
        can_see_eval = bool(user_roles & {"admin", "gerencia", "rrhh", "coordinador_operativo", "supervisor_operaciones"})
        evaluation = fetch_one(
            """
            SELECT evaluation_date, performance_score, potential_score, nine_box_cell,
                   strengths, development_plan
            FROM performance_evaluations WHERE employee_id=%s
            ORDER BY evaluation_date DESC, id DESC LIMIT 1
            """, (record_id,)
        ) if can_see_eval else None
        return jsonify(
            record=dict(employee),
            projects=[dict(row) for row in fetch_all(
                """
                SELECT p.id, p.code, p.name, pa.role, pa.assigned_from, pa.assigned_to
                FROM project_assignments pa JOIN projects p ON p.id=pa.project_id
                WHERE pa.employee_id=%s AND p.deleted_at IS NULL ORDER BY p.status, p.name
                """, (record_id,),
            )],
            latest_evaluation=dict(evaluation) if evaluation else None,
            incidents=[dict(row) for row in fetch_all(
                "SELECT incident_type, severity, occurred_at, status FROM sst_incidents WHERE employee_id=%s ORDER BY occurred_at DESC LIMIT 8",
                (record_id,),
            )],
        )
    return jsonify(error="Contexto no disponible"), 404


def kpi_values():
    roles = {row["name"] for row in g.get("user_roles", [])}
    supervisor_only = "supervisor_operaciones" in roles and not roles.intersection({"admin", "gerencia", "coordinador_operativo"})
    supervisor = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],)) if supervisor_only else None
    supervisor_id = supervisor["id"] if supervisor else -1
    compliance = float(
        fetch_one(
            "SELECT ROUND(COALESCE(AVG(compliance_percent), 0), 1) AS value FROM sst_inspections" + (" WHERE project_id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""),
            (supervisor_id,) if supervisor_only else (),
        )["value"]
        or 0
    )
    scope = " AND p.id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""
    args = (supervisor_id,) if supervisor_only else ()
    sig_dataset = {
        "projects": [dict(row) for row in fetch_all("SELECT p.id, p.budget, 0 AS labor_current, 0 AS labor_prior, COALESCE(AVG(pp.progress_percent),0) AS progress_percent FROM projects p LEFT JOIN project_phases pp ON pp.project_id=p.id WHERE p.deleted_at IS NULL" + scope + " GROUP BY p.id, p.budget", args)],
        "phases": [dict(row) for row in fetch_all("SELECT pp.id, pp.progress_percent, pp.progress_method, pp.planned_quantity, pp.executed_quantity, pp.planned_value, pp.executed_value FROM project_phases pp JOIN projects p ON p.id=pp.project_id WHERE p.deleted_at IS NULL" + (" AND p.id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""), args)],
        "payroll": [], "drivers": [], "materials": [], "crews": [],
    }
    project_scope = " AND p.id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""
    project_args = (supervisor_id,) if supervisor_only else ()
    active_people = fetch_one(
        "SELECT COUNT(DISTINCT e.id) AS value FROM employees e JOIN crew_members cm ON cm.employee_id=e.id JOIN crews c ON c.id=cm.crew_id WHERE e.status='active' AND e.deleted_at IS NULL AND c.deleted_at IS NULL" + (" AND c.supervisor_employee_id=%s" if supervisor_only else ""),
        (supervisor_id,) if supervisor_only else (),
    )["value"]
    active_projects = fetch_one("SELECT COUNT(*) AS value FROM projects p WHERE p.status='active' AND p.deleted_at IS NULL" + project_scope, project_args)["value"]
    open_incidents = fetch_one("SELECT COUNT(*) AS value FROM sst_incidents WHERE status <> 'closed'" + (" AND project_id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""), project_args)["value"]
    equipment_available = fetch_one("SELECT COUNT(*) AS value FROM equipment WHERE status='available' AND deleted_at IS NULL" + (" AND project_id IN (SELECT c.project_id FROM crews c WHERE c.supervisor_employee_id=%s AND c.deleted_at IS NULL)" if supervisor_only else ""), project_args)["value"]
    return {
        "generated_at": date.today().isoformat(),
        "active_people": active_people,
        "active_projects": active_projects,
        "sst_compliance_percent": compliance,
        "open_incidents": open_incidents,
        "equipment_available": equipment_available,
        "sig_report": build_sig_report(sig_dataset),
    }


@bp.get("/api/kpis")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def kpis():
    return jsonify(kpi_values())


@bp.post("/api/<resource>/<int:record_id>/delete")
@login_required
@roles_required("admin", "gerencia")
@permission_required("entities.delete")
def universal_delete(resource, record_id):
    """Eliminación lógica única para entidades principales.

    Requiere confirm=1 y solo permite recursos incluidos en DELETE_TARGETS.
    """
    if resource not in DELETE_TARGETS:
        return jsonify(error="Recurso no permitido"), 404
    if not delete_confirmation(request):
        return jsonify(error="La confirmación es obligatoria"), 400
    if not soft_delete_entity(resource, record_id):
        return jsonify(error="Registro inexistente o ya eliminado"), 404
    return jsonify(status="deleted", resource=resource, id=record_id)


@bp.get("/reportes/kpis.pdf")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def kpi_pdf():
    try:
        import html as _html
        from reportlab.platypus import Paragraph, Spacer
        from .pdf_theme import (
            build_corporate_table,
            build_kpi_row,
            build_metadata_grid,
            build_signature_row,
            build_status_pill,
            build_title_banner,
            fmt_date_es,
            get_corporate_styles,
            render_corporate_pdf,
        )
    except ImportError:
        return jsonify(error="Instala la dependencia reportlab para generar PDF"), 503

    values = kpi_values()
    styles = get_corporate_styles()
    open_inc = int(values["open_incidents"] or 0)
    compliance = float(values["sst_compliance_percent"] or 0)

    story = []
    story.extend(
        build_title_banner(
            "Sistema Integrado de Gestión (SIG)",
            "Informe Ejecutivo de Indicadores Clave y Operación",
            "Consolidado gerencial de talento activo, proyectos en ejecución, cumplimiento SST y disponibilidad de flota.",
            badge_text="ALERTA SST" if open_inc > 0 else "OPERACIÓN ESTABLE",
            badge_tone="warning" if open_inc > 0 else "success",
        )
    )
    story.append(Spacer(1, 8))
    story.append(
        build_metadata_grid(
            [
                ("Fecha de corte", fmt_date_es(values["generated_at"])),
                ("Solicitado por", g.user["full_name"] if g.get("user") else "Sistema"),
                ("Nivel cumplimiento SST", f"{compliance:.1f}% promedio"),
                ("Novedades / Incidentes", f"{open_inc} abiertos" if open_inc else "Sin incidentes abiertos"),
            ],
            cols=4,
        )
    )
    story.append(Spacer(1, 10))
    story.append(
        build_kpi_row(
            [
                {"label": "Personal activo", "value": str(values["active_people"]), "note": "En cuadrillas activas", "tone": "primary"},
                {"label": "Proyectos activos", "value": str(values["active_projects"]), "note": "Frentes en ejecución", "tone": "accent"},
                {"label": "Cumplimiento SST", "value": f"{compliance:.1f}%", "note": "Inspecciones de campo", "tone": "accent" if compliance >= 80 else "warning"},
                {"label": "Incidentes abiertos", "value": str(open_inc), "note": "Requieren seguimiento", "tone": "danger" if open_inc > 0 else "primary"},
                {"label": "Equipos disponibles", "value": str(values["equipment_available"]), "note": "Maquinaria operativa", "tone": "primary"},
            ]
        )
    )

    story.append(Paragraph("Lectura Ejecutiva y Matriz de Hallazgos SIG", styles["Section"]))
    sev_map = {
        "critical": ("CRÍTICO", "danger"),
        "high": ("ALTO", "danger"),
        "warning": ("ALERTA", "warning"),
        "medium": ("MEDIO", "warning"),
        "info": ("INFO", "info"),
        "ok": ("ÓPTIMO", "success"),
        "low": ("BAJO", "neutral"),
    }
    finding_rows = []
    for item in values["sig_report"]["findings"][:15]:
        raw_sev = str(item.get("severity") or "info").lower()
        sev_label, sev_tone = sev_map.get(raw_sev, (raw_sev.upper()[:10], "neutral"))
        finding_rows.append(
            [
                build_status_pill(sev_label, tone=sev_tone, width=66),
                Paragraph(_html.escape(str(item.get("title") or "")), styles["CellBold"]),
                Paragraph(_html.escape(str(item.get("reading") or "")), styles["Cell"]),
            ]
        )
    if not finding_rows:
        finding_rows.append([build_status_pill("ÓPTIMO", tone="success", width=66), "Sin desviaciones críticas", "Los indicadores evaluados se encuentran dentro de los parámetros esperados."])

    story.append(
        build_corporate_table(
            ["Prioridad", "Dimensión / Hallazgo", "Análisis Ejecutivo y Recomendación"],
            finding_rows,
            col_widths=[78, 176, 290],
            center_cols=(0,),
        )
    )

    story.append(
        build_signature_row(
            [
                {"name": g.user["full_name"] if g.get("user") else "Sistema SIG RAÍZ", "role": "Emisión y Consolidación de Datos"},
                {"name": "Gerencia / Dirección de Operaciones", "role": "Revisión y Toma de Decisiones"},
            ]
        )
    )

    buffer = render_corporate_pdf(
        story,
        doc_code=f"SIG-KPI-{values['generated_at'].replace('-', '')}",
        doc_category="INFORME EJECUTIVO SIG",
        title="Reporte Consolidado de Indicadores Clave - Jardines de la Costa S.A.S.",
        issued_by=g.user["full_name"] if g.get("user") else None,
    )
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name="reporte-kpis.pdf")


@bp.get("/reportes/kpis.csv")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def kpi_csv():
    """Exporta el mismo informe SIG del PDF, incluyendo lecturas ejecutivas."""
    values = kpi_values()
    output = StringIO()
    writer = csv.writer(output)
    writer.writerow(["Sección", "Indicador / Hallazgo", "Valor / Lectura", "Severidad"])
    for label, value in (("Generado", values["generated_at"]), ("Personal activo", values["active_people"]), ("Proyectos activos", values["active_projects"]), ("Cumplimiento SST", values["sst_compliance_percent"]), ("Incidentes abiertos", values["open_incidents"]), ("Equipos disponibles", values["equipment_available"])):
        writer.writerow(["KPI", label, _csv_export_value(value), ""])
    for finding in values["sig_report"]["findings"]:
        writer.writerow(["Lectura ejecutiva", _csv_export_value(finding["title"]), _csv_export_value(finding["reading"]), _csv_export_value(finding["severity"])])
    response = make_response("\ufeff" + output.getvalue())
    response.headers["Content-Type"] = "text/csv; charset=utf-8"
    response.headers["Content-Disposition"] = "attachment; filename=reporte-kpis-sig.csv"
    return response


def _csv_export_value(value):
    return "" if value is None else csv_safe(value)


# ── API REST v1: Consultas ERP, Mensajería e Integraciones Externas ──────────

API_V1_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
API_V1_PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")
API_V1_MESSAGE_CHANNELS = {"email", "sms"}
API_V1_BROADCAST_TARGETS = {"all_active", "project", "crew", "selected"}
API_V1_BROADCAST_MAX_RECIPIENTS = 500
API_V1_SMS_MAX_LENGTH = 480
API_V1_WEBHOOK_EVENTS = {
    "payroll.approved",
    "quotation.approved",
    "project.created",
    "attendance.alert",
    "novelty.validated",
    "accounting.posted",
}
API_V1_READ_ROLES = (
    "admin",
    "gerencia",
    "contabilidad",
    "rrhh",
    "asistente_administrativa",
    "coordinador_operativo",
    "supervisor_operaciones",
    "sst",
    "supervisor_sst",
)
API_V1_MESSAGING_ROLES = (
    "admin",
    "gerencia",
    "rrhh",
    "coordinador_operativo",
    "asistente_administrativa",
    "sst",
)


def _api_ok(data=None, status=200, **meta):
    payload = {"ok": True}
    if data is not None:
        payload["data"] = data
    payload.update(meta)
    return jsonify(payload), status


def _api_error(message, status=400, code="bad_request", details=None):
    payload = {"ok": False, "code": code, "error": message}
    if details is not None:
        payload["details"] = details
    return jsonify(payload), status


def _parse_json_body(required_fields=(), allowed_fields=None):
    if not request.is_json:
        return None, _api_error("El cuerpo de la solicitud debe ser JSON (Content-Type: application/json).", 400, "invalid_content_type")
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return None, _api_error("El cuerpo JSON debe ser un objeto válido.", 400, "invalid_json")
    if allowed_fields is not None:
        unknown = sorted(set(data.keys()) - set(allowed_fields))
        if unknown:
            return None, _api_error(
                f"Campos no permitidos en el JSON: {', '.join(unknown)}.",
                400,
                "validation_error",
                {"unknown_fields": unknown},
            )
    missing = [
        field for field in required_fields
        if field not in data or data[field] is None or (isinstance(data[field], str) and not data[field].strip())
    ]
    if missing:
        return None, _api_error(
            f"Faltan campos obligatorios: {', '.join(missing)}.",
            400,
            "validation_error",
            {"missing_fields": missing},
        )
    return data, None


def _parse_pagination(default_limit=25, max_limit=100):
    raw_limit = request.args.get("limit", str(default_limit)).strip()
    raw_offset = request.args.get("offset", "0").strip()
    try:
        limit = int(raw_limit)
        offset = int(raw_offset)
    except ValueError:
        return None, None, _api_error("Los parámetros limit y offset deben ser enteros válidos.", 400, "validation_error")
    if limit < 1 or limit > max_limit or offset < 0:
        return None, None, _api_error(
            f"Rango de paginación inválido (limit: 1..{max_limit}, offset >= 0).",
            400,
            "validation_error",
        )
    return limit, offset, None


def _parse_iso_date_arg(param_name):
    raw = request.args.get(param_name, "").strip()
    if not raw:
        return None, None
    try:
        return date.fromisoformat(raw).isoformat(), None
    except ValueError:
        return None, _api_error(f"El parámetro '{param_name}' debe tener formato YYYY-MM-DD.", 400, "validation_error")


def _parse_int_arg(param_name):
    raw = request.args.get(param_name, "").strip()
    if not raw:
        return None, None
    try:
        value = int(raw)
        if value <= 0:
            raise ValueError
        return value, None
    except ValueError:
        return None, _api_error(f"El parámetro '{param_name}' debe ser un entero positivo.", 400, "validation_error")


def _current_user_roles():
    return {row["name"] for row in g.get("user_roles", [])}


def _current_employee_id():
    emp = fetch_one(
        "SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL",
        (g.user["username"],),
    )
    return emp["id"] if emp else -1


def _is_supervisor_scoped(roles):
    return "supervisor_operaciones" in roles and not (
        roles & {"admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "sst", "supervisor_sst"}
    )


def _validate_webhook_url(raw_url):
    if not isinstance(raw_url, str) or not raw_url.strip() or len(raw_url.strip()) > 500:
        return None, "La URL destino debe ser una cadena válida de hasta 500 caracteres."
    url = raw_url.strip()
    parsed = urlparse(url)
    allowed_schemes = {"https", "http"} if current_app.config.get("TESTING") else {"https"}
    if parsed.scheme.lower() not in allowed_schemes or not parsed.hostname:
        return None, "La URL del webhook debe usar HTTPS y un host válido."
    host = parsed.hostname.lower()
    if not current_app.config.get("TESTING"):
        if host in {"localhost", "127.0.0.1", "::1", "0.0.0.0"} or host.endswith(".local"):
            return None, "La URL del webhook no puede apuntar a direcciones locales."
        try:
            ip = ipaddress.ip_address(host)
            if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved:
                return None, "La URL del webhook no puede apuntar a IPs privadas o reservadas."
        except ValueError:
            pass
    return url, None


# ── A. Consultas REST del ERP (/api/v1/...) ──────────────────────────────────

@bp.get("/api/v1/employees")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_employees_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip().lower()
    allowed_statuses = {"active", "inactive", "vacation", "incapacity", "suspended", "retired"}
    if status and status not in allowed_statuses:
        return _api_error("Estado de colaborador inválido.", 400, "validation_error")

    roles = _current_user_roles()
    where = ["e.deleted_at IS NULL"]
    args = []
    if _is_supervisor_scoped(roles):
        where.append(
            "EXISTS (SELECT 1 FROM crew_members cm JOIN crews c ON c.id=cm.crew_id "
            "WHERE cm.employee_id=e.id AND c.supervisor_employee_id=%s AND c.deleted_at IS NULL)"
        )
        args.append(_current_employee_id())
    if status:
        where.append("e.status = %s")
        args.append(status)
    if q:
        pat = f"%{q}%"
        where.append("(e.first_name || ' ' || e.last_name ILIKE %s OR e.identification_number ILIKE %s OR COALESCE(e.position, '') ILIKE %s)")
        args.extend([pat, pat, pat])

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM employees e WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT e.id, e.identification_number, e.first_name, e.last_name,
               e.position, e.status, e.hire_date, e.email, e.phone,
               e.eps, e.arl, e.pension_fund
        FROM employees e
        WHERE {where_sql}
        ORDER BY e.last_name, e.first_name
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/employees/<int:employee_id>")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_employee_detail(employee_id):
    roles = _current_user_roles()
    if _is_supervisor_scoped(roles):
        in_scope = fetch_one(
            """
            SELECT 1 FROM crew_members cm
            JOIN crews c ON c.id = cm.crew_id
            WHERE cm.employee_id = %s AND c.supervisor_employee_id = %s AND c.deleted_at IS NULL
            """,
            (employee_id, _current_employee_id()),
        )
        if in_scope is None:
            return _api_error("Colaborador fuera de tu alcance operativo.", 403, "forbidden")
    emp = fetch_one(
        """
        SELECT id, identification_number, first_name, last_name,
               position, status, hire_date, email, phone, eps, arl, pension_fund
        FROM employees
        WHERE id = %s AND deleted_at IS NULL
        """,
        (employee_id,),
    )
    if emp is None:
        return _api_error("Colaborador no encontrado.", 404, "not_found")
    return _api_ok(dict(emp))


@bp.get("/api/v1/projects")
@login_required
@roles_required(*API_V1_READ_ROLES, "conductor")
def v1_projects_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip().lower()
    allowed_statuses = {"planning", "active", "paused", "completed", "cancelled"}
    if status and status not in allowed_statuses:
        return _api_error("Estado de proyecto inválido.", 400, "validation_error")

    roles = _current_user_roles()
    where = ["p.deleted_at IS NULL"]
    args = []
    if _is_supervisor_scoped(roles):
        where.append("EXISTS (SELECT 1 FROM crews c WHERE c.project_id=p.id AND c.supervisor_employee_id=%s AND c.deleted_at IS NULL)")
        args.append(_current_employee_id())
    elif "conductor" in roles and not (roles & set(API_V1_READ_ROLES)):
        emp_id = _current_employee_id()
        where.append(
            "(EXISTS (SELECT 1 FROM project_assignments pa WHERE pa.project_id=p.id AND pa.employee_id=%s) "
            "OR EXISTS (SELECT 1 FROM crews c JOIN crew_members cm ON cm.crew_id=c.id "
            "WHERE c.project_id=p.id AND cm.employee_id=%s AND c.deleted_at IS NULL))"
        )
        args.extend([emp_id, emp_id])

    if status:
        where.append("p.status = %s")
        args.append(status)
    if q:
        pat = f"%{q}%"
        where.append("(p.code ILIKE %s OR p.name ILIKE %s OR COALESCE(p.client_name, '') ILIKE %s)")
        args.extend([pat, pat, pat])

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM projects p WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT p.id, p.code, p.name, p.client_name, p.location, p.status,
               p.start_date, p.planned_end_date, p.actual_end_date, p.budget,
               e.first_name || ' ' || e.last_name AS manager_name
        FROM projects p
        LEFT JOIN employees e ON e.id = p.project_manager_employee_id
        WHERE {where_sql}
        ORDER BY p.id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/projects/<int:project_id>")
@login_required
@roles_required(*API_V1_READ_ROLES, "conductor")
def v1_project_detail(project_id):
    roles = _current_user_roles()
    if _is_supervisor_scoped(roles):
        ok = fetch_one(
            "SELECT 1 FROM crews WHERE project_id=%s AND supervisor_employee_id=%s AND deleted_at IS NULL",
            (project_id, _current_employee_id()),
        )
        if ok is None:
            return _api_error("Este proyecto no está asignado a tus cuadrillas.", 403, "forbidden")
    elif "conductor" in roles and not (roles & set(API_V1_READ_ROLES)):
        emp_id = _current_employee_id()
        ok = fetch_one(
            """
            SELECT 1 WHERE EXISTS (SELECT 1 FROM project_assignments WHERE project_id=%s AND employee_id=%s)
            OR EXISTS (SELECT 1 FROM crews c JOIN crew_members cm ON cm.crew_id=c.id
                       WHERE c.project_id=%s AND cm.employee_id=%s AND c.deleted_at IS NULL)
            """,
            (project_id, emp_id, project_id, emp_id),
        )
        if ok is None:
            return _api_error("Este proyecto no está asignado a tu operación.", 403, "forbidden")

    project = fetch_one(
        """
        SELECT p.id, p.code, p.name, p.client_name, p.location, p.status,
               p.start_date, p.planned_end_date, p.actual_end_date, p.budget,
               e.first_name || ' ' || e.last_name AS manager_name
        FROM projects p
        LEFT JOIN employees e ON e.id = p.project_manager_employee_id
        WHERE p.id = %s AND p.deleted_at IS NULL
        """,
        (project_id,),
    )
    if project is None:
        return _api_error("Proyecto no encontrado.", 404, "not_found")
    phases = fetch_all(
        "SELECT id, name, planned_start, planned_end, progress_percent, status FROM project_phases WHERE project_id=%s ORDER BY sequence",
        (project_id,),
    )
    return _api_ok({**dict(project), "phases": [dict(ph) for ph in phases]})


@bp.get("/api/v1/crews")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_crews_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    roles = _current_user_roles()
    where = ["c.deleted_at IS NULL"]
    args = []
    if _is_supervisor_scoped(roles):
        where.append("c.supervisor_employee_id = %s")
        args.append(_current_employee_id())
    project_id, perr = _parse_int_arg("project_id")
    if perr:
        return perr
    if project_id:
        where.append("c.project_id = %s")
        args.append(project_id)

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM crews c WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT c.id, c.name, c.status, c.project_id, p.code AS project_code, p.name AS project_name,
               c.supervisor_employee_id, e.first_name || ' ' || e.last_name AS supervisor_name,
               (SELECT COUNT(*) FROM crew_members cm WHERE cm.crew_id = c.id) AS member_count
        FROM crews c
        LEFT JOIN projects p ON p.id = c.project_id
        LEFT JOIN employees e ON e.id = c.supervisor_employee_id
        WHERE {where_sql}
        ORDER BY c.name
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/attendance")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_attendance_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    desde, err = _parse_iso_date_arg("desde")
    if err:
        return err
    hasta, err = _parse_iso_date_arg("hasta")
    if err:
        return err
    crew_id, err = _parse_int_arg("crew_id")
    if err:
        return err
    employee_id, err = _parse_int_arg("employee_id")
    if err:
        return err
    status = request.args.get("status", "").strip().lower()
    if status and status not in {"present", "late", "absent", "justified", "incapacity", "permission"}:
        return _api_error("Estado de asistencia inválido.", 400, "validation_error")

    roles = _current_user_roles()
    where = ["e.deleted_at IS NULL"]
    args = []
    if _is_supervisor_scoped(roles):
        where.append("EXISTS (SELECT 1 FROM crews sc WHERE sc.id=ar.crew_id AND sc.supervisor_employee_id=%s AND sc.deleted_at IS NULL)")
        args.append(_current_employee_id())
    if desde:
        where.append("ar.attendance_date >= %s")
        args.append(desde)
    if hasta:
        where.append("ar.attendance_date <= %s")
        args.append(hasta)
    if crew_id:
        where.append("ar.crew_id = %s")
        args.append(crew_id)
    if employee_id:
        where.append("ar.employee_id = %s")
        args.append(employee_id)
    if status:
        where.append("ar.status = %s")
        args.append(status)

    where_sql = " AND ".join(where)
    total = int(
        fetch_one(
            f"SELECT COUNT(*) AS c FROM attendance_records ar JOIN employees e ON e.id=ar.employee_id WHERE {where_sql}",
            args,
        )["c"]
    )
    rows = fetch_all(
        f"""
        SELECT ar.id, ar.attendance_date, ar.employee_id, e.identification_number,
               e.first_name || ' ' || e.last_name AS employee_name,
               ar.crew_id, COALESCE(c.name, '') AS crew_name,
               ar.status, ar.check_in_time, ar.notes
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        LEFT JOIN crews c ON c.id = ar.crew_id
        WHERE {where_sql}
        ORDER BY ar.attendance_date DESC, ar.id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/novelties")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_novelties_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    desde, err = _parse_iso_date_arg("desde")
    if err:
        return err
    hasta, err = _parse_iso_date_arg("hasta")
    if err:
        return err
    employee_id, err = _parse_int_arg("employee_id")
    if err:
        return err
    novelty_type = request.args.get("type", "").strip().lower()
    allowed_types = {
        "inasistencia", "horas_extra", "vacaciones", "incapacidad",
        "suspension", "reintegro", "reembolso_dias", "renuncia",
        "ingreso", "licencia_permiso", "otro",
    }
    if novelty_type and novelty_type not in allowed_types:
        return _api_error("Tipo de novedad inválido.", 400, "validation_error")

    roles = _current_user_roles()
    can_see_amount = bool(roles & {"admin", "gerencia", "rrhh", "contabilidad"})
    where = ["e.deleted_at IS NULL"]
    args = []
    if _is_supervisor_scoped(roles):
        where.append(
            "EXISTS (SELECT 1 FROM crew_members cm JOIN crews c ON c.id=cm.crew_id "
            "WHERE cm.employee_id=n.employee_id AND c.supervisor_employee_id=%s AND c.deleted_at IS NULL)"
        )
        args.append(_current_employee_id())
    if desde:
        where.append("n.start_date >= %s")
        args.append(desde)
    if hasta:
        where.append("n.start_date <= %s")
        args.append(hasta)
    if employee_id:
        where.append("n.employee_id = %s")
        args.append(employee_id)
    if novelty_type:
        where.append("n.novelty_type = %s")
        args.append(novelty_type)

    where_sql = " AND ".join(where)
    total = int(
        fetch_one(
            f"SELECT COUNT(*) AS c FROM hr_cutoff_novelties n JOIN employees e ON e.id=n.employee_id WHERE {where_sql}",
            args,
        )["c"]
    )
    rows = fetch_all(
        f"""
        SELECT n.id, n.employee_id, e.identification_number,
               e.first_name || ' ' || e.last_name AS employee_name,
               n.project_id, n.novelty_type, n.start_date, n.end_date,
               n.quantity, n.unit, n.amount, n.notes
        FROM hr_cutoff_novelties n
        JOIN employees e ON e.id = n.employee_id
        WHERE {where_sql}
        ORDER BY n.start_date DESC, n.id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    items = []
    for r in rows:
        item = dict(r)
        if not can_see_amount:
            item.pop("amount", None)
        items.append(item)
    return _api_ok(items, pagination={"limit": limit, "offset": offset, "total": total})


@bp.get("/api/v1/quotations")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "asistente_administrativa", "coordinador_operativo")
def v1_quotations_list():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    q = request.args.get("q", "").strip()
    status = request.args.get("status", "").strip().lower()
    if status and status not in {"draft", "sent", "approved", "rejected", "expired"}:
        return _api_error("Estado de cotización inválido.", 400, "validation_error")

    where = ["deleted_at IS NULL"]
    args = []
    if status:
        where.append("status = %s")
        args.append(status)
    if q:
        pat = f"%{q}%"
        where.append("(doc_code ILIKE %s OR title ILIKE %s OR client_name ILIKE %s)")
        args.extend([pat, pat, pat])

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM quotations WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT id, doc_code, title, client_name, client_tax_id,
               issue_date, valid_until, status, subtotal, iva_total, total, project_id
        FROM quotations
        WHERE {where_sql}
        ORDER BY issue_date DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


# ── B. Envío de Correos (SMTP) y SMS (Twilio) — Individual y Masivo ─────────

def _normalize_sms_phone(raw_phone):
    cleaned = re.sub(r"[\s\-()]+", "", str(raw_phone or "").strip())
    if not cleaned:
        return None
    if len(cleaned) == 10 and cleaned.isdigit() and cleaned.startswith("3"):
        prefix = os.getenv("DEFAULT_SMS_COUNTRY_CODE", "+57").strip() or "+57"
        cleaned = f"{prefix}{cleaned}"
    if not API_V1_PHONE_RE.match(cleaned):
        return None
    return cleaned


def _render_personal_template(text, full_name, first_name):
    return (
        str(text or "")
        .replace("{nombre}", first_name or full_name or "")
        .replace("{colaborador}", full_name or first_name or "")
    )


def _smtp_config():
    host = os.getenv("SMTP_HOST", "").strip()
    if not host:
        return None
    try:
        port = int(os.getenv("SMTP_PORT", "587"))
    except ValueError:
        port = 587
    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "")
    sender = os.getenv("SMTP_FROM", smtp_user or "no-reply@jardinesdelacosta.local").strip()
    use_tls = os.getenv("SMTP_USE_TLS", "1").strip() != "0"
    return {
        "host": host,
        "port": port,
        "user": smtp_user,
        "password": smtp_password,
        "sender": sender,
        "use_tls": use_tls,
    }


def _twilio_config():
    sid = os.getenv("TWILIO_ACCOUNT_SID", "").strip()
    token = os.getenv("TWILIO_AUTH_TOKEN", "").strip()
    from_num = os.getenv("TWILIO_FROM_SMS", "").strip()
    if not sid or not token or not from_num:
        return None
    return {"sid": sid, "token": token, "from_num": from_num}


def _dispatch_smtp_email(recipient, subject, body):
    cfg = _smtp_config()
    if cfg is None:
        return False, "provider_not_configured", "El servidor SMTP no está configurado en variables de entorno (SMTP_HOST)."
    msg = EmailMessage()
    msg["From"] = cfg["sender"]
    msg["To"] = recipient
    msg["Subject"] = subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=10) as client:
            if cfg["use_tls"]:
                client.starttls()
            if cfg["user"] and cfg["password"]:
                client.login(cfg["user"], cfg["password"])
            client.send_message(msg)
        return True, "sent", None
    except Exception:
        current_app.logger.exception("Error enviando correo SMTP desde /api/v1/messages/send")
        return False, "delivery_failed", "No se pudo completar el envío por correo electrónico."


def _dispatch_smtp_batch(items):
    """Envía un lote de correos (recipient, subject, body) reutilizando una sola conexión SMTP."""
    cfg = _smtp_config()
    if cfg is None:
        return None, "provider_not_configured", "El servidor SMTP no está configurado en variables de entorno (SMTP_HOST)."
    results = []
    try:
        with smtplib.SMTP(cfg["host"], cfg["port"], timeout=15) as client:
            if cfg["use_tls"]:
                client.starttls()
            if cfg["user"] and cfg["password"]:
                client.login(cfg["user"], cfg["password"])
            for recipient, subject, body in items:
                msg = EmailMessage()
                msg["From"] = cfg["sender"]
                msg["To"] = recipient
                msg["Subject"] = subject
                msg.set_content(body)
                try:
                    client.send_message(msg)
                    results.append(("sent", None))
                except Exception:
                    current_app.logger.exception("Error enviando correo individual dentro del lote SMTP")
                    results.append(("failed", "delivery_failed"))
        return results, None, None
    except Exception:
        current_app.logger.exception("Error abriendo sesión SMTP para envío masivo")
        return None, "delivery_failed", "No se pudo conectar al servidor SMTP para el envío masivo."


def _dispatch_twilio_sms(recipient, body):
    cfg = _twilio_config()
    if cfg is None:
        return (
            False,
            "provider_not_configured",
            "El proveedor de SMS no está configurado en variables de entorno (TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN / TWILIO_FROM_SMS).",
        )
    url = f"https://api.twilio.com/2010-04-01/Accounts/{cfg['sid']}/Messages.json"
    form_data = urlencode({"To": recipient, "From": cfg["from_num"], "Body": body}).encode("utf-8")
    auth_raw = f"{cfg['sid']}:{cfg['token']}".encode("utf-8")
    auth_header = "Basic " + base64.b64encode(auth_raw).decode("ascii")
    req = Request(
        url,
        data=form_data,
        method="POST",
        headers={
            "Authorization": auth_header,
            "Content-Type": "application/x-www-form-urlencoded",
        },
    )
    try:
        with urlopen(req, timeout=10) as resp:
            status_code = getattr(resp, "status", 200)
            if 200 <= status_code < 300:
                return True, "sent", None
            return False, "delivery_failed", "No se pudo completar el envío por SMS."
    except (HTTPError, URLError, Exception):
        current_app.logger.exception("Error enviando SMS por Twilio")
        return False, "delivery_failed", "No se pudo completar el envío por SMS."


@bp.post("/api/v1/messages/send")
@login_required
@roles_required(*API_V1_MESSAGING_ROLES)
def v1_messages_send():
    data, err = _parse_json_body(
        required_fields=("channel", "recipient", "body"),
        allowed_fields=("channel", "recipient", "subject", "body", "dry_run"),
    )
    if err:
        return err

    channel = str(data["channel"]).strip().lower()
    if channel not in API_V1_MESSAGE_CHANNELS:
        return _api_error("Canal no soportado. Usa: email o sms.", 400, "validation_error")

    body = str(data["body"]).strip()
    max_body = API_V1_SMS_MAX_LENGTH if channel == "sms" else 2000
    if not body or len(body) > max_body:
        return _api_error(
            f"El mensaje ('body') debe tener entre 1 y {max_body} caracteres para {channel}.",
            400,
            "validation_error",
        )

    subject = str(data.get("subject") or "").strip()
    if len(subject) > 200:
        return _api_error("El asunto ('subject') no puede superar 200 caracteres.", 400, "validation_error")

    raw_dry_run = data.get("dry_run", False)
    if not isinstance(raw_dry_run, bool):
        return _api_error("El campo 'dry_run' debe ser booleano (true/false).", 400, "validation_error")
    dry_run = raw_dry_run

    recipient = str(data.get("recipient") or "").strip()
    if channel == "email":
        if not subject:
            return _api_error("El campo 'subject' es obligatorio para correos electrónicos.", 400, "validation_error")
        if not API_V1_EMAIL_RE.match(recipient):
            return _api_error("El campo 'recipient' debe ser un correo electrónico válido.", 400, "validation_error")
        if dry_run:
            status_val, provider = "queued", "smtp_dry_run"
        else:
            ok, code_or_status, err_msg = _dispatch_smtp_email(recipient, subject, body)
            if not ok:
                http_code = 503 if code_or_status == "provider_not_configured" else 502
                return _api_error(err_msg, http_code, code_or_status)
            status_val, provider = code_or_status, "smtp"
    else:
        normalized_phone = _normalize_sms_phone(recipient)
        if not normalized_phone:
            return _api_error(
                "El campo 'recipient' debe ser un número telefónico válido (ej. +573001234567 o 3001234567).",
                400,
                "validation_error",
            )
        recipient = normalized_phone
        if dry_run:
            status_val, provider = "queued", "sms_dry_run"
        else:
            ok, code_or_status, err_msg = _dispatch_twilio_sms(recipient, body)
            if not ok:
                http_code = 503 if code_or_status == "provider_not_configured" else 502
                return _api_error(err_msg, http_code, code_or_status)
            status_val, provider = code_or_status, "twilio_sms"

    msg_id = execute(
        """
        INSERT INTO api_outbound_messages (channel, recipient, subject, body, provider, status, metadata_json, created_by)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (channel, recipient, subject or None, body, provider, status_val, json.dumps({"dry_run": dry_run}), g.user["id"]),
    ).lastrowid
    audit_event(
        "api_message_dispatch",
        "api",
        "api_outbound_messages",
        msg_id,
        after={"channel": channel, "recipient": recipient, "status": status_val, "dry_run": dry_run},
    )
    return _api_ok(
        {"id": msg_id, "channel": channel, "recipient": recipient, "status": status_val, "dry_run": dry_run},
        status=201,
    )


@bp.post("/api/v1/messages/broadcast")
@login_required
@roles_required(*API_V1_MESSAGING_ROLES)
def v1_messages_broadcast():
    """Envío masivo de Correo (SMTP) o SMS (Twilio) a colaboradores del ERP."""
    data, err = _parse_json_body(
        required_fields=("channel", "target", "body"),
        allowed_fields=("channel", "target", "project_id", "crew_id", "employee_ids", "subject", "body", "dry_run"),
    )
    if err:
        return err

    channel = str(data["channel"]).strip().lower()
    if channel not in API_V1_MESSAGE_CHANNELS:
        return _api_error("Canal no soportado. Usa: email o sms.", 400, "validation_error")

    target = str(data["target"]).strip().lower()
    if target not in API_V1_BROADCAST_TARGETS:
        return _api_error(
            "Audiencia inválida. Usa: all_active, project, crew o selected.",
            400,
            "validation_error",
        )

    raw_dry_run = data.get("dry_run", False)
    if not isinstance(raw_dry_run, bool):
        return _api_error("El campo 'dry_run' debe ser booleano (true/false).", 400, "validation_error")
    dry_run = raw_dry_run

    body = str(data["body"]).strip()
    max_body = API_V1_SMS_MAX_LENGTH if channel == "sms" else 2000
    if not body or len(body) > max_body:
        return _api_error(
            f"El mensaje ('body') debe tener entre 1 y {max_body} caracteres para {channel}.",
            400,
            "validation_error",
        )

    subject = str(data.get("subject") or "").strip()
    if channel == "email" and not subject:
        return _api_error("El campo 'subject' es obligatorio para correos electrónicos.", 400, "validation_error")
    if len(subject) > 200:
        return _api_error("El asunto ('subject') no puede superar 200 caracteres.", 400, "validation_error")

    # Verificar proveedor antes de resolver/ejecutar si no es modo prueba
    if not dry_run:
        if channel == "email" and _smtp_config() is None:
            return _api_error(
                "El servidor SMTP no está configurado en variables de entorno (SMTP_HOST).",
                503,
                "provider_not_configured",
            )
        if channel == "sms" and _twilio_config() is None:
            return _api_error(
                "El proveedor de SMS no está configurado en variables de entorno (TWILIO_ACCOUNT_SID / TWILIO_AUTH_TOKEN / TWILIO_FROM_SMS).",
                503,
                "provider_not_configured",
            )

    if target == "all_active":
        rows = fetch_all(
            """
            SELECT id, first_name, last_name, email, phone
            FROM employees
            WHERE status = 'active' AND deleted_at IS NULL
            ORDER BY last_name, first_name
            """
        )
    elif target == "project":
        project_id = data.get("project_id")
        if not isinstance(project_id, int) or isinstance(project_id, bool) or project_id <= 0:
            return _api_error("El campo 'project_id' debe ser un entero positivo.", 400, "validation_error")
        if fetch_one("SELECT id FROM projects WHERE id = %s AND deleted_at IS NULL", (project_id,)) is None:
            return _api_error("Proyecto no encontrado.", 404, "not_found")
        rows = fetch_all(
            """
            SELECT DISTINCT e.id, e.first_name, e.last_name, e.email, e.phone
            FROM employees e
            WHERE e.status = 'active' AND e.deleted_at IS NULL
              AND (
                  EXISTS (SELECT 1 FROM project_assignments pa WHERE pa.project_id = %s AND pa.employee_id = e.id)
                  OR EXISTS (
                      SELECT 1 FROM crews c
                      JOIN crew_members cm ON cm.crew_id = c.id
                      WHERE c.project_id = %s AND cm.employee_id = e.id AND c.deleted_at IS NULL
                  )
              )
            ORDER BY e.last_name, e.first_name
            """,
            (project_id, project_id),
        )
    elif target == "crew":
        crew_id = data.get("crew_id")
        if not isinstance(crew_id, int) or isinstance(crew_id, bool) or crew_id <= 0:
            return _api_error("El campo 'crew_id' debe ser un entero positivo.", 400, "validation_error")
        if fetch_one("SELECT id FROM crews WHERE id = %s AND deleted_at IS NULL", (crew_id,)) is None:
            return _api_error("Cuadrilla no encontrada.", 404, "not_found")
        rows = fetch_all(
            """
            SELECT e.id, e.first_name, e.last_name, e.email, e.phone
            FROM employees e
            JOIN crew_members cm ON cm.employee_id = e.id
            WHERE cm.crew_id = %s AND e.status = 'active' AND e.deleted_at IS NULL
            ORDER BY e.last_name, e.first_name
            """,
            (crew_id,),
        )
    else:
        raw_ids = data.get("employee_ids")
        if not isinstance(raw_ids, list) or not raw_ids:
            return _api_error(
                "El campo 'employee_ids' debe ser una lista no vacía de IDs de colaboradores.",
                400,
                "validation_error",
            )
        if any(not isinstance(x, int) or isinstance(x, bool) or x <= 0 for x in raw_ids):
            return _api_error(
                "Todos los elementos de 'employee_ids' deben ser enteros positivos.",
                400,
                "validation_error",
            )
        unique_ids = sorted(set(raw_ids))
        if len(unique_ids) > API_V1_BROADCAST_MAX_RECIPIENTS:
            return _api_error(
                f"Máximo {API_V1_BROADCAST_MAX_RECIPIENTS} colaboradores por envío masivo.",
                400,
                "validation_error",
            )
        placeholders = ", ".join("%s" for _ in unique_ids)
        rows = fetch_all(
            f"""
            SELECT id, first_name, last_name, email, phone
            FROM employees
            WHERE id IN ({placeholders}) AND status = 'active' AND deleted_at IS NULL
            ORDER BY last_name, first_name
            """,
            unique_ids,
        )

    recipients = []
    skipped = []
    seen_contacts = set()
    for row in rows:
        first_name = (row["first_name"] or "").strip()
        last_name = (row["last_name"] or "").strip()
        full_name = f"{first_name} {last_name}".strip()
        if channel == "email":
            contact = (row["email"] or "").strip().lower()
            if not contact or not API_V1_EMAIL_RE.match(contact):
                skipped.append({"employee_id": row["id"], "name": full_name, "reason": "Sin correo válido"})
                continue
        else:
            contact = _normalize_sms_phone(row["phone"])
            if not contact:
                skipped.append({"employee_id": row["id"], "name": full_name, "reason": "Sin teléfono válido"})
                continue
        if contact in seen_contacts:
            continue
        seen_contacts.add(contact)
        p_subject = _render_personal_template(subject, full_name, first_name) if channel == "email" else None
        p_body = _render_personal_template(body, full_name, first_name)
        recipients.append({
            "employee_id": row["id"],
            "name": full_name,
            "contact": contact,
            "subject": p_subject,
            "body": p_body,
        })

    if not recipients:
        return _api_error(
            "Ningún colaborador seleccionado tiene un contacto válido para este canal.",
            400,
            "no_valid_recipients",
            {"skipped": skipped},
        )
    if len(recipients) > API_V1_BROADCAST_MAX_RECIPIENTS:
        return _api_error(
            f"El envío supera el límite de {API_V1_BROADCAST_MAX_RECIPIENTS} destinatarios por lote.",
            400,
            "validation_error",
        )

    batch_id = f"bch_{uuid.uuid4().hex[:12]}"
    sent_count = 0
    queued_count = 0
    failed_count = 0

    if dry_run:
        provider = "smtp_dry_run" if channel == "email" else "sms_dry_run"
        dispatch_outcomes = [("queued", None) for _ in recipients]
    elif channel == "email":
        provider = "smtp"
        batch_items = [(r["contact"], r["subject"], r["body"]) for r in recipients]
        dispatch_outcomes, err_code, err_msg = _dispatch_smtp_batch(batch_items)
        if dispatch_outcomes is None:
            http_code = 503 if err_code == "provider_not_configured" else 502
            return _api_error(err_msg, http_code, err_code)
    else:
        provider = "twilio_sms"
        dispatch_outcomes = []
        for r in recipients:
            ok, st_or_err, _ = _dispatch_twilio_sms(r["contact"], r["body"])
            dispatch_outcomes.append(("sent", None) if ok else ("failed", st_or_err))

    for rec, (status_val, err_tag) in zip(recipients, dispatch_outcomes):
        if status_val == "sent":
            sent_count += 1
        elif status_val == "queued":
            queued_count += 1
        else:
            failed_count += 1
        meta = {"batch_id": batch_id, "employee_id": rec["employee_id"], "dry_run": dry_run}
        if err_tag:
            meta["error"] = err_tag
        execute(
            """
            INSERT INTO api_outbound_messages (channel, recipient, subject, body, provider, status, metadata_json, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
            """,
            (channel, rec["contact"], rec["subject"], rec["body"], provider, status_val, json.dumps(meta), g.user["id"]),
        )

    audit_event(
        "api_message_broadcast",
        "api",
        "api_outbound_messages",
        metadata={
            "batch_id": batch_id,
            "channel": channel,
            "target": target,
            "dry_run": dry_run,
            "total_recipients": len(recipients),
            "sent": sent_count,
            "queued": queued_count,
            "failed": failed_count,
            "skipped": len(skipped),
        },
    )
    return _api_ok(
        {
            "batch_id": batch_id,
            "channel": channel,
            "target": target,
            "dry_run": dry_run,
            "total_matched": len(rows),
            "sent": sent_count,
            "queued": queued_count,
            "failed": failed_count,
            "skipped_count": len(skipped),
            "skipped": skipped,
        },
        status=201,
    )


# ── C. Integraciones externas (Webhooks, Contabilidad, Nómina y Reportes JSON) ─

@bp.get("/api/v1/integrations/webhooks")
@login_required
@roles_required("admin", "gerencia")
def v1_webhooks_list():
    rows = fetch_all(
        "SELECT id, name, target_url, event_types, is_active, created_at FROM api_webhooks ORDER BY id DESC"
    )
    items = []
    for r in rows:
        item = dict(r)
        try:
            item["event_types"] = json.loads(item["event_types"] or "[]")
        except Exception:
            item["event_types"] = []
        items.append(item)
    return _api_ok(items)


@bp.post("/api/v1/integrations/webhooks")
@login_required
@roles_required("admin", "gerencia")
def v1_webhooks_create():
    data, err = _parse_json_body(
        required_fields=("name", "target_url", "event_types"),
        allowed_fields=("name", "target_url", "event_types", "is_active"),
    )
    if err:
        return err

    name = str(data["name"]).strip()
    if len(name) < 2 or len(name) > 120:
        return _api_error("El nombre del webhook debe tener entre 2 y 120 caracteres.", 400, "validation_error")
    target_url, url_err = _validate_webhook_url(data["target_url"])
    if url_err:
        return _api_error(url_err, 400, "validation_error")
    events = data["event_types"]
    if not isinstance(events, list) or not events:
        return _api_error("El campo 'event_types' debe ser una lista no vacía de eventos.", 400, "validation_error")
    clean_events = sorted({str(ev).strip().lower() for ev in events if isinstance(ev, str) and ev.strip()})
    invalid_events = [ev for ev in clean_events if ev not in API_V1_WEBHOOK_EVENTS]
    if not clean_events or invalid_events:
        return _api_error(
            f"Eventos de webhook no soportados: {', '.join(invalid_events) or 'vacío'}.",
            400,
            "validation_error",
            {"allowed_events": sorted(API_V1_WEBHOOK_EVENTS)},
        )
    raw_is_active = data.get("is_active", True)
    if not isinstance(raw_is_active, bool):
        return _api_error("El campo 'is_active' debe ser booleano (true/false).", 400, "validation_error")
    is_active = 1 if raw_is_active else 0

    webhook_id = execute(
        """
        INSERT INTO api_webhooks (name, target_url, event_types, is_active, created_by)
        VALUES (%s, %s, %s, %s, %s)
        RETURNING id
        """,
        (name, target_url, json.dumps(clean_events), is_active, g.user["id"]),
    ).lastrowid
    audit_event(
        "create_webhook",
        "api",
        "api_webhooks",
        webhook_id,
        after={"name": name, "target_url": target_url, "event_types": clean_events, "is_active": is_active},
    )
    return _api_ok(
        {"id": webhook_id, "name": name, "target_url": target_url, "event_types": clean_events, "is_active": bool(is_active)},
        status=201,
    )


@bp.delete("/api/v1/integrations/webhooks/<int:webhook_id>")
@login_required
@roles_required("admin", "gerencia")
def v1_webhooks_delete(webhook_id):
    existing = fetch_one("SELECT id, name FROM api_webhooks WHERE id = %s", (webhook_id,))
    if existing is None:
        return _api_error("Webhook no encontrado.", 404, "not_found")
    execute("DELETE FROM api_webhooks WHERE id = %s", (webhook_id,))
    audit_event("delete_webhook", "api", "api_webhooks", webhook_id, before={"name": existing["name"]})
    return _api_ok({"id": webhook_id, "deleted": True})


@bp.post("/api/v1/integrations/webhooks/inbound")
def v1_webhook_inbound():
    """Recibe eventos firmados HMAC-SHA256 desde sistemas externos (ERP_WEBHOOK_SECRET)."""
    secret = (current_app.config.get("ERP_WEBHOOK_SECRET") or os.getenv("ERP_WEBHOOK_SECRET", "")).strip()
    if not secret:
        return _api_error("El receptor de webhooks no está configurado (ERP_WEBHOOK_SECRET).", 503, "webhook_not_configured")
    raw_sig = (request.headers.get("X-Webhook-Signature") or "").strip()
    if raw_sig.startswith("sha256="):
        raw_sig = raw_sig[7:]
    raw_body = request.get_data(cache=True) or b""
    expected_sig = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    if not raw_sig or not hmac.compare_digest(raw_sig.lower(), expected_sig.lower()):
        try:
            audit_event(
                "webhook_auth_failed",
                "security",
                "api_webhooks",
                result="rejected",
                reason="Firma HMAC-SHA256 ausente o inválida",
                metadata={"path": request.path},
            )
        except Exception:
            pass
        return _api_error("Firma de webhook inválida o ausente.", 401, "invalid_signature")

    data, err = _parse_json_body(
        required_fields=("event", "source", "payload"),
        allowed_fields=("event", "source", "payload", "external_id"),
    )
    if err:
        return err
    if not isinstance(data["payload"], dict):
        return _api_error("El campo 'payload' debe ser un objeto JSON.", 400, "validation_error")

    event_name = str(data["event"]).strip()
    source_name = str(data["source"]).strip()
    external_id = str(data.get("external_id") or "").strip() or None
    corr_id = audit_event(
        "webhook_inbound_received",
        "api",
        "api_webhooks",
        metadata={"event": event_name, "source": source_name, "external_id": external_id},
    )
    return _api_ok(
        {
            "accepted": True,
            "event": event_name,
            "source": source_name,
            "correlation_id": corr_id,
            "received_at": datetime.now(timezone.utc).isoformat(),
        },
        status=202,
    )


@bp.get("/api/v1/integrations/accounting/entries")
@login_required
@roles_required("admin", "gerencia", "contabilidad")
def v1_accounting_entries():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    desde, err = _parse_iso_date_arg("desde")
    if err:
        return err
    hasta, err = _parse_iso_date_arg("hasta")
    if err:
        return err
    status = request.args.get("status", "").strip().lower()
    if status and status not in {"draft", "posted", "exported", "void"}:
        return _api_error("Estado contable inválido.", 400, "validation_error")
    source_module = request.args.get("source_module", "").strip().lower()
    if source_module and source_module not in {"payroll", "inventory", "maintenance", "manual"}:
        return _api_error("Módulo origen contable inválido.", 400, "validation_error")

    where = ["1=1"]
    args = []
    if status:
        where.append("status = %s")
        args.append(status)
    if source_module:
        where.append("source_module = %s")
        args.append(source_module)
    if desde:
        where.append("entry_date >= %s")
        args.append(desde)
    if hasta:
        where.append("entry_date <= %s")
        args.append(hasta)

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM accounting_entries WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT id, entry_number, entry_date, source_module, source_id,
               description, project_id, status, total_debit, total_credit
        FROM accounting_entries
        WHERE {where_sql}
        ORDER BY entry_date DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/integrations/payroll/periods")
@login_required
@roles_required("admin", "gerencia", "rrhh", "contabilidad")
def v1_payroll_periods():
    limit, offset, err = _parse_pagination()
    if err:
        return err
    status = request.args.get("status", "").strip().lower()
    if status and status not in {"draft", "calculated", "paid", "closed"}:
        return _api_error("Estado de período de nómina inválido.", 400, "validation_error")
    approval_status = request.args.get("approval_status", "").strip().lower()
    if approval_status and approval_status not in {"pending", "reviewed", "approved", "rejected"}:
        return _api_error("Estado de aprobación de nómina inválido.", 400, "validation_error")

    where = ["1=1"]
    args = []
    if status:
        where.append("status = %s")
        args.append(status)
    if approval_status:
        where.append("approval_status = %s")
        args.append(approval_status)

    where_sql = " AND ".join(where)
    total = int(fetch_one(f"SELECT COUNT(*) AS c FROM payroll_periods WHERE {where_sql}", args)["c"])
    rows = fetch_all(
        f"""
        SELECT id, period_start, period_end, payment_date, status, approval_status, approved_at
        FROM payroll_periods
        WHERE {where_sql}
        ORDER BY period_start DESC, id DESC
        LIMIT %s OFFSET %s
        """,
        [*args, limit, offset],
    )
    return _api_ok(
        [dict(r) for r in rows],
        pagination={"limit": limit, "offset": offset, "total": total},
    )


@bp.get("/api/v1/integrations/reports/summary")
@login_required
@roles_required(*API_V1_READ_ROLES)
def v1_reports_summary():
    values = kpi_values()
    return _api_ok(
        {
            "generated_at": values["generated_at"],
            "kpis": {
                "active_people": values["active_people"],
                "active_projects": values["active_projects"],
                "sst_compliance_percent": values["sst_compliance_percent"],
                "open_incidents": values["open_incidents"],
                "equipment_available": values["equipment_available"],
            },
            "sig_findings": values["sig_report"]["findings"],
        }
    )
