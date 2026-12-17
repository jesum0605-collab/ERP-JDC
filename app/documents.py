import hashlib
import json
import re
import uuid
import zipfile
import html
import threading
from datetime import date, datetime
from pathlib import Path

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, send_from_directory, url_for
from werkzeug.utils import secure_filename

from .db import execute, fetch_all, fetch_one, transaction
from .pdf_theme import (
    COLOR_ACCENT,
    COLOR_INK,
    COLOR_MUTED,
    COLOR_PRIMARY,
    COLOR_SLATE,
    COMPANY_ADDRESS,
    COMPANY_CONTACT,
    COMPANY_NAME,
    COMPANY_NIT,
    COMPANY_TAGLINE,
    MONTHS_ES,
    fmt_cop,
    fmt_doc_id,
    static_img_path,
)
from .utils import audit_event, login_required, roles_required

bp = Blueprint("documents", __name__, url_prefix="/documentos")
MANAGER_ROLES = ("admin", "gerencia", "rrhh", "asistente_administrativa")
ALLOWED = {"pdf", "docx", "html", "htm", "txt"}
_WORD_LOCK = threading.Lock()


def _folder():
    folder = Path(current_app.instance_path) / "documents"
    folder.mkdir(parents=True, exist_ok=True)
    return folder


_UNITS = (
    "cero", "uno", "dos", "tres", "cuatro", "cinco", "seis", "siete", "ocho", "nueve",
    "diez", "once", "doce", "trece", "catorce", "quince", "dieciséis", "diecisiete",
    "dieciocho", "diecinueve", "veinte",
)
_TWENTIES = (
    "veinte", "veintiuno", "veintidós", "veintitrés", "veinticuatro",
    "veinticinco", "veintiséis", "veintisiete", "veintiocho", "veintinueve",
)
_TENS = ("", "", "veinte", "treinta", "cuarenta", "cincuenta", "sesenta", "setenta", "ochenta", "noventa")


def _apocopate_one(words: str) -> str:
    """Ajusta 'uno' -> 'un' y 'veintiuno' -> 'veintiún' delante de sustantivos masculinos o 'mil'/'millones'."""
    if words.endswith("veintiuno"):
        return words[:-9] + "veintiún"
    if words == "uno":
        return "un"
    if words.endswith(" y uno"):
        return words[:-6] + " y un"
    if words.endswith(" uno"):
        return words[:-4] + " un"
    return words


def _number_words(value):
    try:
        n = int(round(float(value)))
    except (TypeError, ValueError):
        return str(value or "")
    if n < 0:
        return "menos " + _number_words(-n)
    if n <= 20:
        return _UNITS[n]
    if n < 30:
        return _TWENTIES[n - 20]
    if n < 100:
        return _TENS[n // 10] + (" y " + _UNITS[n % 10] if n % 10 else "")
    if n < 1000:
        hundreds = {
            1: "ciento", 2: "doscientos", 3: "trescientos", 4: "cuatrocientos",
            5: "quinientos", 6: "seiscientos", 7: "setecientos", 8: "ochocientos", 9: "novecientos",
        }
        if n == 100:
            return "cien"
        return hundreds[n // 100] + (" " + _number_words(n % 100) if n % 100 else "")
    if n < 1000000:
        thousands = n // 1000
        prefix = "mil" if thousands == 1 else _apocopate_one(_number_words(thousands)) + " mil"
        return prefix + (" " + _number_words(n % 1000) if n % 1000 else "")
    millions = n // 1000000
    prefix = "un millón" if millions == 1 else _apocopate_one(_number_words(millions)) + " millones"
    return prefix + (" " + _number_words(n % 1000000) if n % 1000000 else "")


def _salary_words_cop(amount: float) -> str:
    n = int(round(float(amount or 0)))
    words = _apocopate_one(_number_words(n)).upper()
    connector = "DE PESOS" if (n >= 1000000 and n % 1000000 == 0) else "PESOS"
    return f"{words} {connector} M/CTE ({fmt_cop(n)})"


def _date_words(raw):
    if not raw:
        return ""
    try:
        parsed = date.fromisoformat(str(raw).strip()[:10])
        day_word = "primero" if parsed.day == 1 else _number_words(parsed.day)
        return f"{day_word} ({parsed.day}) de {MONTHS_ES[parsed.month - 1]} de {_number_words(parsed.year)} ({parsed.year})"
    except ValueError:
        return str(raw)


def _issue_date_words(raw):
    target = str(raw or "").strip()[:10] or date.today().isoformat()
    try:
        parsed = date.fromisoformat(target)
        if parsed.day == 1:
            return f"al primer (1) día del mes de {MONTHS_ES[parsed.month - 1]} de {_number_words(parsed.year)} ({parsed.year})"
        day_word = _apocopate_one(_number_words(parsed.day))
        return f"a los {day_word} ({parsed.day}) días del mes de {MONTHS_ES[parsed.month - 1]} de {_number_words(parsed.year)} ({parsed.year})"
    except ValueError:
        return f"en fecha {raw}"


def _parse_salary(raw):
    value = re.sub(r"[^0-9,.]", "", str(raw or "")).strip()
    if not value:
        return None
    if "," in value and "." in value:
        value = value.replace(".", "").replace(",", ".")
    elif "." in value and all(len(part) == 3 for part in value.split(".")[1:]):
        value = value.replace(".", "")
    elif "," in value and all(len(part) == 3 for part in value.split(",")[1:]):
        value = value.replace(",", "")
    else:
        value = value.replace(",", ".")
    try:
        return float(value)
    except ValueError:
        return None


def _employee_context(employee):
    values = dict(employee)
    values["full_name"] = f"{employee['first_name']} {employee['last_name']}".strip()
    values["document"] = fmt_doc_id(employee["identification_number"])
    values["document_raw"] = employee["identification_number"]
    values["position"] = (employee["position"] or "").strip()
    salary_num = float(employee.get("base_salary") or 0)
    values["base_salary_formatted"] = fmt_cop(salary_num)
    values["base_salary_words"] = _salary_words_cop(salary_num) if salary_num > 0 else fmt_cop(0)
    values["hire_date_words"] = _date_words(employee.get("hire_date") or "") or (employee.get("hire_date") or "")
    today = date.today()
    values["issue_day"] = f"{_apocopate_one(_number_words(today.day))} ({today.day})"
    values["issue_month"] = MONTHS_ES[today.month - 1]
    values["issue_year"] = f"{_number_words(today.year)} ({today.year})"
    return values


def _merge_split_docx_brackets(xml_text: str) -> str:
    """Une marcadores [CAMPO] cuando Word los divide en varios nodos <w:t>."""
    pattern = re.compile(r"(\[[^\[\]<]*)(?:</w:t></w:r><w:r(?:\s[^>]*)?>(?:<w:rPr>.*?</w:rPr>)?<w:t(?:\s[^>]*)?>)+([^\[\]]*\])", re.DOTALL)
    previous = None
    while previous != xml_text:
        previous = xml_text
        xml_text = pattern.sub(r"\1\2", xml_text)
    return xml_text


def _wrap_corporate_html_document(title: str, body_html: str) -> str:
    """Envuelve fragmentos HTML o TXT en una hoja membretada corporativa lista para imprimir."""
    if "<html" in body_html.lower():
        return body_html
    return f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8">
  <title>{html.escape(title)} · {COMPANY_NAME}</title>
  <style>
    @page {{ size: letter; margin: 18mm 20mm; }}
    body {{ font-family: 'Segoe UI', Inter, Arial, sans-serif; color: #0f172a; margin: 0; background: #f1f5f9; }}
    .print-bar {{ background: #073b2a; color: #fff; padding: 10px 20px; display: flex; justify-content: space-between; align-items: center; }}
    .print-bar button {{ background: #10b981; border: 0; color: #042f2e; font-weight: 700; padding: 7px 14px; border-radius: 6px; cursor: pointer; }}
    .sheet {{ max-width: 216mm; min-height: 255mm; margin: 18px auto; background: #fff; padding: 20mm 22mm; box-shadow: 0 10px 30px rgba(15,23,42,.12); box-sizing: border-box; display: flex; flex-direction: column; justify-content: space-between; }}
    .letterhead {{ display: flex; justify-content: space-between; align-items: flex-start; border-bottom: 2px solid #073b2a; padding-bottom: 12px; margin-bottom: 24px; }}
    .brand h1 {{ font-size: 18px; margin: 0; color: #073b2a; letter-spacing: .02em; }}
    .brand p {{ margin: 3px 0 0; font-size: 11px; color: #475569; font-weight: 600; }}
    .services {{ text-align: right; font-size: 10.5px; color: #64748b; line-height: 1.4; }}
    .doc-body {{ font-size: 13.5px; line-height: 1.7; text-align: justify; flex: 1; white-space: pre-wrap; }}
    .doc-footer {{ border-top: 1px solid #cbd5e1; padding-top: 8px; margin-top: 28px; font-size: 10.5px; color: #0f766e; text-align: center; font-weight: 600; }}
    @media print {{ body {{ background: #fff; }} .print-bar {{ display: none; }} .sheet {{ margin: 0; box-shadow: none; padding: 0; min-height: auto; }} }}
  </style>
</head>
<body>
  <div class="print-bar">
    <span><strong>{COMPANY_NAME}</strong> · Vista previa de documento oficial</span>
    <button onclick="window.print()">Imprimir / Guardar PDF</button>
  </div>
  <div class="sheet">
    <div>
      <header class="letterhead">
        <div class="brand">
          <h1>{COMPANY_NAME}</h1>
          <p>{COMPANY_NIT}</p>
        </div>
        <div class="services">{COMPANY_TAGLINE.replace(' · ', '<br>')}</div>
      </header>
      <main class="doc-body">{body_html}</main>
    </div>
    <footer class="doc-footer">{COMPANY_ADDRESS} · {COMPANY_CONTACT}</footer>
  </div>
</body>
</html>"""


def _docx_to_pdf(source_path, output_path, values):
    """Reemplaza marcadores del DOCX y usa Word instalado para exportar a PDF."""
    import tempfile
    import pythoncom
    import win32com.client
    markers = {
        "[NOMBRES Y APELLIDOS]": values.get("full_name", "").upper(),
        "[TIPO DE DOCUMENTO]": values.get("document_type", "CC"),
        "[NÚMERO DE IDENTIFICACIÓN]": values.get("document", ""),
        "[fecha de ingreso en letras y números]": values.get("hire_date_words") or values.get("hire_date", ""),
        "[SALARIO BASE EN LETRAS": str(values.get("base_salary_words", "")),
        "[DÍAS EN LETRAS (": str(values.get("issue_day", "")),
        "[mes]": str(values.get("issue_month", "")),
        "[AÑO EN LETRAS": str(values.get("issue_year", "")),
    }
    def replace_marker(match):
        marker = match.group(0)
        label = marker.strip("[] ").lower()
        if "nombre" in label or "apellido" in label:
            return html.escape(str(values.get("full_name", "")).upper(), quote=False)
        if "salario" in label or "sueldo" in label:
            return html.escape(str(values.get("base_salary_words", "")), quote=False)
        if "fecha de ingreso" in label:
            return html.escape(str(values.get("hire_date_words") or values.get("hire_date", "")), quote=False)
        if "hasta la fecha" in label:
            return "la fecha"
        if "días" in label or "dias" in label:
            return html.escape(str(values.get("issue_day", "")), quote=False)
        if "mes" in label:
            return html.escape(str(values.get("issue_month", "")), quote=False)
        if "año" in label or "ano" in label:
            return html.escape(str(values.get("issue_year", "")), quote=False)
        if "tipo de documento" in label:
            return html.escape(str(values.get("document_type", "CC")), quote=False)
        if "cargo" in label:
            return html.escape(str(values.get("position", "")).upper(), quote=False)
        if "número" in label or "numero" in label or "identific" in label:
            return html.escape(str(values.get("document", "")), quote=False)
        return marker
    with tempfile.TemporaryDirectory(prefix="jdc_docx_") as temp:
        working = Path(temp) / "document.docx"
        with zipfile.ZipFile(source_path) as source, zipfile.ZipFile(working, "w") as target:
            for item in source.infolist():
                data = source.read(item.filename)
                if item.filename == "word/document.xml":
                    text = _merge_split_docx_brackets(data.decode("utf-8"))
                    text = re.sub(r"\[[^\]]+\]", replace_marker, text, flags=re.IGNORECASE)
                    for marker, value in markers.items():
                        text = text.replace(marker, html.escape(str(value or ""), quote=False))
                    data = text.encode("utf-8")
                target.writestr(item, data)
        with _WORD_LOCK:
            pythoncom.CoInitialize()
            word = None
            doc = None
            try:
                word = win32com.client.DispatchEx("Word.Application")
                word.Visible = False
                word.DisplayAlerts = 0
                doc = word.Documents.Open(str(working.resolve()))
                doc.ExportAsFixedFormat(str(output_path.resolve()), 17)
            finally:
                try:
                    if doc is not None:
                        doc.Close(False)
                finally:
                    try:
                        if word is not None:
                            word.Quit()
                    finally:
                        pythoncom.CoUninitialize()


def _draw_fallback_letterhead(c, width: float, height: float):
    """Membrete vectorial de respaldo si la imagen oficial no estuviera disponible."""
    c.setFillColor(COLOR_PRIMARY)
    c.rect(0, height - 6, width, 6, fill=1, stroke=0)
    logo = static_img_path("jdc-logo.png")
    tx = 72
    if logo.exists():
        c.drawImage(str(logo), 72, height - 86, width=48, height=48, preserveAspectRatio=True, mask="auto")
        tx = 128
    c.setFont("Helvetica-Bold", 13)
    c.setFillColor(COLOR_PRIMARY)
    c.drawString(tx, height - 54, COMPANY_NAME)
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(COLOR_SLATE)
    c.drawString(tx, height - 68, COMPANY_NIT)
    c.setFont("Helvetica", 7.5)
    c.setFillColor(COLOR_MUTED)
    c.drawString(tx, height - 80, COMPANY_TAGLINE)
    c.setStrokeColor(COLOR_ACCENT)
    c.setLineWidth(1)
    c.line(72, 42, width - 72, 42)
    c.setFont("Helvetica-Bold", 8)
    c.setFillColor(COLOR_ACCENT)
    c.drawCentredString(width / 2, 27, f"{COMPANY_ADDRESS} · {COMPANY_CONTACT}")


def _build_certificate_pdf(output_path, values):
    from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph

    width, height = letter
    c = canvas.Canvas(str(output_path), pagesize=letter)
    c.setTitle(f"Certificado Laboral - {values['full_name']}")
    c.setAuthor(COMPANY_NAME)

    # 1. Papel membretado oficial limpio (mismo diseño original, sin parches blancos ni texto oculto)
    letterhead_img = static_img_path("jdc-letterhead.jpg")
    if letterhead_img.exists():
        c.drawImage(str(letterhead_img), 0, 0, width=width, height=height, preserveAspectRatio=False)
    else:
        _draw_fallback_letterhead(c, width, height)

    margin_x = 80
    text_width = width - (margin_x * 2)  # 452 pt

    # 2. Título clásico fiel al formato original
    c.setFillColorRGB(0, 0, 0)
    c.setFont("Helvetica-Bold", 14)
    c.drawCentredString(width / 2, 588, "CERTIFICADO")

    # 3. Cuerpo del certificado con espaciado limpio y equilibrado
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle(
        "CertBody",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=11,
        leading=17,
        alignment=TA_JUSTIFY,
        textColor=COLOR_INK,
    )

    treatment = html.escape(str(values.get("treatment") or "el(la) señor(a)"))
    full_name = html.escape(str(values["full_name"]).upper())
    doc_type = html.escape(str(values["document_type"]))
    doc_num = html.escape(fmt_doc_id(values["document"]))
    city = html.escape(str(values["city"]))
    hire_date = html.escape(str(values["hire_date"]))
    position = html.escape(str(values["position"]).upper())
    contract_type = html.escape(str(values["contract_type"]))

    salary_clause = ""
    if values.get("include_salary", True) and values.get("salary"):
        salary_clause = f", devengando un salario de {html.escape(str(values['salary']))}"

    destination = (values.get("addressed_to") or "").strip()
    addressed_line = f"Dirigido a: <b>{html.escape(destination.upper())}</b>." if destination else ""

    p1 = (
        f"Mediante la presente certificamos que {treatment} <b>{full_name}</b>, "
        f"identificado con {doc_type} número {doc_num}, expedida en {city}, "
        f"labora en nuestra empresa desde el {hire_date} hasta la fecha, desempeñando el "
        f"cargo de {position}{salary_clause} con un contrato {contract_type}."
    )
    p2 = (
        "Durante este tiempo ha demostrado ser una persona seria, honesta y responsable "
        "en el desempeño de sus funciones."
    )
    p3 = (
        f"El presente certificado se expide a solicitud del interesado en la ciudad de "
        f"{city} {html.escape(str(values['issue_date']))}."
    )

    paragraphs = [p1, p2, p3]
    if addressed_line:
        paragraphs.insert(0, addressed_line)

    cursor_y = 532
    for idx, text in enumerate(paragraphs):
        st = ParagraphStyle("CertAddr", parent=body_style, alignment=TA_LEFT, fontSize=10.5) if (addressed_line and idx == 0) else body_style
        para = Paragraph(text, st)
        _, h = para.wrap(text_width, 260)
        cursor_y -= h
        para.drawOn(c, margin_x, cursor_y)
        cursor_y -= 20

    # 4. Bloque de firma fiel al formato original (sobrio, en negro)
    sig_line_y = max(140, cursor_y - 68)
    signer_name = (values.get("signer_name") or "").strip()
    signer_role = (values.get("signer_role") or "Jefe del Departamento de Recursos Humanos").strip()

    c.setFillColorRGB(0, 0, 0)
    if signer_name:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(margin_x, sig_line_y - 14, signer_name.upper())
        c.setFont("Helvetica", 9.5)
        c.drawString(margin_x, sig_line_y - 27, signer_role)
    else:
        c.setFont("Helvetica-Bold", 10)
        c.drawString(margin_x, sig_line_y + 12, signer_role)

    c.setStrokeColorRGB(0.1, 0.1, 0.1)
    c.setLineWidth(0.8)
    c.line(margin_x, sig_line_y, margin_x + 215, sig_line_y)

    c.showPage()
    c.save()


@bp.get("")
@login_required
@roles_required(*MANAGER_ROLES)
def index():
    templates = fetch_all("SELECT t.*, u.full_name AS uploader FROM document_templates t LEFT JOIN users u ON u.id=t.uploaded_by WHERE t.is_active=1 ORDER BY t.created_at DESC")
    generated = fetch_all("""SELECT d.*, t.name AS template_name, e.first_name || ' ' || e.last_name AS employee_name
        FROM generated_documents d JOIN document_templates t ON t.id=d.template_id JOIN employees e ON e.id=d.employee_id
        ORDER BY d.created_at DESC LIMIT 100""")
    return render_template("documents/index.html", templates=templates, generated=generated)


@bp.route("/certificado-laboral", methods=("GET", "POST"))
@login_required
@roles_required(*MANAGER_ROLES)
def labor_certificate():
    employees = fetch_all("""SELECT id, first_name || ' ' || last_name AS name, identification_number,
        document_type, position, hire_date, base_salary FROM employees
        WHERE status='active' AND deleted_at IS NULL ORDER BY last_name, first_name""")
    today_iso = date.today().isoformat()
    if request.method == "POST":
        employee = fetch_one("SELECT * FROM employees WHERE id=%s AND status='active' AND deleted_at IS NULL", (request.form.get("employee_id"),))
        if not employee:
            flash("Selecciona un colaborador válido.", "danger")
            return render_template("documents/certificate_form.html", employees=employees, current_date=today_iso)
        include_salary = request.form.get("include_salary", "1") != "0"
        salary_raw = request.form.get("salary", "").strip()
        salary_value = _parse_salary(salary_raw) if salary_raw else float(employee["base_salary"] or 0)
        if include_salary and salary_value is None:
            flash("El salario debe ser una cifra válida, por ejemplo 1.750.905.", "danger")
            return render_template("documents/certificate_form.html", employees=employees, current_date=today_iso)
        issue_raw = request.form.get("issue_date", "").strip() or today_iso
        short_uid = uuid.uuid4().hex[:8].upper()
        ref_code = f"CERT-{today_iso[:4]}-{employee['id']:03d}-{short_uid[:4]}"
        verif_hash = hashlib.sha256(f"{ref_code}|{employee['identification_number']}|{issue_raw}|{salary_value}".encode("utf-8")).hexdigest()[:12].upper()
        values = {
            "full_name": f"{employee['first_name']} {employee['last_name']}".strip(),
            "treatment": request.form.get("treatment", "el(la) señor(a)").strip() or "el(la) señor(a)",
            "document_type": (request.form.get("document_type") or employee["document_type"] or "cédula de ciudadanía").strip(),
            "document": employee["identification_number"],
            "city": request.form.get("city", "Cartagena de Indias").strip() or "Cartagena de Indias",
            "hire_date": _date_words(request.form.get("hire_date") or employee["hire_date"] or "") or "la fecha registrada de ingreso",
            "position": (request.form.get("position") or employee["position"] or "Colaborador Operativo").strip(),
            "include_salary": include_salary,
            "salary": _salary_words_cop(salary_value or 0) if include_salary else "",
            "contract_type": (request.form.get("contract_type") or "a término indefinido").strip(),
            "issue_date": _issue_date_words(issue_raw),
            "addressed_to": request.form.get("addressed_to", "").strip(),
            "signer_name": request.form.get("signer_name", "").strip(),
            "signer_role": request.form.get("signer_role", "Jefe del Departamento de Recursos Humanos").strip(),
            "reference_code": ref_code,
            "verification_hash": verif_hash,
        }
        filename = secure_filename(f"certificado_laboral_{values['full_name']}.pdf")
        stored = f"certificate_{g.user['id']}_{employee['id']}_{uuid.uuid4().hex}_{filename}"
        output_path = _folder() / stored
        try:
            _build_certificate_pdf(output_path, values)
            with transaction():
                template = fetch_one("SELECT id FROM document_templates WHERE name='Certificado laboral (formulario)' ORDER BY id LIMIT 1")
                if template:
                    template_id = template["id"]
                    execute("UPDATE document_templates SET is_active=1 WHERE id=%s", (template_id,))
                else:
                    template_id = execute("INSERT INTO document_templates (name, description, original_name, stored_name, mime_type, uploaded_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", ("Certificado laboral (formulario)", "Certificación oficial en papelería membretada", "jdc-letterhead.jpg", "certificate-base", "application/pdf", g.user["id"])).lastrowid
                created = execute("INSERT INTO generated_documents (template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s) RETURNING id", (template_id, employee["id"], filename, stored, g.user["id"]))
                audit_event("generate", "documents", "generated_documents", created.lastrowid, metadata={"template_id": template_id, "employee_id": employee["id"], "original_name": filename, "reference_code": ref_code, "verification_hash": verif_hash})
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        flash("Certificado laboral generado correctamente.", "success")
        return redirect(url_for("documents.download_generated", document_id=created.lastrowid))
    return render_template("documents/certificate_form.html", employees=employees, current_date=today_iso)


@bp.post("/plantillas")
@login_required
@roles_required(*MANAGER_ROLES)
def template_upload():
    upload = request.files.get("template")
    name = request.form.get("name", "").strip()
    if not upload or not upload.filename or not name:
        flash("Indica un nombre y selecciona una plantilla.", "danger")
        return redirect(url_for("documents.index"))
    extension = Path(upload.filename).suffix.lower().lstrip(".")
    if extension not in ALLOWED:
        flash("La plantilla debe ser PDF, DOCX, HTML o TXT.", "danger")
        return redirect(url_for("documents.index"))
    mapping = request.form.get("field_mapping", "").strip() or None
    if mapping:
        try:
            json.loads(mapping)
        except json.JSONDecodeError:
            flash("La asignación de campos debe ser un JSON válido.", "danger")
            return redirect(url_for("documents.index"))
    stored = f"template_{g.user['id']}_{uuid.uuid4().hex}_{secure_filename(upload.filename)}"
    template_path = _folder() / stored
    try:
        upload.save(template_path)
        with transaction():
            created = execute("INSERT INTO document_templates (name, description, original_name, stored_name, mime_type, field_mapping, uploaded_by) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", (name, request.form.get("description", "").strip() or None, upload.filename, stored, upload.mimetype, mapping, g.user["id"]))
            audit_event("upload", "documents", "document_templates", created.lastrowid, after={"name": name, "original_name": upload.filename, "mime_type": upload.mimetype})
    except Exception:
        template_path.unlink(missing_ok=True)
        raise
    flash("Plantilla cargada. Si es PDF con campos AcroForm, se rellenará automáticamente.", "success")
    return redirect(url_for("documents.index"))


@bp.get("/plantillas/<int:template_id>/generar")
@login_required
@roles_required(*MANAGER_ROLES)
def generate_form(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s AND is_active=1", (template_id,))
    if not template:
        return render_template("error.html", code=404, message="Plantilla no encontrada."), 404
    employees = fetch_all("SELECT id, first_name || ' ' || last_name AS name, identification_number, position FROM employees WHERE status='active' AND deleted_at IS NULL ORDER BY last_name, first_name")
    return render_template("documents/generate.html", template=template, employees=employees)


@bp.post("/plantillas/<int:template_id>/eliminar")
@login_required
@roles_required("admin", "gerencia", "rrhh")
def template_delete(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s", (template_id,))
    if not template:
        flash("Plantilla no encontrada.", "danger")
        return redirect(url_for("documents.index"))
    used = fetch_one("SELECT COUNT(*) AS total FROM generated_documents WHERE template_id=%s", (template_id,))["total"]
    if used:
        execute("UPDATE document_templates SET is_active=0 WHERE id=%s", (template_id,))
        audit_event("archive", "documents", "document_templates", template_id, before={"is_active": template["is_active"]}, after={"is_active": 0}, reason="template_has_generated_documents")
        flash("La plantilla fue archivada porque ya tiene documentos generados. El historial se conserva.", "warning")
    else:
        (_folder() / template["stored_name"]).unlink(missing_ok=True)
        execute("DELETE FROM document_templates WHERE id=%s", (template_id,))
        audit_event("delete", "documents", "document_templates", template_id, before={"name": template["name"], "stored_name": template["stored_name"]})
        flash("Plantilla eliminada correctamente.", "success")
    return redirect(url_for("documents.index"))


@bp.post("/plantillas/<int:template_id>/generar")
@login_required
@roles_required(*MANAGER_ROLES)
def generate(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s AND is_active=1", (template_id,))
    employee = fetch_one("""SELECT e.*, eps.name AS eps_display, arl.name AS arl_display, p.name AS pension_display
        FROM employees e LEFT JOIN reference_items eps ON eps.id=e.eps_reference_id
        LEFT JOIN reference_items arl ON arl.id=e.arl_reference_id LEFT JOIN reference_items p ON p.id=e.pension_fund_reference_id
        WHERE e.id=%s AND e.deleted_at IS NULL""", (request.form.get("employee_id"),))
    if not template or not employee:
        return render_template("error.html", code=404, message="Plantilla o colaborador no encontrado."), 404
    values = _employee_context(employee)
    source_path = _folder() / template["stored_name"]
    if Path(template["original_name"]).suffix.lower() == ".docx":
        filename = secure_filename(f"{template['name']}_{values['full_name']}.pdf")
        stored = f"generated_{g.user['id']}_{employee['id']}_{template_id}_{uuid.uuid4().hex}_{filename}"
        try:
            _docx_to_pdf(source_path, _folder() / stored, values)
        except Exception:
            flash("La plantilla DOCX fue recibida, pero la conversión a PDF requiere que Microsoft Word esté disponible en una sesión de escritorio activa.", "danger")
            return redirect(url_for("documents.generate_form", template_id=template_id))
    elif Path(template["original_name"]).suffix.lower() == ".pdf":
        from pypdf import PdfReader, PdfWriter
        reader = PdfReader(str(source_path))
        form_fields = reader.get_fields() or {}
        if not form_fields:
            flash("Este PDF no tiene campos rellenables AcroForm. Debes cargar una versión editable del formato o configurar posiciones de impresión antes de generarlo.", "danger")
            return redirect(url_for("documents.generate_form", template_id=template_id))
        writer = PdfWriter()
        writer.clone_document_from_reader(reader)
        writer.set_need_appearances_writer()
        mapping = json.loads(template["field_mapping"] or "{}")
        fields = {field: str(values.get(mapping.get(field, field), "") or "") for field in form_fields}
        for page in writer.pages:
            writer.update_page_form_field_values(page, fields, auto_regenerate=False)
        filename = secure_filename(f"{template['name']}_{values['full_name']}.pdf")
        stored = f"generated_{g.user['id']}_{employee['id']}_{template_id}_{uuid.uuid4().hex}_{filename}"
        with ( _folder() / stored).open("wb") as output:
            writer.write(output)
    else:
        source = source_path.read_text(encoding="utf-8")
        rendered = source
        for key, value in values.items():
            rendered = rendered.replace("{{ employee." + key + " }}", html.escape(str(value or ""), quote=True))
        rendered = _wrap_corporate_html_document(f"{template['name']} - {values['full_name']}", rendered)
        filename = secure_filename(f"{template['name']}_{values['full_name']}.html")
        stored = f"generated_{g.user['id']}_{employee['id']}_{template_id}_{uuid.uuid4().hex}_{filename}"
        (_folder() / stored).write_text(rendered, encoding="utf-8")
    generated_path = _folder() / stored
    try:
        with transaction():
            created = execute("INSERT INTO generated_documents (template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s) RETURNING id", (template_id, employee["id"], filename, stored, g.user["id"]))
            audit_event("generate", "documents", "generated_documents", created.lastrowid, metadata={"template_id": template_id, "employee_id": employee["id"], "original_name": filename})
    except Exception:
        generated_path.unlink(missing_ok=True)
        raise
    flash("Documento generado con los datos del colaborador.", "success")
    return redirect(url_for("documents.download_generated", document_id=created.lastrowid))


@bp.get("/generados/<int:document_id>")
@login_required
def download_generated(document_id):
    document = fetch_one("SELECT d.*, e.identification_number FROM generated_documents d JOIN employees e ON e.id=d.employee_id WHERE d.id=%s", (document_id,))
    if not document:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    if not any(row["name"] in MANAGER_ROLES for row in g.get("user_roles", [])) and document["identification_number"] != g.user["username"]:
        return render_template("error.html", code=403, message="No tienes permisos para ver este documento."), 403
    return send_from_directory(_folder(), document["stored_name"], as_attachment=False, download_name=document["original_name"])
