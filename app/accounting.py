import csv
import json
from datetime import date, datetime, timezone
from io import StringIO

from flask import Blueprint, Response, flash, g, redirect, render_template, request, url_for

from .db import execute, fetch_all, fetch_one
from .notifications import create_notification
from .utils import login_required, roles_required

bp = Blueprint("accounting", __name__, url_prefix="/contabilidad")

ACCOUNTING_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa", "coordinador_operativo")


def _log_audit(action, entity_type, entity_id=None, metadata=None):
    user = g.get("user")
    execute(
        "INSERT INTO audit_log (user_id, action, entity_type, entity_id, metadata_json) VALUES (?, ?, ?, ?, ?)",
        (
            user["id"] if user else None,
            action,
            entity_type,
            entity_id,
            json.dumps(metadata, ensure_ascii=False, default=str) if metadata is not None else None,
        ),
    )


def _next_entry_number(prefix, entry_date):
    compact_date = (entry_date or date.today().isoformat()).replace("-", "")[:6]
    pattern = f"{prefix}-{compact_date}-%"
    row = fetch_one("SELECT COUNT(*) AS total FROM accounting_entries WHERE entry_number LIKE ?", (pattern,))
    seq = int(row["total"] if row else 0) + 1
    while True:
        candidate = f"{prefix}-{compact_date}-{seq:04d}"
        if fetch_one("SELECT 1 FROM accounting_entries WHERE entry_number = ?", (candidate,)) is None:
            return candidate
        seq += 1


def _account_by_code(code):
    return fetch_one("SELECT id, code, name FROM accounting_accounts WHERE code = ?", (code,))


def _create_entry_with_lines(entry_date, source_module, source_id, description, lines, *, project_id=None, prefix="MAN"):
    cleaned_lines = []
    for line in lines:
        debit = round(float(line.get("debit") or 0), 2)
        credit = round(float(line.get("credit") or 0), 2)
        if debit == 0 and credit == 0:
            continue
        account = _account_by_code(line["account_code"])
        cleaned_lines.append(
            {
                "account_id": account["id"] if account else None,
                "account_code": line["account_code"],
                "account_name": account["name"] if account else line.get("account_name", line["account_code"]),
                "description": line.get("description") or description,
                "third_party_name": line.get("third_party_name"),
                "third_party_id": line.get("third_party_id"),
                "debit": debit,
                "credit": credit,
            }
        )
    if not cleaned_lines:
        raise ValueError("El comprobante debe tener al menos una línea con valor mayor a cero.")
    total_debit = round(sum(item["debit"] for item in cleaned_lines), 2)
    total_credit = round(sum(item["credit"] for item in cleaned_lines), 2)
    entry_number = _next_entry_number(prefix, entry_date)
    entry_id = execute(
        """
        INSERT INTO accounting_entries
        (entry_number, entry_date, source_module, source_id, description, project_id, status, total_debit, total_credit, created_by)
        VALUES (?, ?, ?, ?, ?, ?, 'draft', ?, ?, ?)
        """,
        (
            entry_number,
            entry_date,
            source_module,
            source_id,
            description,
            project_id,
            total_debit,
            total_credit,
            g.user["id"] if g.get("user") else None,
        ),
    ).lastrowid
    for item in cleaned_lines:
        execute(
            """
            INSERT INTO accounting_entry_lines
            (entry_id, account_id, account_code, account_name, description, third_party_name, third_party_id, debit, credit)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                entry_id,
                item["account_id"],
                item["account_code"],
                item["account_name"],
                item["description"],
                item["third_party_name"],
                item["third_party_id"],
                item["debit"],
                item["credit"],
            ),
        )
    return entry_id, entry_number, total_debit, total_credit


@bp.get("")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def index():
    status_filter = request.args.get("estado", "").strip()
    module_filter = request.args.get("modulo", "").strip()
    clauses = ["1=1"]
    args = []
    if status_filter:
        clauses.append("ae.status = ?")
        args.append(status_filter)
    if module_filter:
        clauses.append("ae.source_module = ?")
        args.append(module_filter)
    entries = fetch_all(
        f"""
        SELECT ae.*, p.code AS project_code, p.name AS project_name, u.full_name AS creator_name
        FROM accounting_entries ae
        LEFT JOIN projects p ON p.id = ae.project_id
        LEFT JOIN users u ON u.id = ae.created_by
        WHERE {' AND '.join(clauses)}
        ORDER BY ae.entry_date DESC, ae.id DESC
        LIMIT 100
        """,
        args,
    )
    summary = fetch_one(
        """
        SELECT
            COUNT(*) AS total_entries,
            SUM(CASE WHEN status = 'draft' THEN 1 ELSE 0 END) AS draft_count,
            SUM(CASE WHEN status = 'posted' THEN 1 ELSE 0 END) AS posted_count,
            SUM(CASE WHEN status = 'exported' THEN 1 ELSE 0 END) AS exported_count,
            COALESCE(SUM(CASE WHEN status IN ('posted', 'exported') THEN total_debit ELSE 0 END), 0) AS posted_debit
        FROM accounting_entries
        """
    )
    pending_payrolls = fetch_all(
        """
        SELECT pp.*
        FROM payroll_periods pp
        WHERE pp.status IN ('calculated', 'paid', 'closed')
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'payroll' AND ae.source_id = pp.id AND ae.status != 'void'
          )
        ORDER BY pp.period_start DESC
        """
    )
    pending_movements_row = fetch_one(
        """
        SELECT COUNT(*) AS total
        FROM inventory_movements im
        WHERE im.movement_type IN ('in', 'out') AND (im.quantity * im.unit_cost) > 0
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'inventory' AND ae.source_id = im.id AND ae.status != 'void'
          )
        """
    )
    pending_maintenance_row = fetch_one(
        """
        SELECT COUNT(*) AS total
        FROM equipment_maintenance em
        WHERE em.status != 'cancelled' AND em.cost > 0
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'maintenance' AND ae.source_id = em.id AND ae.status != 'void'
          )
        """
    )
    return render_template(
        "accounting/index.html",
        entries=entries,
        summary=summary,
        pending_payrolls=pending_payrolls,
        pending_movements=int(pending_movements_row["total"] if pending_movements_row else 0),
        pending_maintenances=int(pending_maintenance_row["total"] if pending_maintenance_row else 0),
        status_filter=status_filter,
        module_filter=module_filter,
    )


@bp.get("/cuentas")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def accounts_list():
    accounts = fetch_all("SELECT * FROM accounting_accounts ORDER BY code")
    return render_template("accounting/accounts.html", accounts=accounts)


@bp.post("/cuentas/nueva")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def account_create():
    code = request.form.get("code", "").strip()
    name = request.form.get("name", "").strip()
    account_type = request.form.get("account_type", "expense").strip()
    if not code or not name or account_type not in {"asset", "liability", "equity", "income", "expense", "cost"}:
        flash("Código, nombre y tipo de cuenta son obligatorios.", "danger")
        return redirect(url_for("accounting.accounts_list"))
    try:
        account_id = execute(
            "INSERT INTO accounting_accounts (code, name, account_type) VALUES (?, ?, ?)",
            (code, name, account_type),
        ).lastrowid
        _log_audit("create", "accounting_accounts", account_id, {"code": code, "name": name, "account_type": account_type})
        flash(f"Cuenta contable {code} creada.", "success")
    except Exception:
        flash("El código de cuenta ya existe.", "danger")
    return redirect(url_for("accounting.accounts_list"))


@bp.route("/asientos/nuevo", methods=("GET", "POST"))
@login_required
@roles_required(*ACCOUNTING_ROLES)
def entry_create():
    accounts = fetch_all("SELECT id, code, name, account_type FROM accounting_accounts WHERE is_active = 1 ORDER BY code")
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    if request.method == "POST":
        entry_date = request.form.get("entry_date") or date.today().isoformat()
        description = request.form.get("description", "").strip()
        project_id = request.form.get("project_id") or None
        codes = request.form.getlist("account_code[]")
        descs = request.form.getlist("line_description[]")
        tp_names = request.form.getlist("third_party_name[]")
        tp_ids = request.form.getlist("third_party_id[]")
        debits = request.form.getlist("debit[]")
        credits = request.form.getlist("credit[]")
        lines = []
        for idx, code in enumerate(codes):
            code = (code or "").strip()
            if not code:
                continue
            lines.append(
                {
                    "account_code": code,
                    "description": descs[idx].strip() if idx < len(descs) else description,
                    "third_party_name": tp_names[idx].strip() if idx < len(tp_names) and tp_names[idx].strip() else None,
                    "third_party_id": tp_ids[idx].strip() if idx < len(tp_ids) and tp_ids[idx].strip() else None,
                    "debit": float(debits[idx] or 0) if idx < len(debits) and debits[idx] else 0,
                    "credit": float(credits[idx] or 0) if idx < len(credits) and credits[idx] else 0,
                }
            )
        if not description or not lines:
            flash("Debes indicar una descripción y al menos una línea contable.", "danger")
            return render_template("accounting/entry_form.html", accounts=accounts, projects=projects, today=date.today().isoformat())
        try:
            entry_id, entry_number, total_debit, total_credit = _create_entry_with_lines(
                entry_date, "manual", None, description, lines, project_id=project_id, prefix="MAN"
            )
            _log_audit("create", "accounting_entries", entry_id, {"entry_number": entry_number, "total_debit": total_debit, "total_credit": total_credit})
            flash(f"Comprobante {entry_number} guardado en borrador.", "success")
            return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
        except ValueError as error:
            flash(str(error), "danger")
    return render_template("accounting/entry_form.html", accounts=accounts, projects=projects, today=date.today().isoformat())


@bp.get("/asientos/<int:entry_id>")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def entry_detail(entry_id):
    entry = fetch_one(
        """
        SELECT ae.*, p.code AS project_code, p.name AS project_name,
               cu.full_name AS creator_name, pu.full_name AS poster_name
        FROM accounting_entries ae
        LEFT JOIN projects p ON p.id = ae.project_id
        LEFT JOIN users cu ON cu.id = ae.created_by
        LEFT JOIN users pu ON pu.id = ae.posted_by
        WHERE ae.id = ?
        """,
        (entry_id,),
    )
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    lines = fetch_all("SELECT * FROM accounting_entry_lines WHERE entry_id = ? ORDER BY id", (entry_id,))
    is_balanced = round(float(entry["total_debit"] or 0), 2) == round(float(entry["total_credit"] or 0), 2) and float(entry["total_debit"] or 0) > 0
    return render_template("accounting/entry_detail.html", entry=entry, lines=lines, is_balanced=is_balanced)


@bp.post("/asientos/<int:entry_id>/contabilizar")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def entry_post(entry_id):
    entry = fetch_one("SELECT * FROM accounting_entries WHERE id = ?", (entry_id,))
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    if entry["status"] != "draft":
        flash("Solo se pueden contabilizar comprobantes en estado borrador.", "warning")
        return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
    total_debit = round(float(entry["total_debit"] or 0), 2)
    total_credit = round(float(entry["total_credit"] or 0), 2)
    if total_debit <= 0 or total_debit != total_credit:
        _log_audit("post_rejected", "accounting_entries", entry_id, {"total_debit": total_debit, "total_credit": total_credit})
        flash("No se puede contabilizar: la suma de débitos y créditos debe ser igual y mayor a cero.", "danger")
        return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
    now_iso = datetime.now(timezone.utc).isoformat()
    execute(
        "UPDATE accounting_entries SET status = 'posted', posted_by = ?, posted_at = ? WHERE id = ?",
        (g.user["id"], now_iso, entry_id),
    )
    _log_audit("post", "accounting_entries", entry_id, {"status": "posted", "posted_at": now_iso})
    flash(f"Comprobante {entry['entry_number']} contabilizado correctamente.", "success")
    return redirect(url_for("accounting.entry_detail", entry_id=entry_id))


@bp.post("/asientos/<int:entry_id>/anular")
@login_required
@roles_required("admin", "gerencia", "coordinador_operativo")
def entry_void(entry_id):
    entry = fetch_one("SELECT * FROM accounting_entries WHERE id = ?", (entry_id,))
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    if entry["status"] == "void":
        flash("El comprobante ya se encuentra anulado.", "info")
        return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
    execute("UPDATE accounting_entries SET status = 'void' WHERE id = ?", (entry_id,))
    _log_audit("void", "accounting_entries", entry_id, {"previous_status": entry["status"]})
    flash(f"Comprobante {entry['entry_number']} anulado.", "warning")
    return redirect(url_for("accounting.entry_detail", entry_id=entry_id))


@bp.post("/generar-nomina/<int:period_id>")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def generate_from_payroll(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = ?", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if period["status"] not in {"calculated", "paid", "closed"}:
        flash("Calcula la nómina antes de generar el comprobante contable.", "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    existing = fetch_one(
        "SELECT id, entry_number FROM accounting_entries WHERE source_module = 'payroll' AND source_id = ? AND status != 'void'",
        (period_id,),
    )
    if existing is not None:
        flash(f"Este período ya tiene el comprobante {existing['entry_number']}.", "info")
        return redirect(url_for("accounting.entry_detail", entry_id=existing["id"]))

    payroll_totals = fetch_one(
        """
        SELECT COALESCE(SUM(gross_amount), 0) AS gross,
               COALESCE(SUM(deductions), 0) AS deductions,
               COALESCE(SUM(net_amount), 0) AS net
        FROM payroll_items WHERE payroll_period_id = ?
        """,
        (period_id,),
    )
    ssc_totals = fetch_one(
        """
        SELECT COALESCE(SUM(eps_amount), 0) AS eps,
               COALESCE(SUM(pension_amount), 0) AS pension,
               COALESCE(SUM(arl_amount), 0) AS arl,
               COALESCE(SUM(caja_amount), 0) AS caja
        FROM social_security_contributions WHERE period_start = ? AND period_end = ?
        """,
        (period["period_start"], period["period_end"]),
    )
    gross = round(float(payroll_totals["gross"] or 0), 2)
    net = round(float(payroll_totals["net"] or 0), 2)
    deductions = round(max(0.0, gross - net), 2)
    eps = round(float(ssc_totals["eps"] or 0), 2)
    pension = round(float(ssc_totals["pension"] or 0), 2)
    arl = round(float(ssc_totals["arl"] or 0), 2)
    caja = round(float(ssc_totals["caja"] or 0), 2)

    lines = [
        {"account_code": "510506", "description": f"Devengos nómina {period['period_start']} a {period['period_end']}", "debit": gross, "credit": 0},
        {"account_code": "250505", "description": f"Salarios por pagar {period['period_start']} a {period['period_end']}", "debit": 0, "credit": net},
        {"account_code": "237025", "description": f"Deducciones de nómina {period['period_start']} a {period['period_end']}", "debit": 0, "credit": deductions},
        {"account_code": "510569", "description": "Gasto aporte EPS", "debit": eps, "credit": 0},
        {"account_code": "237005", "description": "Aportes EPS por pagar", "debit": 0, "credit": eps},
        {"account_code": "510570", "description": "Gasto aporte pensión", "debit": pension, "credit": 0},
        {"account_code": "238030", "description": "Aportes pensión por pagar", "debit": 0, "credit": pension},
        {"account_code": "510568", "description": "Gasto aporte ARL", "debit": arl, "credit": 0},
        {"account_code": "237010", "description": "Aportes ARL por pagar", "debit": 0, "credit": arl},
        {"account_code": "510572", "description": "Gasto aporte Caja de Compensación", "debit": caja, "credit": 0},
        {"account_code": "237010", "description": "Aportes Caja de Compensación por pagar", "debit": 0, "credit": caja},
    ]
    if net > gross:
        lines.append({"account_code": "510506", "description": "Ajuste neto mayor que devengado", "debit": round(net - gross, 2), "credit": 0})

    try:
        entry_date = period["payment_date"] or period["period_end"]
        entry_id, entry_number, total_debit, total_credit = _create_entry_with_lines(
            entry_date,
            "payroll",
            period_id,
            f"Causación nómina {period['period_start']} → {period['period_end']}",
            lines,
            prefix="NOM",
        )
        _log_audit("generate_from_payroll", "accounting_entries", entry_id, {"entry_number": entry_number, "period_id": period_id, "total_debit": total_debit, "total_credit": total_credit})
        create_notification(
            "accounting",
            f"Comprobante de nómina generado: {entry_number}",
            f"Se generó el borrador contable para el período {period['period_start']} → {period['period_end']} por ${total_debit:,.0f}.",
            severity="info",
            target_role="gerencia",
            link_url=url_for("accounting.entry_detail", entry_id=entry_id),
            entity_type="accounting_entries",
            entity_id=entry_id,
            dedupe_key=f"accounting_entry_created:{entry_id}",
        )
        flash(f"Comprobante contable {entry_number} generado desde la nómina.", "success")
        return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
    except ValueError as error:
        flash(f"No se pudo generar el comprobante: {error}", "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/generar-operacion")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def generate_operational_entries():
    created_entries = 0
    movements = fetch_all(
        """
        SELECT im.*, m.name AS material_name, m.sku, m.supplier
        FROM inventory_movements im
        JOIN materials m ON m.id = im.material_id
        WHERE im.movement_type IN ('in', 'out') AND (im.quantity * im.unit_cost) > 0
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'inventory' AND ae.source_id = im.id AND ae.status != 'void'
          )
        ORDER BY im.moved_at ASC
        """
    )
    for mov in movements:
        amount = round(float(mov["quantity"]) * float(mov["unit_cost"]), 2)
        if amount <= 0:
            continue
        entry_date = (mov["moved_at"] or date.today().isoformat())[:10]
        if mov["movement_type"] == "out":
            lines = [
                {"account_code": "613505", "description": f"Consumo {mov['material_name']} ({mov['sku']})", "debit": amount, "credit": 0},
                {"account_code": "143005", "description": f"Salida inventario {mov['sku']}", "debit": 0, "credit": amount},
            ]
        else:
            lines = [
                {"account_code": "143005", "description": f"Ingreso {mov['material_name']} ({mov['sku']})", "third_party_name": mov["supplier"], "debit": amount, "credit": 0},
                {"account_code": "220505", "description": f"Cuenta por pagar {mov['supplier'] or 'Proveedor'}", "third_party_name": mov["supplier"], "debit": 0, "credit": amount},
            ]
        _create_entry_with_lines(
            entry_date,
            "inventory",
            mov["id"],
            f"Movimiento inventario #{mov['id']} · {mov['material_name']}",
            lines,
            project_id=mov["project_id"],
            prefix="INV",
        )
        created_entries += 1

    maintenances = fetch_all(
        """
        SELECT em.*, eq.asset_code, eq.name AS equipment_name, eq.project_id
        FROM equipment_maintenance em
        JOIN equipment eq ON eq.id = em.equipment_id
        WHERE em.status != 'cancelled' AND em.cost > 0
          AND NOT EXISTS (
              SELECT 1 FROM accounting_entries ae
              WHERE ae.source_module = 'maintenance' AND ae.source_id = em.id AND ae.status != 'void'
          )
        ORDER BY em.scheduled_date ASC
        """
    )
    for mnt in maintenances:
        amount = round(float(mnt["cost"] or 0), 2)
        if amount <= 0:
            continue
        entry_date = mnt["completed_date"] or mnt["scheduled_date"] or date.today().isoformat()
        lines = [
            {"account_code": "514525", "description": f"Mantenimiento {mnt['equipment_name']} ({mnt['asset_code']})", "third_party_name": mnt["provider"], "debit": amount, "credit": 0},
            {"account_code": "220505", "description": f"Cuentas por pagar mantenimiento {mnt['asset_code']}", "third_party_name": mnt["provider"], "debit": 0, "credit": amount},
        ]
        _create_entry_with_lines(
            entry_date,
            "maintenance",
            mnt["id"],
            f"Mantenimiento #{mnt['id']} · {mnt['equipment_name']}",
            lines,
            project_id=mnt["project_id"],
            prefix="MNT",
        )
        created_entries += 1

    _log_audit("generate_operational", "accounting_entries", metadata={"created_entries": created_entries})
    flash(f"Se generaron {created_entries} comprobantes contables desde operación.", "success" if created_entries else "info")
    return redirect(url_for("accounting.index"))


def _build_csv_response(entry_ids):
    placeholders = ", ".join("?" for _ in entry_ids)
    rows = fetch_all(
        f"""
        SELECT ae.id AS entry_id, ae.entry_number, ae.entry_date, ae.source_module, ae.status,
               p.code AS project_code,
               ael.account_code, ael.account_name, ael.third_party_name, ael.third_party_id,
               ael.description, ael.debit, ael.credit
        FROM accounting_entries ae
        JOIN accounting_entry_lines ael ON ael.entry_id = ae.id
        LEFT JOIN projects p ON p.id = ae.project_id
        WHERE ae.id IN ({placeholders})
        ORDER BY ae.entry_date, ae.id, ael.id
        """,
        entry_ids,
    )
    output = StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow(
        ["Comprobante", "Fecha", "Modulo", "Centro_Costo", "Cuenta", "Nombre_Cuenta", "Tercero", "Identificacion", "Descripcion", "Debito", "Credito", "Estado"]
    )
    for row in rows:
        writer.writerow(
            [
                row["entry_number"],
                row["entry_date"],
                row["source_module"],
                row["project_code"] or "",
                row["account_code"],
                row["account_name"],
                row["third_party_name"] or "",
                row["third_party_id"] or "",
                row["description"] or "",
                f"{float(row['debit'] or 0):.2f}",
                f"{float(row['credit'] or 0):.2f}",
                row["status"],
            ]
        )
    now_iso = datetime.now(timezone.utc).isoformat()
    execute(
        f"UPDATE accounting_entries SET status = 'exported', exported_at = ? WHERE id IN ({placeholders}) AND status = 'posted'",
        [now_iso, *entry_ids],
    )
    _log_audit("export_csv", "accounting_entries", metadata={"entry_ids": entry_ids, "rows": len(rows)})
    response = Response(output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = "attachment; filename=comprobantes_contables.csv"
    return response


@bp.get("/asientos/exportar.csv")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def export_all_csv():
    rows = fetch_all("SELECT id FROM accounting_entries WHERE status IN ('posted', 'exported') ORDER BY entry_date, id")
    if not rows:
        flash("No hay comprobantes contabilizados para exportar.", "warning")
        return redirect(url_for("accounting.index"))
    return _build_csv_response([row["id"] for row in rows])


@bp.get("/asientos/<int:entry_id>/exportar.csv")
@login_required
@roles_required(*ACCOUNTING_ROLES)
def export_entry_csv(entry_id):
    entry = fetch_one("SELECT id FROM accounting_entries WHERE id = ?", (entry_id,))
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    return _build_csv_response([entry_id])
