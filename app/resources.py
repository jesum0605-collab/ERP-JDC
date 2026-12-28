import csv
import io
from datetime import date, datetime, timedelta, timezone

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for

from .db import IntegrityError, execute, fetch_all, fetch_one, transaction
from .utils import audit_event, login_required, roles_required

bp = Blueprint("resources", __name__, url_prefix="/recursos")

MATERIAL_CATEGORIES = {
    "fertilizantes": "Fertilizantes e insumos",
    "plantas": "Plantas y sustratos",
    "riego": "Riego y tubería",
    "herramienta": "Herramienta menor",
    "combustible": "Combustibles y lubricantes",
    "epp": "EPP y consumibles",
    "general": "General",
}

MOVEMENT_TYPES = {
    "in": "Entrada (compra)",
    "out": "Salida a obra",
    "return": "Devolución de obra",
    "adjustment": "Ajuste de inventario",
}

EQUIPMENT_STATUSES = {
    "available": "Disponible",
    "assigned": "Asignado en obra",
    "maintenance": "En mantenimiento",
    "out_of_service": "Fuera de servicio",
}

EQUIPMENT_TYPES = [
    "Vehículo",
    "Guadaña",
    "Motosierra",
    "Podadora",
    "Sopladora",
    "Fumigadora",
    "Cortasetos",
    "Equipo de riego",
    "Otro",
]

MAINTENANCE_TYPES = {
    "preventive": "Preventivo",
    "corrective": "Correctivo",
    "inspection": "Inspección técnica",
}

MATERIAL_SKU_PREFIXES = {
    "fertilizantes": "JDC-MAT-FER",
    "plantas": "JDC-MAT-PLA",
    "riego": "JDC-MAT-RIE",
    "herramienta": "JDC-MAT-HER",
    "combustible": "JDC-MAT-COM",
    "epp": "JDC-MAT-EPP",
    "general": "JDC-MAT-GEN",
}

EQUIPMENT_CODE_PREFIXES = {
    "Vehículo": "JDC-EQP-VEH",
    "Guadaña": "JDC-EQP-GUA",
    "Motosierra": "JDC-EQP-MOT",
    "Podadora": "JDC-EQP-POD",
    "Sopladora": "JDC-EQP-SOP",
    "Fumigadora": "JDC-EQP-FUM",
    "Cortasetos": "JDC-EQP-COR",
    "Equipo de riego": "JDC-EQP-RIE",
    "Otro": "JDC-EQP-GEN",
}


def _next_material_sku(category: str = "general") -> str:
    prefix = MATERIAL_SKU_PREFIXES.get(category, "JDC-MAT-GEN")
    row = fetch_one("SELECT COUNT(*) AS c FROM materials WHERE sku LIKE %s", (f"{prefix}-%",))
    seq = int(row["c"] if row else 0) + 1
    while True:
        cand = f"{prefix}-{seq:03d}"
        if fetch_one("SELECT 1 FROM materials WHERE sku = %s", (cand,)) is None:
            return cand
        seq += 1


def _next_equipment_code(equipment_type: str = "Otro") -> str:
    prefix = EQUIPMENT_CODE_PREFIXES.get(equipment_type or "Otro", "JDC-EQP-GEN")
    row = fetch_one("SELECT COUNT(*) AS c FROM equipment WHERE asset_code LIKE %s", (f"{prefix}-%",))
    seq = int(row["c"] if row else 0) + 1
    while True:
        cand = f"{prefix}-{seq:03d}"
        if fetch_one("SELECT 1 FROM equipment WHERE asset_code = %s", (cand,)) is None:
            return cand
        seq += 1


# ── MATERIALES E INVENTARIO ───────────────────────────────────────────────────

@bp.get("/materiales")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "asistente_administrativa")
def materials_list():
    materials = fetch_all(
        "SELECT * FROM materials WHERE deleted_at IS NULL ORDER BY name"
    )
    projects = fetch_all(
        "SELECT id, code, name FROM projects WHERE deleted_at IS NULL AND status IN ('planning', 'active') ORDER BY code"
    )
    movements = fetch_all(
        """
        SELECT im.*, m.name AS material_name, m.sku AS material_sku, m.unit AS material_unit,
               p.code AS project_code, p.name AS project_name,
               u.full_name AS actor_name
        FROM inventory_movements im
        JOIN materials m ON m.id = im.material_id
        LEFT JOIN projects p ON p.id = im.project_id
        LEFT JOIN users u ON u.id = im.created_by_user_id
        ORDER BY im.moved_at DESC, im.id DESC
        LIMIT 80
        """
    )
    cutoff_30 = (datetime.now(timezone.utc) - timedelta(days=30)).isoformat()
    movements_30d = fetch_one(
        "SELECT COUNT(*) AS c FROM inventory_movements WHERE moved_at >= %s",
        (cutoff_30,),
    )["c"]

    total_value = sum(float(m["current_stock"] or 0) * float(m["unit_cost"] or 0) for m in materials)
    out_of_stock_count = sum(1 for m in materials if float(m["current_stock"] or 0) <= 0)
    low_stock_count = sum(
        1 for m in materials
        if 0 < float(m["current_stock"] or 0) <= float(m["minimum_stock"] or 0)
    )
    kpis = {
        "total_items": len(materials),
        "total_value": total_value,
        "low_stock_count": low_stock_count,
        "out_of_stock_count": out_of_stock_count,
        "alert_count": low_stock_count + out_of_stock_count,
        "movements_30d": movements_30d,
    }
    return render_template(
        "resources/materials.html",
        materials=materials,
        projects=projects,
        movements=movements,
        kpis=kpis,
        categories=MATERIAL_CATEGORIES,
        movement_types=MOVEMENT_TYPES,
    )


@bp.get("/materiales/exportar.csv")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "asistente_administrativa")
def materials_export_csv():
    materials = fetch_all("SELECT * FROM materials WHERE deleted_at IS NULL ORDER BY name")
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["SKU", "Material", "Categoría", "Unidad", "Existencia", "Stock mínimo", "Costo unitario", "Valor total", "Proveedor", "Estado"])
    from .utils import csv_safe_row
    for m in materials:
        qty = float(m["current_stock"] or 0)
        cost = float(m["unit_cost"] or 0)
        cat = MATERIAL_CATEGORIES.get(m["category"] if "category" in m.keys() else "general", "General")
        writer.writerow(csv_safe_row([m["sku"], m["name"], cat, m["unit"], qty, float(m["minimum_stock"] or 0), cost, round(qty * cost, 2), m["supplier"] or "", m["status"]]))
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=inventario_materiales.csv"},
    )


@bp.route("/materiales/nuevo", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def material_create():
    if request.method == "POST":
        data = request.form
        category = data.get("category", "general")
        if category not in MATERIAL_CATEGORIES:
            category = "general"
        sku = (data.get("sku") or "").strip().upper() or _next_material_sku(category)
        try:
            material_id = execute(
                """
                INSERT INTO materials (sku, name, category, unit, minimum_stock, current_stock, unit_cost, supplier)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    sku, data.get("name", "").strip(), category,
                    data.get("unit", "").strip(),
                    data.get("minimum_stock") or 0, data.get("current_stock") or 0,
                    data.get("unit_cost") or 0, data.get("supplier", "").strip() or None,
                ),
            ).lastrowid
            audit_event("create", "inventory", "materials", material_id, after={"sku": sku, "name": data.get("name"), "category": category})
            flash(f"Material {sku} registrado correctamente.", "success")
            return redirect(url_for("resources.materials_list"))
        except IntegrityError:
            flash("El SKU ya existe o faltan datos obligatorios.", "danger")
    return render_template("resources/material_form.html", material=None, categories=MATERIAL_CATEGORIES, suggested_sku=_next_material_sku("fertilizantes"))


@bp.route("/materiales/<int:material_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def material_edit(material_id):
    material = fetch_one("SELECT * FROM materials WHERE id = %s AND deleted_at IS NULL", (material_id,))
    if material is None:
        return render_template("error.html", code=404, message="Material no encontrado."), 404
    if request.method == "POST":
        data = request.form
        category = data.get("category", "general")
        if category not in MATERIAL_CATEGORIES:
            category = "general"
        status = data.get("status", "active")
        if status not in {"active", "inactive"}:
            status = "active"
        try:
            execute(
                """
                UPDATE materials
                SET sku=%s, name=%s, category=%s, unit=%s, minimum_stock=%s,
                    unit_cost=%s, supplier=%s, status=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id=%s AND deleted_at IS NULL
                """,
                (
                    data.get("sku", "").strip(), data.get("name", "").strip(), category,
                    data.get("unit", "").strip(), data.get("minimum_stock") or 0,
                    data.get("unit_cost") or 0, data.get("supplier", "").strip() or None,
                    status, material_id,
                ),
            )
            audit_event("update", "inventory", "materials", material_id, after={"sku": data.get("sku"), "name": data.get("name"), "category": category, "status": status})
            flash("Material actualizado correctamente.", "success")
            return redirect(url_for("resources.materials_list"))
        except IntegrityError:
            flash("El SKU ya existe o los datos no son válidos.", "danger")
    return render_template("resources/material_form.html", material=material, categories=MATERIAL_CATEGORIES)


@bp.post("/materiales/<int:material_id>/movimiento")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def material_movement(material_id):
    material = fetch_one("SELECT * FROM materials WHERE id = %s AND deleted_at IS NULL", (material_id,))
    if material is None:
        return render_template("error.html", code=404, message="Material no encontrado."), 404
    movement_type = request.form.get("movement_type", "in")
    try:
        quantity = float(request.form.get("quantity") or 0)
    except (TypeError, ValueError):
        quantity = 0
    if movement_type not in {"in", "out", "return", "adjustment"} or quantity <= 0:
        flash("Tipo o cantidad de movimiento no válidos.", "danger")
        return redirect(url_for("resources.materials_list"))

    current_qty = float(material["current_stock"] or 0)
    if movement_type == "adjustment":
        new_stock = quantity
    else:
        delta = -quantity if movement_type == "out" else quantity
        new_stock = current_qty + delta
    if new_stock < 0:
        flash("El movimiento dejaría el inventario en negativo.", "danger")
        return redirect(url_for("resources.materials_list"))

    raw_cost = (request.form.get("unit_cost") or "").strip()
    try:
        unit_cost = float(raw_cost) if raw_cost != "" else float(material["unit_cost"] or 0)
    except ValueError:
        unit_cost = float(material["unit_cost"] or 0)

    project_id = request.form.get("project_id") or None
    reference = request.form.get("reference", "").strip() or None

    with transaction():
        movement_id = execute(
            "INSERT INTO inventory_movements (material_id, project_id, movement_type, quantity, unit_cost, reference, created_by_user_id) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
            (material_id, project_id, movement_type, quantity, unit_cost, reference, g.user["id"]),
        ).lastrowid
        if movement_type == "in" and raw_cost != "" and unit_cost > 0:
            execute("UPDATE materials SET current_stock=%s, unit_cost=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (new_stock, unit_cost, material_id))
        else:
            execute("UPDATE materials SET current_stock=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (new_stock, material_id))
        audit_event(
            "inventory_movement",
            "inventory",
            "inventory_movements",
            movement_id,
            after={"material_id": material_id, "project_id": project_id, "movement_type": movement_type, "quantity": quantity, "stock_after": new_stock, "reference": reference},
        )
    flash("Movimiento de inventario registrado.", "success")
    return redirect(url_for("resources.materials_list"))


# ── MAQUINARIA Y EQUIPOS ──────────────────────────────────────────────────────

@bp.get("/maquinaria")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "asistente_administrativa", "conductor")
def equipment_list():
    roles = {row["name"] for row in g.get("user_roles", [])}
    scope = ""
    args = []
    if "conductor" in roles and not roles.intersection({"admin", "gerencia", "coordinador_operativo", "supervisor_operaciones"}):
        employee = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        scope = " AND eq.assigned_driver_employee_id=%s"
        args = [employee["id"] if employee else -1]
    equipment = fetch_all(
        """
        SELECT eq.*, p.code AS project_code, p.name AS project_name,
               d.first_name || ' ' || d.last_name AS driver_name,
               (SELECT COUNT(*) FROM equipment_maintenance em WHERE em.equipment_id = eq.id AND em.status IN ('scheduled', 'in_progress')) AS pending_maintenance,
               COALESCE((SELECT SUM(em.cost) FROM equipment_maintenance em WHERE em.equipment_id = eq.id AND em.status = 'completed'), 0) AS total_maint_cost
        FROM equipment eq
        LEFT JOIN projects p ON p.id = eq.project_id
        LEFT JOIN employees d ON d.id = eq.assigned_driver_employee_id
        WHERE eq.deleted_at IS NULL""" + scope + " ORDER BY eq.name", args
    )
    maintenances = fetch_all(
        """
        SELECT em.*, eq.asset_code, eq.name AS equipment_name, eq.equipment_type
        FROM equipment_maintenance em
        JOIN equipment eq ON eq.id = em.equipment_id
        WHERE eq.deleted_at IS NULL""" + scope + """
        ORDER BY CASE em.status WHEN 'scheduled' THEN 0 WHEN 'in_progress' THEN 1 ELSE 2 END,
                 em.scheduled_date DESC, em.id DESC
        LIMIT 80
        """,
        args,
    )

    today_iso = date.today().isoformat()
    overdue_count = sum(
        1 for item in equipment
        if item["next_service_date"] and str(item["next_service_date"]) <= today_iso and item["status"] != "out_of_service"
    )
    kpis = {
        "total_assets": len(equipment),
        "available_count": sum(1 for i in equipment if i["status"] == "available"),
        "assigned_count": sum(1 for i in equipment if i["status"] == "assigned"),
        "maintenance_count": sum(1 for i in equipment if i["status"] == "maintenance"),
        "overdue_count": overdue_count,
        "total_maint_cost": sum(float(i["total_maint_cost"] or 0) for i in equipment),
    }
    return render_template(
        "resources/equipment.html",
        equipment=equipment,
        maintenances=maintenances,
        kpis=kpis,
        equipment_statuses=EQUIPMENT_STATUSES,
        maintenance_types=MAINTENANCE_TYPES,
        today_iso=today_iso,
    )


@bp.get("/maquinaria/exportar.csv")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "asistente_administrativa")
def equipment_export_csv():
    equipment = fetch_all(
        """
        SELECT eq.*, p.code AS project_code, d.first_name || ' ' || d.last_name AS driver_name
        FROM equipment eq
        LEFT JOIN projects p ON p.id = eq.project_id
        LEFT JOIN employees d ON d.id = eq.assigned_driver_employee_id
        WHERE eq.deleted_at IS NULL ORDER BY eq.name
        """
    )
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow(["Código / Placa", "Nombre", "Tipo", "Marca", "Modelo", "Serial", "Estado", "Proyecto", "Responsable", "Ubicación", "Próximo servicio"])
    from .utils import csv_safe_row
    for item in equipment:
        writer.writerow(csv_safe_row([
            item["asset_code"], item["name"], item["equipment_type"] or "",
            item["brand"] or "", item["model"] or "", item["serial_number"] or "",
            EQUIPMENT_STATUSES.get(item["status"], item["status"]),
            item["project_code"] or "", item["driver_name"] or "",
            item["location"] or "", item["next_service_date"] or "",
        ]))
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=maquinaria_equipos.csv"},
    )


@bp.route("/maquinaria/nueva", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def equipment_create():
    projects = fetch_all("SELECT id, code, name FROM projects WHERE status IN ('planning','active') AND deleted_at IS NULL ORDER BY code")
    if request.method == "POST":
        data = request.form
        eq_type = data.get("equipment_type", "").strip() or None
        asset_code = (data.get("asset_code") or "").strip().upper() or _next_equipment_code(eq_type or "Otro")
        try:
            equipment_id = execute(
                """
                INSERT INTO equipment (asset_code, name, equipment_type, brand, model, serial_number, status, location, project_id, assigned_driver_employee_id, vehicle_restrictions, next_service_date, notes)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    asset_code, data.get("name", "").strip(), eq_type,
                    data.get("brand", "").strip() or None, data.get("model", "").strip() or None,
                    data.get("serial_number", "").strip() or None, data.get("status", "available"),
                    data.get("location", "").strip() or None, data.get("project_id") or None,
                    data.get("assigned_driver_employee_id") or None, data.get("vehicle_restrictions", "").strip() or None,
                    data.get("next_service_date") or None, data.get("notes", "").strip() or None,
                ),
            ).lastrowid
            audit_event("create", "equipment", "equipment", equipment_id, after={"asset_code": asset_code, "name": data.get("name"), "status": data.get("status", "available")})
            flash(f"Equipo {asset_code} registrado correctamente.", "success")
            return redirect(url_for("resources.equipment_list"))
        except IntegrityError:
            flash("El código de activo ya existe o los datos no son válidos.", "danger")
    drivers = fetch_all("SELECT id, first_name || ' ' || last_name AS name, identification_number, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    return render_template(
        "resources/equipment_form.html",
        equipment=None,
        projects=projects,
        drivers=drivers,
        equipment_statuses=EQUIPMENT_STATUSES,
        equipment_types=EQUIPMENT_TYPES,
        suggested_code=_next_equipment_code("Guadaña"),
    )


@bp.route("/maquinaria/<int:equipment_id>/editar", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def equipment_edit(equipment_id):
    item = fetch_one("SELECT * FROM equipment WHERE id = %s AND deleted_at IS NULL", (equipment_id,))
    if item is None:
        return render_template("error.html", code=404, message="Equipo no encontrado."), 404
    projects = fetch_all("SELECT id, code, name FROM projects WHERE status IN ('planning','active','paused') AND deleted_at IS NULL ORDER BY code")
    if request.method == "POST":
        data = request.form
        status = data.get("status", "available")
        if status not in EQUIPMENT_STATUSES:
            status = "available"
        try:
            execute(
                """
                UPDATE equipment
                SET asset_code=%s, name=%s, equipment_type=%s, brand=%s, model=%s, serial_number=%s,
                    status=%s, location=%s, project_id=%s, assigned_driver_employee_id=%s,
                    vehicle_restrictions=%s, next_service_date=%s, notes=%s, updated_at=CURRENT_TIMESTAMP
                WHERE id=%s AND deleted_at IS NULL
                """,
                (
                    data.get("asset_code", "").strip(), data.get("name", "").strip(),
                    data.get("equipment_type", "").strip() or None, data.get("brand", "").strip() or None,
                    data.get("model", "").strip() or None, data.get("serial_number", "").strip() or None,
                    status, data.get("location", "").strip() or None, data.get("project_id") or None,
                    data.get("assigned_driver_employee_id") or None,
                    data.get("vehicle_restrictions", "").strip() or None,
                    data.get("next_service_date") or None, data.get("notes", "").strip() or None,
                    equipment_id,
                ),
            )
            audit_event("update", "equipment", "equipment", equipment_id, after={"asset_code": data.get("asset_code"), "name": data.get("name"), "status": status})
            flash("Equipo actualizado correctamente.", "success")
            return redirect(url_for("resources.equipment_list"))
        except IntegrityError:
            flash("El código de activo ya existe o los datos no son válidos.", "danger")
    drivers = fetch_all("SELECT id, first_name || ' ' || last_name AS name, identification_number, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name")
    return render_template(
        "resources/equipment_form.html",
        equipment=item,
        projects=projects,
        drivers=drivers,
        equipment_statuses=EQUIPMENT_STATUSES,
        equipment_types=EQUIPMENT_TYPES,
    )


@bp.post("/maquinaria/<int:equipment_id>/mantenimiento")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def maintenance_create(equipment_id):
    equipment = fetch_one("SELECT id, name FROM equipment WHERE id=%s AND deleted_at IS NULL", (equipment_id,))
    if equipment is None:
        return render_template("error.html", code=404, message="Equipo no encontrado."), 404
    mtype = request.form.get("maintenance_type", "preventive")
    if mtype not in MAINTENANCE_TYPES:
        mtype = "preventive"
    scheduled_date = request.form.get("scheduled_date") or date.today().isoformat()
    try:
        cost = float(request.form.get("cost") or 0)
    except ValueError:
        cost = 0
    with transaction():
        maintenance_id = execute(
            """
            INSERT INTO equipment_maintenance
            (equipment_id, maintenance_type, scheduled_date, provider, cost, description, status)
            VALUES (%s, %s, %s, %s, %s, %s, 'scheduled')
            RETURNING id
            """,
            (
                equipment_id, mtype, scheduled_date,
                request.form.get("provider", "").strip() or None, cost,
                request.form.get("description", "").strip() or None,
            ),
        ).lastrowid
        execute("UPDATE equipment SET next_service_date=%s, status='maintenance', updated_at=CURRENT_TIMESTAMP WHERE id=%s", (scheduled_date, equipment_id))
        audit_event("schedule_maintenance", "equipment", "equipment_maintenance", maintenance_id, metadata={"equipment_id": equipment_id, "type": mtype, "cost": cost})
    flash("Mantenimiento programado y equipo puesto en taller.", "success")
    return redirect(url_for("resources.equipment_list"))


@bp.post("/maquinaria/mantenimiento/<int:maint_id>/completar")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones")
def maintenance_complete(maint_id):
    maint = fetch_one(
        """
        SELECT em.*, eq.project_id
        FROM equipment_maintenance em
        JOIN equipment eq ON eq.id = em.equipment_id
        WHERE em.id = %s
        """,
        (maint_id,),
    )
    if maint is None:
        return render_template("error.html", code=404, message="Mantenimiento no encontrado."), 404

    completed_date = request.form.get("completed_date") or date.today().isoformat()
    next_service = request.form.get("next_service_date") or None
    raw_cost = (request.form.get("cost") or "").strip()
    try:
        final_cost = float(raw_cost) if raw_cost != "" else float(maint["cost"] or 0)
    except ValueError:
        final_cost = float(maint["cost"] or 0)
    notes = (request.form.get("description") or "").strip()
    final_desc = notes or maint["description"]
    new_eq_status = "assigned" if maint["project_id"] else "available"

    with transaction():
        execute(
            """
            UPDATE equipment_maintenance
            SET status='completed', completed_date=%s, cost=%s, description=%s
            WHERE id=%s
            """,
            (completed_date, final_cost, final_desc, maint_id),
        )
        execute(
            """
            UPDATE equipment
            SET status=%s, next_service_date=COALESCE(%s, next_service_date), updated_at=CURRENT_TIMESTAMP
            WHERE id=%s
            """,
            (new_eq_status, next_service, maint["equipment_id"]),
        )
        audit_event(
            "complete_maintenance",
            "equipment",
            "equipment_maintenance",
            maint_id,
            after={"equipment_id": maint["equipment_id"], "cost": final_cost, "equipment_status": new_eq_status},
        )
    flash(f"Mantenimiento cerrado. Equipo devuelto a estado '{EQUIPMENT_STATUSES[new_eq_status]}'.", "success")
    return redirect(url_for("resources.equipment_list"))


# ── AUDITORÍAS Y PLANES DE ACCIÓN ─────────────────────────────────────────────

@bp.get("/auditorias")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def audits_list():
    audits = fetch_all(
        """
        SELECT a.*, p.code AS project_code, u.full_name AS auditor_name,
               (SELECT COUNT(*) FROM action_plans ap WHERE ap.audit_id=a.id AND ap.status <> 'completed') AS open_actions
        FROM audits a LEFT JOIN projects p ON p.id=a.project_id LEFT JOIN users u ON u.id=a.auditor_user_id
        ORDER BY a.audit_date DESC, a.id DESC
        """
    )
    plans = fetch_all(
        """
        SELECT ap.*, e.first_name || ' ' || e.last_name AS responsible_name
        FROM action_plans ap LEFT JOIN employees e ON e.id = ap.responsible_employee_id
        ORDER BY ap.due_date IS NULL, ap.due_date
        """
    )
    plans_by_audit = {}
    for plan in plans:
        plans_by_audit.setdefault(plan["audit_id"], []).append(plan)
    employees = fetch_all(
        "SELECT id, first_name || ' ' || last_name AS name FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
    )
    return render_template("resources/audits.html", audits=audits, plans_by_audit=plans_by_audit, employees=employees)


@bp.route("/auditorias/nueva", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def audit_create():
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    if request.method == "POST":
        audit_id = execute(
            "INSERT INTO audits (project_id, audit_type, audit_date, auditor_user_id, score, findings) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
            (
                request.form.get("project_id") or None, request.form.get("audit_type", "operational"),
                request.form.get("audit_date"), g.user["id"],
                request.form.get("score") or None, request.form.get("findings", "").strip() or None,
            ),
        ).lastrowid
        audit_event("create", "sst", "audits", audit_id, after={"audit_type": request.form.get("audit_type"), "project_id": request.form.get("project_id")})
        flash("Auditoría registrada.", "success")
        return redirect(url_for("resources.audits_list"))
    return render_template("resources/audit_form.html", projects=projects)


@bp.post("/auditorias/<int:audit_id>/planes")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def action_plan_create(audit_id):
    audit = fetch_one("SELECT id FROM audits WHERE id=%s", (audit_id,))
    if audit is None:
        return render_template("error.html", code=404, message="Auditoría no encontrada."), 404
    plan_id = execute(
        "INSERT INTO action_plans (audit_id, description, responsible_employee_id, due_date, evidence_url) VALUES (%s, %s, %s, %s, %s) RETURNING id",
        (
            audit_id, request.form.get("description", "").strip(), request.form.get("responsible_employee_id") or None,
            request.form.get("due_date") or None, request.form.get("evidence_url", "").strip() or None,
        ),
    ).lastrowid
    flash("Plan de acción creado.", "success")
    audit_event("create", "sst", "action_plans", plan_id, after={"audit_id": audit_id, "responsible_employee_id": request.form.get("responsible_employee_id"), "due_date": request.form.get("due_date")})
    return redirect(url_for("resources.audits_list"))


@bp.post("/planes/<int:plan_id>/estado")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
def action_plan_status(plan_id):
    status = request.form.get("status", "in_progress")
    if status not in {"open", "in_progress", "completed", "overdue"}:
        flash("Estado no válido.", "danger")
    else:
        completed_at = datetime.now(timezone.utc).isoformat() if status == "completed" else None
        execute(
            "UPDATE action_plans SET status=%s, completed_at=%s WHERE id=%s",
            (status, completed_at, plan_id),
        )
        audit_event("change_status", "sst", "action_plans", plan_id, after={"status": status})
        flash("Estado del plan de acción actualizado.", "success")
    return redirect(url_for("resources.audits_list"))
