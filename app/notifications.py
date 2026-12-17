import json
from datetime import date, datetime, timedelta, timezone

import click
from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from .db import execute, fetch_all, fetch_one
from .utils import login_required, roles_required

bp = Blueprint("notifications", __name__)


def _log_audit(action, entity_type, entity_id=None, metadata=None):
    user = g.get("user")
    execute(
        "INSERT INTO audit_log (user_id, action, entity_type, entity_id, metadata_json) VALUES (%s, %s, %s, %s, %s)",
        (
            user["id"] if user else None,
            action,
            entity_type,
            entity_id,
            json.dumps(metadata, ensure_ascii=False, default=str) if metadata is not None else None,
        ),
    )


def _current_role_names():
    roles = {row["name"] for row in g.get("user_roles", [])}
    if roles.intersection({"gerencia", "supervisor_operaciones", "coordinador_operativo"}):
        roles.add("operaciones")
    if roles.intersection({"gerencia", "supervisor_sst"}):
        roles.add("sst")
    if "gerencia" in roles:
        roles.update({"rrhh", "contabilidad"})
    return roles


def _visibility_clause():
    user = g.get("user")
    if not user:
        return "1=0", []
    roles = _current_role_names()
    if "admin" in roles:
        return "(user_id = %s OR user_id IS NULL)", [user["id"]]
    if not roles:
        return "user_id = %s", [user["id"]]
    placeholders = ", ".join("%s" for _ in roles)
    if roles <= {"jardinero", "conductor"}:
        return (
            f"(user_id = %s OR (user_id IS NULL AND target_role IN ({placeholders})))",
            [user["id"], *sorted(roles)],
        )
    return (
        f"(user_id = %s OR (user_id IS NULL AND (target_role IS NULL OR target_role IN ({placeholders}))))",
        [user["id"], *sorted(roles)],
    )


def create_notification(
    category,
    title,
    message,
    *,
    severity="info",
    user_id=None,
    target_role=None,
    link_url=None,
    entity_type=None,
    entity_id=None,
    dedupe_key=None,
):
    """Inserta una notificación evitando duplicados activos por dedupe_key."""
    if dedupe_key:
        existing = fetch_one(
            "SELECT id FROM notifications WHERE dedupe_key = %s AND is_read = 0",
            (dedupe_key,),
        )
        if existing is not None:
            return existing["id"], False
    cursor = execute(
        """
        INSERT INTO notifications
        (user_id, target_role, category, severity, title, message, link_url, entity_type, entity_id, dedupe_key, created_at)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            user_id,
            target_role,
            category,
            severity,
            title,
            message,
            link_url,
            entity_type,
            entity_id,
            dedupe_key,
            datetime.now(timezone.utc).isoformat(),
        ),
    )
    return cursor.lastrowid, True


def get_unread_notifications_count():
    if not g.get("user"):
        return 0
    clause, args = _visibility_clause()
    row = fetch_one(f"SELECT COUNT(*) AS total FROM notifications WHERE is_read = 0 AND {clause}", args)
    return int(row["total"]) if row else 0


def evaluate_automatic_notifications():
    """Evalúa reglas operativas, SST, RRHH y contables para generar alertas automáticas."""
    today = date.today()
    today_iso = today.isoformat()
    in_7_days = (today + timedelta(days=7)).isoformat()
    in_15_days = (today + timedelta(days=15)).isoformat()
    created_count = 0
    breakdown = {"inventory": 0, "equipment": 0, "sst": 0, "projects": 0, "payroll": 0, "attendance": 0}

    low_materials = fetch_all(
        """
        SELECT id, sku, name, current_stock, minimum_stock, unit
        FROM materials
        WHERE status = 'active' AND deleted_at IS NULL AND current_stock <= minimum_stock
        """
    )
    for mat in low_materials:
        is_zero = float(mat["current_stock"] or 0) <= 0
        _, created = create_notification(
            "inventory",
            f"{'Sin stock' if is_zero else 'Stock bajo mínimo'}: {mat['name']}",
            f"SKU {mat['sku']} tiene {mat['current_stock']} {mat['unit']} (mínimo: {mat['minimum_stock']} {mat['unit']}).",
            severity="critical" if is_zero else "warning",
            target_role="operaciones",
            link_url="/recursos/materiales",
            entity_type="materials",
            entity_id=mat["id"],
            dedupe_key=f"low_stock:material:{mat['id']}",
        )
        if created:
            created_count += 1
            breakdown["inventory"] += 1

    due_equipment = fetch_all(
        """
        SELECT id, asset_code, name, next_service_date
        FROM equipment
        WHERE deleted_at IS NULL AND status != 'out_of_service'
          AND next_service_date IS NOT NULL AND next_service_date <= %s
        """,
        (in_7_days,),
    )
    for eq in due_equipment:
        overdue = eq["next_service_date"] < today_iso
        _, created = create_notification(
            "equipment",
            f"{'Mantenimiento vencido' if overdue else 'Mantenimiento próximo'}: {eq['name']}",
            f"Activo {eq['asset_code']} con fecha de servicio {eq['next_service_date']}.",
            severity="critical" if overdue else "warning",
            target_role="operaciones",
            link_url="/recursos/maquinaria",
            entity_type="equipment",
            entity_id=eq["id"],
            dedupe_key=f"equipment_service:{eq['id']}:{eq['next_service_date']}",
        )
        if created:
            created_count += 1
            breakdown["equipment"] += 1

    open_incidents = fetch_all(
        """
        SELECT id, incident_type, severity, occurred_at
        FROM sst_incidents
        WHERE status != 'closed' AND severity IN ('high', 'critical')
        """
    )
    for inc in open_incidents:
        _, created = create_notification(
            "sst",
            f"Incidente SST {inc['severity'].upper()} pendiente de cierre",
            f"Incidente #{inc['id']} ({inc['incident_type']}) registrado el {inc['occurred_at'][:10]} sigue abierto.",
            severity="critical" if inc["severity"] == "critical" else "warning",
            target_role="sst",
            link_url="/sst",
            entity_type="sst_incidents",
            entity_id=inc["id"],
            dedupe_key=f"sst_incident_open:{inc['id']}",
        )
        if created:
            created_count += 1
            breakdown["sst"] += 1

    overdue_plans = fetch_all(
        """
        SELECT id, description, due_date
        FROM action_plans
        WHERE status != 'completed' AND due_date IS NOT NULL AND due_date < %s
        """,
        (today_iso,),
    )
    for plan in overdue_plans:
        _, created = create_notification(
            "projects",
            f"Plan de acción vencido (#{plan['id']})",
            f"Vencido el {plan['due_date']}: {plan['description'][:120]}",
            severity="warning",
            target_role="operaciones",
            link_url="/recursos/auditorias",
            entity_type="action_plans",
            entity_id=plan["id"],
            dedupe_key=f"action_plan_overdue:{plan['id']}:{plan['due_date']}",
        )
        if created:
            created_count += 1
            breakdown["projects"] += 1

    unposted_payrolls = fetch_all(
        """
        SELECT pp.id, pp.period_start, pp.period_end, pp.status
        FROM payroll_periods pp
        WHERE pp.status IN ('calculated', 'paid', 'closed')
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'payroll' AND ae.source_id = pp.id AND ae.status != 'void'
          )
        """
    )
    for period in unposted_payrolls:
        _, created = create_notification(
            "payroll",
            f"Nómina pendiente de contabilización ({period['period_start']} → {period['period_end']})",
            f"El período #{period['id']} está en estado '{period['status']}' y aún no tiene comprobante contable.",
            severity="info",
            target_role="contabilidad",
            link_url=f"/rrhh/nomina/{period['id']}",
            entity_type="payroll_periods",
            entity_id=period["id"],
            dedupe_key=f"payroll_unposted:{period['id']}",
        )
        if created:
            created_count += 1
            breakdown["payroll"] += 1

    expiring_employees = fetch_all(
        """
        SELECT id, first_name || ' ' || last_name AS full_name, contract_end_date
        FROM employees
        WHERE status = 'active' AND deleted_at IS NULL
          AND contract_end_date IS NOT NULL AND contract_end_date BETWEEN %s AND %s
        """,
        (today_iso, in_15_days),
    )
    for emp in expiring_employees:
        _, created = create_notification(
            "payroll",
            f"Contrato próximo a vencer: {emp['full_name']}",
            f"El contrato finaliza el {emp['contract_end_date']}.",
            severity="warning",
            target_role="rrhh",
            link_url=f"/rrhh/empleados/{emp['id']}",
            entity_type="employees",
            entity_id=emp["id"],
            dedupe_key=f"contract_expiring:employee:{emp['id']}:{emp['contract_end_date']}",
        )
        if created:
            created_count += 1
            breakdown["payroll"] += 1

    # 6. Asistencia: reincidencia de inasistencias injustificadas (>=2 en 15 días) y cuadrillas sin marcar hoy
    cutoff_15d = (today - timedelta(days=15)).isoformat()
    repeated_absences = fetch_all(
        """
        SELECT e.id, e.first_name || ' ' || e.last_name AS full_name, COUNT(*) AS absences
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id
        WHERE ar.status = 'absent' AND ar.attendance_date >= %s AND e.deleted_at IS NULL
        GROUP BY e.id, e.first_name, e.last_name
        HAVING COUNT(*) >= 2
        """,
        (cutoff_15d,),
    )
    for row in repeated_absences:
        for role_target in ("coordinador_operativo", "rrhh"):
            _, created = create_notification(
                "attendance",
                f"Ausentismo reiterado: {row['full_name']} ({row['absences']} inasistencias)",
                f"Acumula {row['absences']} inasistencias sin justificar en los últimos 15 días.",
                severity="critical",
                target_role=role_target,
                link_url="/asistencia",
                entity_type="employees",
                entity_id=row["id"],
                dedupe_key=f"att_repeat:{role_target}:{row['id']}:{today_iso}",
            )
            if created:
                created_count += 1
                breakdown["attendance"] += 1

    return {"created": created_count, "breakdown": breakdown}


@bp.get("/notificaciones")
@login_required
def notification_list():
    only_unread = request.args.get("estado", "all") == "unread"
    category = request.args.get("categoria", "").strip()
    clause, args = _visibility_clause()
    filters = [clause]
    if only_unread:
        filters.append("is_read = 0")
    if category:
        filters.append("category = %s")
        args.append(category)
    where_sql = " AND ".join(filters)
    items = fetch_all(
        f"""
        SELECT * FROM notifications
        WHERE {where_sql}
        ORDER BY is_read ASC,
                 CASE severity WHEN 'critical' THEN 0 WHEN 'warning' THEN 1 ELSE 2 END,
                 created_at DESC, id DESC
        LIMIT 100
        """,
        args,
    )
    return render_template(
        "notifications/index.html",
        notifications=items,
        only_unread=only_unread,
        selected_category=category,
        unread_count=get_unread_notifications_count(),
    )


@bp.post("/notificaciones/evaluar")
@login_required
@roles_required("admin", "gerencia", "contabilidad", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def evaluate_now():
    summary = evaluate_automatic_notifications()
    _log_audit("evaluate", "notifications", metadata=summary)
    flash(f"Evaluación completada: {summary['created']} notificaciones nuevas generadas.", "success" if summary["created"] else "info")
    return redirect(url_for("notifications.notification_list"))


@bp.post("/notificaciones/<int:notification_id>/leer")
@login_required
def mark_read(notification_id):
    clause, args = _visibility_clause()
    item = fetch_one(f"SELECT id, is_read FROM notifications WHERE id = %s AND {clause}", [notification_id, *args])
    if item is None:
        return render_template("error.html", code=404, message="Notificación no encontrada."), 404
    if not item["is_read"]:
        execute(
            "UPDATE notifications SET is_read = 1, read_at = %s WHERE id = %s",
            (datetime.now(timezone.utc).isoformat(), notification_id),
        )
        _log_audit("mark_read", "notifications", notification_id)
    return redirect(request.referrer or url_for("notifications.notification_list"))


@bp.post("/notificaciones/leer-todas")
@login_required
def mark_all_read():
    clause, args = _visibility_clause()
    now_iso = datetime.now(timezone.utc).isoformat()
    cursor = execute(
        f"UPDATE notifications SET is_read = 1, read_at = %s WHERE is_read = 0 AND {clause}",
        [now_iso, *args],
    )
    _log_audit("mark_all_read", "notifications", metadata={"updated": cursor.rowcount})
    flash(f"Se marcaron {cursor.rowcount} notificaciones como leídas.", "success")
    return redirect(url_for("notifications.notification_list"))


@bp.get("/api/notifications")
@login_required
def api_notifications():
    clause, args = _visibility_clause()
    items = fetch_all(
        f"""
        SELECT id, category, severity, title, message, link_url, is_read, created_at
        FROM notifications
        WHERE {clause}
        ORDER BY is_read ASC, created_at DESC, id DESC
        LIMIT 25
        """,
        args,
    )
    return jsonify(
        unread_count=get_unread_notifications_count(),
        items=[dict(row) for row in items],
    )


@click.command("check-notifications")
def check_notifications_command():
    """Evalúa las reglas de notificaciones automáticas del ERP."""
    summary = evaluate_automatic_notifications()
    click.echo(f"Notificaciones nuevas generadas: {summary['created']}")
