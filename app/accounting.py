import base64
import csv
import html
import json
import os
from datetime import date, datetime, timezone
from io import BytesIO, StringIO
from pathlib import Path

from flask import Blueprint, Response, flash, g, jsonify, redirect, render_template, request, send_file, url_for

from .db import execute, fetch_all, fetch_one, transaction
from .notifications import create_notification
from .utils import access_required, audit_event, login_required, permission_required, roles_required

bp = Blueprint("accounting", __name__, url_prefix="/contabilidad")

ACCOUNTING_ROLES = ("admin", "gerencia", "contabilidad")
ACCOUNTING_PERMS = ("accounting.create", "accounting.post", "accounting.void", "accounting.export")


def _log_audit(action, entity_type, entity_id=None, metadata=None, result="success"):
    audit_event(action, "accounting", entity_type, entity_id, result=result, metadata=metadata)


def _next_entry_number(prefix, entry_date):
    clean_prefix = prefix if str(prefix).startswith("JDC-") else f"JDC-CC-{prefix}"
    compact_date = (entry_date or date.today().isoformat()).replace("-", "")[:6]
    pattern = f"{clean_prefix}-{compact_date}-%"
    row = fetch_one("SELECT COUNT(*) AS total FROM accounting_entries WHERE entry_number LIKE %s", (pattern,))
    seq = int(row["total"] if row else 0) + 1
    while True:
        candidate = f"{clean_prefix}-{compact_date}-{seq:04d}"
        if fetch_one("SELECT 1 FROM accounting_entries WHERE entry_number = %s", (candidate,)) is None:
            return candidate
        seq += 1


def _account_by_code(code):
    return fetch_one("SELECT id, code, name FROM accounting_accounts WHERE code = %s", (code,))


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
        VALUES (%s, %s, %s, %s, %s, %s, 'draft', %s, %s, %s)
        RETURNING id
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
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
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
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def index():
    status_filter = request.args.get("estado", "").strip()
    module_filter = request.args.get("modulo", "").strip()
    clauses = ["1=1"]
    args = []
    if status_filter:
        clauses.append("ae.status = %s")
        args.append(status_filter)
    if module_filter:
        clauses.append("ae.source_module = %s")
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
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def accounts_list():
    accounts = fetch_all("SELECT * FROM accounting_accounts ORDER BY code")
    return render_template("accounting/accounts.html", accounts=accounts)


@bp.post("/cuentas/nueva")
@login_required
@roles_required("admin", "gerencia", "contabilidad")
@permission_required("accounting.create")
def account_create():
    code = request.form.get("code", "").strip()
    name = request.form.get("name", "").strip()
    account_type = request.form.get("account_type", "expense").strip()
    if not code or not name or account_type not in {"asset", "liability", "equity", "income", "expense", "cost"}:
        flash("Código, nombre y tipo de cuenta son obligatorios.", "danger")
        return redirect(url_for("accounting.accounts_list"))
    try:
        account_id = execute(
            "INSERT INTO accounting_accounts (code, name, account_type) VALUES (%s, %s, %s) RETURNING id",
            (code, name, account_type),
        ).lastrowid
        _log_audit("create", "accounting_accounts", account_id, {"code": code, "name": name, "account_type": account_type})
        flash(f"Cuenta contable {code} creada.", "success")
    except Exception:
        flash("El código de cuenta ya existe.", "danger")
    return redirect(url_for("accounting.accounts_list"))


def _gemini_invoice_available() -> bool:
    return bool((os.environ.get("GEMINI_API_KEY") or "").strip())


def _extract_invoice_with_gemini(file_bytes: bytes, mime_type: str, accounts: list) -> dict:
    """Extrae datos de una factura/recibo y sugiere líneas contables cuadradas usando Gemini (gemini-helium)."""
    from google import genai

    account_list_txt = "\n".join(f"- {a['code']}: {a['name']} ({a['account_type']})" for a in accounts)
    schema = {
        "type": "object",
        "properties": {
            "invoice_date": {"type": ["string", "null"], "description": "Fecha en formato YYYY-MM-DD"},
            "invoice_number": {"type": ["string", "null"]},
            "supplier_name": {"type": ["string", "null"]},
            "supplier_nit": {"type": ["string", "null"]},
            "description": {"type": "string", "description": "Resumen corto del gasto o compra para el comprobante"},
            "subtotal": {"type": "number"},
            "iva": {"type": "number"},
            "total": {"type": "number"},
            "lines": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "account_code": {"type": "string"},
                        "description": {"type": "string"},
                        "debit": {"type": "number"},
                        "credit": {"type": "number"},
                    },
                    "required": ["account_code", "description", "debit", "credit"],
                },
            },
        },
        "required": ["description", "subtotal", "iva", "total", "lines"],
    }

    prompt = (
        "Analiza esta factura o recibo colombiano de compra/servicio para Jardines de la Costa S.A.S. "
        "Extrae fecha (YYYY-MM-DD), número de factura, proveedor, NIT/CC, subtotal, IVA y total en COP. "
        "Sugiere un asiento contable de partida doble (suma de débitos EXACTAMENTE igual a suma de créditos) "
        "usando ÚNICAMENTE códigos existentes en este plan de cuentas:\n"
        f"{account_list_txt}\n"
        "Si no hay IVA discriminado, pon iva=0 y total=subtotal. Usa cuentas de gasto/costo/inventario al débito "
        "y proveedores (220505) o bancos (111005) al crédito."
    )

    content_type = "document" if mime_type == "application/pdf" else "image"
    b64_data = base64.b64encode(file_bytes).decode("ascii")
    client = genai.Client()
    interaction = client.interactions.create(
        model="gemini-helium",
        input=[
            {"type": content_type, "mime_type": mime_type, "data": b64_data},
            {"type": "text", "text": prompt},
        ],
        response_format={
            "type": "text",
            "mime_type": "application/json",
            "schema": schema,
        },
        store=False,
    )
    raw = (interaction.output_text or "{}").strip()
    data = json.loads(raw)
    valid_codes = {a["code"] for a in accounts}
    cleaned_lines = []
    for ln in data.get("lines") or []:
        code = str(ln.get("account_code") or "").strip()
        if code not in valid_codes:
            continue
        cleaned_lines.append(
            {
                "account_code": code,
                "description": str(ln.get("description") or data.get("description") or "")[:180],
                "third_party_name": (data.get("supplier_name") or "").strip() or None,
                "third_party_id": (data.get("supplier_nit") or "").strip() or None,
                "debit": round(float(ln.get("debit") or 0), 2),
                "credit": round(float(ln.get("credit") or 0), 2),
            }
        )
    data["lines"] = cleaned_lines
    return data


@bp.post("/asientos/leer-factura-ia")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def read_invoice_ai():
    if not _gemini_invoice_available():
        return jsonify(
            ok=False,
            error="Falta configurar GEMINI_API_KEY en el archivo .env (y ejecutar: pip install -U google-genai).",
        ), 400
    file_obj = request.files.get("invoice_file")
    if not file_obj or not file_obj.filename:
        return jsonify(ok=False, error="Selecciona una factura en PDF o imagen (PNG/JPG/WEBP)."), 400
    ext = Path(file_obj.filename).suffix.lower()
    mime_map = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".webp": "image/webp",
    }
    mime_type = mime_map.get(ext)
    if not mime_type:
        return jsonify(ok=False, error="Formato no compatible. Sube PDF, PNG, JPG o WEBP."), 400
    file_bytes = file_obj.read()
    if len(file_bytes) > 12 * 1024 * 1024:
        return jsonify(ok=False, error="El archivo supera el límite de 12 MB."), 400
    accounts = fetch_all("SELECT code, name, account_type FROM accounting_accounts WHERE is_active = 1 ORDER BY code")
    try:
        extracted = _extract_invoice_with_gemini(file_bytes, mime_type, accounts)
    except ImportError:
        return jsonify(
            ok=False,
            error="El paquete google-genai no está instalado todavía. Ejecuta: .venv\\Scripts\\python.exe -m pip install -U google-genai",
        ), 500
    except Exception as exc:
        _log_audit("ai_invoice_read_failed", "accounting_entries", result="failure", metadata={"error": str(exc)[:200]})
        return jsonify(ok=False, error=f"No se pudo leer la factura con Gemini: {exc}"), 500

    _log_audit(
        "ai_invoice_read",
        "accounting_entries",
        metadata={"supplier": extracted.get("supplier_name"), "total": extracted.get("total"), "lines": len(extracted.get("lines") or [])},
    )
    return jsonify(ok=True, data=extracted)


@bp.route("/asientos/nuevo", methods=("GET", "POST"))
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def entry_create():
    accounts = fetch_all("SELECT id, code, name, account_type FROM accounting_accounts WHERE is_active = 1 ORDER BY code")
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    gemini_ready = _gemini_invoice_available()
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
        try:
            for idx, code in enumerate(codes):
                code = (code or "").strip()
                if not code:
                    continue
                d_val = round(float(debits[idx] or 0), 2) if idx < len(debits) and debits[idx] else 0.0
                c_val = round(float(credits[idx] or 0), 2) if idx < len(credits) and credits[idx] else 0.0
                if d_val < 0 or c_val < 0:
                    raise ValueError("Los débitos y créditos no pueden ser negativos.")
                lines.append(
                    {
                        "account_code": code,
                        "description": descs[idx].strip() if idx < len(descs) else description,
                        "third_party_name": tp_names[idx].strip() if idx < len(tp_names) and tp_names[idx].strip() else None,
                        "third_party_id": tp_ids[idx].strip() if idx < len(tp_ids) and tp_ids[idx].strip() else None,
                        "debit": d_val,
                        "credit": c_val,
                    }
                )
        except ValueError as err:
            flash(f"Valores numéricos no válidos: {err}", "danger")
            return render_template("accounting/entry_form.html", accounts=accounts, projects=projects, today=date.today().isoformat(), gemini_ready=gemini_ready)
        if not description or not lines:
            flash("Debes indicar una descripción y al menos una línea contable.", "danger")
            return render_template("accounting/entry_form.html", accounts=accounts, projects=projects, today=date.today().isoformat(), gemini_ready=gemini_ready)
        try:
            with transaction():
                entry_id, entry_number, total_debit, total_credit = _create_entry_with_lines(
                    entry_date, "manual", None, description, lines, project_id=project_id, prefix="MAN"
                )
                _log_audit("create", "accounting_entries", entry_id, {"entry_number": entry_number, "total_debit": total_debit, "total_credit": total_credit})
            flash(f"Comprobante {entry_number} guardado en borrador.", "success")
            return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
        except ValueError as error:
            flash(str(error), "danger")
    return render_template("accounting/entry_form.html", accounts=accounts, projects=projects, today=date.today().isoformat(), gemini_ready=gemini_ready)


@bp.get("/asientos/<int:entry_id>")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def entry_detail(entry_id):
    entry = fetch_one(
        """
        SELECT ae.*, p.code AS project_code, p.name AS project_name,
               cu.full_name AS creator_name, pu.full_name AS poster_name
        FROM accounting_entries ae
        LEFT JOIN projects p ON p.id = ae.project_id
        LEFT JOIN users cu ON cu.id = ae.created_by
        LEFT JOIN users pu ON pu.id = ae.posted_by
        WHERE ae.id = %s
        """,
        (entry_id,),
    )
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    lines = fetch_all("SELECT * FROM accounting_entry_lines WHERE entry_id = %s ORDER BY id", (entry_id,))
    is_balanced = round(float(entry["total_debit"] or 0), 2) == round(float(entry["total_credit"] or 0), 2) and float(entry["total_debit"] or 0) > 0
    return render_template("accounting/entry_detail.html", entry=entry, lines=lines, is_balanced=is_balanced)


@bp.post("/asientos/<int:entry_id>/contabilizar")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.post")
def entry_post(entry_id):
    entry = fetch_one("SELECT * FROM accounting_entries WHERE id = %s", (entry_id,))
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
    with transaction():
        execute(
            "UPDATE accounting_entries SET status = 'posted', posted_by = %s, posted_at = %s WHERE id = %s",
            (g.user["id"], now_iso, entry_id),
        )
        _log_audit("post", "accounting_entries", entry_id, {"status": "posted", "posted_at": now_iso})
    flash(f"Comprobante {entry['entry_number']} contabilizado correctamente.", "success")
    return redirect(url_for("accounting.entry_detail", entry_id=entry_id))


@bp.post("/asientos/<int:entry_id>/anular")
@login_required
@roles_required("admin", "gerencia", "contabilidad")
@permission_required("accounting.void")
def entry_void(entry_id):
    entry = fetch_one("SELECT * FROM accounting_entries WHERE id = %s", (entry_id,))
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    if entry["status"] == "void":
        flash("El comprobante ya se encuentra anulado.", "info")
        return redirect(url_for("accounting.entry_detail", entry_id=entry_id))
    with transaction():
        execute("UPDATE accounting_entries SET status = 'void' WHERE id = %s", (entry_id,))
        _log_audit("void", "accounting_entries", entry_id, {"previous_status": entry["status"]})
    flash(f"Comprobante {entry['entry_number']} anulado.", "warning")
    return redirect(url_for("accounting.entry_detail", entry_id=entry_id))


@bp.post("/generar-nomina/<int:period_id>")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.create")
def generate_from_payroll(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if period["status"] not in {"calculated", "paid", "closed"}:
        flash("Calcula la nómina antes de generar el comprobante contable.", "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    existing = fetch_one(
        "SELECT id, entry_number FROM accounting_entries WHERE source_module = 'payroll' AND source_id = %s AND status != 'void'",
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
        FROM payroll_items WHERE payroll_period_id = %s
        """,
        (period_id,),
    )
    ssc_totals = fetch_one(
        """
        SELECT COALESCE(SUM(eps_amount), 0) AS eps,
               COALESCE(SUM(pension_amount), 0) AS pension,
               COALESCE(SUM(arl_amount), 0) AS arl,
               COALESCE(SUM(caja_amount), 0) AS caja
        FROM social_security_contributions WHERE period_start = %s AND period_end = %s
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
        with transaction():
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
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.create")
def generate_operational_entries():
    with transaction():
        return _generate_operational_entries_impl()


def _generate_operational_entries_impl():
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
    placeholders = ", ".join("%s" for _ in entry_ids)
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
    from .utils import csv_safe_row
    for row in rows:
        writer.writerow(
            csv_safe_row([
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
            ])
        )
    now_iso = datetime.now(timezone.utc).isoformat()
    with transaction():
        execute(
            f"UPDATE accounting_entries SET status = 'exported', exported_at = %s WHERE id IN ({placeholders}) AND status = 'posted'",
            [now_iso, *entry_ids],
        )
        _log_audit("export_csv", "accounting_entries", metadata={"entry_ids": entry_ids, "rows": len(rows)})
    response = Response(output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = "attachment; filename=comprobantes_contables.csv"
    return response


@bp.get("/asientos/exportar.csv")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.export")
def export_all_csv():
    rows = fetch_all("SELECT id FROM accounting_entries WHERE status IN ('posted', 'exported') ORDER BY entry_date, id")
    if not rows:
        flash("No hay comprobantes contabilizados para exportar.", "warning")
        return redirect(url_for("accounting.index"))
    return _build_csv_response([row["id"] for row in rows])


@bp.get("/asientos/<int:entry_id>/exportar.csv")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.export")
def export_entry_csv(entry_id):
    entry = fetch_one("SELECT id FROM accounting_entries WHERE id = %s", (entry_id,))
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    return _build_csv_response([entry_id])


def _report_filters_and_data():
    desde = request.args.get("desde", "").strip()
    hasta = request.args.get("hasta", "").strip()
    project_id = request.args.get("project_id", "").strip()
    tercero = request.args.get("tercero", "").strip()
    cuenta = request.args.get("cuenta", "").strip()

    clauses = ["ae.status != 'void'"]
    args = []
    if desde:
        clauses.append("ae.entry_date >= %s")
        args.append(desde)
    if hasta:
        clauses.append("ae.entry_date <= %s")
        args.append(hasta)
    if project_id and project_id.isdigit():
        clauses.append("ae.project_id = %s")
        args.append(int(project_id))
    if tercero:
        clauses.append("(COALESCE(ael.third_party_name, '') ILIKE %s OR COALESCE(ael.third_party_id, '') ILIKE %s)")
        args.extend([f"%{tercero}%", f"%{tercero}%"])
    if cuenta:
        clauses.append("ael.account_code LIKE %s")
        args.append(f"{cuenta}%")

    where_sql = " AND ".join(clauses)
    by_account = fetch_all(
        f"""
        SELECT ael.account_code, ael.account_name,
               ROUND(COALESCE(SUM(ael.debit), 0), 2) AS debit,
               ROUND(COALESCE(SUM(ael.credit), 0), 2) AS credit
        FROM accounting_entry_lines ael
        JOIN accounting_entries ae ON ae.id = ael.entry_id
        WHERE {where_sql}
        GROUP BY ael.account_code, ael.account_name
        ORDER BY ael.account_code
        """,
        args,
    )
    by_project = fetch_all(
        f"""
        SELECT COALESCE(p.code || ' · ' || p.name, 'General / Sin proyecto') AS project_label,
               COUNT(DISTINCT ae.id) AS entry_count,
               ROUND(COALESCE(SUM(ael.debit), 0), 2) AS debit,
               ROUND(COALESCE(SUM(ael.credit), 0), 2) AS credit
        FROM accounting_entry_lines ael
        JOIN accounting_entries ae ON ae.id = ael.entry_id
        LEFT JOIN projects p ON p.id = ae.project_id
        WHERE {where_sql}
        GROUP BY COALESCE(p.id, 0), COALESCE(p.code || ' · ' || p.name, 'General / Sin proyecto')
        ORDER BY debit DESC
        """,
        args,
    )
    by_third_party = fetch_all(
        f"""
        SELECT COALESCE(NULLIF(ael.third_party_name, ''), 'Sin tercero') AS third_party_name,
               COALESCE(ael.third_party_id, '') AS third_party_id,
               ROUND(COALESCE(SUM(ael.debit), 0), 2) AS debit,
               ROUND(COALESCE(SUM(ael.credit), 0), 2) AS credit
        FROM accounting_entry_lines ael
        JOIN accounting_entries ae ON ae.id = ael.entry_id
        WHERE {where_sql}
        GROUP BY COALESCE(NULLIF(ael.third_party_name, ''), 'Sin tercero'), COALESCE(ael.third_party_id, '')
        ORDER BY debit DESC
        """,
        args,
    )
    detail_rows = fetch_all(
        f"""
        SELECT ae.entry_number, ae.entry_date, ae.source_module, ae.status,
               COALESCE(p.code, '') AS project_code,
               ael.account_code, ael.account_name, ael.third_party_name, ael.third_party_id,
               ael.description, ael.debit, ael.credit
        FROM accounting_entry_lines ael
        JOIN accounting_entries ae ON ae.id = ael.entry_id
        LEFT JOIN projects p ON p.id = ae.project_id
        WHERE {where_sql}
        ORDER BY ae.entry_date DESC, ae.id DESC, ael.id ASC
        """,
        args,
    )
    totals = {
        "debit": round(sum(float(r["debit"] or 0) for r in by_account), 2),
        "credit": round(sum(float(r["credit"] or 0) for r in by_account), 2),
    }
    filters = {"desde": desde, "hasta": hasta, "project_id": project_id, "tercero": tercero, "cuenta": cuenta}
    return filters, by_account, by_project, by_third_party, detail_rows, totals


@bp.get("/reportes")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def reports():
    filters, by_account, by_project, by_third_party, _, totals = _report_filters_and_data()
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    return render_template(
        "accounting/reports.html",
        filters=filters,
        projects=projects,
        by_account=by_account,
        by_project=by_project,
        by_third_party=by_third_party,
        totals=totals,
    )


@bp.get("/reportes/exportar.csv")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
@permission_required("accounting.export")
def reports_export_csv():
    tipo = request.args.get("tipo", "detalle").strip()
    _, by_account, by_project, by_third_party, detail_rows, _ = _report_filters_and_data()
    output = StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    from .utils import csv_safe_row
    if tipo == "centros_costo":
        writer.writerow(["Centro_Costo", "Comprobantes", "Debito", "Credito"])
        for r in by_project:
            writer.writerow(csv_safe_row([r["project_label"], r["entry_count"], f"{float(r['debit']):.2f}", f"{float(r['credit']):.2f}"]))
        filename = "reporte_centros_costo.csv"
    elif tipo == "terceros":
        writer.writerow(["Tercero", "Identificacion", "Debito", "Credito"])
        for r in by_third_party:
            writer.writerow(csv_safe_row([r["third_party_name"], r["third_party_id"], f"{float(r['debit']):.2f}", f"{float(r['credit']):.2f}"]))
        filename = "reporte_terceros.csv"
    elif tipo == "cuentas":
        writer.writerow(["Cuenta", "Nombre_Cuenta", "Debito", "Credito", "Saldo_Neto"])
        for r in by_account:
            neto = float(r["debit"]) - float(r["credit"])
            writer.writerow(csv_safe_row([r["account_code"], r["account_name"], f"{float(r['debit']):.2f}", f"{float(r['credit']):.2f}", f"{neto:.2f}"]))
        filename = "reporte_cuentas_puc.csv"
    else:
        writer.writerow(["Comprobante", "Fecha", "Modulo", "Centro_Costo", "Cuenta", "Nombre_Cuenta", "Tercero", "Identificacion", "Descripcion", "Debito", "Credito", "Estado"])
        for r in detail_rows:
            writer.writerow(csv_safe_row([
                r["entry_number"], r["entry_date"], r["source_module"], r["project_code"],
                r["account_code"], r["account_name"], r["third_party_name"] or "", r["third_party_id"] or "",
                r["description"] or "", f"{float(r['debit'] or 0):.2f}", f"{float(r['credit'] or 0):.2f}", r["status"],
            ]))
        filename = "reporte_contable_detalle.csv"
    _log_audit("export_report_csv", "accounting_entries", metadata={"tipo": tipo})
    response = Response(output.getvalue(), mimetype="text/csv; charset=utf-8")
    response.headers["Content-Disposition"] = f"attachment; filename={filename}"
    return response


@bp.get("/reportes/pdf")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def reports_pdf():
    try:
        from reportlab.platypus import Paragraph, Spacer
        from .pdf_theme import (
            build_corporate_table,
            build_kpi_row,
            build_metadata_grid,
            build_signature_row,
            build_title_banner,
            fmt_cop,
            fmt_doc_id,
            get_corporate_styles,
            render_corporate_pdf,
        )
    except ImportError:
        return jsonify(error="Instala la dependencia reportlab para generar PDF"), 503

    filters, by_account, by_project, by_third_party, _, totals = _report_filters_and_data()
    styles = get_corporate_styles()
    diff = round(float(totals["debit"] or 0) - float(totals["credit"] or 0), 2)
    is_balanced = abs(diff) < 0.01

    story = []
    story.extend(
        build_title_banner(
            "Finanzas y Contabilidad",
            "Informe Contable Consolidado (PUC, Centros de Costo y Terceros)",
            "Resumen financiero de movimientos contables activos registrados en el libro diario.",
            badge_text="BALANCE CUADRADO" if is_balanced else "REVISAR DIFERENCIA",
            badge_tone="success" if is_balanced else "warning",
        )
    )
    story.append(Spacer(1, 8))
    story.append(
        build_metadata_grid(
            [
                ("Rango de fechas", f"{filters['desde'] or 'Inicio histórico'} → {filters['hasta'] or date.today().isoformat()}"),
                ("Filtro cuenta PUC", filters["cuenta"] or "Todas las cuentas"),
                ("Filtro tercero", filters["tercero"] or "Todos los terceros"),
                ("Proyecto / C. Costo", f"ID #{filters['project_id']}" if filters["project_id"] else "Consolidado general"),
            ],
            cols=4,
        )
    )
    story.append(Spacer(1, 10))
    story.append(
        build_kpi_row(
            [
                {"label": "Total débitos", "value": fmt_cop(totals["debit"], 2), "note": "Movimientos débito acumulados", "tone": "primary"},
                {"label": "Total créditos", "value": fmt_cop(totals["credit"], 2), "note": "Movimientos crédito acumulados", "tone": "accent"},
                {"label": "Diferencia neta", "value": fmt_cop(diff, 2), "note": "Partida doble verificada" if is_balanced else "Requiere revisión", "tone": "primary" if is_balanced else "danger"},
                {"label": "Cuentas PUC activas", "value": str(len(by_account)), "note": f"{len(by_project)} centros de costo", "tone": "accent"},
            ]
        )
    )

    story.append(Paragraph("1. Balance de Movimientos por Cuenta PUC", styles["Section"]))
    acc_rows = []
    for r in by_account:
        neto = float(r["debit"] or 0) - float(r["credit"] or 0)
        acc_rows.append(
            [
                Paragraph(html.escape(r["account_code"] or ""), styles["CellBold"]),
                Paragraph(html.escape(r["account_name"] or ""), styles["Cell"]),
                fmt_cop(r["debit"], 2),
                fmt_cop(r["credit"], 2),
                fmt_cop(neto, 2),
            ]
        )
    has_acc_totals = bool(acc_rows)
    if has_acc_totals:
        acc_rows.append(["", "SUMAS TOTALES PUC", fmt_cop(totals["debit"], 2), fmt_cop(totals["credit"], 2), fmt_cop(diff, 2)])
    else:
        acc_rows.append(["—", "Sin movimientos contables en el período filtrado", "$0,00", "$0,00", "$0,00"])
    story.append(
        build_corporate_table(
            ["Cuenta", "Denominación Contable (PUC)", "Débito", "Crédito", "Saldo Neto"],
            acc_rows,
            col_widths=[64, 216, 88, 88, 88],
            right_cols=(2, 3, 4),
            total_row=has_acc_totals,
        )
    )

    story.append(Paragraph("2. Ejecución Contable por Centro de Costo (Proyecto)", styles["Section"]))
    proj_rows = [
        [
            Paragraph(html.escape(r["project_label"] or ""), styles["Cell"]),
            str(r["entry_count"]),
            fmt_cop(r["debit"], 2),
            fmt_cop(r["credit"], 2),
        ]
        for r in by_project
    ] or [["Sin movimientos asociados a centros de costo", "0", "$0,00", "$0,00"]]
    story.append(
        build_corporate_table(
            ["Centro de Costo / Proyecto", "Comprobantes", "Débito", "Crédito"],
            proj_rows,
            col_widths=[274, 80, 95, 95],
            center_cols=(1,),
            right_cols=(2, 3),
        )
    )

    story.append(Paragraph("3. Relación Consolidada por Tercero (Top 30)", styles["Section"]))
    tp_rows = [
        [
            Paragraph(html.escape(r["third_party_name"] or ""), styles["Cell"]),
            fmt_doc_id(r["third_party_id"]) if r["third_party_id"] else "—",
            fmt_cop(r["debit"], 2),
            fmt_cop(r["credit"], 2),
        ]
        for r in by_third_party[:30]
    ] or [["Sin terceros registrados en los criterios actuales", "—", "$0,00", "$0,00"]]
    story.append(
        build_corporate_table(
            ["Tercero / Razón Social", "NIT / Documento", "Débito", "Crédito"],
            tp_rows,
            col_widths=[244, 110, 95, 95],
            right_cols=(2, 3),
        )
    )

    story.append(
        build_signature_row(
            [
                {"name": g.user["full_name"] if g.get("user") else "Contabilidad", "role": "Generado y Revisado · Contabilidad"},
                {"name": "Gerencia General", "role": "Visto Bueno y Aprobación"},
            ]
        )
    )

    rep_code = f"JDC-FIN-PUC-{date.today().strftime('%Y%m%d')}"
    buffer = render_corporate_pdf(
        story,
        doc_code=rep_code,
        doc_category="INFORME CONTABLE",
        title=f"{rep_code} · Informe Contable Consolidado - Jardines de la Costa S.A.S.",
        issued_by=g.user["full_name"] if g.get("user") else None,
    )
    _log_audit("export_report_pdf", "accounting_entries", metadata=filters)
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=f"{rep_code}_Informe_Contable.pdf")


@bp.get("/asientos/<int:entry_id>/pdf")
@login_required
@access_required(roles=ACCOUNTING_ROLES, permissions=ACCOUNTING_PERMS)
def entry_pdf(entry_id):
    try:
        from reportlab.platypus import Paragraph, Spacer
        from .pdf_theme import (
            build_corporate_table,
            build_metadata_grid,
            build_signature_row,
            build_title_banner,
            fmt_cop,
            fmt_date_es,
            fmt_doc_id,
            get_corporate_styles,
            render_corporate_pdf,
        )
    except ImportError:
        return jsonify(error="Instala la dependencia reportlab para generar PDF"), 503

    entry = fetch_one(
        """
        SELECT ae.*, p.code AS project_code, p.name AS project_name,
               cu.full_name AS creator_name, pu.full_name AS poster_name
        FROM accounting_entries ae
        LEFT JOIN projects p ON p.id = ae.project_id
        LEFT JOIN users cu ON cu.id = ae.created_by
        LEFT JOIN users pu ON pu.id = ae.posted_by
        WHERE ae.id = %s
        """,
        (entry_id,),
    )
    if entry is None:
        return render_template("error.html", code=404, message="Comprobante contable no encontrado."), 404
    lines = fetch_all("SELECT * FROM accounting_entry_lines WHERE entry_id = %s ORDER BY id", (entry_id,))

    status_map = {
        "draft": ("BORRADOR", "warning"),
        "posted": ("CONTABILIZADO", "success"),
        "exported": ("EXPORTADO", "info"),
        "void": ("ANULADO", "danger"),
    }
    module_labels = {
        "payroll": "Nómina y Seguridad Social",
        "inventory": "Inventario y Abastecimiento",
        "maintenance": "Mantenimiento de Maquinaria",
        "manual": "Comprobante Manual de Diario",
    }
    badge_text, badge_tone = status_map.get(entry["status"], (str(entry["status"]).upper(), "neutral"))
    styles = get_corporate_styles()
    cc_label = f"{entry['project_code']} · {entry['project_name']}" if entry["project_code"] else "Administración / General"

    story = []
    story.extend(
        build_title_banner(
            "Soporte Contable de Diario",
            f"Comprobante de Contabilidad N° {entry['entry_number']}",
            f"Concepto: {entry['description']}",
            badge_text=badge_text,
            badge_tone=badge_tone,
        )
    )
    story.append(Spacer(1, 8))
    story.append(
        build_metadata_grid(
            [
                ("Fecha contable", fmt_date_es(entry["entry_date"])),
                ("Módulo origen", module_labels.get(entry["source_module"], entry["source_module"])),
                ("Centro de costo", cc_label),
                ("Fecha contabilización", (entry["posted_at"] or "")[:16].replace("T", " ") or "En borrador"),
            ],
            cols=4,
        )
    )
    story.append(Spacer(1, 12))

    rows = []
    for line in lines:
        tp_text = line["third_party_name"] or "—"
        if line["third_party_id"]:
            tp_text = f"{tp_text}\n({fmt_doc_id(line['third_party_id'])})"
        rows.append(
            [
                Paragraph(html.escape(line["account_code"] or ""), styles["CellBold"]),
                Paragraph(html.escape(line["account_name"] or ""), styles["Cell"]),
                Paragraph(html.escape(tp_text).replace("\n", "<br/>"), styles["Cell"]),
                Paragraph(html.escape(line["description"] or ""), styles["Cell"]),
                fmt_cop(line["debit"], 2),
                fmt_cop(line["credit"], 2),
            ]
        )
    rows.append(
        [
            "",
            "",
            "",
            "SUMAS IGUALES",
            fmt_cop(entry["total_debit"], 2),
            fmt_cop(entry["total_credit"], 2),
        ]
    )

    story.append(
        build_corporate_table(
            ["Cuenta", "Denominación PUC", "Tercero / NIT", "Detalle del Movimiento", "Débito", "Crédito"],
            rows,
            col_widths=[54, 128, 98, 116, 74, 74],
            right_cols=(4, 5),
            total_row=True,
        )
    )

    story.append(
        build_signature_row(
            [
                {"name": entry["creator_name"] or "Sistema ERP RAÍZ", "role": "Elaborado por", "detail": f"Registro: {(entry['created_at'] or '')[:10]}"},
                {"name": entry["poster_name"] or "Pendiente", "role": "Revisado y Contabilizado por", "detail": f"Estado: {badge_text}"},
                {"name": "Dirección / Gerencia", "role": "Aprobación Ejecutiva", "detail": "Control interno documental"},
            ]
        )
    )

    buffer = render_corporate_pdf(
        story,
        doc_code=entry["entry_number"],
        doc_category="COMPROBANTE CONTABLE",
        title=f"Comprobante {entry['entry_number']} - Jardines de la Costa S.A.S.",
        issued_by=g.user["full_name"] if g.get("user") else None,
    )
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=f"{entry['entry_number']}.pdf")
