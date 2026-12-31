import csv
from datetime import date, timedelta
from io import StringIO

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for

from .db import execute, fetch_all, fetch_one, transaction
from .notifications import create_notification
from .utils import audit_event, csv_safe_row, has_permission, login_required, roles_required

bp = Blueprint("attendance", __name__, url_prefix="/asistencia")

ATTENDANCE_STATUSES = [
    ("present", "Asistió"),
    ("late", "Llegada tarde"),
    ("absent", "Inasistencia"),
    ("justified", "Inasistencia justificada"),
    ("incapacity", "Incapacidad médica"),
    ("permission", "Permiso / Licencia"),
]
STATUS_LABELS = dict(ATTENDANCE_STATUSES)
VALID_STATUSES = set(STATUS_LABELS.keys())

FULL_ACCESS_ROLES = {"admin", "gerencia", "coordinador_operativo", "rrhh", "asistente_administrativa"}
CAN_MARK_ROLES = FULL_ACCESS_ROLES | {"supervisor_operaciones", "supervisor_sst"}
CAN_SEE_ALERTS_ROLES = FULL_ACCESS_ROLES | {"sst", "supervisor_sst"}
CAN_EXPORT_ROLES = FULL_ACCESS_ROLES | {"contabilidad"}


def _user_roles():
    return {row["name"] for row in g.get("user_roles", [])}


def _current_employee():
    if not g.get("user"):
        return None
    if g.user["employee_id"]:
        emp = fetch_one(
            "SELECT * FROM employees WHERE id = %s AND deleted_at IS NULL",
            (g.user["employee_id"],),
        )
        if emp:
            return emp
    if g.user["username"]:
        return fetch_one(
            "SELECT * FROM employees WHERE identification_number = %s AND deleted_at IS NULL",
            (g.user["username"],),
        )
    return None


def _is_supervisor_scoped(roles):
    return (
        bool(roles.intersection({"supervisor_operaciones", "supervisor_sst"}))
        and not roles.intersection(FULL_ACCESS_ROLES)
    )


def _allowed_employee_ids_for_supervisor(supervisor_emp_id):
    if not supervisor_emp_id:
        return set()
    rows = fetch_all(
        """
        SELECT DISTINCT cm.employee_id
        FROM crew_members cm
        JOIN crews c ON c.id = cm.crew_id
        WHERE c.supervisor_employee_id = %s AND c.deleted_at IS NULL
        """,
        (supervisor_emp_id,),
    )
    return {row["employee_id"] for row in rows}


def _time_to_minutes(hhmm):
    """Convierte 'HH:MM' a minutos desde medianoche, o None si es inválido."""
    if not hhmm or ":" not in str(hhmm):
        return None
    try:
        parts = str(hhmm).strip().split(":")
        h, m = int(parts[0]), int(parts[1])
        if 0 <= h <= 23 and 0 <= m <= 59:
            return h * 60 + m
    except (ValueError, IndexError):
        return None
    return None


def _minutes_to_time(total_minutes):
    h = (total_minutes // 60) % 24
    m = total_minutes % 60
    return f"{h:02d}:{m:02d}"


def default_grace_minutes_for(entry_time):
    """Regla de tolerancia: 20 min para entradas <= 07:00 (y antes de 07:30); 10 min desde 07:30 en adelante."""
    mins = _time_to_minutes(entry_time)
    if mins is None:
        return 20
    if mins >= 7 * 60 + 30:  # >= 07:30
        return 10
    return 20


def _effective_schedule_for_project(project_id):
    if project_id:
        sched = fetch_one(
            "SELECT * FROM work_schedules WHERE project_id = %s AND is_active = 1 ORDER BY id DESC LIMIT 1",
            (project_id,),
        )
        if sched:
            return sched
    return fetch_one(
        "SELECT * FROM work_schedules WHERE project_id IS NULL AND is_active = 1 ORDER BY id DESC LIMIT 1"
    )


def _parse_date(raw_value, fallback=None):
    default_date = fallback or date.today()
    if not raw_value:
        return default_date.isoformat()
    try:
        return date.fromisoformat(raw_value.strip()).isoformat()
    except ValueError:
        return default_date.isoformat()


def _build_alerts(target_date):
    """Genera alertas operativas de asistencia para Coordinador, RR.HH., Gerencia y SST."""
    alerts = []
    cutoff_7d = (date.fromisoformat(target_date) - timedelta(days=6)).isoformat()

    # 1. Inasistencias sin justificar en la fecha consultada
    absents_today = fetch_all(
        """
        SELECT ar.id, ar.attendance_date, ar.notes,
               e.first_name || ' ' || e.last_name AS employee_name,
               c.name AS crew_name
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        LEFT JOIN crews c ON c.id = ar.crew_id
        WHERE ar.attendance_date = %s AND ar.status = 'absent' AND e.deleted_at IS NULL
        ORDER BY e.last_name, e.first_name
        """,
        (target_date,),
    )
    if absents_today:
        names = ", ".join(r["employee_name"] for r in absents_today[:4])
        extra = f" y {len(absents_today) - 4} más" if len(absents_today) > 4 else ""
        alerts.append(
            {
                "severity": "critical",
                "title": f"{len(absents_today)} inasistencia(s) sin justificar el {target_date}",
                "detail": f"Colaboradores: {names}{extra}. Requiere verificación operativa y seguimiento de RR.HH.",
            }
        )

    # 2. Incapacidades médicas recientes (últimos 7 días)
    incapacities = fetch_all(
        """
        SELECT DISTINCT e.id, e.first_name || ' ' || e.last_name AS employee_name,
               MAX(ar.attendance_date) AS last_date
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        WHERE ar.attendance_date >= %s AND ar.attendance_date <= %s
          AND ar.status = 'incapacity' AND e.deleted_at IS NULL
        GROUP BY e.id, e.first_name, e.last_name
        ORDER BY last_date DESC
        """,
        (cutoff_7d, target_date),
    )
    if incapacities:
        names = ", ".join(r["employee_name"] for r in incapacities[:4])
        extra = f" y {len(incapacities) - 4} más" if len(incapacities) > 4 else ""
        alerts.append(
            {
                "severity": "warning",
                "title": f"{len(incapacities)} colaborador(es) con incapacidad médica (últimos 7 días)",
                "detail": f"{names}{extra}. Verificar soporte médico para RR.HH. y SST.",
            }
        )

    # 3. Reincidencia de llegadas tarde (>= 2 en los últimos 7 días)
    repeated_lates = fetch_all(
        """
        SELECT e.first_name || ' ' || e.last_name AS employee_name, COUNT(*) AS late_count
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        WHERE ar.attendance_date >= %s AND ar.attendance_date <= %s
          AND ar.status = 'late' AND e.deleted_at IS NULL
        GROUP BY e.id, e.first_name, e.last_name
        HAVING COUNT(*) >= 2
        ORDER BY late_count DESC
        """,
        (cutoff_7d, target_date),
    )
    if repeated_lates:
        summary = ", ".join(f"{r['employee_name']} ({r['late_count']})" for r in repeated_lates[:4])
        alerts.append(
            {
                "severity": "warning",
                "title": f"Reincidencia de llegadas tarde ({len(repeated_lates)} colaborador/es)",
                "detail": f"Últimos 7 días: {summary}.",
            }
        )

    # 4. Cuadrillas activas sin ningún registro de asistencia en la fecha consultada
    unmarked_crews = fetch_all(
        """
        SELECT c.id, c.name
        FROM crews c
        WHERE c.status = 'active' AND c.deleted_at IS NULL
          AND EXISTS (SELECT 1 FROM crew_members cm WHERE cm.crew_id = c.id)
          AND NOT EXISTS (
              SELECT 1 FROM attendance_records ar
              JOIN crew_members cm ON cm.employee_id = ar.employee_id
              WHERE cm.crew_id = c.id AND ar.attendance_date = %s
          )
        ORDER BY c.name
        """,
        (target_date,),
    )
    if unmarked_crews:
        crew_names = ", ".join(r["name"] for r in unmarked_crews[:5])
        alerts.append(
            {
                "severity": "info",
                "title": f"{len(unmarked_crews)} cuadrilla(s) sin toma de asistencia el {target_date}",
                "detail": f"Pendientes por registrar: {crew_names}.",
            }
        )

    return alerts


def get_employee_attendance_summary(employee_id, days=30):
    """Resumen rápido de asistencia para el panel personal del colaborador."""
    if not employee_id:
        return {"present": 0, "late": 0, "absent": 0, "justified": 0, "incapacity": 0, "permission": 0, "warnings": []}
    cutoff = (date.today() - timedelta(days=days)).isoformat()
    rows = fetch_all(
        """
        SELECT attendance_date, status, check_in_time, notes
        FROM attendance_records
        WHERE employee_id = %s AND attendance_date >= %s
        ORDER BY attendance_date DESC
        """,
        (employee_id, cutoff),
    )
    counts = {k: 0 for k in VALID_STATUSES}
    warnings = []
    cutoff_15d = (date.today() - timedelta(days=15)).isoformat()
    for row in rows:
        if row["status"] in counts:
            counts[row["status"]] += 1
        if row["attendance_date"] >= cutoff_15d and row["status"] in {"absent", "late"}:
            warnings.append(row)
    counts["warnings"] = warnings
    counts["recent"] = rows
    return counts


@bp.route("/")
@login_required
def index():
    roles = _user_roles()
    # Colaboradores (jardinero / conductor) van directo a su panel personal de asistencia.
    if roles and roles <= {"jardinero", "conductor"}:
        return redirect(url_for("attendance.my_attendance"))

    from .hr import _sync_expired_vacations
    _sync_expired_vacations()
    target_date = _parse_date(request.args.get("fecha"))
    selected_project_id = request.args.get("proyecto", "").strip()
    selected_crew_id = request.args.get("cuadrilla", "").strip()
    selected_status = request.args.get("estado", "").strip()

    can_mark = bool(roles.intersection(CAN_MARK_ROLES))
    can_see_alerts = bool(roles.intersection(CAN_SEE_ALERTS_ROLES))
    can_export = bool(roles.intersection(CAN_EXPORT_ROLES))
    can_manage_crews = bool(roles.intersection({"admin", "gerencia", "coordinador_operativo", "rrhh"}))
    supervisor_scoped = _is_supervisor_scoped(roles)

    supervisor_emp = _current_employee() if supervisor_scoped else None
    supervisor_emp_id = supervisor_emp["id"] if supervisor_emp else -1

    if supervisor_scoped:
        crews = fetch_all(
            """
            SELECT c.id, c.name, c.project_id, p.code AS project_code, p.name AS project_name
            FROM crews c
            LEFT JOIN projects p ON p.id = c.project_id
            WHERE c.deleted_at IS NULL AND c.supervisor_employee_id = %s
            ORDER BY c.name
            """,
            (supervisor_emp_id,),
        )
        projects = fetch_all(
            """
            SELECT DISTINCT p.id, p.code, p.name
            FROM projects p
            JOIN crews c ON c.project_id = p.id
            WHERE p.deleted_at IS NULL AND c.deleted_at IS NULL AND c.supervisor_employee_id = %s
            ORDER BY p.code
            """,
            (supervisor_emp_id,),
        )
    else:
        crews = fetch_all(
            """
            SELECT c.id, c.name, c.project_id, p.code AS project_code, p.name AS project_name
            FROM crews c
            LEFT JOIN projects p ON p.id = c.project_id
            WHERE c.deleted_at IS NULL
            ORDER BY c.name
            """
        )
        projects = fetch_all(
            "SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code"
        )

    where = ["e.deleted_at IS NULL", "e.status IN ('active', 'incapacitated')"]
    args = [target_date]

    if supervisor_scoped:
        where.append(
            "EXISTS (SELECT 1 FROM crew_members cm2 JOIN crews c2 ON c2.id = cm2.crew_id "
            "WHERE cm2.employee_id = e.id AND c2.supervisor_employee_id = %s AND c2.deleted_at IS NULL)"
        )
        args.append(supervisor_emp_id)

    if selected_project_id.isdigit():
        where.append(
            "(EXISTS (SELECT 1 FROM crew_members cmp JOIN crews cp ON cp.id = cmp.crew_id "
            "WHERE cmp.employee_id = e.id AND cp.project_id = %s AND cp.deleted_at IS NULL) "
            "OR EXISTS (SELECT 1 FROM project_assignments pa WHERE pa.employee_id = e.id AND pa.project_id = %s))"
        )
        args.extend([int(selected_project_id), int(selected_project_id)])

    if selected_crew_id.isdigit():
        where.append("EXISTS (SELECT 1 FROM crew_members cmf WHERE cmf.employee_id = e.id AND cmf.crew_id = %s)")
        args.append(int(selected_crew_id))

    employees = fetch_all(
        f"""
        SELECT e.id, e.first_name, e.last_name, e.identification_number, e.position, e.status AS employee_status,
               (SELECT c.id FROM crew_members cm JOIN crews c ON c.id = cm.crew_id
                WHERE cm.employee_id = e.id AND c.deleted_at IS NULL ORDER BY c.id LIMIT 1) AS crew_id,
               (SELECT c.name FROM crew_members cm JOIN crews c ON c.id = cm.crew_id
                WHERE cm.employee_id = e.id AND c.deleted_at IS NULL ORDER BY c.id LIMIT 1) AS crew_name,
               (SELECT c.project_id FROM crew_members cm JOIN crews c ON c.id = cm.crew_id
                WHERE cm.employee_id = e.id AND c.deleted_at IS NULL ORDER BY c.id LIMIT 1) AS project_id,
               (SELECT p.code FROM crew_members cm JOIN crews c ON c.id = cm.crew_id
                LEFT JOIN projects p ON p.id = c.project_id
                WHERE cm.employee_id = e.id AND c.deleted_at IS NULL ORDER BY c.id LIMIT 1) AS project_code,
               ar.id AS attendance_id,
               ar.status AS attendance_status,
               ar.check_in_time,
               ar.notes AS attendance_notes,
               u_rec.full_name AS recorded_by_name
        FROM employees e
        LEFT JOIN attendance_records ar
               ON ar.employee_id = e.id AND ar.attendance_date = %s
        LEFT JOIN users u_rec ON u_rec.id = ar.recorded_by_user_id
        WHERE {' AND '.join(where)}
        ORDER BY e.last_name, e.first_name
        """,
        tuple(args),
    )

    # Sincroniza la hora de entrada esperada desde el horario de la cuadrilla / proyecto
    _sched_cache = {}
    enriched_employees = []
    for emp in employees:
        row = dict(emp)
        pid = row.get("project_id")
        if pid not in _sched_cache:
            _sched_cache[pid] = _effective_schedule_for_project(pid)
        sched = _sched_cache[pid]
        row["scheduled_entry_time"] = sched["entry_time"] if sched else ""
        row["scheduled_grace_minutes"] = int(sched["grace_minutes"] or 0) if sched else 0
        row["scheduled_name"] = sched["name"] if sched else ""
        enriched_employees.append(row)
    employees = enriched_employees

    crew_coverage = []
    unassigned_active_count = 0
    if not supervisor_scoped:
        crew_coverage = fetch_all(
            """
            SELECT c.id, c.name AS crew_name,
                   COALESCE(p.code, 'Sin proyecto') AS project_code,
                   COALESCE(sup.first_name || ' ' || sup.last_name, 'Sin supervisor') AS supervisor_name,
                   COUNT(DISTINCT cm.employee_id) AS member_count,
                   COUNT(DISTINCT ar.employee_id) AS marked_count
            FROM crews c
            LEFT JOIN projects p ON p.id = c.project_id
            LEFT JOIN employees sup ON sup.id = c.supervisor_employee_id
            LEFT JOIN crew_members cm ON cm.crew_id = c.id
            LEFT JOIN attendance_records ar ON ar.employee_id = cm.employee_id AND ar.attendance_date = %s
            WHERE c.deleted_at IS NULL AND c.status = 'active'
            GROUP BY c.id, c.name, p.code, sup.first_name, sup.last_name
            ORDER BY c.name
            """,
            (target_date,),
        )
        unassigned_row = fetch_one(
            """
            SELECT COUNT(*) AS total
            FROM employees e
            WHERE e.deleted_at IS NULL AND e.status = 'active'
              AND NOT EXISTS (
                  SELECT 1 FROM crew_members cm JOIN crews c ON c.id = cm.crew_id
                  WHERE cm.employee_id = e.id AND c.deleted_at IS NULL
              )
            """
        )
        unassigned_active_count = int(unassigned_row["total"]) if unassigned_row else 0

    summary = {
        "total": len(employees),
        "present": 0,
        "late": 0,
        "absent": 0,
        "justified": 0,
        "incapacity": 0,
        "permission": 0,
        "unmarked": 0,
    }
    for emp in employees:
        st = emp["attendance_status"]
        if st in summary:
            summary[st] += 1
        else:
            summary["unmarked"] += 1

    if selected_status:
        if selected_status == "unmarked":
            employees = [e for e in employees if not e["attendance_status"]]
        elif selected_status in VALID_STATUSES:
            employees = [e for e in employees if e["attendance_status"] == selected_status]

    alerts = _build_alerts(target_date) if can_see_alerts else []
    target_dt = date.fromisoformat(target_date)
    prev_date = (target_dt - timedelta(days=1)).isoformat()
    next_date = (target_dt + timedelta(days=1)).isoformat()
    today_iso = date.today().isoformat()

    return render_template(
        "attendance/index.html",
        target_date=target_date,
        prev_date=prev_date,
        next_date=next_date,
        today_iso=today_iso,
        selected_project_id=selected_project_id,
        selected_crew_id=selected_crew_id,
        selected_status=selected_status,
        projects=projects,
        crews=crews,
        crew_coverage=crew_coverage,
        unassigned_active_count=unassigned_active_count,
        employees=employees,
        statuses=ATTENDANCE_STATUSES,
        status_labels=STATUS_LABELS,
        summary=summary,
        alerts=alerts,
        can_mark=can_mark,
        can_see_alerts=can_see_alerts,
        can_export=can_export,
        can_manage_crews=can_manage_crews,
        supervisor_scoped=supervisor_scoped,
    )


@bp.post("/registrar")
@login_required
@roles_required(*sorted(CAN_MARK_ROLES))
def save_batch():
    roles = _user_roles()
    target_date = _parse_date(request.form.get("attendance_date"))
    selected_crew_id = request.form.get("cuadrilla", "").strip()
    supervisor_scoped = _is_supervisor_scoped(roles)
    allowed_ids = None
    if supervisor_scoped:
        sup_emp = _current_employee()
        allowed_ids = _allowed_employee_ids_for_supervisor(sup_emp["id"] if sup_emp else None)

    employee_ids = request.form.getlist("employee_ids")
    saved_count = 0
    absent_notified = 0
    incapacity_notified = 0
    late_notified = 0

    with transaction():
        for raw_emp_id in employee_ids:
            if not str(raw_emp_id).isdigit():
                continue
            emp_id = int(raw_emp_id)
            if allowed_ids is not None and emp_id not in allowed_ids:
                continue

            status = (request.form.get(f"status_{emp_id}") or "").strip()
            if status not in VALID_STATUSES:
                continue

            check_in_time = (request.form.get(f"time_{emp_id}") or "").strip() or None
            notes = (request.form.get(f"notes_{emp_id}") or "").strip() or None
            crew_raw = (request.form.get(f"crew_{emp_id}") or "").strip()
            proj_raw = (request.form.get(f"project_{emp_id}") or "").strip()
            crew_id = int(crew_raw) if crew_raw.isdigit() else None
            project_id = int(proj_raw) if proj_raw.isdigit() else None

            # Sincroniza hora de entrada con el horario de la cuadrilla / proyecto si se dejó vacía
            schedule = _effective_schedule_for_project(project_id)
            if status == "present" and not check_in_time and schedule:
                check_in_time = schedule["entry_time"]

            # Validación automática de margen de tolerancia según horario del proyecto
            if status == "present" and check_in_time and schedule:
                entry_mins = _time_to_minutes(schedule["entry_time"])
                in_mins = _time_to_minutes(check_in_time)
                grace = int(schedule["grace_minutes"] or 0)
                if entry_mins is not None and in_mins is not None and in_mins > entry_mins + grace:
                    status = "late"
                    limit_str = _minutes_to_time(entry_mins + grace)
                    auto_note = f"Llegada tarde automática (entrada {check_in_time}, límite {limit_str})"
                    notes = f"{notes} · {auto_note}" if notes else auto_note

            val_status = "pending" if status in {"incapacity", "justified", "permission"} else "validated"
            execute(
                """
                INSERT INTO attendance_records
                (employee_id, crew_id, project_id, attendance_date, status, check_in_time, notes, validation_status, recorded_by_user_id)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (employee_id, attendance_date) DO UPDATE SET
                    crew_id = EXCLUDED.crew_id,
                    project_id = EXCLUDED.project_id,
                    status = EXCLUDED.status,
                    check_in_time = EXCLUDED.check_in_time,
                    notes = EXCLUDED.notes,
                    validation_status = EXCLUDED.validation_status,
                    recorded_by_user_id = EXCLUDED.recorded_by_user_id,
                    updated_at = CURRENT_TIMESTAMP
                """,
                (emp_id, crew_id, project_id, target_date, status, check_in_time, notes, val_status, g.user["id"]),
            )
            saved_count += 1

            # Notificaciones automáticas según novedad registrada
            if status in {"absent", "late", "incapacity"}:
                emp = fetch_one(
                    "SELECT id, first_name, last_name, identification_number FROM employees WHERE id = %s",
                    (emp_id,),
                )
                emp_name = f"{emp['first_name']} {emp['last_name']}" if emp else f"Empleado #{emp_id}"
                emp_user = fetch_one(
                    "SELECT id FROM users WHERE is_active = 1 AND (employee_id = %s OR username = %s) LIMIT 1",
                    (emp_id, emp["identification_number"] if emp else ""),
                )

                if status == "absent":
                    absent_notified += 1
                    if emp_user:
                        create_notification(
                            "attendance",
                            f"Advertencia: inasistencia registrada ({target_date})",
                            f"Se registró una inasistencia sin justificar el {target_date}. "
                            f"{('Observación: ' + notes) if notes else 'Comunícate con tu supervisor o RR.HH. si cuentas con soporte.'}",
                            severity="critical",
                            user_id=emp_user["id"],
                            link_url="/asistencia/mi-asistencia",
                            entity_type="attendance_records",
                            entity_id=emp_id,
                            dedupe_key=f"att:user:absent:{emp_id}:{target_date}",
                        )
                    for role_target in ("coordinador_operativo", "rrhh"):
                        create_notification(
                            "attendance",
                            f"Inasistencia sin justificar: {emp_name} ({target_date})",
                            f"Registrada por {g.user['full_name']}. {notes or 'Sin observaciones adicionales.'}",
                            severity="critical",
                            target_role=role_target,
                            link_url=f"/asistencia?fecha={target_date}",
                            entity_type="attendance_records",
                            entity_id=emp_id,
                            dedupe_key=f"att:{role_target}:absent:{emp_id}:{target_date}",
                        )
                elif status == "late":
                    late_notified += 1
                    if emp_user:
                        create_notification(
                            "attendance",
                            f"Aviso de llegada tarde ({target_date})",
                            f"Se registró llegada tarde el {target_date}"
                            f"{(' a las ' + check_in_time) if check_in_time else ''}. "
                            f"{notes or 'Recuerda cumplir con el horario asignado.'}",
                            severity="warning",
                            user_id=emp_user["id"],
                            link_url="/asistencia/mi-asistencia",
                            entity_type="attendance_records",
                            entity_id=emp_id,
                            dedupe_key=f"att:user:late:{emp_id}:{target_date}",
                        )
                elif status == "incapacity":
                    incapacity_notified += 1
                    for role_target in ("coordinador_operativo", "rrhh", "sst"):
                        create_notification(
                            "attendance",
                            f"Incapacidad médica reportada: {emp_name} ({target_date})",
                            f"Reportada por {g.user['full_name']}. {notes or 'Solicitar soporte médico para RR.HH. y seguimiento SST.'}",
                            severity="warning",
                            target_role=role_target,
                            link_url=f"/asistencia?fecha={target_date}",
                            entity_type="attendance_records",
                            entity_id=emp_id,
                            dedupe_key=f"att:{role_target}:incapacity:{emp_id}:{target_date}",
                        )

        audit_event(
            "record_attendance",
            "attendance",
            "attendance_records",
            metadata={
                "date": target_date,
                "saved": saved_count,
                "absent": absent_notified,
                "late": late_notified,
                "incapacity": incapacity_notified,
            },
        )

    if saved_count:
        flash(f"Asistencia del {target_date} guardada ({saved_count} registro(s) actualizado(s)).", "success")
    else:
        flash("No se seleccionaron estados de asistencia para guardar.", "warning")

    redirect_params = {"fecha": target_date}
    if selected_crew_id:
        redirect_params["cuadrilla"] = selected_crew_id
    return redirect(url_for("attendance.index", **redirect_params))


@bp.route("/mi-asistencia")
@login_required
def my_attendance():
    employee = _current_employee()
    if employee is None:
        flash("Tu cuenta de usuario no tiene una ficha de colaborador vinculada.", "warning")
        return redirect(url_for("main.dashboard"))

    summary = get_employee_attendance_summary(employee["id"], days=30)
    return render_template(
        "attendance/my_attendance.html",
        employee=employee,
        summary=summary,
        records=summary["recent"],
        warnings=summary["warnings"],
        status_labels=STATUS_LABELS,
    )


@bp.get("/exportar.csv")
@login_required
@roles_required(*sorted(CAN_EXPORT_ROLES))
def export_csv():
    date_from = _parse_date(request.args.get("desde"), fallback=date.today() - timedelta(days=30))
    date_to = _parse_date(request.args.get("hasta"), fallback=date.today())
    rows = fetch_all(
        """
        SELECT ar.attendance_date, e.identification_number,
               e.first_name || ' ' || e.last_name AS employee_name,
               e.position, COALESCE(c.name, '') AS crew_name,
               ar.status, COALESCE(ar.check_in_time, '') AS check_in_time,
               COALESCE(ar.notes, '') AS notes,
               COALESCE(u.full_name, '') AS recorded_by
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        LEFT JOIN crews c ON c.id = ar.crew_id
        LEFT JOIN users u ON u.id = ar.recorded_by_user_id
        WHERE ar.attendance_date >= %s AND ar.attendance_date <= %s
        ORDER BY ar.attendance_date DESC, e.last_name, e.first_name
        """,
        (date_from, date_to),
    )
    buf = StringIO()
    buf.write("\ufeff")
    writer = csv.writer(buf)
    writer.writerow(["Fecha", "Documento", "Colaborador", "Cargo", "Cuadrilla", "Estado", "Hora entrada", "Observación", "Registrado por"])
    for r in rows:
        writer.writerow(csv_safe_row([
            r["attendance_date"],
            r["identification_number"],
            r["employee_name"],
            r["position"] or "",
            r["crew_name"],
            STATUS_LABELS.get(r["status"], r["status"]),
            r["check_in_time"],
            r["notes"],
            r["recorded_by"],
        ]))
    audit_event("export_csv", "attendance", "attendance_records", metadata={"desde": date_from, "hasta": date_to, "rows": len(rows)})
    return Response(
        buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="asistencia_{date_from}_{date_to}.csv"'},
    )


@bp.route("/horarios")
@login_required
@roles_required(*sorted(CAN_MARK_ROLES))
def schedules_list():
    schedules = fetch_all(
        """
        SELECT ws.*, p.code AS project_code, p.name AS project_name,
               u.full_name AS created_by_name
        FROM work_schedules ws
        LEFT JOIN projects p ON p.id = ws.project_id
        LEFT JOIN users u ON u.id = ws.created_by
        WHERE ws.is_active = 1
        ORDER BY CASE WHEN ws.project_id IS NULL THEN 1 ELSE 0 END, p.code, ws.entry_time
        """
    )
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    can_manage_tolerance = has_permission("attendance.manage_tolerance")
    can_create_schedule = bool(_user_roles().intersection(FULL_ACCESS_ROLES))
    return render_template(
        "attendance/schedules.html",
        schedules=schedules,
        projects=projects,
        can_manage_tolerance=can_manage_tolerance,
        can_create_schedule=can_create_schedule,
    )


@bp.post("/horarios")
@login_required
@roles_required(*sorted(FULL_ACCESS_ROLES))
def schedule_create():
    name = (request.form.get("name") or "").strip()
    entry_time = (request.form.get("entry_time") or "").strip()
    exit_time = (request.form.get("exit_time") or "").strip() or None
    raw_project = (request.form.get("project_id") or "").strip()
    project_id = int(raw_project) if raw_project.isdigit() else None

    if not name or _time_to_minutes(entry_time) is None:
        flash("Ingresa un nombre y una hora de entrada válida (HH:MM).", "danger")
        return redirect(url_for("attendance.schedules_list"))

    auto_grace = default_grace_minutes_for(entry_time)
    raw_grace = (request.form.get("grace_minutes") or "").strip()
    if raw_grace != "":
        if not has_permission("attendance.manage_tolerance"):
            audit_event(
                "tolerance_override_rejected",
                "security",
                "work_schedules",
                result="rejected",
                reason="Sin permiso attendance.manage_tolerance",
                metadata={"requested_grace": raw_grace},
            )
            flash("No tienes permiso para modificar el margen de tolerancia; se aplicó la regla automática.", "warning")
            grace_minutes = auto_grace
        else:
            try:
                grace_minutes = max(0, min(120, int(raw_grace)))
            except ValueError:
                grace_minutes = auto_grace
    else:
        grace_minutes = auto_grace

    created = execute(
        """
        INSERT INTO work_schedules (name, project_id, entry_time, exit_time, grace_minutes, is_active, created_by)
        VALUES (%s, %s, %s, %s, %s, 1, %s) RETURNING id
        """,
        (name, project_id, entry_time, exit_time, grace_minutes, g.user["id"]),
    )
    audit_event(
        "create_schedule",
        "attendance",
        "work_schedules",
        created.lastrowid,
        metadata={"name": name, "project_id": project_id, "entry_time": entry_time, "grace_minutes": grace_minutes},
    )
    flash(f"Horario '{name}' creado (entrada {entry_time}, tolerancia {grace_minutes} min).", "success")
    return redirect(url_for("attendance.schedules_list"))


@bp.post("/horarios/<int:schedule_id>/tolerancia")
@login_required
def schedule_update_tolerance(schedule_id):
    if not has_permission("attendance.manage_tolerance"):
        audit_event(
            "tolerance_update_rejected",
            "security",
            "work_schedules",
            schedule_id,
            result="rejected",
            reason="Sin permiso attendance.manage_tolerance",
        )
        return render_template("error.html", code=403, message="Solo Administración y Coordinación pueden modificar el margen de tolerancia."), 403

    schedule = fetch_one("SELECT * FROM work_schedules WHERE id = %s AND is_active = 1", (schedule_id,))
    if schedule is None:
        return render_template("error.html", code=404, message="Horario no encontrado."), 404

    try:
        new_grace = int((request.form.get("grace_minutes") or "").strip())
        if not (0 <= new_grace <= 120):
            raise ValueError
    except ValueError:
        flash("El margen de tolerancia debe ser un número entre 0 y 120 minutos.", "danger")
        return redirect(url_for("attendance.schedules_list"))

    execute(
        "UPDATE work_schedules SET grace_minutes = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (new_grace, schedule_id),
    )
    audit_event(
        "update_tolerance",
        "attendance",
        "work_schedules",
        schedule_id,
        metadata={"before_grace": schedule["grace_minutes"], "after_grace": new_grace},
    )
    flash(f"Margen de tolerancia actualizado a {new_grace} minutos.", "success")
    return redirect(url_for("attendance.schedules_list"))


@bp.post("/horarios/<int:schedule_id>/eliminar")
@login_required
@roles_required(*sorted(FULL_ACCESS_ROLES))
def schedule_delete(schedule_id):
    execute("UPDATE work_schedules SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (schedule_id,))
    audit_event("delete_schedule", "attendance", "work_schedules", schedule_id)
    flash("Horario desactivado.", "success")
    return redirect(url_for("attendance.schedules_list"))


@bp.post("/<int:record_id>/soporte")
@login_required
@roles_required("admin", "gerencia", "asistente_administrativa", "rrhh", "coordinador_operativo", "sst", "supervisor_sst")
def upload_support(record_id):
    from pathlib import Path
    import uuid
    from flask import current_app
    from werkzeug.utils import secure_filename

    record = fetch_one("SELECT * FROM attendance_records WHERE id = %s", (record_id,))
    if record is None:
        return render_template("error.html", code=404, message="Registro de asistencia no encontrado."), 404
    file_obj = request.files.get("support_file")
    if not file_obj or not file_obj.filename:
        flash("Selecciona un archivo PDF o imagen de soporte.", "danger")
        return redirect(request.form.get("next") or url_for("sst.dashboard"))
    original_name = secure_filename(file_obj.filename)
    ext = Path(original_name).suffix.lower()
    if ext not in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        flash("Formato no permitido. Sube PDF, PNG o JPG.", "danger")
        return redirect(request.form.get("next") or url_for("sst.dashboard"))

    folder = Path(current_app.instance_path) / "support_documents"
    folder.mkdir(parents=True, exist_ok=True)
    stored_name = f"att_{record_id}_{uuid.uuid4().hex[:10]}{ext}"
    file_obj.save(folder / stored_name)
    execute(
        "UPDATE attendance_records SET support_document_name = %s, support_stored_name = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (original_name, stored_name, record_id),
    )
    audit_event("upload_support", "attendance", "attendance_records", record_id, after={"file": original_name})
    flash(f"Soporte '{original_name}' cargado correctamente.", "success")
    return redirect(request.form.get("next") or url_for("sst.dashboard"))


@bp.post("/<int:record_id>/validar")
@login_required
@roles_required("admin", "gerencia", "sst", "supervisor_sst", "rrhh", "coordinador_operativo")
def validate_record(record_id):
    from datetime import datetime, timezone
    from .utils import has_permission

    record = fetch_one("SELECT * FROM attendance_records WHERE id = %s", (record_id,))
    if record is None:
        return render_template("error.html", code=404, message="Registro no encontrado."), 404
    if record["status"] == "incapacity" and not has_permission("sst.validate_incapacities"):
        audit_event("validate_rejected", "security", "attendance_records", record_id, result="rejected", reason="Permiso sst.validate_incapacities requerido")
        return render_template("error.html", code=403, message="No tienes permiso para validar incapacidades (requiere SST)."), 403

    decision = (request.form.get("decision") or "").strip()
    if decision not in {"validated", "rejected"}:
        flash("Decisión de validación no válida.", "danger")
        return redirect(request.form.get("next") or url_for("sst.dashboard"))

    if decision == "validated" and record["status"] in {"incapacity", "justified", "permission"} and not record["support_stored_name"]:
        flash("No se puede validar sin soporte: primero debes subir el documento soporte (incapacidad médica o excusa firmada).", "warning")
        return redirect(request.form.get("next") or url_for("sst.dashboard"))

    notes = (request.form.get("validation_notes") or "").strip() or None
    now_iso = datetime.now(timezone.utc).isoformat(timespec="minutes")
    if decision == "rejected":
        execute(
            """
            UPDATE attendance_records
            SET validation_status = 'rejected', status = 'absent',
                validated_by_user_id = %s, validated_at = %s, validation_notes = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (g.user["id"], now_iso, notes or "Rechazada en validación (sin soporte válido)", record_id),
        )
        flash("Novedad rechazada y reclasificada como inasistencia injustificada.", "warning")
    else:
        execute(
            """
            UPDATE attendance_records
            SET validation_status = 'validated',
                validated_by_user_id = %s, validated_at = %s, validation_notes = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (g.user["id"], now_iso, notes, record_id),
        )
        if record["status"] == "incapacity":
            execute(
                "UPDATE employees SET status = 'incapacitated', updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                (record["employee_id"],),
            )
            flash("Incapacidad validada: estatus del colaborador actualizado a 'Incapacitado'.", "success")
        else:
            flash("Novedad validada correctamente.", "success")
    audit_event("validate_attendance", "sst" if record["status"] == "incapacity" else "attendance", "attendance_records", record_id, after={"decision": decision, "notes": notes})
    return redirect(request.form.get("next") or url_for("sst.dashboard"))
