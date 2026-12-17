import csv
import json
from datetime import date
from io import BytesIO, StringIO

from flask import Blueprint, current_app, g, jsonify, make_response, request, send_file

from .db import execute, fetch_all, fetch_one
from .utils import DELETE_TARGETS, delete_confirmation, login_required, permission_required, roles_required, soft_delete_entity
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
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in {"=", "+", "-", "@"} else text
