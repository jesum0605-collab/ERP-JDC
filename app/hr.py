import csv
import hashlib
import html
import shutil
import uuid
import os
import re
from pathlib import Path
from datetime import date, datetime, timezone
from io import BytesIO, StringIO

from flask import Blueprint, Response, abort, current_app, flash, g, jsonify, redirect, render_template, request, send_file, send_from_directory, url_for
from werkzeug.utils import secure_filename

from .db import execute, fetch_all, fetch_one, transaction
from .utils import access_required, audit_event, login_required, permission_required, roles_required

bp = Blueprint("hr", __name__, url_prefix="/rrhh")

PAYROLL_VIEW_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa", "contabilidad")
PAYROLL_PREP_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa")

# Valores parametrizables para el cálculo inicial. Deben ser revisados por contabilidad
# antes de usar el sistema para liquidaciones legales reales.
SOCIAL_SECURITY_RATES = {
    "eps": 0.04,
    "pension": 0.04,
    "arl": 0.00522,
    "caja": 0.04,
}

NINE_BOX_LABELS = {
    (1, 1): "Bajo desempeño / Bajo potencial",
    (1, 2): "Bajo desempeño / Potencial medio",
    (1, 3): "Bajo desempeño / Alto potencial",
    (2, 1): "Desempeño medio / Bajo potencial",
    (2, 2): "Desempeño medio / Potencial medio",
    (2, 3): "Desempeño medio / Alto potencial",
    (3, 1): "Alto desempeño / Bajo potencial",
    (3, 2): "Alto desempeño / Potencial medio",
    (3, 3): "Alto desempeño / Alto potencial",
}


def _is_pdf_upload(upload):
    if not upload or not upload.filename.lower().endswith(".pdf"):
        return False
    header = upload.stream.read(5)
    upload.stream.seek(0)
    return header == b"%PDF-"


def _csv_safe(value):
    text = "" if value is None else str(value)
    return "'" + text if text[:1] in {"=", "+", "-", "@"} else text
EVALUATION_QUESTIONS = [
    "Cumple los objetivos y entregables asignados", "Mantiene la calidad esperada en su trabajo",
    "Cumple normas de seguridad y procedimientos", "Trabaja efectivamente con el equipo", "Demuestra responsabilidad y autonomía",
    "Aprende rápidamente nuevas tareas", "Se adapta a cambios y nuevos retos", "Propone mejoras para la operación", "Puede asumir responsabilidades de liderazgo", "Tiene proyección para crecer dentro de la empresa",
]


def _money_value(value):
    """Convierte valores monetarios de planillas/volantes colombianos a float."""
    if value is None:
        return None
    raw = re.sub(r"[^0-9,.-]", "", str(value)).strip()
    if not raw:
        return None
    if "," in raw and "." in raw:
        raw = raw.replace(".", "").replace(",", ".")
    elif "," in raw:
        raw = raw.replace(",", ".")
    elif "." in raw and all(len(part) == 3 for part in raw.split(".")[1:]):
        raw = raw.replace(".", "")
    try:
        return float(raw)
    except ValueError:
        return None


def _extract_slip_values(path, identification=None):
    """Lee valores principales de un volante PDF; devuelve None si no es legible."""
    try:
        from pypdf import PdfReader
        text = "\n".join((page.extract_text() or "") for page in PdfReader(str(path)).pages)
    except Exception:
        return None
    if identification:
        wanted = re.sub(r"\D", "", str(identification))
        blocks = re.split(r"(?=Nombre\s*:)", text, flags=re.I)
        matching = [block for block in blocks if wanted and wanted in re.sub(r"\D", "", block[:180])]
        if matching:
            text = matching[0]
    patterns = {
        "base_salary": r"salario\s+b[aá]sico\s*[:$]*\s*([\d.,]+)",
        "total_base": r"total\s+base\s*[:$]*\s*([\d.,]+)",
        "biweekly_salary": r"salario\s+quincenal\s*[:$-]*\s*([\d.,]+)",
        "gross": r"(?:total\s+devengos?|devengado|ingresos)\s*[:$]*\s*([\d.,]+)",
        "deductions": r"(?:total\s+deducci[oó]n(?:es)?|deducciones|descuentos)\s*[:$]*\s*([\d.,]+)",
        "net": r"(?:valor\s+a\s+recibir|neto\s+(?:a\s+)?pagar|total\s+neto|neto)\s*[:$]*\s*([\d.,]+)",
    }
    values = {key: _money_value(re.search(pattern, text, re.I).group(1)) for key, pattern in patterns.items() if re.search(pattern, text, re.I)}
    if values.get("gross") is None and values.get("net") is None:
        return None
    gross = max(0.0, float(values.get("gross") or values.get("net") or 0))
    deductions = values.get("deductions")
    deductions_val = max(0.0, float(deductions)) if deductions is not None else max(0.0, round(gross - float(values.get("net") or 0), 2))
    net = max(0.0, float(values.get("net")) if values.get("net") is not None else round(gross - deductions_val, 2))
    transport_matches = re.findall(r"subs\.?\s*transp\.?\s*[:$-]*\s*([\d.,]+)", text, re.I)
    overtime_match = re.search(r"horas\s+extras?\s*[:$-]*\s*([\d.,]+)", text, re.I)
    transport = max(0.0, float((_money_value(transport_matches[-1]) if transport_matches else 0) or 0))
    overtime = max(0.0, float((_money_value(overtime_match.group(1)) if overtime_match else 0) or 0))
    other = max(0.0, round(gross - float(values.get("biweekly_salary") or 0) - transport - overtime, 2))
    return {
        "base_salary": values.get("base_salary") or 0,
        "total_base": values.get("total_base") or 0,
        "biweekly_salary": values.get("biweekly_salary") or 0,
        "transport_subsidy": transport or 0,
        "overtime": overtime or 0,
        "other_earnings": other,
        "gross": gross,
        "deductions": deductions if deductions is not None else round(gross - net, 2),
        "net": net,
    }


@bp.get("/nomina")
@login_required
@access_required(roles=PAYROLL_VIEW_ROLES, permissions=("payroll.calculate", "payroll.review", "payroll.approve", "payroll.close"))
def payroll_list():
    periods = fetch_all(
        """
        SELECT pp.*, COUNT(pi.id) AS item_count,
               COALESCE(SUM(pi.net_amount), 0) AS total_net
        FROM payroll_periods pp
        LEFT JOIN payroll_items pi ON pi.payroll_period_id = pp.id
        GROUP BY pp.id ORDER BY pp.period_start DESC
        """
    )
    return render_template("hr/payroll_list.html", periods=periods)


@bp.route("/nomina/nueva", methods=("GET", "POST"))
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
def payroll_create():
    if request.method == "POST":
        start = request.form.get("period_start")
        end = request.form.get("period_end")
        if not start or not end or start > end:
            flash("El rango de fechas de la nómina no es válido.", "danger")
        else:
            try:
                period_id = execute(
                    "INSERT INTO payroll_periods (period_start, period_end, payment_date, notes) VALUES (%s, %s, %s, %s) RETURNING id",
                    (start, end, request.form.get("payment_date") or None, request.form.get("notes", "").strip() or None),
                ).lastrowid
                audit_event("create", "payroll", "payroll_periods", period_id, after={"period_start": start, "period_end": end, "payment_date": request.form.get("payment_date")})
                flash("Periodo de nómina creado. Ahora puedes calcularlo.", "success")
                return redirect(url_for("hr.payroll_detail", period_id=period_id))
            except Exception:
                flash("El periodo ya existe o los datos no son válidos.", "danger")
    return render_template("hr/payroll_form.html")


@bp.get("/nomina/<int:period_id>")
@login_required
@access_required(roles=PAYROLL_VIEW_ROLES, permissions=("payroll.calculate", "payroll.review", "payroll.approve", "payroll.close"))
def payroll_detail(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    items = fetch_all(
        """
        SELECT pi.*, e.first_name || ' ' || e.last_name AS employee_name, e.identification_number,
               COALESCE(e.base_salary, 0) AS base_salary
        FROM payroll_items pi LEFT JOIN employees e ON e.id = pi.employee_id
        WHERE pi.payroll_period_id = %s ORDER BY employee_name
        """,
        (period_id,),
    )
    contributions = fetch_all(
        """
        SELECT ssc.*, e.first_name || ' ' || e.last_name AS employee_name,
               COALESCE(eps_ref.name, e.eps, 'No registrada') AS eps_name,
               COALESCE(pension_ref.name, e.pension_fund, 'No registrada') AS pension_name,
               COALESCE(arl_ref.name, e.arl, 'No registrada') AS arl_name
        FROM social_security_contributions ssc
        LEFT JOIN employees e ON e.id = ssc.employee_id
        LEFT JOIN reference_items eps_ref ON eps_ref.id=e.eps_reference_id
        LEFT JOIN reference_items pension_ref ON pension_ref.id=e.pension_fund_reference_id
        LEFT JOIN reference_items arl_ref ON arl_ref.id=e.arl_reference_id
        WHERE ssc.period_start = %s AND ssc.period_end = %s ORDER BY employee_name
        """,
        (period["period_start"], period["period_end"]),
    )
    totals = {
        "gross": sum(float(item["gross_amount"] or 0) for item in items),
        "deductions": sum(float(item["deductions"] or 0) for item in items),
        "net": sum(float(item["net_amount"] or 0) for item in items),
    }
    documents = fetch_all("""
        SELECT pd.*, e.first_name || ' ' || e.last_name AS employee_name
        FROM payroll_documents pd LEFT JOIN employees e ON e.id = pd.employee_id
        WHERE pd.payroll_period_id = %s ORDER BY pd.uploaded_at DESC
    """, (period_id,))
    approvals = fetch_all("SELECT * FROM payroll_approvals WHERE payroll_period_id = %s ORDER BY created_at DESC, id DESC", (period_id,))
    return render_template("hr/payroll_detail.html", period=period, items=items, contributions=contributions, totals=totals, documents=documents, approvals=approvals)


@bp.get("/nomina/<int:period_id>/planilla-aportes")
@login_required
@access_required(roles=PAYROLL_VIEW_ROLES, permissions=("payroll.calculate", "payroll.review", "payroll.approve", "payroll.close"))
def payroll_contributions(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    contributions = fetch_all("""
        SELECT e.identification_number, e.first_name || ' ' || e.last_name AS employee_name,
               COALESCE(eps_ref.name, e.eps, '') AS eps_name,
               COALESCE(pension_ref.name, e.pension_fund, '') AS pension_name,
               COALESCE(arl_ref.name, e.arl, '') AS arl_name,
               ssc.eps_amount, ssc.pension_amount, ssc.arl_amount, ssc.caja_amount
        FROM social_security_contributions ssc
        JOIN employees e ON e.id=ssc.employee_id
        LEFT JOIN reference_items eps_ref ON eps_ref.id=e.eps_reference_id
        LEFT JOIN reference_items pension_ref ON pension_ref.id=e.pension_fund_reference_id
        LEFT JOIN reference_items arl_ref ON arl_ref.id=e.arl_reference_id
        WHERE ssc.period_start=%s AND ssc.period_end=%s ORDER BY employee_name
    """, (period["period_start"], period["period_end"]))
    return render_template("hr/payroll_contributions.html", period=period, contributions=contributions)


@bp.post("/nomina/<int:period_id>/importar-planilla")
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
def payroll_import(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    upload = request.files.get("planilla")
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if not upload or not upload.filename.lower().endswith((".csv", ".pdf")):
        flash("Selecciona la planilla original en CSV o PDF.", "danger")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    if upload.filename.lower().endswith(".pdf"):
        if not _is_pdf_upload(upload):
            flash("El archivo no tiene una firma PDF válida.", "danger")
            return redirect(url_for("hr.payroll_detail", period_id=period_id))
        folder = Path(current_app.instance_path) / "payroll_documents"
        folder.mkdir(parents=True, exist_ok=True)
        stored = f"{period_id}_planilla_{secure_filename(upload.filename)}"
        upload.save(folder / stored)
        execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s AND document_type='payroll_sheet'", (period_id,))
        created = execute("INSERT INTO payroll_documents (payroll_period_id, employee_id, document_type, original_name, stored_name, mime_type) VALUES (%s, NULL, 'payroll_sheet', %s, %s, 'application/pdf') RETURNING id", (period_id, upload.filename, stored))
        audit_event("import", "payroll", "payroll_documents", created.lastrowid, metadata={"period_id": period_id, "document_type": "payroll_sheet", "original_name": upload.filename})
        flash("Planilla original importada y disponible para visualizar o descargar.", "success")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    try:
        content = upload.stream.read().decode("utf-8-sig")
        reader = csv.DictReader(StringIO(content))
        required = {"identificacion", "devengado", "deducciones", "neto"}
        headers = {str(h or "").strip().lower().replace(" ", "_") for h in (reader.fieldnames or [])}
        if not required.issubset(headers):
            raise ValueError("La planilla debe incluir identificacion, devengado, deducciones y neto.")
        imported = 0
        with transaction():
            for row in reader:
                normalized = {str(k or "").strip().lower().replace(" ", "_"): (v or "").strip() for k, v in row.items()}
                employee = fetch_one("SELECT id FROM employees WHERE identification_number = %s AND deleted_at IS NULL", (normalized["identificacion"],))
                if employee is None:
                    continue
                execute("""
                    INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount, payment_status)
                    VALUES (%s, %s, %s, %s, %s, %s)
                    ON CONFLICT DO NOTHING
                """, (period_id, employee["id"], float(normalized["devengado"] or 0), float(normalized["deducciones"] or 0), float(normalized["neto"] or 0), normalized.get("estado", "pending") or "pending"))
                imported += 1
            execute(
                "UPDATE payroll_periods SET status='calculated', notes=CASE WHEN COALESCE(notes,'') NOT LIKE %s THEN TRIM(COALESCE(notes,'') || ' [SOURCE:PLANILLA]') ELSE notes END WHERE id=%s",
                ("%[SOURCE:PLANILLA]%", period_id),
            )
            audit_event("import", "payroll", "payroll_periods", period_id, metadata={"source": "csv", "imported": imported})
        flash(f"Planilla importada: {imported} registros asociados por identificación.", "success")
    except (ValueError, UnicodeDecodeError) as error:
        flash(f"No se pudo importar la planilla: {error}", "danger")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/volantes")
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
def payroll_upload_slip(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    employee_id = request.form.get("employee_id")
    upload = request.files.get("volante")
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if not upload or not employee_id or not _is_pdf_upload(upload):
        flash("Selecciona un empleado y un volante PDF válido.", "danger")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    folder = Path(current_app.instance_path) / "payroll_documents"
    folder.mkdir(parents=True, exist_ok=True)
    stored = f"{period_id}_{employee_id}_{secure_filename(upload.filename)}"
    destination = folder / stored
    upload.save(destination)
    try:
        with transaction():
            execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s AND employee_id=%s AND document_type='pay_stub'", (period_id, employee_id))
            created = execute("""INSERT INTO payroll_documents (payroll_period_id, employee_id, document_type, original_name, stored_name, mime_type)
                      VALUES (%s, %s, 'pay_stub', %s, %s, 'application/pdf') RETURNING id""", (period_id, employee_id, upload.filename, stored))
            audit_event("upload", "payroll", "payroll_documents", created.lastrowid, metadata={"period_id": period_id, "employee_id": employee_id, "document_type": "pay_stub"})
    except Exception:
        destination.unlink(missing_ok=True)
        raise
    flash("Volante de pago cargado correctamente.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/volantes-consolidados")
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
def payroll_upload_consolidated_slips(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    upload = request.files.get("volantes_consolidados")
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if not upload or not _is_pdf_upload(upload):
        flash("Selecciona un PDF consolidado válido.", "danger")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    folder = Path(current_app.instance_path) / "payroll_documents"
    folder.mkdir(parents=True, exist_ok=True)
    if request.form.get("distribute") == "1":
        try:
            import PIL
            if not getattr(PIL, "__version__", None):
                PIL.__version__ = "13.0.0"
            from pypdf import PdfReader, PdfWriter
            from copy import deepcopy
        except ImportError:
            flash("Falta instalar el componente PDF para distribuir automáticamente los volantes.", "danger")
            return redirect(url_for("hr.payroll_detail", period_id=period_id))
        staging_dir = folder / f"_staging_{uuid.uuid4().hex}"
        staging_dir.mkdir(parents=True, exist_ok=True)
        source = staging_dir / f"source_{secure_filename(upload.filename)}"
        promoted_files = []
        records = []
        old_documents = []
        try:
            upload.save(source)
            reader = PdfReader(str(source))
            distributed = unmatched = 0
            for page_number, original_page in enumerate(reader.pages):
                width, height = float(original_page.mediabox.width), float(original_page.mediabox.height)
                page_text = original_page.extract_text() or ""
                page_ids = re.findall(r"C\.?C\.?\s*#?\s*([0-9][0-9. ]{4,})", page_text, re.I)
                for block, (bottom, top) in enumerate(((height / 2, height), (0, height / 2)), start=1):
                    page = deepcopy(original_page)
                    page.cropbox.lower_left = (0, bottom)
                    page.cropbox.upper_right = (width, top)
                    identification = re.sub(r"\D", "", page_ids[block - 1]) if len(page_ids) >= block else ""
                    employee = fetch_one("SELECT id FROM employees WHERE replace(replace(identification_number, '.', ''), ' ', '') = %s AND deleted_at IS NULL", (identification,)) if identification else None
                    if employee is None:
                        unmatched += 1
                        continue
                    stored = f"{period_id}_{employee['id']}_volante_{page_number + 1}_{block}_{uuid.uuid4().hex[:6]}.pdf"
                    writer = PdfWriter(); writer.add_page(page)
                    with open(staging_dir / stored, "wb") as output:
                        writer.write(output)
                    records.append((employee["id"], f"Volante página {page_number + 1}-{block}.pdf", stored))
                    distributed += 1
            with transaction():
                old_documents = fetch_all("SELECT stored_name FROM payroll_documents WHERE payroll_period_id=%s AND document_type='pay_stub'", (period_id,))
                execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s AND document_type='pay_stub'", (period_id,))
                for employee_id, original_name, stored in records:
                    shutil.move(str(staging_dir / stored), str(folder / stored))
                    promoted_files.append(folder / stored)
                    execute("INSERT INTO payroll_documents (payroll_period_id, employee_id, document_type, original_name, stored_name, mime_type) VALUES (%s, %s, 'pay_stub', %s, %s, 'application/pdf')", (period_id, employee_id, original_name, stored))
                audit_event("distribute", "payroll", "payroll_periods", period_id, metadata={"distributed": distributed, "unmatched": unmatched, "atomic_staging": True})
            for old in old_documents:
                if old["stored_name"] not in {record[2] for record in records}:
                    (folder / old["stored_name"]).unlink(missing_ok=True)
        except Exception:
            for path in promoted_files:
                path.unlink(missing_ok=True)
            raise
        finally:
            shutil.rmtree(staging_dir, ignore_errors=True)
        flash(f"Distribución terminada: {distributed} volantes asociados. {unmatched} bloques requieren revisión.", "success" if distributed else "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    stored = f"{period_id}_consolidado_{secure_filename(upload.filename)}"
    upload.save(folder / stored)
    execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s AND document_type='payroll_sheet'", (period_id,))
    created = execute("""INSERT INTO payroll_documents (payroll_period_id, employee_id, document_type, original_name, stored_name, mime_type)
              VALUES (%s, NULL, 'payroll_sheet', %s, %s, 'application/pdf') RETURNING id""", (period_id, upload.filename, stored))
    audit_event("upload", "payroll", "payroll_documents", created.lastrowid, metadata={"period_id": period_id, "document_type": "payroll_sheet", "original_name": upload.filename})
    flash("Volantes consolidados cargados correctamente para todo el periodo.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.get("/nomina/documentos/<int:document_id>")
@login_required
def payroll_document(document_id):
    document = fetch_one("SELECT pd.*, e.identification_number FROM payroll_documents pd LEFT JOIN employees e ON e.id=pd.employee_id WHERE pd.id=%s", (document_id,))
    if document is None:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    manager_roles = set(PAYROLL_VIEW_ROLES)
    current_roles = {row["name"] for row in g.get("user_roles", [])}
    if not current_roles.intersection(manager_roles) and document["identification_number"] != g.user["username"]:
        abort(403)
    return send_from_directory(Path(current_app.instance_path) / "payroll_documents", document["stored_name"], as_attachment=False, download_name=document["original_name"])


@bp.post("/nomina/<int:period_id>/eliminar-corte")
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
def payroll_delete_cut(period_id):
    documents = fetch_all("SELECT stored_name FROM payroll_documents WHERE payroll_period_id=%s AND document_type='pay_stub'", (period_id,))
    folder = Path(current_app.instance_path) / "payroll_documents"
    for document in documents:
        try:
            (folder / document["stored_name"]).unlink()
        except OSError:
            pass
    with transaction():
        execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s AND document_type='pay_stub'", (period_id,))
        audit_event("delete_cut", "payroll", "payroll_documents", period_id, metadata={"deleted_documents": len(documents), "document_type": "pay_stub"})
    flash(f"Corte eliminado. Se retiraron {len(documents)} volantes individuales; el PDF consolidado se conservó.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/calcular")
@login_required
@access_required(roles=PAYROLL_PREP_ROLES, permissions=("payroll.calculate",))
@permission_required("payroll.calculate")
def payroll_calculate(period_id):
    # El cálculo toca liquidaciones, aportes y estado del período: todo debe
    # confirmarse o revertirse como una única operación.
    with transaction():
        return _payroll_calculate_impl(period_id)


def _payroll_calculate_impl(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    start = date.fromisoformat(period["period_start"])
    end = date.fromisoformat(period["period_end"])
    days = (end - start).days + 1
    employees = fetch_all(
        "SELECT * FROM employees WHERE status IN ('active', 'vacation', 'incapacitated') AND deleted_at IS NULL ORDER BY last_name, first_name"
    )
    execute(
        "DELETE FROM social_security_contributions WHERE period_start = %s AND period_end = %s",
        (period["period_start"], period["period_end"]),
    )
    imported_items = {}
    if "[SOURCE:PLANILLA]" in (period["notes"] or ""):
        imported_items = {
            row["employee_id"]: row for row in fetch_all(
                "SELECT * FROM payroll_items WHERE payroll_period_id=%s AND employee_id IS NOT NULL", (period_id,)
            )
        }
    # Un empleado debe tener una sola liquidación por período. Las versiones
    # anteriores insertaban otra fila cada vez que se pulsaba Calcular.
    execute("""
        DELETE FROM payroll_items
        WHERE payroll_period_id=%s AND id NOT IN (
            SELECT MIN(id) FROM payroll_items
            WHERE payroll_period_id=%s GROUP BY employee_id
        )
    """, (period_id, period_id))
    current_items = {
        row["employee_id"]: row for row in fetch_all(
            "SELECT * FROM payroll_items WHERE payroll_period_id=%s AND employee_id IS NOT NULL",
            (period_id,),
        )
    }
    slip_values = {}
    documents = fetch_all(
        "SELECT employee_id, stored_name FROM payroll_documents WHERE payroll_period_id=%s AND document_type='pay_stub' AND employee_id IS NOT NULL",
        (period_id,),
    )
    document_folder = Path(current_app.instance_path) / "payroll_documents"
    for document in documents:
        employee = fetch_one("SELECT identification_number FROM employees WHERE id=%s", (document["employee_id"],))
        values = _extract_slip_values(document_folder / document["stored_name"], employee["identification_number"] if employee else None)
        if values:
            slip_values[document["employee_id"]] = values
    sources = {"planilla": 0, "volante": 0, "pendiente": 0}
    for employee in employees:
        source = "sistema"
        components = {"base_salary": 0, "total_base": 0, "biweekly_salary": 0, "transport_subsidy": 0, "overtime": 0, "other_earnings": 0}
        if employee["id"] in imported_items:
            values = imported_items[employee["id"]]
            gross = max(0.0, float(values["gross_amount"] or 0))
            deductions = max(0.0, float(values["deductions"] or 0))
            net = max(0.0, float(values["net_amount"] or 0))
            source = "planilla"
        elif employee["id"] in slip_values:
            values = slip_values[employee["id"]]
            gross = max(0.0, float(values.get("gross") or 0))
            deductions = max(0.0, float(values.get("deductions") or 0))
            net = max(0.0, float(values.get("net") or 0))
            components = values
            source = "volante"
        else:
            # El salario base es contractual y no representa una liquidación.
            # Sin planilla ni volante, dejamos el registro en cero para revisión.
            gross = deductions = net = 0.0
            source = "pendiente"
        sources[source] += 1
        eps = round(gross * SOCIAL_SECURITY_RATES["eps"], 2)
        pension = round(gross * SOCIAL_SECURITY_RATES["pension"], 2)
        arl = round(gross * SOCIAL_SECURITY_RATES["arl"], 2)
        caja = round(gross * SOCIAL_SECURITY_RATES["caja"], 2)
        # Las deducciones y el neto pertenecen al volante/planilla importado.
        # No se reemplazan por una estimación de EPS + pensión: esos aportes
        # se muestran por separado en seguridad social.
        if employee["id"] in current_items:
            execute("""UPDATE payroll_items SET gross_amount=%s, deductions=%s, net_amount=%s,
                base_salary_amount=%s, total_base_amount=%s, biweekly_salary_amount=%s,
                transport_subsidy_amount=%s, overtime_amount=%s, other_earnings_amount=%s WHERE id=%s""",
                    (gross, deductions, net, components["base_salary"], components["total_base"], components["biweekly_salary"],
                     components["transport_subsidy"], components["overtime"], components["other_earnings"], current_items[employee["id"]]["id"]))
        else:
            execute("""
                INSERT INTO payroll_items (payroll_period_id, employee_id, gross_amount, deductions, net_amount,
                    base_salary_amount, total_base_amount, biweekly_salary_amount, transport_subsidy_amount,
                    overtime_amount, other_earnings_amount, payment_status)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending')
            """, (period_id, employee["id"], gross, deductions, net, components["base_salary"], components["total_base"],
                   components["biweekly_salary"], components["transport_subsidy"], components["overtime"], components["other_earnings"]))
        execute(
            """
            INSERT INTO social_security_contributions
            (period_start, period_end, employee_id, eps_amount, pension_amount, arl_amount, caja_amount)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            """,
            (period["period_start"], period["period_end"], employee["id"], eps, pension, arl, caja),
        )
    execute("UPDATE payroll_periods SET status='calculated' WHERE id = %s", (period_id,))
    audit_event("calculate", "payroll", "payroll_periods", period_id, after={"status": "calculated", "sources": sources})
    flash(f"Nómina calculada con planilla: {sources['planilla']}, volantes: {sources['volante']} y pendientes de soporte: {sources['pendiente']}. El salario base no se usa como devengado.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


def _payroll_signature(period_id, period, totals, user_id, timestamp_iso):
    payload = f"{period_id}|{period['period_start']}|{period['period_end']}|{totals['gross']:.2f}|{totals['net']:.2f}|{user_id}|{timestamp_iso}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


@bp.post("/nomina/<int:period_id>/revisar")
@login_required
@roles_required("admin", "gerencia", "rrhh", "asistente_administrativa")
@permission_required("payroll.review")
def payroll_review(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if period["status"] not in {"calculated", "paid", "closed"}:
        flash("Calcula la nómina antes de enviarla a revisión.", "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    totals = fetch_one("SELECT COALESCE(SUM(gross_amount), 0) AS gross, COALESCE(SUM(net_amount), 0) AS net FROM payroll_items WHERE payroll_period_id=%s", (period_id,))
    now_iso = datetime.now(timezone.utc).isoformat()
    sig = _payroll_signature(period_id, period, totals, g.user["id"], now_iso)
    notes = request.form.get("notes", "").strip() or "Revisión RRHH completada."
    with transaction():
        execute(
            "INSERT INTO payroll_approvals (payroll_period_id, approval_stage, status, approver_user_id, approver_name, signature_hash, notes, created_at) VALUES (%s, 'rrhh_review', 'approved', %s, %s, %s, %s, %s)",
            (period_id, g.user["id"], g.user["full_name"], sig, notes, now_iso),
        )
        execute("UPDATE payroll_periods SET approval_status='reviewed' WHERE id=%s AND approval_status != 'approved'", (period_id,))
        audit_event("review", "payroll", "payroll_periods", period_id, after={"approval_status": "reviewed", "signature_hash": sig[:16]})
    flash("Planilla marcada como revisada y lista para firma de Gerencia.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/aprobar")
@login_required
@roles_required("admin", "gerencia")
@permission_required("payroll.approve")
def payroll_approve(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    if period["status"] not in {"calculated", "paid", "closed"}:
        flash("Calcula la nómina antes de aprobar y firmar.", "warning")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    totals = fetch_one("SELECT COALESCE(SUM(gross_amount), 0) AS gross, COALESCE(SUM(net_amount), 0) AS net FROM payroll_items WHERE payroll_period_id=%s", (period_id,))
    now_iso = datetime.now(timezone.utc).isoformat()
    sig = _payroll_signature(period_id, period, totals, g.user["id"], now_iso)
    notes = request.form.get("notes", "").strip() or "Aprobación y firma electrónica de planilla."
    with transaction():
        execute(
            "INSERT INTO payroll_approvals (payroll_period_id, approval_stage, status, approver_user_id, approver_name, signature_hash, notes, created_at) VALUES (%s, 'gerencia_approval', 'approved', %s, %s, %s, %s, %s)",
            (period_id, g.user["id"], g.user["full_name"], sig, notes, now_iso),
        )
        execute(
            "UPDATE payroll_periods SET approval_status='approved', approved_by=%s, approved_at=%s, approval_signature=%s WHERE id=%s",
            (g.user["id"], now_iso, sig, period_id),
        )
        audit_event("approve", "payroll", "payroll_periods", period_id, after={"approval_status": "approved", "approved_by": g.user["id"], "signature_hash": sig[:16]})
        from .notifications import create_notification
        create_notification(
            "payroll",
            f"Planilla aprobada y firmada ({period['period_start']} → {period['period_end']})",
            f"Firmada por {g.user['full_name']} (código {sig[:12]}). Ya puede cerrarse y contabilizarse.",
            severity="info",
            target_role="rrhh",
            link_url=url_for("hr.payroll_detail", period_id=period_id),
            entity_type="payroll_periods",
            entity_id=period_id,
            dedupe_key=f"payroll_approved:{period_id}:{sig[:8]}",
        )
    flash(f"Planilla aprobada y firmada correctamente (firma {sig[:12]}).", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/rechazar")
@login_required
@roles_required("admin", "gerencia", "rrhh")
def payroll_reject(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    notes = request.form.get("notes", "").strip()
    if not notes:
        flash("Indica el motivo del rechazo o devolución de la planilla.", "danger")
        return redirect(url_for("hr.payroll_detail", period_id=period_id))
    totals = fetch_one("SELECT COALESCE(SUM(gross_amount), 0) AS gross, COALESCE(SUM(net_amount), 0) AS net FROM payroll_items WHERE payroll_period_id=%s", (period_id,))
    now_iso = datetime.now(timezone.utc).isoformat()
    sig = _payroll_signature(period_id, period, totals, g.user["id"], now_iso)
    with transaction():
        execute(
            "INSERT INTO payroll_approvals (payroll_period_id, approval_stage, status, approver_user_id, approver_name, signature_hash, notes, created_at) VALUES (%s, 'rejected', 'rejected', %s, %s, %s, %s, %s)",
            (period_id, g.user["id"], g.user["full_name"], sig, notes, now_iso),
        )
        execute("UPDATE payroll_periods SET approval_status='rejected', approved_by=NULL, approved_at=NULL, approval_signature=NULL WHERE id=%s", (period_id,))
        audit_event("reject", "payroll", "payroll_periods", period_id, reason=notes, after={"approval_status": "rejected"})
        from .notifications import create_notification
        create_notification(
            "payroll",
            f"Planilla devuelta para corrección ({period['period_start']} → {period['period_end']})",
            f"Motivo ({g.user['full_name']}): {notes}",
            severity="warning",
            target_role="rrhh",
            link_url=url_for("hr.payroll_detail", period_id=period_id),
            entity_type="payroll_periods",
            entity_id=period_id,
            dedupe_key=f"payroll_rejected:{period_id}:{now_iso}",
        )
    flash("Planilla rechazada y devuelta para corrección.", "warning")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.get("/nomina/<int:period_id>/acta-aprobacion.pdf")
@login_required
@access_required(roles=PAYROLL_VIEW_ROLES, permissions=("payroll.calculate", "payroll.review", "payroll.approve", "payroll.close"))
def payroll_approval_pdf(period_id):
    try:
        from reportlab.platypus import Paragraph, Spacer
        from .pdf_theme import (
            build_corporate_table,
            build_kpi_row,
            build_metadata_grid,
            build_signature_row,
            build_status_pill,
            build_title_banner,
            fmt_cop,
            fmt_date_es,
            get_corporate_styles,
            render_corporate_pdf,
        )
    except ImportError:
        return jsonify(error="Instala la dependencia reportlab para generar PDF"), 503

    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    totals = fetch_one(
        """
        SELECT COUNT(*) AS count_items,
               COALESCE(SUM(gross_amount), 0) AS gross,
               COALESCE(SUM(deductions), 0) AS deductions,
               COALESCE(SUM(net_amount), 0) AS net
        FROM payroll_items WHERE payroll_period_id=%s
        """,
        (period_id,),
    )
    ssc = fetch_one(
        """
        SELECT COALESCE(SUM(eps_amount), 0) AS eps,
               COALESCE(SUM(pension_amount), 0) AS pension,
               COALESCE(SUM(arl_amount), 0) AS arl,
               COALESCE(SUM(caja_amount), 0) AS caja
        FROM social_security_contributions
        WHERE period_start=%s AND period_end=%s
        """,
        (period["period_start"], period["period_end"]),
    )
    approvals = fetch_all("SELECT * FROM payroll_approvals WHERE payroll_period_id=%s ORDER BY created_at ASC, id ASC", (period_id,))

    status_labels = {"draft": "Borrador", "calculated": "Calculado", "paid": "Pagado", "closed": "Cerrado"}
    app_status_map = {
        "approved": ("APROBADA Y FIRMADA", "success"),
        "reviewed": ("REVISADA POR RR.HH.", "info"),
        "rejected": ("DEVUELTA / RECHAZADA", "danger"),
        "pending": ("PENDIENTE DE FIRMA", "warning"),
    }
    stage_labels = {
        "rrhh_review": "Revisión RR.HH.",
        "gerencia_approval": "Aprobación Gerencia",
        "rejected": "Devolución / Rechazo",
    }
    badge_text, badge_tone = app_status_map.get(period["approval_status"] or "pending", ("PENDIENTE", "warning"))
    styles = get_corporate_styles()

    story = []
    story.extend(
        build_title_banner(
            "Talento Humano y Nómina",
            "Acta de Aprobación y Firma Electrónica de Nómina",
            f"Corte de liquidación comprendido entre el {fmt_date_es(period['period_start'])} y el {fmt_date_es(period['period_end'])}",
            badge_text=badge_text,
            badge_tone=badge_tone,
        )
    )
    story.append(Spacer(1, 8))
    story.append(
        build_metadata_grid(
            [
                ("Período liquidado", f"{period['period_start']} a {period['period_end']}"),
                ("Fecha programada de pago", period["payment_date"] or "Por definir"),
                ("Estado operativo", status_labels.get(period["status"], period["status"] or "—")),
                ("Sello maestro SHA-256", (period["approval_signature"] or "Sin firma en firme")[:18]),
            ],
            cols=4,
        )
    )
    story.append(Spacer(1, 10))
    story.append(
        build_kpi_row(
            [
                {"label": "Colaboradores", "value": str(totals["count_items"]), "note": "Registros incluidos en planilla", "tone": "primary"},
                {"label": "Total devengado", "value": fmt_cop(totals["gross"]), "note": "Ingresos brutos del período", "tone": "accent"},
                {"label": "Total deducciones", "value": fmt_cop(totals["deductions"]), "note": "Descuentos de ley y nómina", "tone": "warning"},
                {"label": "Neto a pagar", "value": fmt_cop(totals["net"]), "note": "Dispersión neta autorizada", "tone": "primary"},
            ]
        )
    )

    total_ssc = float(ssc["eps"] or 0) + float(ssc["pension"] or 0) + float(ssc["arl"] or 0) + float(ssc["caja"] or 0)
    story.append(Paragraph("1. Consolidado de Aportes de Seguridad Social y Parafiscales", styles["Section"]))
    story.append(
        build_corporate_table(
            ["EPS (Salud)", "Fondo de Pensión", "ARL (Riesgos)", "Caja de Compensación", "Total Aportes"],
            [[fmt_cop(ssc["eps"]), fmt_cop(ssc["pension"]), fmt_cop(ssc["arl"]), fmt_cop(ssc["caja"]), fmt_cop(total_ssc)]],
            col_widths=[108, 108, 108, 110, 110],
            right_cols=(0, 1, 2, 3, 4),
        )
    )

    story.append(Paragraph("2. Registro Criptográfico de Revisiones y Firmas", styles["Section"]))
    approval_rows = []
    reviewer_name = "Pendiente de revisión"
    approver_name = "Pendiente de aprobación"
    approver_hash = ""
    for ap in approvals:
        if ap["approval_stage"] == "rrhh_review" and ap["status"] == "approved":
            reviewer_name = ap["approver_name"] or reviewer_name
        if ap["approval_stage"] == "gerencia_approval" and ap["status"] == "approved":
            approver_name = ap["approver_name"] or approver_name
            approver_hash = (ap["signature_hash"] or "")[:16]
        pill = build_status_pill(
            "Aprobado" if ap["status"] == "approved" else "Rechazado",
            tone="success" if ap["status"] == "approved" else "danger",
            width=60,
        )
        approval_rows.append(
            [
                stage_labels.get(ap["approval_stage"], ap["approval_stage"]),
                pill,
                Paragraph(html.escape(ap["approver_name"] or "—"), styles["CellBold"]),
                (ap["created_at"] or "")[:19].replace("T", " "),
                (ap["signature_hash"] or "")[:12].upper(),
                Paragraph(html.escape(ap["notes"] or "—"), styles["Cell"]),
            ]
        )
    if not approval_rows:
        approval_rows.append(["—", "Sin firmas", "—", "—", "—", "Planilla pendiente de flujo de revisión y firma electrónica."])

    story.append(
        build_corporate_table(
            ["Etapa", "Estado", "Responsable", "Fecha y Hora (UTC)", "Hash SHA-256", "Observaciones"],
            approval_rows,
            col_widths=[94, 68, 106, 86, 82, 108],
            center_cols=(1, 3, 4),
        )
    )

    story.append(
        build_signature_row(
            [
                {
                    "name": reviewer_name,
                    "role": "Revisión y Validación · Recursos Humanos",
                    "detail": "Verificación de novedades, soportes y volantes",
                },
                {
                    "name": approver_name,
                    "role": "Aprobación y Firma · Gerencia General",
                    "detail": f"Firma electrónica SHA-256: {approver_hash}" if approver_hash else "Autorización ejecutiva de dispersión",
                },
            ]
        )
    )

    act_year = (period["period_start"] or str(date.today().year))[:4]
    act_code = f"JDC-NOM-ACT-{act_year}-{period['id']:04d}"
    buffer = render_corporate_pdf(
        story,
        doc_code=act_code,
        doc_category="ACTA DE NÓMINA",
        title=f"{act_code} · Acta de Nómina {period['period_start']} a {period['period_end']}",
        issued_by=g.user["full_name"] if g.get("user") else None,
    )
    return send_file(buffer, mimetype="application/pdf", as_attachment=True, download_name=f"{act_code}_Nomina_{period['period_start']}_{period['period_end']}.pdf")


@bp.post("/nomina/<int:period_id>/cerrar")
@login_required
@roles_required("admin", "gerencia", "rrhh")
@permission_required("payroll.close")
def payroll_close(period_id):
    with transaction():
        before = fetch_one("SELECT status, approval_status FROM payroll_periods WHERE id=%s", (period_id,))
        if before is None:
            return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
        if before["approval_status"] != "approved":
            audit_event("close", "payroll", "payroll_periods", period_id, result="rejected", reason="Planilla sin aprobación firmada de Gerencia")
            flash("No se puede cerrar el período: requiere aprobación y firma previa de Gerencia.", "danger")
            return redirect(url_for("hr.payroll_detail", period_id=period_id))
        execute("UPDATE payroll_periods SET status='closed' WHERE id = %s AND status='calculated'", (period_id,))
        after = fetch_one("SELECT status, approval_status FROM payroll_periods WHERE id=%s", (period_id,))
        if before and after and before["status"] != after["status"]:
            audit_event("close", "payroll", "payroll_periods", period_id, before=dict(before), after=dict(after))
    flash("Periodo de nómina cerrado.", "success")
    return redirect(url_for("hr.payroll_detail", period_id=period_id))


@bp.post("/nomina/<int:period_id>/eliminar")
@login_required
@roles_required("admin", "gerencia")
def payroll_delete(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    documents = fetch_all("SELECT stored_name FROM payroll_documents WHERE payroll_period_id=%s", (period_id,))
    folder = Path(current_app.instance_path) / "payroll_documents"
    for document in documents:
        try:
            (folder / document["stored_name"]).unlink(missing_ok=True)
        except OSError:
            pass
    with transaction():
        execute("DELETE FROM payroll_documents WHERE payroll_period_id=%s", (period_id,))
        execute("DELETE FROM payroll_items WHERE payroll_period_id=%s", (period_id,))
        execute("DELETE FROM social_security_contributions WHERE period_start=%s AND period_end=%s", (period["period_start"], period["period_end"]))
        execute("DELETE FROM payroll_periods WHERE id=%s", (period_id,))
        audit_event("delete", "payroll", "payroll_periods", period_id, before={"period_start": period["period_start"], "period_end": period["period_end"]})
    flash("Periodo de nómina y sus soportes eliminados.", "success")
    return redirect(url_for("hr.payroll_list"))


@bp.get("/nomina/<int:period_id>/planilla.csv")
@login_required
@access_required(roles=PAYROLL_VIEW_ROLES, permissions=("payroll.calculate", "payroll.review", "payroll.approve", "payroll.close"))
def payroll_social_security_csv(period_id):
    period = fetch_one("SELECT * FROM payroll_periods WHERE id=%s", (period_id,))
    if period is None:
        return render_template("error.html", code=404, message="Periodo de nómina no encontrado."), 404
    rows = fetch_all(
        """
        SELECT e.identification_number, e.first_name || ' ' || e.last_name AS employee_name,
               COALESCE(eps_ref.name, e.eps, '') AS eps_name,
               COALESCE(pension_ref.name, e.pension_fund, '') AS pension_name,
               COALESCE(arl_ref.name, e.arl, '') AS arl_name,
               ssc.eps_amount, ssc.pension_amount,
               ssc.arl_amount, ssc.caja_amount, ssc.status
        FROM social_security_contributions ssc
        JOIN employees e ON e.id=ssc.employee_id
        LEFT JOIN reference_items eps_ref ON eps_ref.id=e.eps_reference_id
        LEFT JOIN reference_items pension_ref ON pension_ref.id=e.pension_fund_reference_id
        LEFT JOIN reference_items arl_ref ON arl_ref.id=e.arl_reference_id
        WHERE ssc.period_start=%s AND ssc.period_end=%s
        ORDER BY employee_name
        """,
        (period["period_start"], period["period_end"]),
    )
    output = StringIO()
    output.write("\ufeff")
    writer = csv.writer(output)
    writer.writerow([
        "Identificación", "Empleado", "EPS", "Fondo pensión", "ARL",
        "Aporte EPS", "Aporte pensión", "Aporte ARL", "Caja", "Estado",
    ])
    for row in rows:
        writer.writerow([
            _csv_safe(row["identification_number"]), _csv_safe(row["employee_name"]), _csv_safe(row["eps_name"] or ""),
            _csv_safe(row["pension_name"] or ""), _csv_safe(row["arl_name"] or ""), _csv_safe(row["eps_amount"]),
            _csv_safe(row["pension_amount"]), _csv_safe(row["arl_amount"]), _csv_safe(row["caja_amount"]), _csv_safe(row["status"]),
        ])
    filename = f"planilla-seguridad-social-{period['period_start']}-{period['period_end']}.csv"
    return Response(
        output.getvalue(), mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={filename}"},
    )


def _supervisor_only_employee_id():
    roles = {row["name"] for row in g.get("user_roles", [])}
    if "supervisor_operaciones" in roles and not (roles & {"admin", "gerencia", "rrhh", "coordinador_operativo"}):
        sup = fetch_one("SELECT id FROM employees WHERE identification_number=%s AND deleted_at IS NULL", (g.user["username"],))
        return sup["id"] if sup else -1
    return None


@bp.get("/evaluaciones-9box")
@login_required
@roles_required("admin", "gerencia", "rrhh", "coordinador_operativo", "supervisor_operaciones")
def evaluation_list():
    sup_id = _supervisor_only_employee_id()
    where_clause = ""
    args = ()
    if sup_id is not None:
        where_clause = """
        WHERE EXISTS (
            SELECT 1 FROM crew_members cm
            JOIN crews c ON c.id = cm.crew_id
            WHERE cm.employee_id = pe.employee_id
              AND c.supervisor_employee_id = %s
              AND c.deleted_at IS NULL
        )
        """
        args = (sup_id,)
    evaluations = fetch_all(
        """
        SELECT pe.*, e.first_name || ' ' || e.last_name AS employee_name,
               u.full_name AS evaluator_name
        FROM performance_evaluations pe
        JOIN employees e ON e.id = pe.employee_id
        LEFT JOIN users u ON u.id = pe.evaluator_user_id
        """ + where_clause + """
        ORDER BY pe.evaluation_date DESC, employee_name
        """,
        args,
    )
    history = {}
    for evaluation in evaluations:
        history.setdefault(evaluation["employee_id"], []).append(evaluation)
    return render_template("hr/evaluations.html", evaluations=evaluations, history=history, labels=NINE_BOX_LABELS)


@bp.route("/evaluaciones-9box/nueva", methods=("GET", "POST"))
@login_required
@roles_required("admin", "gerencia", "rrhh", "coordinador_operativo", "supervisor_operaciones")
def evaluation_create():
    sup_id = _supervisor_only_employee_id()
    if sup_id is not None:
        employees = fetch_all(
            """
            SELECT DISTINCT e.id, e.first_name || ' ' || e.last_name AS name, e.position
            FROM employees e
            JOIN crew_members cm ON cm.employee_id = e.id
            JOIN crews c ON c.id = cm.crew_id
            WHERE e.status='active' AND e.deleted_at IS NULL
              AND c.supervisor_employee_id = %s AND c.deleted_at IS NULL
            ORDER BY name
            """,
            (sup_id,),
        )
    else:
        employees = fetch_all(
            "SELECT id, first_name || ' ' || last_name AS name, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY name"
        )
    allowed_ids = {str(emp["id"]) for emp in employees}
    if request.method == "POST":
        target_emp_id = str(request.form.get("employee_id") or "").strip()
        if sup_id is not None and target_emp_id not in allowed_ids:
            abort(403)
        answers = [int(request.form.get(f"question_{i}", 0)) for i in range(1, 11)]
        performance = round(sum(answers[:5]) / 5) if all(1 <= value <= 3 for value in answers) else 0
        potential = round(sum(answers[5:]) / 5) if all(1 <= value <= 3 for value in answers) else 0
        if performance not in (1, 2, 3) or potential not in (1, 2, 3):
            flash("El desempeño y el potencial deben estar entre 1 y 3.", "danger")
        else:
            cell = NINE_BOX_LABELS[(performance, potential)]
            created = execute(
                """
                INSERT INTO performance_evaluations
                (employee_id, evaluation_date, evaluator_user_id, performance_score, potential_score,
                 nine_box_cell, strengths, development_plan)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                RETURNING id
                """,
                (
                    request.form.get("employee_id"), request.form.get("evaluation_date") or date.today().isoformat(),
                    g.user["id"], performance, potential, cell,
                    request.form.get("strengths", "").strip() or None,
                    request.form.get("development_plan", "").strip() or None,
                ),
            )
            for number, score in enumerate(answers, 1):
                execute("INSERT INTO performance_evaluation_answers (evaluation_id, question_number, answer_score) VALUES (%s, %s, %s)", (created.lastrowid, number, score))
            audit_event("create", "hr", "performance_evaluations", created.lastrowid, after={"employee_id": request.form.get("employee_id"), "performance_score": performance, "potential_score": potential, "nine_box_cell": cell})
            flash("Evaluación 9-Box registrada.", "success")
            return redirect(url_for("hr.evaluation_list"))
    return render_template("hr/evaluation_form.html", employees=employees, evaluation_questions=EVALUATION_QUESTIONS)


# ── CONSOLIDADOR DE NOVEDADES POR CORTE ───────────────────────────────────────

CUTOFF_NOVELTY_TYPES = {
    "inasistencia": "Inasistencia",
    "horas_extra": "Horas extra",
    "vacaciones": "Vacaciones",
    "incapacidad": "Incapacidad médica",
    "suspension": "Suspensión disciplinaria",
    "reintegro": "Reintegro / Alta laboral",
    "reembolso_dias": "Reembolso de días laborados",
    "renuncia": "Renuncias/Retiros",
    "ingreso": "Ingreso de personal",
    "licencia_permiso": "Licencia / Permiso",
    "otro": "Otra novedad",
}

REQUIRED_STATUS_SUPPORT_LABELS = {
    "vacaciones": "la autorización o carta de vacaciones firmada (formato JDC-GH-VAC-001)",
    "incapacidad": "el certificado de incapacidad médica expedido por EPS o ARL",
    "suspension": "la notificación de suspensión o acta de descargos firmada (formato JDC-GH-SUS-001)",
    "renuncia": "la carta de renuncia o constancia de retiro firmada (formato JDC-GH-RET-001)",
}

CUTOFF_NOVELTY_STATUSES = {
    "pending": "Pendiente",
    "approved": "Aprobada",
    "applied": "Aplicada en nómina",
    "rejected": "Rechazada",
}

CUTOFF_VIEW_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa", "contabilidad", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
CUTOFF_CREATE_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa", "coordinador_operativo", "supervisor_operaciones", "sst", "supervisor_sst")
CUTOFF_APPROVE_ROLES = ("admin", "gerencia", "rrhh", "sst", "supervisor_sst", "coordinador_operativo")
CUTOFF_SUPPORT_UPLOAD_ROLES = ("admin", "gerencia", "asistente_administrativa", "rrhh", "coordinador_operativo", "sst", "supervisor_sst")


def _default_cutoff_dates():
    import calendar
    today = date.today()
    if today.day <= 15:
        return today.replace(day=1).isoformat(), today.replace(day=15).isoformat()
    last_day = calendar.monthrange(today.year, today.month)[1]
    return today.replace(day=16).isoformat(), today.replace(day=last_day).isoformat()


def _resolve_cutoff_window(args):
    period_id_raw = (args.get("period_id") or "").strip()
    selected_period = None
    if period_id_raw.isdigit():
        selected_period = fetch_one("SELECT * FROM payroll_periods WHERE id = %s", (int(period_id_raw),))
    if selected_period:
        return selected_period["period_start"], selected_period["period_end"], selected_period
    default_start, default_end = _default_cutoff_dates()
    start_date = (args.get("start_date") or "").strip() or default_start
    end_date = (args.get("end_date") or "").strip() or default_end
    if end_date < start_date:
        start_date, end_date = end_date, start_date
    return start_date, end_date, None


def _collect_cutoff_consolidation(start_date, end_date, period_id=None, novelty_type_filter="", project_id_filter=""):
    items = []
    project_filter_int = int(project_id_filter) if str(project_id_filter or "").strip().isdigit() else None

    # Mapa rápido de proyecto/cuadrilla actual por empleado para enriquecer todas las fuentes
    emp_projects = {}
    for row in fetch_all(
        """
        SELECT cm.employee_id, p.id AS project_id, p.code AS project_code, c.name AS crew_name
        FROM crew_members cm
        JOIN crews c ON c.id = cm.crew_id AND c.deleted_at IS NULL
        LEFT JOIN projects p ON p.id = c.project_id AND p.deleted_at IS NULL
        WHERE cm.employee_id IS NOT NULL
        """
    ):
        emp_projects[row["employee_id"]] = {
            "project_id": row["project_id"],
            "project_code": row["project_code"] or "",
            "crew_name": row["crew_name"] or "",
        }

    # 1. Automáticas desde Asistencia (inasistencias, llegadas tarde, incapacidades, permisos)
    att_rows = fetch_all(
        """
        SELECT ar.id, ar.employee_id, ar.project_id, ar.attendance_date, ar.status, ar.check_in_time, ar.notes,
               ar.validation_status, ar.support_document_name, ar.support_stored_name,
               e.identification_number, e.first_name || ' ' || e.last_name AS employee_name, e.position,
               p.code AS project_code
        FROM attendance_records ar
        JOIN employees e ON e.id = ar.employee_id AND e.deleted_at IS NULL
        LEFT JOIN projects p ON p.id = ar.project_id
        WHERE ar.attendance_date >= %s AND ar.attendance_date <= %s
          AND ar.status IN ('absent', 'justified', 'late', 'incapacity', 'permission')
        ORDER BY ar.attendance_date DESC
        """,
        (start_date, end_date),
    )
    att_map = {
        "absent": ("inasistencia", "Inasistencia injustificada"),
        "justified": ("inasistencia", "Inasistencia justificada"),
        "late": ("otro", "Llegada tarde"),
        "incapacity": ("incapacidad", "Incapacidad médica"),
        "permission": ("licencia_permiso", "Permiso / licencia"),
    }
    for r in att_rows:
        proj_info = emp_projects.get(r["employee_id"], {})
        eff_proj_id = r["project_id"] or proj_info.get("project_id")
        if project_filter_int and eff_proj_id != project_filter_int:
            continue
        ntype, default_note = att_map[r["status"]]
        note_txt = r["notes"] or default_note
        if r["status"] == "late" and r["check_in_time"]:
            note_txt = f"Llegada tarde ({r['check_in_time']})" + (f" · {r['notes']}" if r["notes"] else "")
        v_stat = r["validation_status"] if "validation_status" in r.keys() and r["validation_status"] else "validated"
        mapped_status = "pending" if v_stat == "pending" else ("rejected" if v_stat == "rejected" else "approved")
        items.append({
            "id": r["id"],
            "source": "Asistencia",
            "source_code": "attendance",
            "sub_kind": "late" if r["status"] == "late" else ntype,
            "is_manual": False,
            "is_attendance": True,
            "raw_att_status": r["status"],
            "employee_id": r["employee_id"],
            "identification_number": r["identification_number"],
            "employee_name": r["employee_name"],
            "position": r["position"] or "",
            "project_code": r["project_code"] or proj_info.get("project_code", ""),
            "crew_name": proj_info.get("crew_name", ""),
            "novelty_type": ntype,
            "start_date": r["attendance_date"],
            "end_date": r["attendance_date"],
            "quantity": 1.0,
            "unit": "registro" if r["status"] == "late" else "días",
            "amount": 0.0,
            "status": mapped_status,
            "support_document_name": r["support_document_name"] if "support_document_name" in r.keys() else None,
            "support_stored_name": r["support_stored_name"] if "support_stored_name" in r.keys() else None,
            "notes": note_txt,
        })

    # 2. Automáticas desde Panel de Novedades / SST (sst_incidents ligados a colaborador)
    sst_rows = fetch_all(
        """
        SELECT si.id, si.employee_id, si.project_id, si.report_type, si.incident_type, si.severity,
               si.occurred_at, si.description, si.status,
               e.identification_number, e.first_name || ' ' || e.last_name AS employee_name, e.position,
               p.code AS project_code
        FROM sst_incidents si
        JOIN employees e ON e.id = si.employee_id AND e.deleted_at IS NULL
        LEFT JOIN projects p ON p.id = si.project_id
        WHERE SUBSTR(si.occurred_at, 1, 10) >= %s AND SUBSTR(si.occurred_at, 1, 10) <= %s
        ORDER BY si.occurred_at DESC
        """,
        (start_date, end_date),
    )
    for s in sst_rows:
        proj_info = emp_projects.get(s["employee_id"], {})
        eff_proj_id = s["project_id"] or proj_info.get("project_id")
        if project_filter_int and eff_proj_id != project_filter_int:
            continue
        mapped_type = "incapacidad" if s["incident_type"] in {"accident", "illness"} else "otro"
        items.append({
            "id": None,
            "source": "Panel Novedades / SST",
            "source_code": "sst",
            "sub_kind": "sst",
            "is_manual": False,
            "employee_id": s["employee_id"],
            "identification_number": s["identification_number"],
            "employee_name": s["employee_name"],
            "position": s["position"] or "",
            "project_code": s["project_code"] or proj_info.get("project_code", ""),
            "crew_name": proj_info.get("crew_name", ""),
            "novelty_type": mapped_type,
            "start_date": (s["occurred_at"] or "")[:10],
            "end_date": (s["occurred_at"] or "")[:10],
            "quantity": 1.0,
            "unit": "evento",
            "amount": 0.0,
            "status": "approved" if s["status"] == "closed" else "pending",
            "notes": f"[#{s['id']}] {s['description'] or ''}",
        })

    # 3. Automáticas desde RRHH (Ingresos y Renuncias/Retiros en el rango)
    hires = fetch_all(
        """
        SELECT id, identification_number, first_name || ' ' || last_name AS employee_name, position, hire_date
        FROM employees
        WHERE deleted_at IS NULL AND hire_date >= %s AND hire_date <= %s
        ORDER BY hire_date DESC
        """,
        (start_date, end_date),
    )
    for h in hires:
        proj_info = emp_projects.get(h["id"], {})
        if project_filter_int and proj_info.get("project_id") != project_filter_int:
            continue
        items.append({
            "id": None,
            "source": "RRHH (Empleados)",
            "source_code": "hr",
            "sub_kind": "ingreso",
            "is_manual": False,
            "employee_id": h["id"],
            "identification_number": h["identification_number"],
            "employee_name": h["employee_name"],
            "position": h["position"] or "",
            "project_code": proj_info.get("project_code", ""),
            "crew_name": proj_info.get("crew_name", ""),
            "novelty_type": "ingreso",
            "start_date": h["hire_date"],
            "end_date": h["hire_date"],
            "quantity": 1.0,
            "unit": "registro",
            "amount": 0.0,
            "status": "approved",
            "notes": "Ingreso registrado en ficha de empleado",
        })

    exits = fetch_all(
        """
        SELECT id, identification_number, first_name || ' ' || last_name AS employee_name, position, contract_end_date
        FROM employees
        WHERE deleted_at IS NULL AND status = 'inactive'
          AND contract_end_date >= %s AND contract_end_date <= %s
        ORDER BY contract_end_date DESC
        """,
        (start_date, end_date),
    )
    for ex in exits:
        proj_info = emp_projects.get(ex["id"], {})
        if project_filter_int and proj_info.get("project_id") != project_filter_int:
            continue
        items.append({
            "id": None,
            "source": "RRHH (Empleados)",
            "source_code": "hr",
            "sub_kind": "renuncia",
            "is_manual": False,
            "employee_id": ex["id"],
            "identification_number": ex["identification_number"],
            "employee_name": ex["employee_name"],
            "position": ex["position"] or "",
            "project_code": proj_info.get("project_code", ""),
            "crew_name": proj_info.get("crew_name", ""),
            "novelty_type": "renuncia",
            "start_date": ex["contract_end_date"],
            "end_date": ex["contract_end_date"],
            "quantity": 1.0,
            "unit": "registro",
            "amount": 0.0,
            "status": "approved",
            "notes": "Retiro / fin de contrato en ficha de empleado",
        })

    # 4. Automáticas desde Nómina (horas extra y otros devengos/reembolsos liquidados en el corte)
    pay_rows = fetch_all(
        """
        SELECT pi.id, pi.employee_id, pi.overtime_amount, pi.other_earnings_amount,
               pp.id AS period_id, pp.period_start, pp.period_end, pp.status AS period_status,
               e.identification_number, e.first_name || ' ' || e.last_name AS employee_name, e.position
        FROM payroll_items pi
        JOIN payroll_periods pp ON pp.id = pi.payroll_period_id
        JOIN employees e ON e.id = pi.employee_id AND e.deleted_at IS NULL
        WHERE pp.period_start <= %s AND pp.period_end >= %s
          AND (COALESCE(pi.overtime_amount, 0) > 0 OR COALESCE(pi.other_earnings_amount, 0) > 0)
        """,
        (end_date, start_date),
    )
    for pr in pay_rows:
        proj_info = emp_projects.get(pr["employee_id"], {})
        if project_filter_int and proj_info.get("project_id") != project_filter_int:
            continue
        if float(pr["overtime_amount"] or 0) > 0:
            items.append({
                "id": None,
                "source": f"Nómina (Corte #{pr['period_id']})",
                "source_code": "payroll",
                "sub_kind": "horas_extra",
                "is_manual": False,
                "employee_id": pr["employee_id"],
                "identification_number": pr["identification_number"],
                "employee_name": pr["employee_name"],
                "position": pr["position"] or "",
                "project_code": proj_info.get("project_code", ""),
                "crew_name": proj_info.get("crew_name", ""),
                "novelty_type": "horas_extra",
                "start_date": pr["period_start"],
                "end_date": pr["period_end"],
                "quantity": 1.0,
                "unit": "liquidación",
                "amount": float(pr["overtime_amount"]),
                "status": "applied",
                "notes": f"Horas extra causadas en planilla {pr['period_start']} → {pr['period_end']}",
            })
        if float(pr["other_earnings_amount"] or 0) > 0:
            items.append({
                "id": None,
                "source": f"Nómina (Corte #{pr['period_id']})",
                "source_code": "payroll",
                "sub_kind": "reembolso_dias",
                "is_manual": False,
                "employee_id": pr["employee_id"],
                "identification_number": pr["identification_number"],
                "employee_name": pr["employee_name"],
                "position": pr["position"] or "",
                "project_code": proj_info.get("project_code", ""),
                "crew_name": proj_info.get("crew_name", ""),
                "novelty_type": "reembolso_dias",
                "start_date": pr["period_start"],
                "end_date": pr["period_end"],
                "quantity": 1.0,
                "unit": "liquidación",
                "amount": float(pr["other_earnings_amount"]),
                "status": "applied",
                "notes": f"Otros devengos / reembolsos en planilla {pr['period_start']} → {pr['period_end']}",
            })

    # 5. Novedades manuales del corte (hr_cutoff_novelties)
    man_sql = """
        SELECT cn.*, e.identification_number,
               e.first_name || ' ' || e.last_name AS employee_name, e.position,
               p.code AS project_code,
               u.full_name AS created_by_name
        FROM hr_cutoff_novelties cn
        JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
        LEFT JOIN projects p ON p.id = cn.project_id
        LEFT JOIN users u ON u.id = cn.created_by_user_id
    """
    if period_id is not None:
        man_sql += " WHERE ((cn.start_date >= %s AND cn.start_date <= %s) OR cn.payroll_period_id = %s)"
        man_args = [start_date, end_date, period_id]
    else:
        man_sql += " WHERE (cn.start_date >= %s AND cn.start_date <= %s)"
        man_args = [start_date, end_date]
    man_rows = fetch_all(man_sql + " ORDER BY cn.start_date DESC, cn.id DESC", man_args)
    for m in man_rows:
        proj_info = emp_projects.get(m["employee_id"], {})
        eff_proj_id = m["project_id"] or proj_info.get("project_id")
        if project_filter_int and eff_proj_id != project_filter_int:
            continue
        items.append({
            "id": m["id"],
            "source": f"Manual ({m['created_by_name'] or 'Usuario'})",
            "source_code": "manual",
            "sub_kind": m["novelty_type"],
            "is_manual": True,
            "employee_id": m["employee_id"],
            "identification_number": m["identification_number"],
            "employee_name": m["employee_name"],
            "position": m["position"] or "",
            "project_code": m["project_code"] or proj_info.get("project_code", ""),
            "crew_name": proj_info.get("crew_name", ""),
            "novelty_type": m["novelty_type"],
            "start_date": m["start_date"],
            "end_date": m["end_date"] or m["start_date"],
            "quantity": float(m["quantity"] or 0),
            "unit": m["unit"] or "días",
            "amount": float(m["amount"] or 0),
            "status": m["status"],
            "support_document_name": m["support_document_name"] if "support_document_name" in m.keys() else None,
            "support_stored_name": m["support_stored_name"] if "support_stored_name" in m.keys() else None,
            "notes": m["notes"] or "",
        })

    if novelty_type_filter in CUTOFF_NOVELTY_TYPES:
        items = [it for it in items if it["novelty_type"] == novelty_type_filter]

    items.sort(key=lambda x: (x["start_date"] or "", 1 if x["is_manual"] else 0), reverse=True)

    # Consolidación por colaborador (excluye rechazadas en totales)
    by_emp = {}
    kpi_counts = {k: 0 for k in CUTOFF_NOVELTY_TYPES}
    kpi_totals = {"horas_extra": 0.0, "reembolso_amount": 0.0, "total_amount": 0.0, "tardes": 0, "sst_events": 0}
    source_counts = {"attendance": 0, "hr": 0, "sst": 0, "payroll": 0, "manual": 0}

    for it in items:
        if it["status"] == "rejected":
            continue
        sc = it.get("source_code", "manual")
        source_counts[sc] = source_counts.get(sc, 0) + 1
        ntype = it["novelty_type"]
        kpi_counts[ntype] = kpi_counts.get(ntype, 0) + 1
        kpi_totals["total_amount"] += it["amount"]
        if it.get("sub_kind") == "late":
            kpi_totals["tardes"] += 1
        if sc == "sst":
            kpi_totals["sst_events"] += 1
        if ntype == "horas_extra" and it["unit"] == "horas":
            kpi_totals["horas_extra"] += it["quantity"]
        if ntype == "reembolso_dias":
            kpi_totals["reembolso_amount"] += it["amount"]

        emp_entry = by_emp.setdefault(it["employee_id"], {
            "employee_id": it["employee_id"],
            "identification_number": it["identification_number"],
            "employee_name": it["employee_name"],
            "position": it["position"],
            "project_code": it.get("project_code", ""),
            "crew_name": it.get("crew_name", ""),
            "inasistencias": 0.0,
            "tardes": 0,
            "horas_extra": 0.0,
            "vacaciones": 0.0,
            "incapacidades": 0.0,
            "suspensiones": 0.0,
            "reembolso_dias": 0.0,
            "licencias": 0.0,
            "sst_events": 0,
            "ingreso": False,
            "renuncia": False,
            "reintegro": False,
            "total_amount": 0.0,
            "count": 0,
        })
        emp_entry["count"] += 1
        emp_entry["total_amount"] += it["amount"]
        if it.get("sub_kind") == "late":
            emp_entry["tardes"] += 1
        if sc == "sst":
            emp_entry["sst_events"] += 1
        if ntype == "inasistencia":
            emp_entry["inasistencias"] += it["quantity"]
        elif ntype == "horas_extra" and it["unit"] == "horas":
            emp_entry["horas_extra"] += it["quantity"]
        elif ntype == "vacaciones":
            emp_entry["vacaciones"] += it["quantity"]
        elif ntype == "incapacidad":
            emp_entry["incapacidades"] += it["quantity"]
        elif ntype == "suspension":
            emp_entry["suspensiones"] += it["quantity"]
        elif ntype == "reembolso_dias" and it["unit"] == "días":
            emp_entry["reembolso_dias"] += it["quantity"]
        elif ntype == "licencia_permiso":
            emp_entry["licencias"] += it["quantity"]
        elif ntype == "ingreso":
            emp_entry["ingreso"] = True
        elif ntype == "renuncia":
            emp_entry["renuncia"] = True
        elif ntype == "reintegro":
            emp_entry["reintegro"] = True

    kpi_totals["sources"] = source_counts
    employee_summary = sorted(by_emp.values(), key=lambda r: r["employee_name"])
    return items, employee_summary, kpi_counts, kpi_totals


OVERTIME_MULTIPLIERS = {
    "diurna": ("Extra diurna (+25%)", 1.25),
    "nocturna": ("Extra nocturna (+75%)", 1.75),
    "dom_diurna": ("Extra dom./fest. diurna (+100%)", 2.00),
    "dom_nocturna": ("Extra dom./fest. nocturna (+150%)", 2.50),
}


def _monthly_hours_divisor(ref_date_iso: str) -> int:
    """Divisor mensual de horas según Ley 2101 de 2021 (Colombia)."""
    d = (ref_date_iso or "").strip()[:10]
    if d >= "2026-07-15":
        return 210  # 42 h/sem
    if d >= "2025-07-15":
        return 220  # 44 h/sem
    return 230  # 46 h/sem


def _suggest_overtime_amount(base_salary: float, qty: float, ref_date_iso: str, kind: str = "diurna") -> float:
    if base_salary <= 0 or qty <= 0:
        return 0.0
    divisor = _monthly_hours_divisor(ref_date_iso)
    mult = OVERTIME_MULTIPLIERS.get(kind, OVERTIME_MULTIPLIERS["diurna"])[1]
    return float(round((base_salary / divisor) * mult * qty))


def _sync_expired_vacations():
    """Sincroniza automáticamente estatus de colaboradores según vigencia de vacaciones, suspensiones e incapacidades aprobadas."""
    today_iso = date.today().isoformat()
    # 1. Activar novedades aprobadas cuya fecha de inicio ya llegó (si aún siguen vigentes)
    for emp_status, nov_type, action_code in (
        ("vacation", "vacaciones", "vacation_auto_start"),
        ("suspended", "suspension", "suspension_auto_start"),
        ("incapacitated", "incapacidad", "incapacity_auto_start"),
    ):
        starting = fetch_all(
            """
            SELECT e.id, e.status AS cur_status,
                   MAX(cn.start_date) AS start_date,
                   MAX(COALESCE(cn.end_date, cn.start_date)) AS end_date
            FROM employees e
            JOIN hr_cutoff_novelties cn
              ON cn.employee_id = e.id AND cn.novelty_type = %s AND cn.status IN ('approved', 'applied')
            WHERE e.status = 'active' AND e.deleted_at IS NULL
              AND cn.start_date <= %s AND COALESCE(cn.end_date, cn.start_date) >= %s
            GROUP BY e.id, e.status
            """,
            (nov_type, today_iso, today_iso),
        )
        for row in starting:
            execute("UPDATE employees SET status = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (emp_status, row["id"]))
            audit_event(
                action_code,
                "hr",
                "employees",
                row["id"],
                before={"status": row["cur_status"]},
                after={"status": emp_status, "start_date": row["start_date"], "end_date": row["end_date"]},
            )

    # 2. Reintegrar automáticamente a 'active' al vencer vacaciones, suspensiones o incapacidades aprobadas
    for emp_status, nov_type, action_code in (
        ("vacation", "vacaciones", "vacation_auto_return"),
        ("suspended", "suspension", "suspension_auto_return"),
        ("incapacitated", "incapacidad", "incapacity_auto_return"),
    ):
        expired = fetch_all(
            """
            SELECT e.id, e.first_name || ' ' || e.last_name AS name,
                   MAX(COALESCE(cn.end_date, cn.start_date)) AS last_end
            FROM employees e
            JOIN hr_cutoff_novelties cn
              ON cn.employee_id = e.id AND cn.novelty_type = %s AND cn.status IN ('approved', 'applied')
            WHERE e.status = %s AND e.deleted_at IS NULL
            GROUP BY e.id, e.first_name, e.last_name
            HAVING MAX(COALESCE(cn.end_date, cn.start_date)) < %s
            """,
            (nov_type, emp_status, today_iso),
        )
        for row in expired:
            execute("UPDATE employees SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (row["id"],))
            audit_event(
                action_code,
                "hr",
                "employees",
                row["id"],
                before={"status": emp_status},
                after={"status": "active", "period_ended": row["last_end"]},
            )


@bp.get("/novedades-corte")
@login_required
@access_required(
    roles=CUTOFF_VIEW_ROLES,
    permissions=("hr.validate_resignations", "hr.validate_vacations", "hr.validate_suspensions", "sst.validate_incapacities"),
    functions=("hr.consolidado_corte",),
)
def cutoff_novelties():
    _sync_expired_vacations()
    start_date, end_date, selected_period = _resolve_cutoff_window(request.args)
    novelty_type_filter = (request.args.get("novelty_type") or "").strip()
    project_id_filter = (request.args.get("project_id") or "").strip()

    items, employee_summary, kpi_counts, kpi_totals = _collect_cutoff_consolidation(
        start_date,
        end_date,
        period_id=selected_period["id"] if selected_period else None,
        novelty_type_filter=novelty_type_filter,
        project_id_filter=project_id_filter,
    )
    periods = fetch_all("SELECT id, period_start, period_end, status FROM payroll_periods ORDER BY period_start DESC LIMIT 24")
    employees = fetch_all("SELECT id, identification_number, first_name || ' ' || last_name AS name, position, base_salary FROM employees WHERE deleted_at IS NULL ORDER BY name")
    projects = fetch_all("SELECT id, code, name FROM projects WHERE deleted_at IS NULL ORDER BY code")
    pending_resignations = fetch_all(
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
    )
    pending_vacations = fetch_all(
        """
        SELECT cn.id, cn.start_date, cn.end_date, cn.quantity, cn.notes,
               cn.requires_replacement, cn.replacement_employee_id,
               cn.support_document_name, cn.support_stored_name,
               e.identification_number, e.first_name || ' ' || e.last_name AS employee_name,
               e.position,
               rep.first_name || ' ' || rep.last_name AS replacement_name
        FROM hr_cutoff_novelties cn
        JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
        LEFT JOIN employees rep ON rep.id = cn.replacement_employee_id
        WHERE cn.novelty_type = 'vacaciones' AND cn.status = 'pending'
        ORDER BY cn.start_date DESC LIMIT 30
        """
    )
    active_vacation_employees = fetch_all(
        """
        SELECT e.id, e.identification_number, e.first_name || ' ' || e.last_name AS name, e.position,
               (SELECT cn.start_date FROM hr_cutoff_novelties cn
                WHERE cn.employee_id = e.id AND cn.novelty_type = 'vacaciones' AND cn.status IN ('approved', 'applied')
                ORDER BY cn.start_date DESC LIMIT 1) AS vac_start,
               (SELECT cn.end_date FROM hr_cutoff_novelties cn
                WHERE cn.employee_id = e.id AND cn.novelty_type = 'vacaciones' AND cn.status IN ('approved', 'applied')
                ORDER BY cn.start_date DESC LIMIT 1) AS vac_end
        FROM employees e
        WHERE e.status = 'vacation' AND e.deleted_at IS NULL
        ORDER BY name
        """
    )

    pending_suspensions = fetch_all(
        """
        SELECT cn.id, cn.novelty_type, cn.start_date, cn.end_date, cn.quantity, cn.notes,
               cn.support_document_name, cn.support_stored_name,
               e.identification_number, e.first_name || ' ' || e.last_name AS employee_name,
               e.position, e.status AS current_emp_status
        FROM hr_cutoff_novelties cn
        JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
        WHERE cn.novelty_type IN ('suspension', 'reintegro') AND cn.status = 'pending'
        ORDER BY cn.start_date DESC LIMIT 30
        """
    )
    pending_incapacities = (
        [dict(r) for r in fetch_all(
            """
            SELECT ar.id, 'attendance' AS origin, ar.attendance_date AS start_date, ar.attendance_date AS end_date,
                   1.0 AS quantity, ar.notes, ar.support_document_name, ar.support_stored_name,
                   e.identification_number, e.first_name || ' ' || e.last_name AS employee_name, e.position
            FROM attendance_records ar
            JOIN employees e ON e.id = ar.employee_id AND e.deleted_at IS NULL
            WHERE ar.status = 'incapacity' AND ar.validation_status = 'pending'
            ORDER BY ar.attendance_date DESC LIMIT 30
            """
        )]
        + [dict(r) for r in fetch_all(
            """
            SELECT cn.id, 'cutoff' AS origin, cn.start_date, cn.end_date, cn.quantity, cn.notes,
                   cn.support_document_name, cn.support_stored_name,
                   e.identification_number, e.first_name || ' ' || e.last_name AS employee_name, e.position
            FROM hr_cutoff_novelties cn
            JOIN employees e ON e.id = cn.employee_id AND e.deleted_at IS NULL
            WHERE cn.novelty_type = 'incapacidad' AND cn.status = 'pending'
            ORDER BY cn.start_date DESC LIMIT 30
            """
        )]
    )

    from .utils import has_permission
    roles = {row["name"] for row in g.get("user_roles", [])}
    return render_template(
        "hr/cutoff_novelties.html",
        start_date=start_date,
        end_date=end_date,
        selected_period=selected_period,
        periods=periods,
        employees=employees,
        projects=projects,
        items=items,
        employee_summary=employee_summary,
        pending_resignations=pending_resignations,
        pending_vacations=pending_vacations,
        pending_suspensions=pending_suspensions,
        pending_incapacities=pending_incapacities,
        active_vacation_employees=active_vacation_employees,
        kpi_counts=kpi_counts,
        kpi_totals=kpi_totals,
        novelty_types=CUTOFF_NOVELTY_TYPES,
        novelty_statuses=CUTOFF_NOVELTY_STATUSES,
        can_create=bool(roles & set(CUTOFF_CREATE_ROLES)),
        can_approve=bool(roles & set(CUTOFF_APPROVE_ROLES)) or has_permission("hr.validate_resignations") or has_permission("hr.validate_vacations") or has_permission("hr.validate_suspensions") or has_permission("sst.validate_incapacities"),
        can_validate_resignation=has_permission("hr.validate_resignations"),
        can_validate_vacation=has_permission("hr.validate_vacations"),
        can_validate_suspension=has_permission("hr.validate_suspensions"),
        can_validate_incapacity=has_permission("sst.validate_incapacities"),
        filters={"novelty_type": novelty_type_filter, "project_id": project_id_filter},
    )


@bp.post("/novedades-corte")
@login_required
@roles_required(*CUTOFF_CREATE_ROLES)
def cutoff_novelty_create():
    import uuid
    from werkzeug.utils import secure_filename

    data = request.form
    employee_id = (data.get("employee_id") or "").strip()
    novelty_type = (data.get("novelty_type") or "").strip()
    start_date = (data.get("start_date") or "").strip() or date.today().isoformat()
    end_date = (data.get("end_date") or "").strip() or start_date
    if end_date < start_date:
        flash("La fecha fin no puede ser anterior a la fecha de inicio.", "danger")
        return redirect(url_for("hr.cutoff_novelties"))
    if not employee_id.isdigit() or novelty_type not in CUTOFF_NOVELTY_TYPES:
        flash("Selecciona un colaborador y un tipo de novedad válidos.", "danger")
        return redirect(url_for("hr.cutoff_novelties"))
    emp_row = fetch_one("SELECT id, status, base_salary FROM employees WHERE id = %s AND deleted_at IS NULL", (int(employee_id),))
    if emp_row is None:
        flash("El colaborador seleccionado no existe.", "danger")
        return redirect(url_for("hr.cutoff_novelties"))
    if emp_row["status"] == "inactive" and novelty_type not in {"reintegro", "ingreso", "reembolso_dias"}:
        flash("Este colaborador está inactivo. Registra primero un reintegro o ingreso antes de cargar otra novedad.", "warning")
        return redirect(url_for("hr.cutoff_novelties"))

    # Evitar duplicados traslapados para ausencias / cambios de estatus
    if novelty_type in {"vacaciones", "incapacidad", "suspension"}:
        overlap = fetch_one(
            """
            SELECT id, start_date, COALESCE(end_date, start_date) AS end_date, status
            FROM hr_cutoff_novelties
            WHERE employee_id = %s
              AND novelty_type = %s
              AND status IN ('pending', 'approved', 'applied')
              AND start_date <= %s
              AND COALESCE(end_date, start_date) >= %s
            LIMIT 1
            """,
            (int(employee_id), novelty_type, end_date, start_date),
        )
        if overlap:
            flash(
                f"Ya existe una novedad de '{CUTOFF_NOVELTY_TYPES[novelty_type]}' ({overlap['start_date']} → {overlap['end_date']}) que se traslapa con esas fechas.",
                "warning",
            )
            return redirect(url_for("hr.cutoff_novelties", start_date=data.get("filter_start") or start_date, end_date=data.get("filter_end") or end_date))

    try:
        raw_qty = (data.get("quantity") or "").strip()
        if novelty_type in {"vacaciones", "suspension", "incapacidad"} and end_date > start_date and (not raw_qty or float(raw_qty) <= 1):
            d1 = date.fromisoformat(start_date)
            d2 = date.fromisoformat(end_date)
            quantity = float((d2 - d1).days + 1)
        else:
            quantity = float(raw_qty or 1)
        amount = float(data.get("amount") or 0)
        if quantity < 0 or amount < 0:
            raise ValueError
    except ValueError:
        flash("La cantidad y el valor deben ser números mayores o iguales a cero.", "danger")
        return redirect(url_for("hr.cutoff_novelties"))

    overtime_kind = (data.get("overtime_kind") or "diurna").strip()
    if novelty_type == "horas_extra" and amount == 0 and float(emp_row["base_salary"] or 0) > 0 and quantity > 0:
        amount = _suggest_overtime_amount(float(emp_row["base_salary"]), quantity, start_date, overtime_kind)
    elif novelty_type == "reembolso_dias" and amount == 0 and float(emp_row["base_salary"] or 0) > 0 and quantity > 0:
        amount = float(round((float(emp_row["base_salary"]) / 30.0) * quantity))

    unit = (data.get("unit") or "").strip() or ("horas" if novelty_type == "horas_extra" else ("registro" if novelty_type in {"renuncia", "ingreso", "reintegro"} else "días"))
    period_id = int(data["payroll_period_id"]) if (data.get("payroll_period_id") or "").strip().isdigit() else None
    project_id = int(data["project_id"]) if (data.get("project_id") or "").strip().isdigit() else None
    requires_replacement = 1 if str(data.get("requires_replacement") or "0").strip() in {"1", "true", "yes", "on"} else 0
    replacement_emp_id = int(data["replacement_employee_id"]) if (requires_replacement and (data.get("replacement_employee_id") or "").strip().isdigit()) else None
    notes = (data.get("notes") or "").strip() or None
    if novelty_type == "horas_extra" and overtime_kind in OVERTIME_MULTIPLIERS:
        ot_label = OVERTIME_MULTIPLIERS[overtime_kind][0]
        divisor = _monthly_hours_divisor(start_date)
        tag = f"[{ot_label} · base /{divisor}h]"
        notes = f"{tag} {notes}" if notes else tag

    support_doc_name = None
    support_stored_name = None
    file_obj = request.files.get("support_file")
    if file_obj and file_obj.filename:
        original_name = secure_filename(file_obj.filename)
        ext = Path(original_name).suffix.lower()
        if ext in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
            folder = Path(current_app.instance_path) / "support_documents"
            folder.mkdir(parents=True, exist_ok=True)
            support_stored_name = f"nov_new_{uuid.uuid4().hex[:10]}{ext}"
            file_obj.save(folder / support_stored_name)
            support_doc_name = original_name
        else:
            flash("Formato de soporte no permitido. Usa PDF, PNG, JPG o WEBP.", "warning")

    novelty_id = execute(
        """
        INSERT INTO hr_cutoff_novelties
            (payroll_period_id, employee_id, project_id, novelty_type, start_date, end_date,
             quantity, unit, amount, status, notes, requires_replacement, replacement_employee_id,
             support_document_name, support_stored_name, created_by_user_id)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s)
        RETURNING id
        """,
        (
            period_id, int(employee_id), project_id, novelty_type, start_date, end_date,
            quantity, unit, amount, notes, requires_replacement, replacement_emp_id,
            support_doc_name, support_stored_name, g.user["id"],
        ),
    ).lastrowid
    audit_event(
        "create",
        "hr",
        "hr_cutoff_novelties",
        novelty_id,
        after={
            "employee_id": int(employee_id),
            "novelty_type": novelty_type,
            "quantity": quantity,
            "amount": amount,
            "start_date": start_date,
            "end_date": end_date,
            "requires_replacement": bool(requires_replacement),
            "replacement_employee_id": replacement_emp_id,
            "has_support": bool(support_stored_name),
        },
    )
    flash(f"Novedad '{CUTOFF_NOVELTY_TYPES[novelty_type]}' registrada como pendiente de validación.", "success")
    return redirect(url_for("hr.cutoff_novelties", start_date=data.get("filter_start") or start_date, end_date=data.get("filter_end") or end_date, period_id=period_id or ""))


@bp.post("/novedades-corte/vacaciones/<int:employee_id>/fechas")
@login_required
@roles_required("admin", "gerencia", "rrhh", "coordinador_operativo", "asistente_administrativa")
def cutoff_vacation_set_dates(employee_id):
    emp = fetch_one("SELECT id, first_name || ' ' || last_name AS name, status FROM employees WHERE id = %s AND deleted_at IS NULL", (employee_id,))
    if emp is None:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    data = request.form
    start_date = (data.get("start_date") or "").strip()
    end_date = (data.get("end_date") or "").strip()
    if not start_date or not end_date:
        flash("Debes indicar fecha de inicio y fecha de finalización.", "danger")
        return redirect(data.get("next") or url_for("hr.cutoff_novelties"))
    if end_date < start_date:
        flash("La fecha fin no puede ser anterior a la fecha de inicio.", "danger")
        return redirect(data.get("next") or url_for("hr.cutoff_novelties"))
    try:
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        qty = float((d2 - d1).days + 1)
    except ValueError:
        flash("Formato de fecha no válido.", "danger")
        return redirect(data.get("next") or url_for("hr.cutoff_novelties"))

    requires_replacement = 1 if str(data.get("requires_replacement") or "0").strip() in {"1", "true", "yes", "on"} else 0
    replacement_emp_id = int(data["replacement_employee_id"]) if (requires_replacement and (data.get("replacement_employee_id") or "").strip().isdigit()) else None

    existing = fetch_one(
        """
        SELECT id FROM hr_cutoff_novelties
        WHERE employee_id = %s AND novelty_type = 'vacaciones' AND status IN ('approved', 'applied')
        ORDER BY start_date DESC, id DESC LIMIT 1
        """,
        (employee_id,),
    )
    if existing:
        execute(
            """
            UPDATE hr_cutoff_novelties
            SET start_date = %s, end_date = %s, quantity = %s,
                requires_replacement = %s, replacement_employee_id = %s,
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (start_date, end_date, qty, requires_replacement, replacement_emp_id, existing["id"]),
        )
        nov_id = existing["id"]
    else:
        nov_id = execute(
            """
            INSERT INTO hr_cutoff_novelties
                (employee_id, novelty_type, start_date, end_date, quantity, unit, amount,
                 status, notes, requires_replacement, replacement_employee_id,
                 created_by_user_id, approved_by_user_id, approved_at)
            VALUES (%s, 'vacaciones', %s, %s, %s, 'días', 0, 'approved', 'Fechas establecidas en panel de vacaciones', %s, %s, %s, %s, %s)
            RETURNING id
            """,
            (employee_id, start_date, end_date, qty, requires_replacement, replacement_emp_id, g.user["id"], g.user["id"], datetime.now(timezone.utc).isoformat(timespec="minutes")),
        ).lastrowid

    audit_event(
        "set_vacation_dates",
        "hr",
        "hr_cutoff_novelties",
        nov_id,
        after={"employee_id": employee_id, "start_date": start_date, "end_date": end_date, "days": qty},
    )
    # Si la fecha fin ya pasó, reintegra de una vez al día siguiente
    _sync_expired_vacations()
    flash(f"Fechas de vacaciones de {emp['name']} guardadas ({start_date} → {end_date} · {int(qty)} días). Se reintegrará automáticamente el día siguiente al fin.", "success")
    return redirect(data.get("next") or url_for("hr.cutoff_novelties"))


@bp.post("/novedades-corte/reintegrar/<int:employee_id>")
@login_required
@roles_required("admin", "gerencia", "rrhh", "coordinador_operativo")
def cutoff_reintegrate_employee(employee_id):
    emp = fetch_one("SELECT id, first_name || ' ' || last_name AS name, status FROM employees WHERE id = %s AND deleted_at IS NULL", (employee_id,))
    if emp is None:
        return render_template("error.html", code=404, message="Colaborador no encontrado."), 404
    execute("UPDATE employees SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (employee_id,))
    audit_event("reintegrate_from_vacation", "hr", "employees", employee_id, before={"status": emp["status"]}, after={"status": "active"})
    flash(f"{emp['name']} reintegrado a estado Activo.", "success")
    return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))


@bp.post("/novedades-corte/<int:novelty_id>/editar")
@login_required
@roles_required(*CUTOFF_CREATE_ROLES)
def cutoff_novelty_edit(novelty_id):
    row = fetch_one("SELECT * FROM hr_cutoff_novelties WHERE id = %s", (novelty_id,))
    if row is None:
        return render_template("error.html", code=404, message="Novedad de corte no encontrada."), 404
    data = request.form
    start_date = (data.get("start_date") or "").strip() or row["start_date"]
    end_date = (data.get("end_date") or "").strip() or start_date
    if end_date < start_date:
        flash("La fecha fin no puede ser anterior a la fecha de inicio.", "danger")
        return redirect(data.get("next") or url_for("hr.cutoff_novelties"))
    try:
        d1 = date.fromisoformat(start_date)
        d2 = date.fromisoformat(end_date)
        if row["novelty_type"] in {"vacaciones", "incapacidad", "suspension"}:
            quantity = float((d2 - d1).days + 1)
        else:
            quantity = float(data.get("quantity") or row["quantity"] or 1)
    except ValueError:
        flash("Verifica el formato de las fechas.", "danger")
        return redirect(data.get("next") or url_for("hr.cutoff_novelties"))

    requires_replacement = 1 if str(data.get("requires_replacement") or "0").strip() in {"1", "true", "yes", "on"} else 0
    replacement_emp_id = int(data["replacement_employee_id"]) if (requires_replacement and (data.get("replacement_employee_id") or "").strip().isdigit()) else None
    notes = (data.get("notes") or "").strip() or None

    execute(
        """
        UPDATE hr_cutoff_novelties
        SET start_date = %s, end_date = %s, quantity = %s,
            requires_replacement = %s, replacement_employee_id = %s,
            notes = %s, updated_at = CURRENT_TIMESTAMP
        WHERE id = %s
        """,
        (start_date, end_date, quantity, requires_replacement, replacement_emp_id, notes, novelty_id),
    )
    audit_event(
        "update",
        "hr",
        "hr_cutoff_novelties",
        novelty_id,
        before={"start_date": row["start_date"], "end_date": row["end_date"], "quantity": float(row["quantity"] or 0)},
        after={"start_date": start_date, "end_date": end_date, "quantity": quantity, "requires_replacement": bool(requires_replacement), "replacement_employee_id": replacement_emp_id},
    )
    flash(f"Fechas actualizadas ({start_date} → {end_date} · {int(quantity)} días).", "success")
    return redirect(data.get("next") or url_for("hr.cutoff_novelties"))


@bp.post("/novedades-corte/<int:novelty_id>/soporte")
@login_required
@access_required(
    roles=CUTOFF_SUPPORT_UPLOAD_ROLES,
    functions=("hr.soportes",),
)
def cutoff_novelty_upload_support(novelty_id):
    import uuid
    from werkzeug.utils import secure_filename

    row = fetch_one("SELECT * FROM hr_cutoff_novelties WHERE id = %s", (novelty_id,))
    if row is None:
        return render_template("error.html", code=404, message="Novedad de corte no encontrada."), 404
    file_obj = request.files.get("support_file")
    if not file_obj or not file_obj.filename:
        flash("Selecciona un archivo PDF o imagen de soporte.", "danger")
        return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))
    original_name = secure_filename(file_obj.filename)
    ext = Path(original_name).suffix.lower()
    if ext not in {".pdf", ".png", ".jpg", ".jpeg", ".webp"}:
        flash("Formato no permitido. Sube PDF, PNG o JPG.", "danger")
        return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))
    folder = Path(current_app.instance_path) / "support_documents"
    folder.mkdir(parents=True, exist_ok=True)
    stored_name = f"nov_{novelty_id}_{uuid.uuid4().hex[:10]}{ext}"
    file_obj.save(folder / stored_name)
    execute(
        "UPDATE hr_cutoff_novelties SET support_document_name = %s, support_stored_name = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
        (original_name, stored_name, novelty_id),
    )
    audit_event("upload_support", "hr", "hr_cutoff_novelties", novelty_id, after={"file": original_name})
    flash(f"Soporte '{original_name}' cargado correctamente.", "success")
    return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))


@bp.get("/soportes/<path:stored_name>")
@login_required
@access_required(
    roles=CUTOFF_VIEW_ROLES,
    permissions=("hr.validate_resignations", "hr.validate_vacations", "hr.validate_suspensions", "sst.validate_incapacities"),
    functions=("hr.consolidado_corte",),
)
def download_support(stored_name):
    from flask import send_from_directory
    safe_inline_mimes = {
        ".pdf": "application/pdf",
        ".png": "image/png",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
    }
    ext = Path(stored_name or "").suffix.lower()
    safe_mime = safe_inline_mimes.get(ext)
    folder = Path(current_app.instance_path) / "support_documents"
    return send_from_directory(
        folder,
        stored_name,
        as_attachment=safe_mime is None,
        mimetype=safe_mime or "application/octet-stream",
    )


@bp.post("/novedades-corte/<int:novelty_id>/estado")
@login_required
@access_required(roles=CUTOFF_APPROVE_ROLES, permissions=("hr.validate_resignations", "hr.validate_vacations", "hr.validate_suspensions", "sst.validate_incapacities"))
def cutoff_novelty_status(novelty_id):
    from .utils import has_permission

    row = fetch_one("SELECT * FROM hr_cutoff_novelties WHERE id = %s", (novelty_id,))
    if row is None:
        return render_template("error.html", code=404, message="Novedad de corte no encontrada."), 404
    new_status = (request.form.get("status") or "").strip()
    if new_status not in CUTOFF_NOVELTY_STATUSES:
        flash("Estado no válido.", "danger")
        return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))

    ntype = row["novelty_type"]
    if ntype == "incapacidad" and not has_permission("sst.validate_incapacities"):
        audit_event("validate_rejected", "security", "hr_cutoff_novelties", novelty_id, result="rejected", reason="Permiso sst.validate_incapacities requerido")
        return render_template("error.html", code=403, message="No tienes permiso para validar incapacidades (requiere permiso SST)."), 403
    if ntype == "renuncia" and not has_permission("hr.validate_resignations"):
        audit_event("validate_rejected", "security", "hr_cutoff_novelties", novelty_id, result="rejected", reason="Permiso hr.validate_resignations requerido")
        return render_template("error.html", code=403, message="No tienes permiso para validar renuncias/retiros (requiere SST o Coordinación)."), 403
    if ntype == "vacaciones" and not has_permission("hr.validate_vacations"):
        audit_event("validate_rejected", "security", "hr_cutoff_novelties", novelty_id, result="rejected", reason="Permiso hr.validate_vacations requerido")
        return render_template("error.html", code=403, message="No tienes permiso para aprobar vacaciones (requiere Gerencia o Coordinación)."), 403
    if ntype in {"suspension", "reintegro"} and not has_permission("hr.validate_suspensions"):
        audit_event("validate_rejected", "security", "hr_cutoff_novelties", novelty_id, result="rejected", reason="Permiso hr.validate_suspensions requerido")
        return render_template("error.html", code=403, message="No tienes permiso para validar suspensiones o reintegros."), 403

    if new_status == row["status"]:
        flash(f"La novedad ya está en estado '{CUTOFF_NOVELTY_STATUSES[new_status]}'.", "info")
        return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))

    # Regla universal: TODO cambio de estatus (excepto reintegro) requiere documento soporte cargado antes de aprobar
    if ntype in REQUIRED_STATUS_SUPPORT_LABELS and new_status == "approved" and not row["support_stored_name"]:
        flash(f"Para validar y aplicar este cambio de estatus primero debes subir {REQUIRED_STATUS_SUPPORT_LABELS[ntype]}.", "warning")
        return redirect(request.form.get("next") or url_for("hr.cutoff_novelties"))

    today_iso = date.today().isoformat()
    eff_start = (row["start_date"] or today_iso)[:10]
    is_future = eff_start > today_iso
    approved_at = datetime.now(timezone.utc).isoformat(timespec="minutes") if new_status in {"approved", "applied"} else None
    approved_by = g.user["id"] if new_status in {"approved", "applied"} else None
    status_change_msg = None
    with transaction():
        execute(
            """
            UPDATE hr_cutoff_novelties
            SET status = %s,
                approved_by_user_id = COALESCE(%s, approved_by_user_id),
                approved_at = COALESCE(%s, approved_at),
                updated_at = CURRENT_TIMESTAMP
            WHERE id = %s
            """,
            (new_status, approved_by, approved_at, novelty_id),
        )
        emp_id = row["employee_id"]
        if new_status in {"approved", "applied"}:
            if ntype == "renuncia":
                if not is_future:
                    execute(
                        "UPDATE employees SET status = 'inactive', contract_end_date = %s, updated_at = CURRENT_TIMESTAMP WHERE id = %s",
                        (eff_start, emp_id),
                    )
                    execute("DELETE FROM crew_members WHERE employee_id = %s", (emp_id,))
                    execute("UPDATE users SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE employee_id = %s", (emp_id,))
                    status_change_msg = "Renuncia/Retiro validado: colaborador inactivado, retirado de cuadrillas y acceso al ERP desactivado."
                else:
                    status_change_msg = f"Renuncia/Retiro aprobado con fecha efectiva {eff_start}."
                audit_event("approve_resignation_offboarding", "hr", "employees", emp_id, after={"novelty_id": novelty_id, "status": "inactive", "contract_end_date": eff_start, "scheduled": is_future})
            elif ntype == "vacaciones":
                if not is_future:
                    execute("UPDATE employees SET status = 'vacation', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (emp_id,))
                    status_change_msg = "Vacaciones aprobadas con soporte: estatus del colaborador actualizado a 'En vacaciones'."
                else:
                    status_change_msg = f"Vacaciones aprobadas: el colaborador pasará automáticamente a 'En vacaciones' el {eff_start}."
                audit_event("approve_vacation_status", "hr", "employees", emp_id, after={"novelty_id": novelty_id, "status": "vacation", "scheduled": is_future, "requires_replacement": bool(row["requires_replacement"]), "replacement_employee_id": row["replacement_employee_id"]})
            elif ntype == "incapacidad":
                if not is_future:
                    execute("UPDATE employees SET status = 'incapacitated', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (emp_id,))
                    status_change_msg = "Incapacidad validada con soporte: estatus del colaborador actualizado a 'Incapacitado'."
                else:
                    status_change_msg = f"Incapacidad aprobada con vigencia desde {eff_start}."
                audit_event("approve_incapacity_status", "sst", "employees", emp_id, after={"novelty_id": novelty_id, "status": "incapacitated", "scheduled": is_future})
            elif ntype == "suspension":
                if not is_future:
                    execute("UPDATE employees SET status = 'suspended', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (emp_id,))
                    status_change_msg = "Suspensión validada con soporte: estatus del colaborador actualizado a 'Suspendido'."
                else:
                    status_change_msg = f"Suspensión aprobada: se activará automáticamente el {eff_start}."
                audit_event("approve_suspension_status", "hr", "employees", emp_id, after={"novelty_id": novelty_id, "status": "suspended", "start_date": row["start_date"], "end_date": row["end_date"], "scheduled": is_future})
            elif ntype in {"ingreso", "reintegro"}:
                execute("UPDATE employees SET status = 'active', updated_at = CURRENT_TIMESTAMP WHERE id = %s", (emp_id,))
                execute("UPDATE users SET is_active = 1, updated_at = CURRENT_TIMESTAMP WHERE employee_id = %s", (emp_id,))
                audit_event("approve_active_status", "hr", "employees", emp_id, after={"novelty_id": novelty_id, "novelty_type": ntype, "status": "active"})
                status_change_msg = "Reintegro / ingreso aplicado: estatus del colaborador actualizado a 'Activo'."

    audit_event("change_status", "hr", "hr_cutoff_novelties", novelty_id, before={"status": row["status"]}, after={"status": new_status})
    flash(status_change_msg or f"Novedad marcada como '{CUTOFF_NOVELTY_STATUSES[new_status]}'.", "success")
    next_url = request.form.get("next")
    if next_url:
        return redirect(next_url)
    return redirect(url_for("hr.cutoff_novelties", start_date=request.form.get("start_date") or "", end_date=request.form.get("end_date") or "", period_id=request.form.get("period_id") or ""))


@bp.get("/novedades-corte/exportar.csv")
@login_required
@access_required(
    roles=CUTOFF_VIEW_ROLES,
    permissions=("hr.validate_resignations", "hr.validate_vacations", "hr.validate_suspensions", "sst.validate_incapacities"),
    functions=("hr.consolidado_corte",),
)
def cutoff_novelties_export_csv():
    start_date, end_date, selected_period = _resolve_cutoff_window(request.args)
    _, employee_summary, _, _ = _collect_cutoff_consolidation(
        start_date,
        end_date,
        period_id=selected_period["id"] if selected_period else None,
        novelty_type_filter=(request.args.get("novelty_type") or "").strip(),
        project_id_filter=(request.args.get("project_id") or "").strip(),
    )
    out = StringIO()
    out.write("\ufeff")
    writer = csv.writer(out)
    writer.writerow([
        "Cédula", "Colaborador", "Cargo", "Inasistencias (días)", "Horas extra (h)",
        "Vacaciones (días)", "Incapacidades (días)", "Reembolso días laborados",
        "Licencias/Permisos (días)", "Ingreso en corte", "Renuncia/Retiro en corte", "Valor adicional (COP)",
    ])
    from .utils import csv_safe_row
    for row in employee_summary:
        writer.writerow(csv_safe_row([
            row["identification_number"],
            row["employee_name"],
            row["position"],
            round(row["inasistencias"], 2),
            round(row["horas_extra"], 2),
            round(row["vacaciones"], 2),
            round(row["incapacidades"], 2),
            round(row["reembolso_dias"], 2),
            round(row["licencias"], 2),
            "Sí" if row["ingreso"] else "No",
            "Sí" if row["renuncia"] else "No",
            round(row["total_amount"], 2),
        ]))
    cor_code = f"JDC-NOM-COR-{start_date.replace('-', '')}"
    return Response(
        out.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename={cor_code}_{end_date.replace('-', '')}.csv"},
    )


@bp.get("/novedades-corte/reporte.pdf")
@login_required
@access_required(
    roles=CUTOFF_VIEW_ROLES,
    permissions=("hr.validate_resignations", "hr.validate_vacations", "hr.validate_suspensions", "sst.validate_incapacities"),
    functions=("hr.consolidado_corte",),
)
def cutoff_novelties_pdf():
    from reportlab.platypus import Paragraph, Spacer
    from .pdf_theme import (
        build_corporate_table,
        build_kpi_row,
        build_metadata_grid,
        build_signature_row,
        build_title_banner,
        fmt_cop,
        fmt_date_es,
        get_corporate_styles,
        render_corporate_pdf,
    )

    start_date, end_date, selected_period = _resolve_cutoff_window(request.args)
    novelty_type_filter = (request.args.get("novelty_type") or "").strip()
    project_id_filter = (request.args.get("project_id") or "").strip()
    items, employee_summary, kpi_counts, kpi_totals = _collect_cutoff_consolidation(
        start_date,
        end_date,
        period_id=selected_period["id"] if selected_period else None,
        novelty_type_filter=novelty_type_filter,
        project_id_filter=project_id_filter,
    )

    styles = get_corporate_styles()
    story = []
    story.extend(
        build_title_banner(
            "RECURSOS HUMANOS Y NÓMINA",
            "Consolidado de Novedades por Corte",
            f"Corte del {fmt_date_es(start_date)} al {fmt_date_es(end_date)} · Integración de Asistencia, RRHH, SST, Nómina y registros manuales",
            badge_text=f"{len(employee_summary)} COLAB.",
            badge_tone="info",
        )
    )
    story.append(Spacer(1, 8))
    sources = kpi_totals.get("sources", {})
    story.append(
        build_metadata_grid(
            [
                ("Corte evaluado", f"{start_date} a {end_date}"),
                ("Fecha de emisión", fmt_date_es(date.today().isoformat())),
                ("Emitido por", g.user["full_name"] if g.get("user") else "Sistema"),
                ("Fuentes integradas", f"Asist: {sources.get('attendance', 0)} · RRHH: {sources.get('hr', 0)} · SST: {sources.get('sst', 0)} · Nóm: {sources.get('payroll', 0)} · Man: {sources.get('manual', 0)}"),
            ],
            cols=4,
        )
    )
    story.append(Spacer(1, 10))
    story.append(
        build_kpi_row(
            [
                {"label": "Inasistencias / Tardes", "value": f"{kpi_counts.get('inasistencia', 0)} / {kpi_totals.get('tardes', 0)}", "note": "ausencias y retardos"},
                {"label": "Horas extra", "value": f"{kpi_totals.get('horas_extra', 0):.1f} h", "note": f"{kpi_counts.get('horas_extra', 0)} registros"},
                {"label": "Vacac. / Incap.", "value": f"{kpi_counts.get('vacaciones', 0)} / {kpi_counts.get('incapacidad', 0)}", "note": "novedades de tiempo"},
                {"label": "Ingresos / Renuncias", "value": f"{kpi_counts.get('ingreso', 0)} / {kpi_counts.get('renuncia', 0)}", "note": "movimientos de personal"},
                {"label": "Valor adicional", "value": fmt_cop(kpi_totals.get("total_amount", 0)), "note": "horas extra y reembolsos"},
            ]
        )
    )
    story.append(Spacer(1, 12))
    story.append(Paragraph("1. Consolidado por colaborador", styles["Section"]))
    story.append(Spacer(1, 4))

    if employee_summary:
        summary_rows = []
        tot_inas = tot_tard = tot_he = tot_vac = tot_inc = tot_reem = tot_amt = 0.0
        for r in employee_summary:
            tot_inas += r["inasistencias"]
            tot_tard += r["tardes"]
            tot_he += r["horas_extra"]
            tot_vac += r["vacaciones"]
            tot_inc += r["incapacidades"]
            tot_reem += r["reembolso_dias"]
            tot_amt += r["total_amount"]
            mov = ", ".join(filter(None, ["Ingreso" if r["ingreso"] else "", "Renuncia" if r["renuncia"] else ""])) or "—"
            summary_rows.append([
                f"{r['employee_name']} ({r['identification_number']})",
                r["project_code"] or "—",
                f"{r['inasistencias']:.1f}" if r["inasistencias"] else "—",
                str(r["tardes"]) if r["tardes"] else "—",
                f"{r['horas_extra']:.1f}h" if r["horas_extra"] else "—",
                f"{r['vacaciones']:.1f}" if r["vacaciones"] else "—",
                f"{r['incapacidades']:.1f}" if r["incapacidades"] else "—",
                f"{r['reembolso_dias']:.1f}" if r["reembolso_dias"] else "—",
                mov,
                fmt_cop(r["total_amount"]),
            ])
        summary_rows.append([
            "TOTAL CONSOLIDADO",
            "",
            f"{tot_inas:.1f}",
            str(int(tot_tard)),
            f"{tot_he:.1f}h",
            f"{tot_vac:.1f}",
            f"{tot_inc:.1f}",
            f"{tot_reem:.1f}",
            "",
            fmt_cop(tot_amt),
        ])
        story.append(
            build_corporate_table(
                ["Colaborador", "Obra", "Inas.", "Tard.", "H.Ext", "Vac.", "Incap.", "Reem.", "Mov.", "Valor COP"],
                summary_rows,
                [145, 48, 32, 30, 38, 32, 34, 34, 52, 75],
                right_cols=(2, 3, 4, 5, 6, 7, 9),
                total_row=True,
            )
        )
    else:
        story.append(Paragraph("No se registraron novedades en el corte seleccionado.", styles["Body"]))

    story.append(Spacer(1, 14))
    story.append(Paragraph("2. Detalle de novedades integradas", styles["Section"]))
    story.append(Spacer(1, 4))
    if items:
        detail_rows = []
        for it in items[:80]:
            detail_rows.append([
                it["start_date"],
                it["employee_name"],
                CUTOFF_NOVELTY_TYPES.get(it["novelty_type"], it["novelty_type"]),
                it["source"],
                f"{it['quantity']:.1f} {it['unit']}",
                fmt_cop(it["amount"]),
                (it["notes"] or "")[:70],
            ])
        story.append(
            build_corporate_table(
                ["Fecha", "Colaborador", "Tipo", "Origen", "Cant.", "Valor", "Observación"],
                detail_rows,
                [56, 105, 78, 78, 48, 60, 115],
                right_cols=(4, 5),
            )
        )
    else:
        story.append(Paragraph("Sin registros detallados para este período.", styles["Body"]))

    story.append(
        build_signature_row(
            [
                {"role": "Elaboró · Recursos Humanos", "name": g.user["full_name"] if g.get("user") else ""},
                {"role": "Revisó · Coordinación Operativa", "name": ""},
                {"role": "Aprobó · Gerencia", "name": ""},
            ]
        )
    )

    cor_code = f"JDC-NOM-COR-{start_date.replace('-', '')}"
    pdf_buf = render_corporate_pdf(
        story,
        doc_code=cor_code,
        doc_category="CONSOLIDADO DE NOVEDADES",
        title=f"{cor_code} · Consolidado de Novedades {start_date} a {end_date}",
        issued_by=g.user["full_name"] if g.get("user") else None,
    )
    return Response(
        pdf_buf.getvalue(),
        mimetype="application/pdf",
        headers={"Content-Disposition": f"inline; filename={cor_code}_{end_date.replace('-', '')}.pdf"},
    )


