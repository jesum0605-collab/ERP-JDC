import hashlib
import json
import re
import uuid
import zipfile
import html
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, send_file, send_from_directory, url_for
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
    fmt_date_es,
    fmt_doc_id,
    static_img_path,
)
from .utils import access_required, audit_event, has_function, login_required, roles_required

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
    salary_num = float(values.get("base_salary") or 0)
    values["base_salary_formatted"] = fmt_cop(salary_num)
    values["base_salary_words"] = _salary_words_cop(salary_num) if salary_num > 0 else fmt_cop(0)
    values["hire_date_words"] = _date_words(values.get("hire_date") or "") or (values.get("hire_date") or "")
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


# Catálogo oficial extraído del Reglamento Interno de Trabajo (RIT) — Jardines de la Costa S.A.S. (26 ago 2016)
RIT_CLAUSES = [
    ("RIT Art. 47 lit. a)", "Falta leve: retardo hasta de 15 min sin excusa suficiente (1ª–4ª vez)"),
    ("RIT Art. 47 lit. b)", "Falta leve: ausencia en la mañana, tarde o turno sin excusa (1ª–2ª vez)"),
    ("RIT Art. 47 lit. c)", "Falta leve: ausencia total durante el día sin excusa (1ª–2ª vez)"),
    ("RIT Art. 47 lit. d)", "Falta leve: violación leve de obligaciones contractuales o reglamentarias"),
    ("RIT Art. 48 lit. a)", "Falta grave: retardo hasta de 15 min sin excusa por quinta (5ª) vez"),
    ("RIT Art. 48 lit. b)", "Falta grave: ausencia total en la mañana o turno por tercera (3ª) vez"),
    ("RIT Art. 48 lit. c)", "Falta grave: ausencia total durante el día sin excusa por tercera (3ª) vez"),
    ("RIT Art. 48 lit. d)", "Falta grave: violación grave de obligaciones contractuales o reglamentarias"),
    ("RIT Art. 43 num. 1 (CST Art. 58)", "No acatar órdenes e instrucciones según el orden jerárquico"),
    ("RIT Art. 43 num. 3 (CST Art. 58)", "No conservar o restituir en buen estado herramientas, útiles o materiales"),
    ("RIT Art. 43 num. 7 (CST Art. 58)", "Incumplir medidas preventivas de higiene, seguridad o uso de EPP"),
    ("RIT Art. 43 num. 9 (CST Art. 58)", "Falta de orden y presentación en el sitio de trabajo o equipos"),
    ("RIT Art. 43 num. 10 (CST Art. 58)", "Incumplir las consignas y funciones específicas del puesto de trabajo"),
    ("RIT Art. 43 num. 11 (CST Art. 58)", "Trato irrespetuoso hacia usuarios, clientes o visitantes"),
    ("RIT Art. 45 num. 1 (CST Art. 60)", "Sustraer útiles, herramientas o materiales sin permiso de la empresa"),
    ("RIT Art. 45 num. 2 (CST Art. 60)", "Presentarse en estado de embriaguez o bajo influencia de narcóticos"),
    ("RIT Art. 45 num. 4 (CST Art. 60)", "Faltar al trabajo sin justa causa de impedimento o sin permiso"),
    ("RIT Art. 45 num. 5 (CST Art. 60)", "Disminuir intencionalmente el ritmo o suspender labores"),
    ("RIT Art. 45 num. 8 (CST Art. 60)", "Usar útiles o herramientas en fines distintos al trabajo contratado"),
    ("RIT Art. 31", "No avisar enfermedad el mismo día ni someterse a valoración médica"),
    ("RIT Art. 33 Parágrafo (D. 1295/94 Art. 91)", "Grave incumplimiento de normas de prevención de riesgos y SG-SST"),
    ("RIT Art. 38 lit. a)–b)", "Falta de respeto o insubordinación frente a superiores o compañeros"),
    ("RIT Art. 38 lit. i)", "Ausentarse del puesto o frente de trabajo sin orden superior"),
]

# Motivos tipificados (texto, artículo RIT sugerido)
DISCIPLINARY_REASONS = [
    ("Llegada tarde reiterada a la hora de ingreso sin excusa suficiente.", "RIT Art. 47 lit. a)"),
    ("Ausencia parcial en el turno (mañana o tarde) sin excusa ni permiso previo.", "RIT Art. 47 lit. b)"),
    ("Inasistencia total a la jornada laboral sin justa causa ni soporte.", "RIT Art. 47 lit. c)"),
    ("Incumplimiento reiterado de llegadas tarde (quinta vez sin excusa suficiente).", "RIT Art. 48 lit. a)"),
    ("Inasistencia total injustificada reincidente (tercera vez).", "RIT Art. 48 lit. c)"),
    ("Desacato a órdenes o instrucciones impartidas por el superior inmediato.", "RIT Art. 43 num. 1 (CST Art. 58)"),
    ("Incumplimiento de normas de seguridad industrial, salud ocupacional o no uso de EPP.", "RIT Art. 43 num. 7 (CST Art. 58)"),
    ("Daño, pérdida o mal uso de herramientas, maquinaria o materiales asignados.", "RIT Art. 43 num. 3 (CST Art. 58)"),
    ("Incumplimiento de funciones o consignas específicas del frente de trabajo.", "RIT Art. 43 num. 10 (CST Art. 58)"),
    ("Presentarse a laborar en estado de embriaguez o bajo efecto de sustancias psicoactivas.", "RIT Art. 45 num. 2 (CST Art. 60)"),
    ("Uso indebido de herramientas o equipos para fines distintos al trabajo contratado.", "RIT Art. 45 num. 8 (CST Art. 60)"),
    ("No informar enfermedad o incapacidad el mismo día de ocurrencia.", "RIT Art. 31"),
    ("Abandono o retiro del frente de trabajo sin autorización del supervisor.", "RIT Art. 38 lit. i)"),
    ("Conducta irrespetuosa hacia superiores, compañeros o usuarios.", "RIT Art. 38 lit. a)–b)"),
]

MEMO_COMMITMENTS = [
    "Cumplir estrictamente el horario de ingreso y salida fijado por la empresa (RIT Art. 8).",
    "Portar permanentemente los EPP y acatar las normas de seguridad y salud en el trabajo (RIT Art. 33 y 43 num. 7).",
    "Cuidar, conservar y entregar en buen estado las herramientas y equipos asignados (RIT Art. 43 num. 3).",
    "Notificar oportunamente cualquier ausencia, retardo o incapacidad el mismo día al superior inmediato (RIT Art. 31).",
    "Ejecutar con diligencia las órdenes e instrucciones operativas del jefe inmediato (RIT Art. 43 num. 1).",
]

VACATION_NOTES = [
    "Disfrute de vacaciones correspondiente al período causado vigente (RIT Art. 17–23).",
    "Se notifica con la antelación legal establecida de 15 días (RIT Art. 18 / CST Art. 187).",
    "Se dejan herramientas, llaves y pendientes operativos entregados antes de iniciar el descanso.",
    "Período de descanso programado en común acuerdo sin afectar la continuidad del servicio.",
]

RET_NOTES = [
    "El colaborador entrega a paz y salvo herramientas, dotación, EPP y pendientes operativos.",
    "Liquidación final de prestaciones sociales y vacaciones proporcionales en trámite según ley.",
    "Queda pendiente entrega o devolución de elemento asignado para validación de SST/Almacén.",
    "Retiro documentado sin novedades pendientes con el área operativa.",
]

BUILTIN_TEMPLATES = {
    "builtin:JDC-GH-CIT-001": {
        "template_code": "JDC-GH-CIT-001",
        "prefix": "JDC-GH-CIT",
        "title": "CITACIÓN A DILIGENCIA DE DESCARGOS",
        "category": "GESTIÓN HUMANA · PROCESO DISCIPLINARIO",
        "fields": ("event_date", "event_time", "event_place", "reason", "rit_clause", "signer_name", "signer_role"),
        "reason_label": "Hechos objeto de verificación",
        "reason_placeholder": "Describe de forma clara y objetiva los hechos por los cuales se cita a descargos...",
        "reason_required": True,
        "require_validity_notice": False,
    },
    "builtin:JDC-GH-ACT-001": {
        "template_code": "JDC-GH-ACT-001",
        "prefix": "JDC-GH-ACT",
        "title": "ACTA DE DILIGENCIA DE DESCARGOS",
        "category": "GESTIÓN HUMANA · PROCESO DISCIPLINARIO",
        "fields": (
            "event_date", "event_time", "end_time", "event_place",
            "reason", "rit_clause", "qa_pairs", "evidence_notes",
            "employee_statement", "witness_name", "signer_name", "signer_role",
        ),
        "reason_label": "Hechos y cargos formulados por la empresa",
        "reason_placeholder": "Resume los hechos y la conducta presuntamente cometida que se ponen en conocimiento del colaborador...",
        "reason_required": True,
        "require_validity_notice": False,
    },
    "builtin:JDC-GH-SUS-001": {
        "template_code": "JDC-GH-SUS-001",
        "prefix": "JDC-GH-SUS",
        "title": "NOTIFICACIÓN DE SUSPENSIÓN DISCIPLINARIA",
        "category": "GESTIÓN HUMANA · SANCIÓN DISCIPLINARIA",
        "fields": ("start_date", "end_date", "return_date", "days_count", "reason", "rit_clause", "witness_name", "signer_name", "signer_role"),
        "reason_label": "Conducta comprobada y sustento de la sanción",
        "reason_placeholder": "Detalla la falta disciplinaria acreditada tras los descargos y el motivo de la suspensión...",
        "reason_required": True,
        "require_validity_notice": True,
    },
    "builtin:JDC-GH-MEM-001": {
        "template_code": "JDC-GH-MEM-001",
        "prefix": "JDC-GH-MEM",
        "title": "LLAMADO DE ATENCIÓN ESCRITO / MEMORANDO",
        "category": "GESTIÓN HUMANA · SEGUIMIENTO LABORAL",
        "fields": ("event_date", "reason", "rit_clause", "commitments", "signer_name", "signer_role"),
        "reason_label": "Descripción de la novedad o incumplimiento",
        "reason_placeholder": "Explica qué ocurrió, cuándo y cómo afectó la operación o las normas internas...",
        "reason_required": True,
        "require_validity_notice": False,
    },
    "builtin:JDC-GH-VAC-001": {
        "template_code": "JDC-GH-VAC-001",
        "prefix": "JDC-GH-VAC",
        "title": "SOLICITUD Y AUTORIZACIÓN DE VACACIONES",
        "category": "GESTIÓN HUMANA · NOVEDADES DE ESTATUS",
        "fields": ("start_date", "end_date", "return_date", "days_count", "replacement_name", "reason", "signer_name", "signer_role"),
        "reason_label": "Nota adicional (opcional)",
        "reason_placeholder": "Ej. Pendiente entrega de herramienta, período causado 2025-2026...",
        "reason_required": False,
        "require_validity_notice": False,
    },
    "builtin:JDC-GH-RET-001": {
        "template_code": "JDC-GH-RET-001",
        "prefix": "JDC-GH-RET",
        "title": "CONSTANCIA DE RETIRO Y PAZ Y SALVO LABORAL",
        "category": "GESTIÓN HUMANA · DESVINCULACIÓN",
        "fields": ("event_date", "withdrawal_cause", "commitments", "signer_name", "signer_role"),
        "require_validity_notice": True,
    },
    "builtin:JDC-SST-EPP-001": {
        "template_code": "JDC-SST-EPP-001",
        "prefix": "JDC-SST-EPP",
        "title": "ACTA DE ENTREGA DE DOTACIÓN Y EPP",
        "category": "SEGURIDAD Y SALUD EN EL TRABAJO · SST",
        "fields": ("event_date", "epp_items", "signer_name", "signer_role"),
        "require_validity_notice": False,
    },
}


def _next_doc_code(prefix: str) -> str:
    """Genera consecutivo normalizado JDC-AREA-TIPO-YYYY-0001 sin colisiones (incluyendo cotizaciones)."""
    year = date.today().year
    base_pattern = f"{prefix}-{year}-%"
    row = fetch_one("SELECT COUNT(*) AS total FROM generated_documents WHERE doc_code LIKE %s", (base_pattern,))
    q_row = fetch_one("SELECT COUNT(*) AS total FROM quotations WHERE doc_code LIKE %s", (base_pattern,))
    seq = int(row["total"] if row else 0) + int(q_row["total"] if q_row else 0) + 1
    while True:
        candidate = f"{prefix}-{year}-{seq:04d}"
        in_docs = fetch_one("SELECT 1 FROM generated_documents WHERE doc_code = %s", (candidate,))
        in_quots = fetch_one("SELECT 1 FROM quotations WHERE doc_code = %s", (candidate,))
        if in_docs is None and in_quots is None:
            return candidate
        seq += 1


def _official_pdf_filename(doc_code: str, employee, ext: str = "pdf") -> str:
    last_clean = re.sub(r"[^A-Za-z0-9]+", "_", str(employee["last_name"] or "").strip()).strip("_").upper()
    first_clean = re.sub(r"[^A-Za-z0-9]+", "_", str(employee["first_name"] or "").strip()).strip("_").upper()
    person_slug = "_".join(filter(None, [last_clean, first_clean]))[:36] or str(employee["identification_number"])
    return secure_filename(f"{doc_code}_{person_slug}.{ext}")


def _draw_fallback_letterhead(c, width: float, height: float):
    """Membrete vectorial de respaldo con márgenes amplios si la imagen oficial no está disponible."""
    pad_x = 54
    logo = static_img_path("jdc-logo.png")
    tx = pad_x
    if logo.exists():
        c.drawImage(str(logo), pad_x, height - 96, width=46, height=46, preserveAspectRatio=True, mask="auto")
        tx = pad_x + 56
    c.setFont("Helvetica-Bold", 13)
    c.setFillColor(COLOR_PRIMARY)
    c.drawString(tx, height - 62, COMPANY_NAME)
    c.setFont("Helvetica-Bold", 9)
    c.setFillColor(COLOR_SLATE)
    c.drawString(tx, height - 76, COMPANY_NIT)
    c.setFont("Helvetica", 7.5)
    c.setFillColor(COLOR_MUTED)
    c.drawString(tx, height - 88, COMPANY_TAGLINE)
    c.setStrokeColor(COLOR_ACCENT)
    c.setLineWidth(0.8)
    c.line(pad_x, 52, width - pad_x, 52)
    c.setFont("Helvetica-Bold", 8)
    c.setFillColor(COLOR_ACCENT)
    c.drawCentredString(width / 2, 38, f"{COMPANY_ADDRESS} · {COMPANY_CONTACT}")


def _draw_official_letterhead(c, width: float, height: float):
    """Dibuja el membrete oficial con márgenes limpios para evitar bordes pegados o recortes al imprimir."""
    letterhead_img = static_img_path("jdc-letterhead.jpg")
    if letterhead_img.exists():
        pad_x = 46
        pad_top = 40
        pad_bottom = 36
        c.setFillColorRGB(1, 1, 1)
        c.rect(0, 0, width, height, fill=1, stroke=0)
        c.drawImage(
            str(letterhead_img),
            pad_x,
            pad_bottom,
            width=width - (pad_x * 2),
            height=height - pad_top - pad_bottom,
            preserveAspectRatio=False,
        )
    else:
        _draw_fallback_letterhead(c, width, height)


def _draw_validity_notice(c, margin_x: float, text_width: float, y: float, doc_code: str, verif_hash: str = ""):
    """Dibuja la cláusula obligatoria de validez supeditada a firma autorizada."""
    c.saveState()
    box_h = 30
    c.setFillColorRGB(0.975, 0.98, 0.985)
    c.setStrokeColorRGB(0.78, 0.81, 0.85)
    c.setLineWidth(0.6)
    c.roundRect(margin_x, y, text_width, box_h, 3, fill=1, stroke=1)
    c.setFillColorRGB(0.12, 0.16, 0.22)
    c.setFont("Helvetica-Bold", 7.6)
    c.drawString(margin_x + 8, y + 17, "CONDICIÓN DE VALIDEZ: Este documento solo es válido si se encuentra debidamente firmado.")
    c.setFillColorRGB(0.35, 0.40, 0.46)
    c.setFont("Helvetica", 7.2)
    extra = f" · Verificación: {verif_hash}" if verif_hash else ""
    c.drawString(margin_x + 8, y + 7, f"Sin firma autorizada carece de efectos oficiales · Radicado: {doc_code}{extra}")
    c.restoreState()


def _set_pdf_metadata(c, title: str, doc_code: str):
    """Estampa título, autor (quien generó el documento), creador y radicado en los metadatos del PDF."""
    c.setTitle(title)
    try:
        u = g.get("user")
    except RuntimeError:
        u = None
    if u:
        actor = f"{u['full_name']} ({u['username']})" if ("username" in u.keys() and u["username"]) else u["full_name"]
    else:
        actor = "Sistema"
    c.setAuthor(actor)
    c.setCreator(f"RAÍZ ERP · {COMPANY_NAME}")
    c.setSubject(f"Emitido por: {actor} · Radicado: {doc_code}")


def _build_certificate_pdf(output_path, values):
    from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph

    width, height = letter
    c = canvas.Canvas(str(output_path), pagesize=letter)
    doc_code = values.get("reference_code") or "JDC-GH-CER"
    _set_pdf_metadata(c, f"{doc_code} · Certificado Laboral - {values['full_name']}", doc_code)

    # 1. Papel membretado oficial con márgenes amplios (nunca pegado a los bordes)
    _draw_official_letterhead(c, width, height)

    margin_x = 84
    text_width = width - (margin_x * 2)  # 444 pt

    # 2. Cintillo discreto de codificación documental SIG
    c.setFillColorRGB(0.35, 0.40, 0.45)
    c.setFont("Helvetica", 8)
    c.drawRightString(width - margin_x, 608, f"Formato: JDC-GH-CER-001  ·  Radicado: {doc_code}")

    # 3. Título clásico centrado con filete corporativo sobrio
    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", 13.5)
    c.drawCentredString(width / 2, 570, "CERTIFICADO LABORAL")
    c.setStrokeColorRGB(0.024, 0.373, 0.275)
    c.setLineWidth(1.3)
    c.line((width / 2) - 28, 560, (width / 2) + 28, 560)

    # 4. Cuerpo del certificado con espaciado limpio y concordancia gramatical
    styles = getSampleStyleSheet()
    body_style = ParagraphStyle(
        "CertBody",
        parent=styles["Normal"],
        fontName="Helvetica",
        fontSize=10.8,
        leading=17,
        alignment=TA_JUSTIFY,
        textColor=COLOR_INK,
    )

    raw_treatment = str(values.get("treatment") or "el(la) señor(a)").strip()
    treatment = html.escape(raw_treatment)
    t_low = raw_treatment.lower()
    if t_low == "el señor":
        id_word, req_word = "identificado", "del interesado"
    elif t_low == "la señora":
        id_word, req_word = "identificada", "de la interesada"
    else:
        id_word, req_word = "identificado(a)", "del(la) interesado(a)"

    full_name = html.escape(str(values["full_name"]).upper())
    doc_type = html.escape(str(values["document_type"]))
    doc_num = html.escape(fmt_doc_id(values["document"]))
    city = html.escape(str(values["city"]))
    doc_exp_city = (values.get("doc_expedition_city") or "").strip()
    exp_clause = f", expedida en {html.escape(doc_exp_city)}" if doc_exp_city else ""
    hire_date = html.escape(str(values["hire_date"]))
    position = html.escape(str(values["position"]).upper())
    contract_type = html.escape(str(values["contract_type"]))

    salary_clause = ""
    if values.get("include_salary", True) and values.get("salary"):
        salary_clause = f", devengando una asignación básica mensual de {html.escape(str(values['salary']))}"

    destination = (values.get("addressed_to") or "").strip()
    addressed_line = f"Dirigido a: <b>{html.escape(destination.upper())}</b>." if destination else ""

    p1 = (
        f"Mediante la presente certificamos que {treatment} <b>{full_name}</b>, "
        f"{id_word} con {doc_type} número {doc_num}{exp_clause}, "
        f"labora en nuestra empresa desde el {hire_date} hasta la fecha, desempeñando el "
        f"cargo de <b>{position}</b>{salary_clause}, mediante contrato de trabajo {contract_type}."
    )
    p2 = (
        "Durante su vinculación se ha caracterizado por su responsabilidad, honestidad y "
        "cumplimiento en el ejercicio de las funciones asignadas."
    )
    p3 = (
        f"La presente certificación se expide a solicitud {req_word} en la ciudad de "
        f"{city}, {html.escape(str(values['issue_date']))}."
    )

    paragraphs = [p1, p2, p3]
    if addressed_line:
        paragraphs.insert(0, addressed_line)

    cursor_y = 538
    for idx, text in enumerate(paragraphs):
        st = ParagraphStyle("CertAddr", parent=body_style, alignment=TA_LEFT, fontSize=10.2) if (addressed_line and idx == 0) else body_style
        para = Paragraph(text, st)
        _, h = para.wrap(text_width, 260)
        cursor_y -= h
        para.drawOn(c, margin_x, cursor_y)
        cursor_y -= 14

    # 5. Bloque de firma con CAMPO 100% LIBRE sobre la línea (para firma autógrafa o autorizada y sello)
    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica", 10.5)
    atentamente_y = cursor_y - 8
    c.drawString(margin_x, atentamente_y, "Atentamente,")

    # 72 puntos completamente libres y limpios entre "Atentamente," y la línea de firma
    sig_line_y = max(180, atentamente_y - 72)
    c.setStrokeColorRGB(0.12, 0.16, 0.22)
    c.setLineWidth(0.85)
    c.line(margin_x, sig_line_y, margin_x + 235, sig_line_y)

    signer_name = (values.get("signer_name") or "").strip()
    signer_role = (values.get("signer_role") or "Departamento de Recursos Humanos").strip()

    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", 9.8)
    c.drawString(margin_x, sig_line_y - 14, signer_name.upper() if signer_name else "FIRMA AUTORIZADA")
    c.setFont("Helvetica", 9.2)
    c.drawString(margin_x, sig_line_y - 26, signer_role)
    c.setFillColorRGB(0.35, 0.40, 0.45)
    c.setFont("Helvetica", 8.4)
    c.drawString(margin_x, sig_line_y - 38, f"{COMPANY_NAME} · {COMPANY_NIT}")

    # 6. Nota obligatoria: solo es válido si está firmado (mínimo 18 pt libres debajo del texto de firma)
    validity_y = max(94, sig_line_y - 88)
    _draw_validity_notice(c, margin_x, text_width, validity_y, doc_code, values.get("verification_hash", ""))

    c.showPage()
    c.save()


def _build_builtin_template_pdf(output_path, spec: dict, employee, form_data: dict, doc_code: str):
    """Genera actas, citaciones, suspensiones, vacaciones, paz y salvo y entrega de EPP en PDF membretado oficial."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_JUSTIFY, TA_LEFT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, Table, TableStyle

    width, height = letter
    c = canvas.Canvas(str(output_path), pagesize=letter)
    full_name = f"{employee['first_name']} {employee['last_name']}".strip().upper()
    doc_num = fmt_doc_id(employee["identification_number"])
    position = (employee["position"] or "COLABORADOR OPERATIVO").strip().upper()
    hire_str = fmt_date_es(employee["hire_date"]) if employee["hire_date"] else "Registrada en expediente"
    today_iso = date.today().isoformat()
    today_es = fmt_date_es(today_iso)

    _set_pdf_metadata(c, f"{doc_code} · {spec['title']} - {full_name}", doc_code)
    _draw_official_letterhead(c, width, height)

    margin_x = 68
    text_width = width - (margin_x * 2)  # 476 pt
    brand_hex = colors.HexColor("#065F46")

    # Encabezado de control SIG
    c.setFillColorRGB(0.024, 0.373, 0.275)
    c.setFont("Helvetica-Bold", 7.6)
    c.drawString(margin_x, 616, spec["category"])
    c.setFillColorRGB(0.35, 0.40, 0.45)
    c.setFont("Helvetica", 8)
    c.drawRightString(width - margin_x, 616, f"Formato: {spec['template_code']}  ·  Radicado: {doc_code}")

    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", 12.5)
    c.drawCentredString(width / 2, 593, spec["title"])
    c.setStrokeColorRGB(0.024, 0.373, 0.275)
    c.setLineWidth(1.1)
    c.line((width / 2) - 34, 585, (width / 2) + 34, 585)

    styles = getSampleStyleSheet()
    body_st = ParagraphStyle("TplBody", parent=styles["Normal"], fontName="Helvetica", fontSize=9.6, leading=14.2, alignment=TA_JUSTIFY, textColor=COLOR_INK)
    lbl_st = ParagraphStyle("TplLbl", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.2, leading=9.2, textColor=COLOR_MUTED)
    val_st = ParagraphStyle("TplVal", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.6, leading=11.2, textColor=COLOR_INK)
    sec_st = ParagraphStyle("TplSec", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=9.4, leading=13, alignment=TA_LEFT, textColor=brand_hex)

    # Ficha resumen del colaborador
    meta_rows = [
        [
            [Paragraph("COLABORADOR", lbl_st), Paragraph(html.escape(full_name), val_st)],
            [Paragraph("DOCUMENTO", lbl_st), Paragraph(f"C.C. {html.escape(doc_num)}", val_st)],
            [Paragraph("FECHA DE EMISIÓN", lbl_st), Paragraph(html.escape(today_es), val_st)],
        ],
        [
            [Paragraph("CARGO", lbl_st), Paragraph(html.escape(position), val_st)],
            [Paragraph("FECHA DE INGRESO", lbl_st), Paragraph(html.escape(str(hire_str)), val_st)],
            [Paragraph("RADICADO OFICIAL", lbl_st), Paragraph(html.escape(doc_code), val_st)],
        ],
    ]
    col_w = [text_width * 0.44, text_width * 0.28, text_width * 0.28]
    meta_tbl = Table(meta_rows, colWidths=col_w)
    meta_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
        ("LINEABOVE", (0, 0), (-1, 0), 1.4, brand_hex),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    _, mh = meta_tbl.wrap(text_width, 120)
    cursor_y = 574 - mh
    meta_tbl.drawOn(c, margin_x, cursor_y)
    cursor_y -= 14

    def ensure_space(needed_h: float, reserve_footer: float = 96.0):
        nonlocal cursor_y
        if cursor_y - needed_h < reserve_footer:
            c.showPage()
            _draw_official_letterhead(c, width, height)
            c.setFillColorRGB(0.35, 0.40, 0.45)
            c.setFont("Helvetica", 7.5)
            c.drawRightString(width - margin_x, 616, f"{spec['template_code']}  ·  Radicado: {doc_code}  ·  (cont.)")
            cursor_y = 594

    def draw_block(flowable, gap=10):
        nonlocal cursor_y
        _, h = flowable.wrap(text_width, 500)
        ensure_space(h + 4, 96.0)
        cursor_y -= h
        flowable.drawOn(c, margin_x, cursor_y)
        cursor_y -= gap

    tcode = spec["template_code"]
    ev_date = html.escape(fmt_date_es((form_data.get("event_date") or today_iso).strip()))
    ev_time = html.escape((form_data.get("event_time") or "08:00 a. m.").strip())
    end_time = html.escape((form_data.get("end_time") or "").strip())
    ev_place = html.escape((form_data.get("event_place") or "Oficina Administrativa · Jardines de la Costa S.A.S.").strip())
    raw_start = (form_data.get("start_date") or today_iso).strip()
    raw_end = (form_data.get("end_date") or raw_start).strip()
    raw_ret = (form_data.get("return_date") or raw_end).strip()
    start_d = html.escape(fmt_date_es(raw_start))
    end_d = html.escape(fmt_date_es(raw_end))
    ret_d = html.escape(fmt_date_es(raw_ret))
    days_cnt = html.escape(str(form_data.get("days_count") or "1").strip())
    rit_clause_sel = (form_data.get("rit_clause") or "").strip()
    rit_clause_extra = (form_data.get("rit_clause_extra") or "").strip()
    rit_clause = html.escape(rit_clause_extra if rit_clause_sel == "__extra__" else rit_clause_sel)

    reason_sel = (form_data.get("reason_preset") or "").strip()
    reason_extra = (form_data.get("reason") or "").strip()
    if reason_sel and reason_sel != "__extra__":
        reason_raw = f"{reason_sel} {reason_extra}".strip() if reason_extra else reason_sel
    else:
        reason_raw = (reason_extra or form_data.get("withdrawal_cause") or "").strip()
    reason = html.escape(reason_raw or "Hechos / novedad reportada en operación.")

    evidence = html.escape((form_data.get("evidence_notes") or "").strip())
    statement = html.escape((form_data.get("employee_statement") or "").strip())

    commits_sel = (form_data.get("commitments_preset") or "").strip()
    commits_extra = (form_data.get("commitments") or "").strip()
    if commits_sel and commits_sel != "__extra__":
        commits_raw = f"{commits_sel} {commits_extra}".strip() if commits_extra else commits_sel
    else:
        commits_raw = commits_extra
    commits = html.escape(commits_raw)
    repl_name = html.escape((form_data.get("replacement_name") or "No requiere / Por asignar").strip())
    witness = (form_data.get("witness_name") or "").strip()
    signer_name = (form_data.get("signer_name") or "").strip()
    signer_role = (form_data.get("signer_role") or "Departamento de Recursos Humanos").strip()

    # Pares de preguntas y respuestas para el Acta de Descargos
    questions = form_data.getlist("qa_question") if hasattr(form_data, "getlist") else []
    answers = form_data.getlist("qa_answer") if hasattr(form_data, "getlist") else []
    qa_pairs = []
    for idx_q in range(max(len(questions), len(answers))):
        q_txt = (questions[idx_q] if idx_q < len(questions) else "").strip()
        a_txt = (answers[idx_q] if idx_q < len(answers) else "").strip()
        if q_txt or a_txt:
            qa_pairs.append((html.escape(q_txt), html.escape(a_txt)))

    signers = [
        {"title": signer_name.upper() if signer_name else "FIRMA AUTORIZADA EMPRESA", "subtitle": signer_role},
        {"title": full_name, "subtitle": f"Colaborador · C.C. {doc_num}"},
    ]

    if tcode == "JDC-GH-CIT-001":
        draw_block(Paragraph(
            f"Por medio de la presente, <b>{COMPANY_NAME}</b> cita formalmente al(la) colaborador(a) <b>{full_name}</b> "
            f"para asistir a diligencia de descargos el día <b>{ev_date}</b> a las <b>{ev_time}</b> en <b>{ev_place}</b>, "
            "con el fin de escuchar su versión frente a los siguientes hechos:", body_st))
        draw_block(Paragraph("1. RELACIÓN DE HECHOS OBJETO DE VERIFICACIÓN", sec_st), gap=4)
        draw_block(Paragraph(reason, body_st))
        if rit_clause:
            draw_block(Paragraph(f"<b>Norma / Reglamento Interno presuntamente vulnerado:</b> {rit_clause}", body_st))
        draw_block(Paragraph(
            "Se le informa que durante la diligencia podrá ejercer plenamente su derecho a la defensa, controvertir pruebas, "
            "aportar los soportes documentales que estime pertinentes y, si lo desea, asistir acompañado(a) por dos (2) compañeros de trabajo.",
            body_st))

    elif tcode == "JDC-GH-ACT-001":
        small_st = ParagraphStyle("TplSmall", parent=body_st, fontSize=8.6, leading=11.8)
        def draw_blank_lines(count=2, step=14):
            nonlocal cursor_y
            for _ in range(count):
                cursor_y -= step
                c.setStrokeColorRGB(0.75, 0.78, 0.82)
                c.setLineWidth(0.5)
                c.line(margin_x, cursor_y, width - margin_x, cursor_y)
            cursor_y -= 6

        draw_block(Paragraph(
            f"En Cartagena de Indias, siendo las <b>{ev_time}</b> del día <b>{ev_date}</b>, reunidos en <b>{ev_place}</b>, "
            f"se da apertura a la diligencia de descargos del(la) colaborador(a) <b>{full_name}</b>, garantizando el debido proceso y el derecho a la defensa.",
            small_st), gap=7)

        draw_block(Paragraph("1. HECHOS Y CARGOS FORMULADOS", sec_st), gap=3)
        draw_block(Paragraph(reason, small_st), gap=4)
        if rit_clause:
            draw_block(Paragraph(f"<b>Norma / Reglamento Interno presuntamente vulnerado:</b> {rit_clause}", small_st), gap=6)

        draw_block(Paragraph("2. DESARROLLO DE LA DILIGENCIA (PREGUNTAS Y RESPUESTAS)", sec_st), gap=3)
        if qa_pairs:
            for idx_q, (q_txt, a_txt) in enumerate(qa_pairs, 1):
                qa_tbl = Table(
                    [[
                        Paragraph(f"<b>P{idx_q}:</b> {q_txt or '_______________________________________'}", small_st),
                        Paragraph(f"<b>R{idx_q}:</b> {a_txt or '_______________________________________'}", small_st),
                    ]],
                    colWidths=[text_width * 0.44, text_width * 0.56],
                )
                qa_tbl.setStyle(TableStyle([
                    ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#FCFDFF")),
                    ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#CBD5E1")),
                    ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
                    ("TOPPADDING", (0, 0), (-1, -1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                    ("LEFTPADDING", (0, 0), (-1, -1), 5),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                    ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ]))
                draw_block(qa_tbl, gap=4)
            cursor_y -= 4
        else:
            draw_block(Paragraph("<b>Pregunta 1 / Respuesta:</b>", small_st), gap=2)
            draw_blank_lines(2, 13)
            draw_block(Paragraph("<b>Pregunta 2 / Respuesta:</b>", small_st), gap=2)
            draw_blank_lines(2, 13)

        if evidence:
            draw_block(Paragraph("3. PRUEBAS Y SOPORTES APORTADOS", sec_st), gap=3)
            draw_block(Paragraph(evidence, small_st), gap=6)

        free_title = "4. VERSIÓN LIBRE FINAL / OBSERVACIONES" if evidence else "3. VERSIÓN LIBRE FINAL / OBSERVACIONES"
        draw_block(Paragraph(free_title, sec_st), gap=3)
        if statement:
            draw_block(Paragraph(statement, small_st), gap=6)
        else:
            draw_blank_lines(2, 13)

        close_txt = f"siendo las <b>{end_time}</b>" if end_time else "siendo las ______:______"
        draw_block(Paragraph(
            f"No siendo otro el objeto de la presente diligencia, se lee y firma en constancia por quienes en ella intervinieron, {close_txt}.",
            small_st), gap=6)
        signers.append({"title": witness.upper() if witness else "TESTIGO / ACOMPAÑANTE", "subtitle": "Nombre y C.C. del testigo"})

    elif tcode == "JDC-GH-SUS-001":
        draw_block(Paragraph(
            f"Una vez agotado el procedimiento disciplinario correspondiente y valoradas las pruebas obrantes, "
            f"<b>{COMPANY_NAME}</b> notifica al(la) colaborador(a) <b>{full_name}</b> la decisión de aplicar una "
            f"<b>SUSPENSIÓN DISCIPLINARIA DEL CONTRATO DE TRABAJO</b> por término de <b>{days_cnt} día(s)</b>, "
            "de conformidad con el Reglamento Interno de Trabajo y los artículos 51, 53 y 112 del Código Sustantivo del Trabajo.", body_st))
        draw_block(Paragraph("1. CONDUCTA Y SUSTENTO DE LA MEDIDA", sec_st), gap=4)
        draw_block(Paragraph(reason, body_st))
        if rit_clause:
            draw_block(Paragraph(f"<b>Norma / Reglamento Interno aplicado:</b> {rit_clause}", body_st))
        draw_block(Paragraph("2. VIGENCIA DE LA SUSPENSIÓN Y REINTEGRO", sec_st), gap=5)
        sus_tbl = Table(
            [
                [
                    [Paragraph("INICIO DE SUSPENSIÓN", lbl_st), Paragraph(start_d, val_st)],
                    [Paragraph("FIN DE SUSPENSIÓN", lbl_st), Paragraph(end_d, val_st)],
                    [Paragraph("DURACIÓN", lbl_st), Paragraph(f"{days_cnt} día(s)", val_st)],
                    [Paragraph("REINTEGRO OBLIGATORIO", lbl_st), Paragraph(ret_d, val_st)],
                ]
            ],
            colWidths=[text_width * 0.27, text_width * 0.27, text_width * 0.19, text_width * 0.27],
        )
        sus_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ]))
        draw_block(sus_tbl, gap=8)
        draw_block(Paragraph(
            "Nota: Una vez firmada, esta notificación constituye el soporte obligatorio para validar el cambio a estatus "
            "<i>Suspendido</i> y aplicar los efectos legales en la liquidación de nómina del corte.", body_st))
        signers.append({"title": witness.upper() if witness else "TESTIGO (SI APLICA)", "subtitle": "Constancia de notificación"})

    elif tcode == "JDC-GH-MEM-001":
        draw_block(Paragraph(
            f"Por medio del presente documento, <b>{COMPANY_NAME}</b> realiza un <b>LLAMADO DE ATENCIÓN ESCRITO</b> "
            f"al(la) colaborador(a) <b>{full_name}</b> con ocasión de los hechos registrados en fecha <b>{ev_date}</b>:", body_st))
        draw_block(Paragraph("1. DESCRIPCIÓN DE LA NOVEDAD O INCUMPLIMIENTO", sec_st), gap=4)
        draw_block(Paragraph(reason, body_st))
        if rit_clause:
            draw_block(Paragraph(f"<b>Referencia normativa (Reglamento Interno de Trabajo):</b> {rit_clause}", body_st))
        draw_block(Paragraph("2. COMPROMISOS Y EXHORTACIÓN DE MEJORA", sec_st), gap=4)
        draw_block(Paragraph(
            commits or "Se exhorta al(la) colaborador(a) a dar cumplimiento estricto a los procedimientos operativos, horarios y normas SST vigentes. Copia del presente memorando reposará en su hoja de vida.",
            body_st))

    elif tcode == "JDC-GH-VAC-001":
        draw_block(Paragraph(
            f"Mediante la presente acta se formaliza la solicitud y autorización de disfrute de vacaciones remuneradas "
            f"del(la) colaborador(a) <b>{full_name}</b>, conforme al artículo 186 del Código Sustantivo del Trabajo:", body_st))
        draw_block(Paragraph("1. PERÍODO AUTORIZADO Y COBERTURA OPERATIVA", sec_st), gap=5)
        vac_tbl = Table(
            [
                [
                    [Paragraph("FECHA DE INICIO", lbl_st), Paragraph(start_d, val_st)],
                    [Paragraph("FECHA DE TERMINACIÓN", lbl_st), Paragraph(end_d, val_st)],
                    [Paragraph("TOTAL DÍAS", lbl_st), Paragraph(f"{days_cnt} día(s)", val_st)],
                    [Paragraph("FECHA DE REINTEGRO", lbl_st), Paragraph(ret_d, val_st)],
                ],
                [
                    [Paragraph("COBERTURA / REEMPLAZO OPERATIVO", lbl_st), Paragraph(repl_name, val_st)],
                    "", "", "",
                ],
            ],
            colWidths=[text_width * 0.27, text_width * 0.27, text_width * 0.19, text_width * 0.27],
        )
        vac_tbl.setStyle(TableStyle([
            ("SPAN", (0, 1), (3, 1)),
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#A7F3D0")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#A7F3D0")),
            ("TOPPADDING", (0, 0), (-1, -1), 5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ]))
        draw_block(vac_tbl, gap=8)
        if reason_raw:
            draw_block(Paragraph(f"<b>Observaciones:</b> {reason}", body_st), gap=8)
        draw_block(Paragraph(
            "IMPORTANTE: Este formato debidamente firmado debe cargarse como soporte en el módulo de Novedades de Nómina "
            "para aprobar y activar el cambio de estatus del colaborador a 'En vacaciones'.", body_st))
        signers = [
            {"title": full_name, "subtitle": f"Solicitante · C.C. {doc_num}"},
            {"title": "COORDINACIÓN / JEFE INMEDIATO", "subtitle": "Visto bueno operativo"},
            {"title": signer_name.upper() if signer_name else "RECURSOS HUMANOS / GERENCIA", "subtitle": signer_role},
        ]

    elif tcode == "JDC-GH-RET-001":
        draw_block(Paragraph(
            f"Se deja constancia formal de la finalización del vínculo laboral y verificación de entrega de cargo del(la) colaborador(a) "
            f"<b>{full_name}</b> con fecha efectiva de retiro <b>{ev_date}</b>. Motivo / causal registrada: <b>{reason}</b>.", body_st))
        cb = '<font name="ZapfDingbats" size="8.5">o</font>'
        paz_rows = [
            [Paragraph("<b>ÁREA / ELEMENTO VERIFICADO</b>", lbl_st), Paragraph("<b>ESTADO (PAZ Y SALVO)</b>", lbl_st), Paragraph("<b>OBSERVACIÓN / FIRMA ÁREA</b>", lbl_st)],
            [Paragraph("Herramientas menores, llaves y equipos asignados", body_st), Paragraph(f"{cb} Entregado &nbsp;&nbsp; {cb} N/A", body_st), Paragraph("", body_st)],
            [Paragraph("Elementos de Protección Personal (EPP) y carné", body_st), Paragraph(f"{cb} Entregado &nbsp;&nbsp; {cb} N/A", body_st), Paragraph("", body_st)],
            [Paragraph("Soportes operativos, informes y pendientes de frente", body_st), Paragraph(f"{cb} Al día &nbsp;&nbsp; {cb} N/A", body_st), Paragraph("", body_st)],
            [Paragraph("Anticipos, préstamos o saldos contables", body_st), Paragraph(f"{cb} Paz y salvo &nbsp;&nbsp; {cb} Descontar", body_st), Paragraph("", body_st)],
        ]
        pt = Table(paz_rows, colWidths=[text_width * 0.44, text_width * 0.28, text_width * 0.28])
        pt.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ECFDF5")),
            ("BACKGROUND", (0, 2), (-1, 2), colors.HexColor("#F8FAFC")),
            ("BACKGROUND", (0, 4), (-1, 4), colors.HexColor("#F8FAFC")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
            ("TOPPADDING", (0, 0), (-1, -1), 5.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 5.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ]))
        draw_block(pt, gap=10)
        if commits:
            draw_block(Paragraph(f"Observaciones adicionales: {commits}", body_st))
        signers = [
            {"title": full_name, "subtitle": f"Colaborador saliente · C.C. {doc_num}"},
            {"title": "COORDINACIÓN / SST", "subtitle": "Verificación de equipos y retiro"},
            {"title": signer_name.upper() if signer_name else "RECURSOS HUMANOS", "subtitle": signer_role},
        ]

    elif tcode == "JDC-SST-EPP-001":
        draw_block(Paragraph(
            f"En cumplimiento del Sistema de Gestión de Seguridad y Salud en el Trabajo (SG-SST), en fecha <b>{ev_date}</b> "
            f"se hace entrega formal al(la) colaborador(a) <b>{full_name}</b> de los siguientes elementos de dotación y protección personal:", body_st))
        raw_items = [ln.strip() for ln in (form_data.get("epp_items") or "").splitlines() if ln.strip()]
        if not raw_items:
            raw_items = [
                "Camisa y pantalón de dotación operativa · Cant: 2 · Estado: Nuevo",
                "Botas de seguridad con puntera · Cant: 1 par · Estado: Nuevo",
                "Guantes de carnaza / protección · Cant: 1 par · Estado: Nuevo",
                "Gafas de seguridad y protección auditiva · Cant: 1 kit · Estado: Nuevo",
            ]
        cb = '<font name="ZapfDingbats" size="8.5">o</font>'
        epp_rows = [[Paragraph("<b>ÍTEM</b>", lbl_st), Paragraph("<b>DESCRIPCIÓN DEL ELEMENTO / TALLA / CANTIDAD</b>", lbl_st), Paragraph("<b>RECIBIDO</b>", lbl_st)]]
        for i, line_txt in enumerate(raw_items, 1):
            epp_rows.append([Paragraph(str(i), body_st), Paragraph(html.escape(line_txt), body_st), Paragraph(f"{cb} Conforme", body_st)])
        et = Table(epp_rows, colWidths=[34, text_width - 124, 90], repeatRows=1)
        epp_style = [
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#ECFDF5")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#CBD5E1")),
            ("TOPPADDING", (0, 0), (-1, -1), 4.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ]
        for r_i in range(2, len(epp_rows), 2):
            epp_style.append(("BACKGROUND", (0, r_i), (-1, r_i), colors.HexColor("#F8FAFC")))
        et.setStyle(TableStyle(epp_style))
        avail_epp_h = max(90, cursor_y - 98)
        epp_parts = et.split(text_width, avail_epp_h)
        for p_idx, part in enumerate(epp_parts):
            if p_idx > 0:
                c.showPage()
                _draw_official_letterhead(c, width, height)
                c.setFillColorRGB(0.35, 0.40, 0.45)
                c.setFont("Helvetica", 7.5)
                c.drawRightString(width - margin_x, 616, f"{spec['template_code']}  ·  Radicado: {doc_code}  ·  (cont.)")
                cursor_y = 594
            _, eh = part.wrap(text_width, 520)
            cursor_y -= eh
            part.drawOn(c, margin_x, cursor_y)
        cursor_y -= 8
        draw_block(Paragraph(
            "El(la) colaborador(a) se compromete a utilizar permanentemente los EPP durante su jornada laboral, cuidarlos y reportar oportunamente su deterioro.",
            body_st))
        signers = [
            {"title": full_name, "subtitle": f"Recibí a conformidad · C.C. {doc_num}"},
            {"title": signer_name.upper() if signer_name else "RESPONSABLE SST / ALMACÉN", "subtitle": signer_role or "Seguridad y Salud en el Trabajo"},
        ]

    # Bloques de firma con CAMPO 100% LIBRE (58 pt limpios encima de cada línea, salto de página si no cabe)
    needs_validity = bool(spec.get("require_validity_notice", False))
    min_sig_y = 168 if needs_validity else 118
    if cursor_y - 58 < min_sig_y:
        c.showPage()
        _draw_official_letterhead(c, width, height)
        c.setFillColorRGB(0.35, 0.40, 0.45)
        c.setFont("Helvetica", 7.5)
        c.drawRightString(width - margin_x, 616, f"{spec['template_code']}  ·  Radicado: {doc_code}  ·  Firmas")
        cursor_y = 560

    sig_count = len(signers)
    gap_x = 16
    sig_w = (text_width - gap_x * (sig_count - 1)) / sig_count
    sig_line_y = max(min_sig_y, min(cursor_y - 58, 235 if cursor_y < 360 else cursor_y - 68))

    def _fit_text(text: str, font_name: str, base_size: float, max_w: float) -> tuple[str, float]:
        txt = (text or "").strip()
        size = base_size
        while size > 6.2 and c.stringWidth(txt, font_name, size) > max_w:
            size -= 0.3
        while len(txt) > 3 and c.stringWidth(txt, font_name, size) > max_w:
            txt = txt[:-4].rstrip() + "…"
        return txt, size

    for idx, sg in enumerate(signers):
        sx = margin_x + idx * (sig_w + gap_x)
        c.setStrokeColorRGB(0.15, 0.19, 0.25)
        c.setLineWidth(0.8)
        c.line(sx, sig_line_y, sx + sig_w, sig_line_y)
        c.setFillColorRGB(0.06, 0.09, 0.14)
        title_txt, t_size = _fit_text(sg["title"], "Helvetica-Bold", 8.2, sig_w - 2)
        c.setFont("Helvetica-Bold", t_size)
        c.drawString(sx, sig_line_y - 12, title_txt)
        c.setFillColorRGB(0.35, 0.40, 0.45)
        sub_txt, s_size = _fit_text(sg["subtitle"], "Helvetica", 7.6, sig_w - 2)
        c.setFont("Helvetica", s_size)
        c.drawString(sx, sig_line_y - 23, sub_txt)

    if needs_validity:
        verif_hash = hashlib.sha256(f"{doc_code}|{employee['identification_number']}|{today_iso}".encode("utf-8")).hexdigest()[:12].upper()
        _draw_validity_notice(c, margin_x, text_width, max(88, sig_line_y - 74), doc_code, verif_hash)

    c.showPage()
    c.save()


@bp.get("")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def index():
    templates = fetch_all(
        """
        SELECT t.*, u.full_name AS uploader
        FROM document_templates t
        LEFT JOIN users u ON u.id=t.uploaded_by
        WHERE t.is_active=1
        ORDER BY CASE WHEN t.stored_name LIKE 'builtin:%' THEN 0 ELSE 1 END, t.template_code, t.name
        """
    )
    generated = fetch_all(
        """
        SELECT d.*, t.name AS template_name, t.template_code,
               e.first_name || ' ' || e.last_name AS employee_name,
               e.identification_number,
               ug.full_name AS generated_by_name,
               ug.username AS generated_by_username
        FROM generated_documents d
        JOIN document_templates t ON t.id=d.template_id
        JOIN employees e ON e.id=d.employee_id
        LEFT JOIN users ug ON ug.id=d.generated_by
        ORDER BY d.created_at DESC, d.id DESC LIMIT 100
        """
    )
    return render_template("documents/index.html", templates=templates, generated=generated)


@bp.route("/certificado-laboral", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def labor_certificate():
    employees = fetch_all("""SELECT id, first_name || ' ' || last_name AS name, identification_number,
        document_type, position, hire_date, base_salary, sex FROM employees
        WHERE status IN ('active', 'vacation', 'incapacitated') AND deleted_at IS NULL ORDER BY last_name, first_name""")
    today_iso = date.today().isoformat()
    if request.method == "POST":
        employee = fetch_one("SELECT * FROM employees WHERE id=%s AND status IN ('active', 'vacation', 'incapacitated') AND deleted_at IS NULL", (request.form.get("employee_id"),))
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
        ref_code = _next_doc_code("JDC-GH-CER")
        verif_hash = hashlib.sha256(f"{ref_code}|{employee['identification_number']}|{issue_raw}|{salary_value}".encode("utf-8")).hexdigest()[:12].upper()
        values = {
            "full_name": f"{employee['first_name']} {employee['last_name']}".strip(),
            "treatment": request.form.get("treatment", "el(la) señor(a)").strip() or "el(la) señor(a)",
            "document_type": (request.form.get("document_type") or employee["document_type"] or "cédula de ciudadanía").strip(),
            "document": employee["identification_number"],
            "doc_expedition_city": request.form.get("doc_expedition_city", "").strip(),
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
        filename = _official_pdf_filename(ref_code, employee, "pdf")
        stored = f"{ref_code}_{uuid.uuid4().hex[:8]}_{filename}"
        output_path = _folder() / stored
        try:
            _build_certificate_pdf(output_path, values)
            with transaction():
                template = fetch_one("SELECT id FROM document_templates WHERE stored_name='certificate-base' OR name='Certificado laboral (formulario)' ORDER BY id LIMIT 1")
                if template:
                    template_id = template["id"]
                    execute("UPDATE document_templates SET is_active=1, template_code='JDC-GH-CER-001' WHERE id=%s", (template_id,))
                else:
                    template_id = execute("INSERT INTO document_templates (template_code, name, description, original_name, stored_name, mime_type, uploaded_by) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id", ("JDC-GH-CER-001", "Certificado laboral (formulario)", "Certificación oficial en papelería membretada", "JDC-GH-CER-001_Certificado_Laboral.pdf", "certificate-base", "application/pdf", g.user["id"])).lastrowid
                created = execute("INSERT INTO generated_documents (doc_code, template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id", (ref_code, template_id, employee["id"], filename, stored, g.user["id"]))
                audit_event("generate", "documents", "generated_documents", created.lastrowid, metadata={"doc_code": ref_code, "template_id": template_id, "employee_id": employee["id"], "original_name": filename, "verification_hash": verif_hash})
        except Exception:
            output_path.unlink(missing_ok=True)
            raise
        flash(f"Certificado laboral {ref_code} generado correctamente.", "success")
        return redirect(url_for("documents.download_generated", document_id=created.lastrowid))
    return render_template("documents/certificate_form.html", employees=employees, current_date=today_iso)


def _parse_custom_fields(raw_json) -> list[dict]:
    if not raw_json:
        return []
    try:
        data = json.loads(raw_json) if isinstance(raw_json, str) else raw_json
    except (TypeError, json.JSONDecodeError):
        return []
    if not isinstance(data, list):
        return []
    allowed_types = {"text", "textarea", "date", "number"}
    cleaned = []
    seen = set()
    for item in data:
        if not isinstance(item, dict):
            continue
        label = str(item.get("label") or "").strip()
        raw_key = str(item.get("key") or label).strip().lower()
        key = re.sub(r"[^a-z0-9_]+", "_", raw_key).strip("_")[:32]
        if not key or not label or key in seen:
            continue
        seen.add(key)
        ftype = str(item.get("type") or "text").strip().lower()
        if ftype not in allowed_types:
            ftype = "text"
        cleaned.append({
            "key": key,
            "label": label,
            "type": ftype,
            "required": bool(item.get("required")),
        })
    return cleaned


def _build_custom_template_pdf(output_path, template, employee, form_data, doc_code: str):
    """Genera un PDF oficial membretado a partir de una plantilla creada con nombre, texto y campos."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.lib.enums import TA_JUSTIFY
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph

    width, height = letter
    margin_x = 68
    text_width = width - (margin_x * 2)  # 476 pt — idéntico a plantillas SIG oficiales
    today_iso = date.today().isoformat()
    city = (form_data.get("city") or "Cartagena de Indias").strip() or "Cartagena de Indias"

    emp_ctx = _employee_context(employee)
    custom_fields = _parse_custom_fields(template["custom_fields_json"])
    emp_sex = (str(emp_ctx.get("sex") or "")).strip().upper()
    tratamiento = "el señor" if emp_sex == "M" else ("la señora" if emp_sex == "F" else "el(la) señor(a)")
    replacements = {
        "tratamiento": tratamiento,
        "nombre": emp_ctx.get("full_name") or "",
        "full_name": emp_ctx.get("full_name") or "",
        "cedula": emp_ctx.get("document") or "",
        "document": emp_ctx.get("document") or "",
        "tipo_documento": emp_ctx.get("document_type") or "cédula de ciudadanía",
        "cargo": emp_ctx.get("position") or "Colaborador Operativo",
        "position": emp_ctx.get("position") or "Colaborador Operativo",
        "salario": _salary_words_cop(float(emp_ctx.get("base_salary") or 0)),
        "salario_numero": fmt_cop(float(emp_ctx.get("base_salary") or 0)),
        "fecha_ingreso": emp_ctx.get("hire_date_words") or str(emp_ctx.get("hire_date") or ""),
        "hire_date": emp_ctx.get("hire_date_words") or str(emp_ctx.get("hire_date") or ""),
        "fecha_actual": _issue_date_words(today_iso),
        "hoy": fmt_date_es(today_iso),
        "ciudad": city,
        "eps": emp_ctx.get("eps_display") or emp_ctx.get("eps") or "N/A",
        "arl": emp_ctx.get("arl_display") or emp_ctx.get("arl") or "N/A",
        "pension": emp_ctx.get("pension_display") or emp_ctx.get("pension_fund") or "N/A",
        "correo": emp_ctx.get("email") or "",
        "celular": emp_ctx.get("phone") or "",
        "radicado": doc_code,
    }
    for cf in custom_fields:
        val = (form_data.get(f"cf_{cf['key']}") or "").strip()
        if cf["type"] == "date" and val:
            val = _date_words(val) or val
        replacements[cf["key"]] = val

    def render_tokens(raw_text: str) -> str:
        lines = []
        for raw_ln in (raw_text or "").split("\n"):
            stripped = raw_ln.strip()
            bullet_prefix = ""
            if stripped.startswith("- ") or stripped.startswith("• "):
                bullet_prefix = "&bull; &nbsp;"
                raw_ln = stripped[2:]
            safe_ln = html.escape(raw_ln)

            def _sub(match):
                k = match.group(1).strip().lower()
                return html.escape(str(replacements.get(k, "")))

            safe_ln = re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _sub, safe_ln)
            safe_ln = re.sub(r"\{\s*([a-zA-Z0-9_]+)\s*\}", _sub, safe_ln)
            safe_ln = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe_ln)
            lines.append(bullet_prefix + safe_ln)
        return "<br/>".join(lines)

    c = canvas.Canvas(str(output_path), pagesize=letter)
    _set_pdf_metadata(c, f"{doc_code} · {template['name']} - {emp_ctx.get('full_name', '')}", doc_code)
    _draw_official_letterhead(c, width, height)

    from reportlab.platypus import Table, TableStyle

    # Encabezado alineado al área segura del membrete (ink superior hasta y=669)
    code_label = template["template_code"] or (template["prefix_code"] or "JDC-GH-DOC")
    c.setFillColorRGB(0.024, 0.373, 0.275)
    c.setFont("Helvetica-Bold", 7.6)
    c.drawString(margin_x, 616, "GESTIÓN DOCUMENTAL · FORMATO INSTITUCIONAL")
    c.setFillColorRGB(0.35, 0.40, 0.45)
    c.setFont("Helvetica", 8.0)
    c.drawRightString(width - margin_x, 616, f"Formato: {code_label}  ·  Radicado: {doc_code}")

    title_str = (template["name"] or "DOCUMENTO OFICIAL").upper()
    title_size = 11.2 if len(title_str) > 46 else 12.5
    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", title_size)
    c.drawCentredString(width / 2, 593, title_str[:76])
    c.setStrokeColorRGB(0.024, 0.373, 0.275)
    c.setLineWidth(1.1)
    c.line((width / 2) - 32, 585, (width / 2) + 32, 585)

    cursor_y = 568
    has_card_key = "include_employee_card" in (template.keys() if hasattr(template, "keys") else template)
    include_card = bool(template["include_employee_card"]) if has_card_key else False
    if include_card:
        lbl_st = ParagraphStyle("CustLbl", fontName="Helvetica-Bold", fontSize=7.2, leading=9.2, textColor=COLOR_MUTED)
        val_st = ParagraphStyle("CustVal", fontName="Helvetica-Bold", fontSize=8.6, leading=11.2, textColor=COLOR_INK)
        raw_hd = emp_ctx.get("hire_date")
        hire_es = fmt_date_es(raw_hd) if raw_hd else "Registrada"
        meta_tbl = Table(
            [
                [
                    [Paragraph("COLABORADOR", lbl_st), Paragraph(html.escape((emp_ctx.get("full_name") or "").upper()), val_st)],
                    [Paragraph("DOCUMENTO", lbl_st), Paragraph(f"C.C. {html.escape(emp_ctx.get('document') or '')}", val_st)],
                    [Paragraph("FECHA DE EMISIÓN", lbl_st), Paragraph(html.escape(fmt_date_es(today_iso)), val_st)],
                ],
                [
                    [Paragraph("CARGO", lbl_st), Paragraph(html.escape((emp_ctx.get("position") or "COLABORADOR").upper()), val_st)],
                    [Paragraph("FECHA DE INGRESO", lbl_st), Paragraph(html.escape(hire_es), val_st)],
                    [Paragraph("RADICADO OFICIAL", lbl_st), Paragraph(html.escape(doc_code), val_st)],
                ],
            ],
            colWidths=[text_width * 0.44, text_width * 0.28, text_width * 0.28],
        )
        meta_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#CBD5E1")),
            ("LINEABOVE", (0, 0), (-1, 0), 1.4, colors.HexColor("#065F46")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#E2E8F0")),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        _, mh = meta_tbl.wrap(text_width, 110)
        cursor_y = 574 - mh
        meta_tbl.drawOn(c, margin_x, cursor_y)
        cursor_y -= 14

    body_style = ParagraphStyle(
        "custom_body",
        fontName="Helvetica",
        fontSize=10.0,
        leading=14.8,
        alignment=TA_JUSTIFY,
        textColor=COLOR_INK,
    )

    body_raw = (template["body_text"] or "").strip()
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", body_raw) if p.strip()]
    if not paragraphs:
        paragraphs = [f"Documento emitido para **{{{{nombre}}}}** (C.C. **{{{{cedula}}}}**), cargo **{{{{cargo}}}}**."]

    for para_txt in paragraphs:
        p = Paragraph(render_tokens(para_txt), body_style)
        _, ph = p.wrap(text_width, height)
        if cursor_y - ph < 100:
            c.showPage()
            _draw_official_letterhead(c, width, height)
            c.setFillColorRGB(0.35, 0.40, 0.45)
            c.setFont("Helvetica", 7.5)
            c.drawRightString(width - margin_x, 616, f"{code_label}  ·  Radicado: {doc_code}  ·  (cont.)")
            cursor_y = 594
        cursor_y -= ph
        p.drawOn(c, margin_x, cursor_y)
        cursor_y -= 11

    # Firmas (emisor y colaborador) con 62 pt libres sobre la línea y salto de página seguro
    needs_validity = bool(template["require_validity_notice"])
    min_sig_y = 168 if needs_validity else 118
    if cursor_y - 62 < min_sig_y:
        c.showPage()
        _draw_official_letterhead(c, width, height)
        c.setFillColorRGB(0.35, 0.40, 0.45)
        c.setFont("Helvetica", 7.5)
        c.drawRightString(width - margin_x, 616, f"{code_label}  ·  Radicado: {doc_code}  ·  Firmas")
        cursor_y = 560

    signer_name = (form_data.get("signer_name") or "").strip()
    signer_role = (form_data.get("signer_role") or "Departamento de Recursos Humanos").strip()
    sig_line_y = max(min_sig_y, cursor_y - 62)

    half_w = (text_width - 42) / 2
    left_x = margin_x
    right_x = margin_x + half_w + 42

    c.setStrokeColorRGB(0.15, 0.19, 0.25)
    c.setLineWidth(0.8)
    c.line(left_x, sig_line_y, left_x + half_w, sig_line_y)
    c.line(right_x, sig_line_y, right_x + half_w, sig_line_y)

    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", 8.4)
    c.drawString(left_x, sig_line_y - 12, (signer_name or "Firma autorizada").upper()[:42])
    c.drawString(right_x, sig_line_y - 12, (emp_ctx.get("full_name") or "COLABORADOR").upper()[:42])

    c.setFillColorRGB(0.35, 0.40, 0.45)
    c.setFont("Helvetica", 7.7)
    c.drawString(left_x, sig_line_y - 23, signer_role[:48])
    c.drawString(right_x, sig_line_y - 23, f"Colaborador · C.C. {emp_ctx.get('document', '')}")

    if needs_validity:
        verif_hash = hashlib.sha256(f"{doc_code}|{employee['identification_number']}|{today_iso}".encode("utf-8")).hexdigest()[:12].upper()
        _draw_validity_notice(c, margin_x, text_width, max(88, sig_line_y - 74), doc_code, verif_hash)

    c.save()


@bp.route("/plantillas/nueva", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def template_new():
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        body_text = (request.form.get("body_text") or "").strip()
        template_code = (request.form.get("template_code") or "").strip().upper() or None
        prefix_code = (request.form.get("prefix_code") or "").strip().upper() or None
        description = (request.form.get("description") or "").strip() or None
        require_validity = 1 if request.form.get("require_validity_notice") == "1" else 0
        include_card = 1 if request.form.get("include_employee_card") == "1" else 0
        custom_fields = _parse_custom_fields(request.form.get("custom_fields_json"))
        if not name or not body_text:
            flash("Debes indicar el nombre del documento y el texto principal.", "danger")
            return render_template("documents/template_form.html", template=None, custom_fields=custom_fields, is_legacy_file=False)
        if not prefix_code and template_code:
            prefix_code = re.sub(r"-\d+$", "", template_code)
        stored = f"custom:{uuid.uuid4().hex[:12]}"
        orig_name = f"{(template_code or 'JDC-GH-DOC')}_{secure_filename(name) or 'plantilla'}.pdf"
        with transaction():
            created = execute(
                """INSERT INTO document_templates
                   (template_code, prefix_code, name, description, original_name, stored_name, mime_type,
                    body_text, custom_fields_json, require_validity_notice, include_employee_card, template_kind, uploaded_by)
                   VALUES (%s, %s, %s, %s, %s, %s, 'application/pdf', %s, %s, %s, %s, 'builder', %s)
                   RETURNING id""",
                (template_code, prefix_code, name, description, orig_name, stored,
                 body_text, json.dumps(custom_fields, ensure_ascii=False), require_validity, include_card, g.user["id"]),
            )
            audit_event("create", "documents", "document_templates", created.lastrowid, after={"name": name, "template_code": template_code, "fields_count": len(custom_fields)})
        flash(f"Plantilla «{name}» creada y lista para usar.", "success")
        return redirect(url_for("documents.index"))
    return render_template("documents/template_form.html", template=None, custom_fields=[], is_legacy_file=False)


@bp.route("/plantillas/<int:template_id>/editar", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def template_edit(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s AND is_active=1", (template_id,))
    if not template:
        flash("Plantilla no encontrada.", "danger")
        return redirect(url_for("documents.index"))
    stored_name = template["stored_name"] or ""
    if stored_name.startswith("builtin:") or stored_name == "certificate-base":
        flash("Las plantillas oficiales del Sistema de Gestión (SIG) están protegidas. Crea una plantilla personalizada si necesitas ajustar un texto propio.", "warning")
        return redirect(url_for("documents.index"))
    is_legacy_file = not (stored_name.startswith("custom:") or (template["template_kind"] or "") == "builder")
    current_fields = _parse_custom_fields(template["custom_fields_json"])
    if request.method == "POST":
        name = (request.form.get("name") or "").strip()
        template_code = (request.form.get("template_code") or "").strip().upper() or None
        prefix_code = (request.form.get("prefix_code") or "").strip().upper() or None
        description = (request.form.get("description") or "").strip() or None
        require_validity = 1 if request.form.get("require_validity_notice") == "1" else 0
        include_card = 1 if request.form.get("include_employee_card") == "1" else 0
        if not name:
            flash("El nombre del documento es obligatorio.", "danger")
            return render_template("documents/template_form.html", template=template, custom_fields=current_fields, is_legacy_file=is_legacy_file)
        if not prefix_code and template_code:
            prefix_code = re.sub(r"-\d+$", "", template_code)
        if is_legacy_file:
            mapping = (request.form.get("field_mapping") or "").strip() or None
            if mapping:
                try:
                    json.loads(mapping)
                except json.JSONDecodeError:
                    flash("El mapeo de campos debe ser un JSON válido.", "danger")
                    return render_template("documents/template_form.html", template=template, custom_fields=current_fields, is_legacy_file=True)
            with transaction():
                execute(
                    """UPDATE document_templates
                       SET name=%s, template_code=%s, prefix_code=%s, description=%s,
                           require_validity_notice=%s, field_mapping=%s
                       WHERE id=%s""",
                    (name, template_code, prefix_code, description, require_validity, mapping, template_id),
                )
                audit_event("update", "documents", "document_templates", template_id, after={"name": name, "template_code": template_code})
        else:
            body_text = (request.form.get("body_text") or "").strip()
            custom_fields = _parse_custom_fields(request.form.get("custom_fields_json"))
            if not body_text:
                flash("El texto del documento es obligatorio.", "danger")
                return render_template("documents/template_form.html", template=template, custom_fields=custom_fields, is_legacy_file=False)
            with transaction():
                execute(
                    """UPDATE document_templates
                       SET name=%s, template_code=%s, prefix_code=%s, description=%s,
                           body_text=%s, custom_fields_json=%s, require_validity_notice=%s,
                           include_employee_card=%s, template_kind='builder'
                       WHERE id=%s""",
                    (name, template_code, prefix_code, description,
                     body_text, json.dumps(custom_fields, ensure_ascii=False), require_validity, include_card, template_id),
                )
                audit_event("update", "documents", "document_templates", template_id, after={"name": name, "template_code": template_code, "fields_count": len(custom_fields)})
        flash(f"Plantilla «{name}» actualizada correctamente.", "success")
        return redirect(url_for("documents.index"))
    return render_template("documents/template_form.html", template=template, custom_fields=current_fields, is_legacy_file=is_legacy_file)


@bp.post("/plantillas")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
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
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def generate_form(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s AND is_active=1", (template_id,))
    if not template:
        return render_template("error.html", code=404, message="Plantilla no encontrada."), 404
    if template["stored_name"] == "certificate-base":
        return redirect(url_for("documents.labor_certificate"))
    if template["stored_name"] == "builtin:JDC-GH-REL-001":
        return redirect(url_for("documents.personnel_report"))
    if template["stored_name"] == "builtin:JDC-COM-COT-001":
        return redirect(url_for("documents.quotation"))
    employees = fetch_all("SELECT id, first_name || ' ' || last_name AS name, identification_number, position, status FROM employees WHERE deleted_at IS NULL ORDER BY last_name, first_name")

    builtin_spec = BUILTIN_TEMPLATES.get(template["stored_name"])
    is_builder = (template["stored_name"] or "").startswith("custom:") or (template["template_kind"] or "") == "builder"
    custom_fields = _parse_custom_fields(template["custom_fields_json"]) if is_builder else []
    return render_template(
        "documents/generate.html",
        template=template,
        employees=employees,
        builtin_spec=builtin_spec,
        is_builder=is_builder,
        custom_fields=custom_fields,
        rit_clauses=RIT_CLAUSES,
        disciplinary_reasons=DISCIPLINARY_REASONS,
        memo_commitments=MEMO_COMMITMENTS,
        vacation_notes=VACATION_NOTES,
        ret_notes=RET_NOTES,
        current_date=date.today().isoformat(),
    )


@bp.post("/plantillas/<int:template_id>/eliminar")
@login_required
@roles_required("admin", "gerencia", "rrhh")
def template_delete(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s", (template_id,))
    if not template:
        flash("Plantilla no encontrada.", "danger")
        return redirect(url_for("documents.index"))
    if (template["stored_name"] or "").startswith("builtin:") or template["stored_name"] == "certificate-base":
        flash("Las plantillas oficiales del Sistema de Gestión (SIG) están protegidas y no se pueden eliminar.", "warning")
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
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def generate(template_id):
    template = fetch_one("SELECT * FROM document_templates WHERE id=%s AND is_active=1", (template_id,))
    employee = fetch_one("""SELECT e.*, eps.name AS eps_display, arl.name AS arl_display, p.name AS pension_display
        FROM employees e LEFT JOIN reference_items eps ON eps.id=e.eps_reference_id
        LEFT JOIN reference_items arl ON arl.id=e.arl_reference_id LEFT JOIN reference_items p ON p.id=e.pension_fund_reference_id
        WHERE e.id=%s AND e.deleted_at IS NULL""", (request.form.get("employee_id"),))
    if not template or not employee:
        return render_template("error.html", code=404, message="Plantilla o colaborador no encontrado."), 404

    if template["stored_name"] == "builtin:JDC-GH-REL-001":
        return redirect(url_for("documents.personnel_report"))
    if template["stored_name"] == "builtin:JDC-COM-COT-001":
        return redirect(url_for("documents.quotation"))

    builtin_spec = BUILTIN_TEMPLATES.get(template["stored_name"])
    is_builder = (template["stored_name"] or "").startswith("custom:") or (template["template_kind"] or "") == "builder"
    if builtin_spec:
        doc_code = _next_doc_code(builtin_spec["prefix"])
        filename = _official_pdf_filename(doc_code, employee, "pdf")
        stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
        output_path = _folder() / stored
        _build_builtin_template_pdf(output_path, builtin_spec, employee, request.form, doc_code)
    elif is_builder:
        prefix = (template["prefix_code"] or re.sub(r"-\d+$", "", template["template_code"] or "") or "JDC-GH-DOC").strip().upper()
        doc_code = _next_doc_code(prefix)
        filename = _official_pdf_filename(doc_code, employee, "pdf")
        stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
        output_path = _folder() / stored
        _build_custom_template_pdf(output_path, template, employee, request.form, doc_code)
    else:
        doc_code = _next_doc_code("JDC-GH-DOC")
        values = _employee_context(employee)
        source_path = _folder() / template["stored_name"]
        if Path(template["original_name"]).suffix.lower() == ".docx":
            filename = _official_pdf_filename(doc_code, employee, "pdf")
            stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
            try:
                _docx_to_pdf(source_path, _folder() / stored, values)
            except Exception:
                flash("La plantilla DOCX requiere Microsoft Word en escritorio activo. Usa las plantillas oficiales PDF nativas del catálogo.", "danger")
                return redirect(url_for("documents.generate_form", template_id=template_id))
        elif Path(template["original_name"]).suffix.lower() == ".pdf":
            from pypdf import PdfReader, PdfWriter
            reader = PdfReader(str(source_path))
            form_fields = reader.get_fields() or {}
            if not form_fields:
                flash("Este PDF no tiene campos rellenables AcroForm.", "danger")
                return redirect(url_for("documents.generate_form", template_id=template_id))
            writer = PdfWriter()
            writer.clone_document_from_reader(reader)
            writer.set_need_appearances_writer()
            mapping = json.loads(template["field_mapping"] or "{}")
            fields = {field: str(values.get(mapping.get(field, field), "") or "") for field in form_fields}
            for page in writer.pages:
                writer.update_page_form_field_values(page, fields, auto_regenerate=False)
            filename = _official_pdf_filename(doc_code, employee, "pdf")
            stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
            with (_folder() / stored).open("wb") as output:
                writer.write(output)
        else:
            source = source_path.read_text(encoding="utf-8")
            rendered = source
            for key, value in values.items():
                rendered = rendered.replace("{{ employee." + key + " }}", html.escape(str(value or ""), quote=True))
            rendered = _wrap_corporate_html_document(f"{doc_code} · {template['name']} - {values['full_name']}", rendered)
            filename = _official_pdf_filename(doc_code, employee, "html")
            stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
            (_folder() / stored).write_text(rendered, encoding="utf-8")

    generated_path = _folder() / stored
    try:
        with transaction():
            created = execute(
                "INSERT INTO generated_documents (doc_code, template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (doc_code, template_id, employee["id"], filename, stored, g.user["id"]),
            )
            audit_event("generate", "documents", "generated_documents", created.lastrowid, metadata={"doc_code": doc_code, "template_id": template_id, "employee_id": employee["id"], "original_name": filename})
    except Exception:
        generated_path.unlink(missing_ok=True)
        raise
    flash(f"Documento {doc_code} generado correctamente.", "success")
    return redirect(url_for("documents.download_generated", document_id=created.lastrowid))


@bp.post("/mi-certificado")
@login_required
def my_labor_certificate():
    employee = None
    if g.user["employee_id"]:
        employee = fetch_one(
            "SELECT * FROM employees WHERE id=%s AND status IN ('active', 'vacation', 'incapacitated') AND deleted_at IS NULL",
            (g.user["employee_id"],),
        )
    if employee is None and g.user["username"]:
        employee = fetch_one(
            "SELECT * FROM employees WHERE identification_number=%s AND status IN ('active', 'vacation', 'incapacitated') AND deleted_at IS NULL",
            (g.user["username"],),
        )
    if employee is None:
        flash("No se encontró un perfil laboral activo para generar tu certificado.", "danger")
        return redirect(url_for("employees.my_profile"))

    include_salary = request.form.get("include_salary", "1") != "0"
    salary_value = float(employee["base_salary"] or 0)
    today_iso = date.today().isoformat()
    ref_code = _next_doc_code("JDC-GH-CER")
    verif_hash = hashlib.sha256(
        f"{ref_code}|{employee['identification_number']}|{today_iso}|{salary_value}".encode("utf-8")
    ).hexdigest()[:12].upper()
    sex = (employee["sex"] or "").strip().upper() if "sex" in employee.keys() else ""
    treatment = "el señor" if sex == "M" else ("la señora" if sex == "F" else "el(la) señor(a)")
    values = {
        "full_name": f"{employee['first_name']} {employee['last_name']}".strip(),
        "treatment": treatment,
        "document_type": (employee["document_type"] or "cédula de ciudadanía").strip(),
        "document": employee["identification_number"],
        "city": "Cartagena de Indias",
        "hire_date": _date_words(employee["hire_date"] or "") or "la fecha registrada de ingreso",
        "position": (employee["position"] or "Colaborador Operativo").strip(),
        "include_salary": include_salary,
        "salary": _salary_words_cop(salary_value) if include_salary else "",
        "contract_type": "a término indefinido",
        "issue_date": _issue_date_words(today_iso),
        "addressed_to": "A QUIEN INTERESE",
        "signer_name": "",
        "signer_role": "Departamento de Recursos Humanos",
        "reference_code": ref_code,
        "verification_hash": verif_hash,
    }
    filename = _official_pdf_filename(ref_code, employee, "pdf")
    stored = f"{ref_code}_{uuid.uuid4().hex[:8]}_{filename}"
    output_path = _folder() / stored
    try:
        _build_certificate_pdf(output_path, values)
        with transaction():
            template = fetch_one("SELECT id FROM document_templates WHERE stored_name='certificate-base' OR name='Certificado laboral (formulario)' ORDER BY id LIMIT 1")
            if template:
                template_id = template["id"]
                execute("UPDATE document_templates SET is_active=1, template_code='JDC-GH-CER-001' WHERE id=%s", (template_id,))
            else:
                template_id = execute(
                    "INSERT INTO document_templates (template_code, name, description, original_name, stored_name, mime_type, uploaded_by) VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id",
                    ("JDC-GH-CER-001", "Certificado laboral (formulario)", "Certificación oficial en papelería membretada", "JDC-GH-CER-001_Certificado_Laboral.pdf", "certificate-base", "application/pdf", g.user["id"]),
                ).lastrowid
            created = execute(
                "INSERT INTO generated_documents (doc_code, template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (ref_code, template_id, employee["id"], filename, stored, g.user["id"]),
            )
            audit_event(
                "self_certificate",
                "documents",
                "generated_documents",
                created.lastrowid,
                metadata={"doc_code": ref_code, "employee_id": employee["id"], "include_salary": include_salary},
            )
    except Exception:
        output_path.unlink(missing_ok=True)
        raise
    return redirect(url_for("documents.download_generated", document_id=created.lastrowid))


@bp.get("/generados/<int:document_id>")
@login_required
def download_generated(document_id):
    document = fetch_one("SELECT d.*, e.identification_number FROM generated_documents d JOIN employees e ON e.id=d.employee_id WHERE d.id=%s", (document_id,))
    if not document:
        return render_template("error.html", code=404, message="Documento no encontrado."), 404
    is_owner = (document["identification_number"] == g.user["username"]) or (
        g.user["employee_id"] and int(g.user["employee_id"]) == int(document["employee_id"])
    )
    if not any(row["name"] in MANAGER_ROLES for row in g.get("user_roles", [])) and not has_function("hr.certificados") and not is_owner:
        return render_template("error.html", code=403, message="No tienes permisos para ver este documento."), 403
    stored_ext = Path(document["stored_name"] or "").suffix.lower()
    is_safe_pdf = stored_ext == ".pdf"
    resp = send_from_directory(
        _folder(),
        document["stored_name"],
        as_attachment=not is_safe_pdf,
        download_name=document["original_name"],
        mimetype="application/pdf" if is_safe_pdf else "application/octet-stream",
    )
    if not is_safe_pdf:
        resp.headers["Content-Security-Policy"] = "sandbox"
    return resp


# ── JDC-GH-REL-001: RELACIÓN DE PERSONAL EN OBRA (COMPROMISO SOCIAL) ─────────

_QUALIFIED_KEYWORDS = ("supervisor", "inspector", "coordinador", "ingenier", "director", "residente", "jefe", "sst", "asistente", "profesional", "tecnico", "técnico", "conductor", "operador")


def _infer_labor_category(emp_row) -> str:
    stored = (emp_row["labor_category"] if "labor_category" in emp_row.keys() else "") or ""
    if stored in {"qualified", "unqualified"}:
        return stored
    pos = (emp_row["position"] or "").strip().lower()
    return "qualified" if any(k in pos for k in _QUALIFIED_KEYWORDS) else "unqualified"


def _is_target_community(community_text: str) -> bool:
    txt = (community_text or "").strip().lower()
    if not txt or txt in {"n/a", "na", "ninguna", "no aplica", "-", "—"}:
        return False
    return True


RELATION_TYPES = {
    "compromiso_social": {
        "label": "Compromiso social en obra",
        "title": "VERIFICACIÓN DE CUMPLIMIENTO COMPROMISO SOCIAL",
        "subtitle": "PERSONAL EN OBRA",
        "columns": ("entry_date", "eps", "pension", "arl", "community"),
        "split_categories": True,
        "show_community_kpi": True,
        "show_contract": True,
        "contract_required": True,
        "require_validity": True,
        "signer_count": 4,
        "default_roles": ("JARDINES DE LA COSTA S.A.S.", "DIRECTOR DE PROYECTO", "INTERVENTORÍA", "RESIDENTE SST"),
    },
    "obra_basica": {
        "label": "Relación de personal en obra (acceso / portería)",
        "title": "RELACIÓN DE PERSONAL EN OBRA",
        "subtitle": "LISTADO DE PERSONAL AUTORIZADO",
        "columns": ("entry_date", "eps", "arl"),
        "split_categories": False,
        "show_community_kpi": False,
        "show_contract": True,
        "contract_required": False,
        "require_validity": False,
        "signer_count": 2,
        "default_roles": ("JARDINES DE LA COSTA S.A.S.", "INTERVENTORÍA / CLIENTE", "", ""),
    },
    "seguridad_social": {
        "label": "Relación de seguridad social (EPS / Pensión / ARL)",
        "title": "RELACIÓN DE AFILIACIÓN A SEGURIDAD SOCIAL",
        "subtitle": "VERIFICACIÓN DE EPS, PENSIÓN Y ARL",
        "columns": ("eps", "pension", "arl"),
        "split_categories": False,
        "show_community_kpi": False,
        "show_contract": True,
        "contract_required": False,
        "require_validity": True,
        "signer_count": 2,
        "default_roles": ("JARDINES DE LA COSTA S.A.S.", "RESIDENTE SST", "", ""),
    },
    "lista_interna": {
        "label": "Listado interno / planilla de firmas en campo",
        "title": "LISTADO DE PERSONAL",
        "subtitle": "CONTROL INTERNO Y FIRMAS",
        "columns": ("row_signature",),
        "split_categories": False,
        "show_community_kpi": False,
        "show_contract": False,
        "contract_required": False,
        "require_validity": False,
        "signer_count": 1,
        "default_roles": ("RESPONSABLE / SUPERVISOR", "", "", ""),
    },
}


def _build_personnel_relation_pdf(
    output_path,
    *,
    doc_code: str,
    contract_number: str,
    project_label: str,
    report_date: str,
    qualified_rows: list,
    unqualified_rows: list,
    signers: list,
    notes: str = "",
    observations: str = "",
    relation_type: str = "compromiso_social",
    active_columns=None,
    split_categories=None,
    show_community_kpi=None,
    show_contract=None,
    require_validity=None,
):
    """Genera PDF horizontal (Letter Landscape) fiel a la hoja Verificación de Cumplimiento Compromiso Social."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import landscape, letter
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, Table, TableStyle

    width, height = landscape(letter)  # 792 x 612 pt
    margin_x = 34
    table_w = width - (margin_x * 2)  # 724 pt
    c = canvas.Canvas(str(output_path), pagesize=landscape(letter))
    _set_pdf_metadata(c, f"{doc_code} · Relación de Personal", doc_code)

    styles = getSampleStyleSheet()
    th_st = ParagraphStyle("RelTH", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=6.8, leading=8.5, alignment=TA_CENTER, textColor=colors.HexColor("#111827"))
    sec_q_st = ParagraphStyle("RelSecQ", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.4, leading=9.5, alignment=TA_CENTER, textColor=colors.HexColor("#14532D"))
    sec_u_st = ParagraphStyle("RelSecU", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=7.4, leading=9.5, alignment=TA_CENTER, textColor=colors.HexColor("#1E3A8A"))
    cell_st = ParagraphStyle("RelCell", parent=styles["Normal"], fontName="Helvetica", fontSize=6.8, leading=8.5, alignment=TA_LEFT, textColor=colors.HexColor("#111827"))
    cell_c_st = ParagraphStyle("RelCellC", parent=cell_st, alignment=TA_CENTER)
    kpi_lbl_st = ParagraphStyle("RelKL", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=6.3, leading=7.8, alignment=TA_CENTER, textColor=colors.HexColor("#111827"))
    kpi_val_st = ParagraphStyle("RelKV", parent=styles["Normal"], fontName="Helvetica-Bold", fontSize=8.5, leading=10.5, alignment=TA_CENTER, textColor=colors.HexColor("#111827"))

    spec = RELATION_TYPES.get(relation_type, RELATION_TYPES["compromiso_social"])
    cols = set(active_columns if active_columns is not None else spec["columns"])
    do_split = spec["split_categories"] if split_categories is None else bool(split_categories)
    do_kpi = spec["show_community_kpi"] if show_community_kpi is None else bool(show_community_kpi)
    do_contract = spec["show_contract"] if show_contract is None else bool(show_contract)
    do_validity = spec["require_validity"] if require_validity is None else bool(require_validity)

    # Encabezado corporativo superior sin superposición + franja esmeralda
    def draw_landscape_chrome(is_continuation=False):
        c.saveState()
        c.setFillColor(colors.HexColor("#065F46"))
        c.rect(0, height - 6, width, 6, fill=1, stroke=0)
        c.setFillColor(colors.HexColor("#475569"))
        c.setFont("Helvetica", 7.0)
        cont_lbl = "  ·  (Continuación)" if is_continuation else ""
        c.drawRightString(width - margin_x, height - 22, f"Formato: JDC-GH-REL-001  ·  Radicado: {doc_code}{cont_lbl}")
        c.drawString(margin_x, height - 22, f"{COMPANY_NAME}  ·  {COMPANY_NIT}")
        c.restoreState()

    draw_landscape_chrome(is_continuation=False)
    c.setStrokeColor(colors.HexColor("#CBD5E1"))
    c.setLineWidth(0.5)
    c.line(margin_x, height - 27, width - margin_x, height - 27)
    y = height - 43
    c.setFillColor(colors.HexColor("#065F46"))
    c.setFont("Helvetica-Bold", 11.8)
    c.drawCentredString(width / 2, y, spec["title"])
    y -= 11

    meta_rows = []
    if do_contract and contract_number:
        meta_rows.append([
            Paragraph(f"<b>CONTRATISTA:</b> {COMPANY_NAME} ({COMPANY_NIT})", cell_st),
            Paragraph(f"<b>CONTRATO:</b> {html.escape(contract_number.upper())}", cell_st),
        ])
        meta_rows.append([
            Paragraph(f"<b>FECHA:</b> {html.escape(report_date)}", cell_st),
            Paragraph(f"<b>PROYECTO / OBRA:</b> {html.escape(project_label or 'General')}", cell_st),
        ])
    else:
        meta_rows.append([
            Paragraph(f"<b>EMPRESA:</b> {COMPANY_NAME} ({COMPANY_NIT})", cell_st),
            Paragraph(f"<b>FECHA:</b> {html.escape(report_date)}", cell_st),
        ])
        meta_rows.append([
            Paragraph(f"<b>PROYECTO / OBRA:</b> {html.escape(project_label or 'General')}", cell_st),
            Paragraph(f"<b>TIPO:</b> {html.escape(spec['label'])}", cell_st),
        ])
    meta_tbl = Table(meta_rows, colWidths=[table_w * 0.58, table_w * 0.42])
    meta_tbl.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#334155")),
        ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#64748B")),
        ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#F8FAFC")),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
    ]))
    _, mh = meta_tbl.wrap(table_w, 60)
    y -= mh
    meta_tbl.drawOn(c, margin_x, y)
    y -= 6

    # Columnas dinámicas ajustadas automáticamente al ancho total (724 pt)
    col_defs = [
        ("no", "NO.", 24, cell_c_st),
        ("doc", "CÉDULA<br/>CIUDADANÍA", 68, cell_c_st),
        ("name", "APELLIDOS Y NOMBRE", 152, cell_st),
        ("position", "CARGO", 114, cell_st),
    ]
    if "entry_date" in cols:
        col_defs.append(("entry_date", "FECHA INGRESO<br/>A LA OBRA", 72, cell_c_st))
    if "eps" in cols:
        col_defs.append(("eps", "EPS", 78, cell_c_st))
    if "pension" in cols:
        col_defs.append(("pension", "PENSIÓN", 72, cell_c_st))
    if "arl" in cols:
        col_defs.append(("arl", "ARL", 68, cell_c_st))
    if "community" in cols:
        col_defs.append(("community", "COMUNIDAD", 76, cell_c_st))
    if "row_signature" in cols:
        col_defs.append(("row_signature", "FIRMA", 120, cell_c_st))

    base_sum = sum(w for _, _, w, _ in col_defs)
    col_widths = [w * (table_w / base_sum) for _, _, w, _ in col_defs]
    ncols = len(col_defs)
    last_col = ncols - 1

    data = [
        [Paragraph(f"<b>{html.escape(spec['subtitle'])}</b>", th_st)] + [""] * last_col,
        [Paragraph(lbl, th_st) for _, lbl, _, _ in col_defs],
    ]
    style_cmds = [
        ("SPAN", (0, 0), (last_col, 0)),
        ("BACKGROUND", (0, 0), (last_col, 0), colors.HexColor("#E2E8F0")),
        ("BACKGROUND", (0, 1), (last_col, 1), colors.HexColor("#F1F5F9")),
        ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#334155")),
        ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#94A3B8")),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("TOPPADDING", (0, 0), (-1, -1), 3.6 if "row_signature" in cols else 2.8),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.6 if "row_signature" in cols else 2.8),
        ("LEFTPADDING", (0, 0), (-1, -1), 3),
        ("RIGHTPADDING", (0, 0), (-1, -1), 3),
    ]

    def build_row(seq_num, row):
        out = []
        for key, _, _, st in col_defs:
            if key == "no":
                out.append(Paragraph(str(seq_num), st))
            elif key == "doc":
                out.append(Paragraph(html.escape(fmt_doc_id(row["doc"])), st))
            elif key == "name":
                out.append(Paragraph(html.escape(row["name"].upper()), st))
            elif key == "position":
                out.append(Paragraph(html.escape((row["position"] or "—").upper()), st))
            elif key == "entry_date":
                raw_ed = str(row["entry_date"] or "").strip()
                if re.fullmatch(r"\d{4}-\d{2}-\d{2}", raw_ed):
                    yyyy, mm, dd = raw_ed.split("-")
                    fmt_ed = f"{dd}/{mm}/{yyyy}"
                else:
                    fmt_ed = raw_ed or "—"
                out.append(Paragraph(html.escape(fmt_ed), st))
            elif key == "eps":
                out.append(Paragraph(html.escape((row["eps"] or "—").upper()), st))
            elif key == "pension":
                out.append(Paragraph(html.escape((row["pension"] or "—").upper()), st))
            elif key == "arl":
                out.append(Paragraph(html.escape((row["arl"] or "—").upper()), st))
            elif key == "community":
                out.append(Paragraph(html.escape((row["community"] or "N/A").upper()), st))
            elif key == "row_signature":
                out.append(Paragraph(" ", st))
        return out

    seq = 1
    if do_split:
        r_idx = len(data)
        data.append([Paragraph("PERSONAL CALIFICADO", sec_q_st)] + [""] * last_col)
        style_cmds.extend([
            ("SPAN", (0, r_idx), (last_col, r_idx)),
            ("BACKGROUND", (0, r_idx), (last_col, r_idx), colors.HexColor("#BBF7D0")),
        ])
        if qualified_rows:
            for row in qualified_rows:
                data.append(build_row(seq, row))
                seq += 1
        else:
            er = len(data)
            data.append([Paragraph("Sin personal calificado seleccionado", cell_c_st)] + [""] * last_col)
            style_cmds.append(("SPAN", (0, er), (last_col, er)))

        r_idx = len(data)
        data.append([Paragraph("MANO DE OBRA NO CALIFICADA", sec_u_st)] + [""] * last_col)
        style_cmds.extend([
            ("SPAN", (0, r_idx), (last_col, r_idx)),
            ("BACKGROUND", (0, r_idx), (last_col, r_idx), colors.HexColor("#BFDBFE")),
        ])
        if unqualified_rows:
            for row in unqualified_rows:
                data.append(build_row(seq, row))
                seq += 1
        else:
            er = len(data)
            data.append([Paragraph("Sin mano de obra no calificada seleccionada", cell_c_st)] + [""] * last_col)
            style_cmds.append(("SPAN", (0, er), (last_col, er)))
    else:
        all_rows = sorted(qualified_rows + unqualified_rows, key=lambda r: r["name"].upper())
        for row in all_rows:
            data.append(build_row(seq, row))
            seq += 1

    # Paginación real de la tabla principal con encabezados repetidos (repeatRows=2)
    main_tbl = Table(data, colWidths=col_widths, repeatRows=2)
    main_tbl.setStyle(TableStyle(style_cmds))

    def ensure_rel_space(needed_h: float, floor_y: float = 28.0):
        nonlocal y
        if y - needed_h < floor_y:
            c.showPage()
            draw_landscape_chrome(is_continuation=True)
            y = height - 36

    parts = main_tbl.split(table_w, max(120, y - 34))
    for p_idx, part in enumerate(parts):
        if p_idx > 0:
            c.showPage()
            draw_landscape_chrome(is_continuation=True)
            y = height - 36
        _, ph = part.wrap(table_w, height - 60)
        y -= ph
        part.drawOn(c, margin_x, y)
    y -= 8

    # Tablas resumen de cumplimiento comunitario (solo si aplica)
    if do_kpi and "community" in cols:
        q_total = len(qualified_rows)
        q_local = sum(1 for r in qualified_rows if _is_target_community(r["community"]))
        q_pct = (q_local / q_total * 100.0) if q_total else 0.0

        u_total = len(unqualified_rows)
        u_local = sum(1 for r in unqualified_rows if _is_target_community(r["community"]))
        u_pct = (u_local / u_total * 100.0) if u_total else 0.0

        kpi_tbl = Table(
            [
                [
                    Paragraph("MANO DE OBRA<br/>CALIFICADA", kpi_lbl_st),
                    Paragraph("PERSONAL T. BAJA /<br/>MANZANILLO", kpi_lbl_st),
                    Paragraph("% CUMPLIMIENTO M.O.<br/>CALIFICADA", kpi_lbl_st),
                    Paragraph("", kpi_lbl_st),
                    Paragraph("MANO DE OBRA<br/>NO CALIFICADA", kpi_lbl_st),
                    Paragraph("PERSONAL T. BAJA /<br/>MANZANILLO", kpi_lbl_st),
                    Paragraph("% CUMPLIMIENTO M.O.<br/>NO CALIFICADA", kpi_lbl_st),
                ],
                [
                    Paragraph(str(q_total), kpi_val_st),
                    Paragraph(str(q_local), kpi_val_st),
                    Paragraph(f"{q_pct:.2f}%".replace(".", ","), kpi_val_st),
                    Paragraph("", kpi_val_st),
                    Paragraph(str(u_total), kpi_val_st),
                    Paragraph(str(u_local), kpi_val_st),
                    Paragraph(f"{u_pct:.2f}%".replace(".", ","), kpi_val_st),
                ],
            ],
            colWidths=[106, 118, 120, 36, 106, 118, 120],
        )
        kpi_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (0, 0), colors.HexColor("#BBF7D0")),
            ("BACKGROUND", (1, 0), (2, 0), colors.HexColor("#FEF08A")),
            ("BACKGROUND", (4, 0), (4, 0), colors.HexColor("#BFDBFE")),
            ("BACKGROUND", (5, 0), (6, 0), colors.HexColor("#FEF08A")),
            ("BOX", (0, 0), (2, 1), 0.7, colors.HexColor("#334155")),
            ("INNERGRID", (0, 0), (2, 1), 0.4, colors.HexColor("#64748B")),
            ("BOX", (4, 0), (6, 1), 0.7, colors.HexColor("#334155")),
            ("INNERGRID", (4, 0), (6, 1), 0.4, colors.HexColor("#64748B")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
        ]))
        _, kh = kpi_tbl.wrap(table_w, 60)
        ensure_rel_space(kh + 8)
        y -= kh
        kpi_tbl.drawOn(c, margin_x, y)
        y -= 10

    # Bloques de firma dinámicos (1 a 4 firmantes con campo libre amplio)
    active_signers = [s for s in signers if (s.get("role") or "").strip() or (s.get("name") or "").strip()]
    if active_signers:
        sig_n = len(active_signers)
        sig_box_h = 62
        sig_w = table_w / sig_n
        sig_rows = [
            [""] * sig_n,
            [Paragraph(f"<b>{html.escape(s['name'])}</b>", cell_c_st) for s in active_signers],
            [Paragraph(html.escape(s["role"]), kpi_lbl_st) for s in active_signers],
        ]
        sig_tbl = Table(sig_rows, colWidths=[sig_w] * sig_n, rowHeights=[38, 12, 12])
        sig_tbl.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.7, colors.HexColor("#334155")),
            ("INNERGRID", (0, 0), (-1, -1), 0.5, colors.HexColor("#64748B")),
            ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ("TOPPADDING", (0, 0), (-1, -1), 1.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 1.5),
        ]))
        _, sh = sig_tbl.wrap(table_w, sig_box_h + 10)
        reserve_obs = 46 if (notes or observations or do_validity) else 26
        ensure_rel_space(sh + reserve_obs)
        y -= sh
        sig_tbl.drawOn(c, margin_x, y)
        y -= 4

    # Nota y observaciones (solo se dibujan si hay validez externa o texto ingresado)
    obs_rows = []
    obs_heights = []
    if notes or do_validity:
        nota_txt = notes or "Este documento solo es válido si se encuentra debidamente firmado por las partes."
        obs_rows.append([Paragraph(f"<b>NOTA:</b> {html.escape(nota_txt)}", cell_st)])
        obs_heights.append(18)
    if observations:
        obs_rows.append([Paragraph(f"<b>OBSERVACIONES:</b> {html.escape(observations)}", cell_st)])
        obs_heights.append(22)
    if obs_rows:
        obs_tbl = Table(obs_rows, colWidths=[table_w], rowHeights=obs_heights)
        obs_tbl.setStyle(TableStyle([
            ("BOX", (0, 0), (-1, -1), 0.6, colors.HexColor("#334155")),
            ("INNERGRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#94A3B8")),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("TOPPADDING", (0, 0), (-1, -1), 3),
            ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ]))
        _, oh = obs_tbl.wrap(table_w, 50)
        ensure_rel_space(oh + 4, 22.0)
        y -= oh
        obs_tbl.drawOn(c, margin_x, y)

    c.showPage()
    c.save()


@bp.route("/relacion-personal", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def personnel_report():
    projects = fetch_all(
        """
        SELECT p.id, p.code, p.name,
               (SELECT pc.contract_number FROM project_contracts pc WHERE pc.project_id=p.id AND pc.deleted_at IS NULL ORDER BY pc.id LIMIT 1) AS contract_number
        FROM projects p
        WHERE p.deleted_at IS NULL
        ORDER BY p.code, p.name
        """
    )
    employees = fetch_all(
        """
        SELECT e.*,
               COALESCE(eps_r.name, e.eps) AS eps_display,
               COALESCE(pen_r.name, e.pension_fund) AS pension_display,
               COALESCE(arl_r.name, e.arl) AS arl_display
        FROM employees e
        LEFT JOIN reference_items eps_r ON eps_r.id = e.eps_reference_id
        LEFT JOIN reference_items pen_r ON pen_r.id = e.pension_fund_reference_id
        LEFT JOIN reference_items arl_r ON arl_r.id = e.arl_reference_id
        WHERE e.status IN ('active', 'vacation', 'incapacitated') AND e.deleted_at IS NULL
        ORDER BY e.last_name, e.first_name
        """
    )
    emp_list = []
    for emp in employees:
        d = dict(emp)
        d["inferred_category"] = _infer_labor_category(emp)
        emp_list.append(d)

    if request.method == "POST":
        relation_type = request.form.get("relation_type") or "compromiso_social"
        if relation_type not in RELATION_TYPES:
            relation_type = "compromiso_social"
        rel_spec = RELATION_TYPES[relation_type]
        active_columns = request.form.getlist("include_cols")
        split_categories = request.form.get("split_categories") == "1"
        show_community_kpi = request.form.get("show_community_kpi") == "1"
        selected_ids = [int(x) for x in request.form.getlist("employee_ids") if str(x).isdigit()]
        if not selected_ids:
            flash("Selecciona al menos un colaborador para generar la relación de personal.", "danger")
            return render_template("documents/personnel_report_form.html", projects=projects, employees=emp_list, relation_types=RELATION_TYPES, today_iso=date.today().isoformat())

        project_id = request.form.get("project_id")
        project_row = fetch_one("SELECT id, code, name FROM projects WHERE id=%s", (project_id,)) if (project_id and project_id.isdigit()) else None
        contract_raw = (request.form.get("contract_number") or "").strip()
        contract_number = contract_raw or (project_row["code"] if (project_row and rel_spec["show_contract"]) else "")
        project_label = f"{project_row['code']} · {project_row['name']}" if project_row else (request.form.get("project_label") or "General").strip()
        report_date_raw = (request.form.get("report_date") or "").strip() or date.today().isoformat()
        try:
            rd = date.fromisoformat(report_date_raw)
            report_date_es = f"{rd.day} de {MONTHS_ES[rd.month - 1]} de {rd.year}"
        except ValueError:
            report_date_es = report_date_raw

        emp_map = {e["id"]: e for e in emp_list}
        qualified_rows = []
        unqualified_rows = []
        for eid in selected_ids:
            emp = emp_map.get(eid)
            if not emp:
                continue
            cat = request.form.get(f"cat_{eid}") or emp["inferred_category"]
            community = (request.form.get(f"comm_{eid}") or emp.get("community") or "N/A").strip() or "N/A"
            entry_date = (request.form.get(f"entry_{eid}") or emp.get("hire_date") or "").strip()
            if "community" in active_columns or split_categories:
                execute(
                    "UPDATE employees SET community=%s, labor_category=%s WHERE id=%s",
                    (community if community.upper() != "N/A" else emp.get("community"), cat if cat in {"qualified", "unqualified"} else emp.get("labor_category"), eid),
                )
            item = {
                "doc": emp["identification_number"],
                "name": f"{emp['first_name']} {emp['last_name']}".strip(),
                "position": emp.get("position") or "",
                "entry_date": entry_date,
                "eps": emp.get("eps_display") or "",
                "pension": emp.get("pension_display") or "",
                "arl": emp.get("arl_display") or "",
                "community": community,
            }
            if cat == "qualified":
                qualified_rows.append(item)
            else:
                unqualified_rows.append(item)

        signers = []
        for idx in (1, 2, 3, 4):
            role_txt = (request.form.get(f"signer{idx}_role") or "").strip()
            name_txt = (request.form.get(f"signer{idx}_name") or "").strip()
            if role_txt or name_txt:
                signers.append({"name": name_txt or "FIRMA AUTORIZADA", "role": role_txt})
        doc_code = _next_doc_code("JDC-GH-REL")
        slug_src = contract_number or relation_type
        slug = re.sub(r"[^A-Za-z0-9]+", "_", slug_src).strip("_").upper()[:28] or "PERSONAL"
        filename = secure_filename(f"{doc_code}_{slug}.pdf")
        stored = f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}"
        output_path = _folder() / stored
        _build_personnel_relation_pdf(
            output_path,
            doc_code=doc_code,
            contract_number=contract_number,
            project_label=project_label,
            report_date=report_date_es,
            qualified_rows=qualified_rows,
            unqualified_rows=unqualified_rows,
            signers=signers,
            notes=(request.form.get("notes") or "").strip(),
            observations=(request.form.get("observations") or "").strip(),
            relation_type=relation_type,
            active_columns=active_columns,
            split_categories=split_categories,
            show_community_kpi=show_community_kpi,
            show_contract=bool(rel_spec["show_contract"] and contract_number),
            require_validity=rel_spec["require_validity"],
        )
        with transaction():
            tpl = fetch_one("SELECT id FROM document_templates WHERE stored_name='builtin:JDC-GH-REL-001' ORDER BY id LIMIT 1")
            if tpl:
                tpl_id = tpl["id"]
            else:
                tpl_id = execute(
                    "INSERT INTO document_templates (template_code, name, description, original_name, stored_name, mime_type, is_active) VALUES ('JDC-GH-REL-001', 'Relación de Personal en Obra (Compromiso Social)', 'Listado por obra/contrato', 'JDC-GH-REL-001_Relacion_Personal_Obra.pdf', 'builtin:JDC-GH-REL-001', 'application/pdf', 1) RETURNING id"
                ).lastrowid
            created = execute(
                "INSERT INTO generated_documents (doc_code, template_id, employee_id, original_name, stored_name, generated_by) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                (doc_code, tpl_id, selected_ids[0], filename, stored, g.user["id"]),
            )
            audit_event("generate_personnel_relation", "documents", "generated_documents", created.lastrowid, metadata={"doc_code": doc_code, "relation_type": relation_type, "contract_number": contract_number, "qualified": len(qualified_rows), "unqualified": len(unqualified_rows)})
        flash(f"Relación de personal {doc_code} generada correctamente.", "success")
        return redirect(url_for("documents.download_generated", document_id=created.lastrowid))

    return render_template("documents/personnel_report_form.html", projects=projects, employees=emp_list, relation_types=RELATION_TYPES, today_iso=date.today().isoformat())


QUOTATION_STATUS_LABELS = {
    "draft": "Borrador",
    "sent": "Enviada",
    "approved": "Aprobada",
    "rejected": "Rechazada",
    "expired": "Vencida",
}

QUOTATION_CATALOG_CATEGORIES = [
    ("servicio", "Servicio / Mano de obra"),
    ("obra", "Obra / Paisajismo"),
    ("insumo", "Insumo / Material"),
    ("maquinaria", "Alquiler / Maquinaria"),
]


def _next_catalog_code(category: str = "servicio") -> str:
    prefix_map = {"servicio": "SRV", "obra": "PAIS", "insumo": "INS", "maquinaria": "MAQ"}
    pref = prefix_map.get(category, "ITEM")
    rows = fetch_all("SELECT code FROM quotation_catalog_items WHERE code LIKE %s", (f"{pref}-%",))
    max_n = 0
    for r in rows:
        m = re.search(r"-(\d+)$", r["code"] or "")
        if m:
            max_n = max(max_n, int(m.group(1)))
    return f"{pref}-{max_n + 1:02d}"


def _build_quotation_pdf(output_path, data: dict):
    """Genera Cotización Comercial oficial (JDC-COM-COT-001) en PDF tamaño Carta con códigos, IVA 5%/19% o AIU y total en letras."""
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_LEFT, TA_RIGHT
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import ParagraphStyle
    from reportlab.pdfgen import canvas
    from reportlab.platypus import Paragraph, Table, TableStyle

    width, height = letter
    margin_x = 52
    text_width = width - (margin_x * 2)  # 508 pt
    brand = colors.HexColor("#065F46")
    ink = colors.HexColor("#0F172A")
    muted = colors.HexColor("#475569")
    border_c = colors.HexColor("#CBD5E1")
    bg_soft = colors.HexColor("#F8FAFC")

    doc_code = data["doc_code"]
    items = data["items"]

    c = canvas.Canvas(str(output_path), pagesize=letter)
    _set_pdf_metadata(c, f"{doc_code} · Cotización Comercial - {data['client_name']}", doc_code)
    _draw_official_letterhead(c, width, height)

    def _cop(v: float) -> str:
        return f"${round(float(v or 0)):,.0f}".replace(",", ".")

    # --- 1. ENCABEZADO Y TRAZABILIDAD ---
    lbl_st = ParagraphStyle("CotLbl", fontName="Helvetica-Bold", fontSize=6.8, leading=8.5, textColor=muted)
    val_st = ParagraphStyle("CotVal", fontName="Helvetica", fontSize=8.0, leading=10.5, textColor=ink)
    val_b = ParagraphStyle("CotValB", fontName="Helvetica-Bold", fontSize=8.2, leading=10.5, textColor=ink)
    th_st = ParagraphStyle("CotTh", fontName="Helvetica-Bold", fontSize=7.1, leading=9.0, textColor=colors.white)
    th_r = ParagraphStyle("CotThR", parent=th_st, alignment=TA_RIGHT)
    td_st = ParagraphStyle("CotTd", fontName="Helvetica", fontSize=7.5, leading=10.0, textColor=ink)
    td_mono = ParagraphStyle("CotTdM", fontName="Helvetica-Bold", fontSize=7.2, leading=9.8, textColor=brand)
    td_r = ParagraphStyle("CotTdR", parent=td_st, alignment=TA_RIGHT)
    sec_st = ParagraphStyle("CotSec", fontName="Helvetica-Bold", fontSize=8.4, leading=10.8, textColor=brand)

    c.setFillColorRGB(0.024, 0.373, 0.275)
    c.setFont("Helvetica-Bold", 13.0)
    c.drawString(margin_x, 622, "COTIZACIÓN COMERCIAL")
    c.setFillColorRGB(0.28, 0.33, 0.41)
    c.setFont("Helvetica", 7.6)
    c.drawString(margin_x, 610, f"{COMPANY_NAME}  ·  {COMPANY_NIT}  ·  Cartagena de Indias")

    ctrl_tbl = Table(
        [
            [Paragraph("N.° COTIZACIÓN", lbl_st), Paragraph(html.escape(doc_code), val_b)],
            [Paragraph("EMISIÓN", lbl_st), Paragraph(html.escape(fmt_date_es(data["issue_date"])), val_st)],
            [Paragraph("VÁLIDA HASTA", lbl_st), Paragraph(html.escape(fmt_date_es(data["valid_until"])), val_b)],
        ],
        colWidths=[72, 126],
    )
    ctrl_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
        ("BOX", (0, 0), (-1, -1), 0.7, brand),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, border_c),
        ("TOPPADDING", (0, 0), (-1, -1), 2.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
    ]))
    ctrl_tbl.wrap(198, 80)
    ctrl_tbl.drawOn(c, width - margin_x - 198, 604)

    cli_rows = [
        [
            [Paragraph("CLIENTE / RAZÓN SOCIAL", lbl_st), Paragraph(html.escape(data["client_name"]), val_b)],
            [Paragraph("NIT / CÉDULA", lbl_st), Paragraph(html.escape(data.get("client_tax_id") or "—"), val_st)],
            [Paragraph("CONTACTO", lbl_st), Paragraph(html.escape(data.get("client_contact") or "—"), val_st)],
        ],
        [
            [Paragraph("DIRECCIÓN DE EJECUCIÓN / ENTREGA", lbl_st), Paragraph(html.escape(data.get("client_address") or "—"), val_st)],
            [Paragraph("TELÉFONO", lbl_st), Paragraph(html.escape(data.get("client_phone") or "—"), val_st)],
            [Paragraph("CORREO", lbl_st), Paragraph(html.escape(data.get("client_email") or "—"), val_st)],
        ],
    ]
    cli_tbl = Table(cli_rows, colWidths=[text_width * 0.48, text_width * 0.24, text_width * 0.28])
    cli_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
        ("BOX", (0, 0), (-1, -1), 0.6, border_c),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))
    _, clh = cli_tbl.wrap(text_width, 95)
    cursor_y = 594 - clh
    cli_tbl.drawOn(c, margin_x, cursor_y)
    cursor_y -= 6

    title_txt = (data.get("title") or "").strip()
    if title_txt:
        subj_tbl = Table(
            [[Paragraph(f"<b>OBJETO / SERVICIO COTIZADO:</b> {html.escape(title_txt)}", td_st)]],
            colWidths=[text_width],
        )
        subj_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), colors.HexColor("#ECFDF5")),
            ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#A7F3D0")),
            ("TOPPADDING", (0, 0), (-1, -1), 3.5),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        _, sjh = subj_tbl.wrap(text_width, 40)
        cursor_y -= sjh
        subj_tbl.drawOn(c, margin_x, cursor_y)
    cursor_y -= 10

    def ensure_space(need_h: float, floor_y: float = 92.0):
        nonlocal cursor_y
        if cursor_y - need_h < floor_y:
            c.showPage()
            _draw_official_letterhead(c, width, height)
            c.setFillColorRGB(0.35, 0.40, 0.45)
            c.setFont("Helvetica", 7.4)
            c.drawRightString(width - margin_x, 622, f"{doc_code}  ·  {data['client_name'][:40]}  ·  (cont.)")
            cursor_y = 602

    # --- 2. ALCANCE Y TABLA DE ÍTEMS CON CÓDIGO ---
    has_line_disc = any(float(it.get("discount_pct") or 0) > 0 for it in items)
    if has_line_disc:
        header_row = [
            Paragraph("Ítem", th_st),
            Paragraph("Código", th_st),
            Paragraph("Descripción detallada", th_st),
            Paragraph("Unid.", th_st),
            Paragraph("Cant.", th_r),
            Paragraph("V. Unit.", th_r),
            Paragraph("Dto.", th_r),
            Paragraph("IVA", th_r),
            Paragraph("Subtotal", th_r),
        ]
        col_widths = [24, 50, 174, 34, 34, 58, 32, 32, 70]  # sum = 508
    else:
        header_row = [
            Paragraph("Ítem", th_st),
            Paragraph("Código", th_st),
            Paragraph("Descripción detallada", th_st),
            Paragraph("Unid.", th_st),
            Paragraph("Cant.", th_r),
            Paragraph("V. Unitario", th_r),
            Paragraph("IVA", th_r),
            Paragraph("Subtotal", th_r),
        ]
        col_widths = [24, 54, 194, 36, 36, 62, 32, 70]  # sum = 508

    item_rows = [header_row]
    for i, it in enumerate(items, 1):
        dpct = float(it.get("discount_pct") or 0)
        sub = float(it["qty"]) * float(it["unit_price"]) * (1.0 - min(100.0, max(0.0, dpct)) / 100.0)
        code_txt = (it.get("code") or f"ITEM-{i:02d}").strip()
        row_cells = [
            Paragraph(f"{i:02d}", td_st),
            Paragraph(html.escape(code_txt), td_mono),
            Paragraph(html.escape(it["description"]), td_st),
            Paragraph(html.escape(it.get("unit") or "Unid"), td_st),
            Paragraph(f"{float(it['qty']):g}", td_r),
            Paragraph(_cop(it["unit_price"]), td_r),
        ]
        if has_line_disc:
            row_cells.append(Paragraph(f"{dpct:g}%" if dpct > 0 else "—", td_r))
        row_cells.extend([
            Paragraph(f"{float(it['iva_pct']):g}%" if not data["use_aiu"] else "AIU", td_r),
            Paragraph(_cop(sub), td_r),
        ])
        item_rows.append(row_cells)

    tbl = Table(item_rows, colWidths=col_widths, repeatRows=1)
    tbl_style = [
        ("BACKGROUND", (0, 0), (-1, 0), brand),
        ("BOX", (0, 0), (-1, -1), 0.6, border_c),
        ("INNERGRID", (0, 0), (-1, -1), 0.35, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
    ]
    for r_idx in range(2, len(item_rows), 2):
        tbl_style.append(("BACKGROUND", (0, r_idx), (-1, r_idx), bg_soft))
    tbl.setStyle(TableStyle(tbl_style))

    avail_h = cursor_y - 96
    parts = tbl.split(text_width, avail_h)
    for pi, part in enumerate(parts):
        if pi > 0:
            c.showPage()
            _draw_official_letterhead(c, width, height)
            c.setFillColorRGB(0.35, 0.40, 0.45)
            c.setFont("Helvetica", 7.4)
            c.drawRightString(width - margin_x, 622, f"{doc_code}  ·  (cont.)")
            cursor_y = 602
        _, ph = part.wrap(text_width, 520)
        cursor_y -= ph
        part.drawOn(c, margin_x, cursor_y)
    cursor_y -= 8

    # Valor total en letras
    words_cop = _salary_words_cop(round(float(data["total"] or 0)))
    words_p = Paragraph(f"<b>SON:</b> {html.escape(words_cop)}", ParagraphStyle("CotWords", parent=td_st, fontSize=7.3, textColor=muted))
    _, wh = words_p.wrap(text_width, 28)
    ensure_space(wh + 6)
    cursor_y -= wh
    words_p.drawOn(c, margin_x, cursor_y)
    cursor_y -= 8

    # --- 3. RESUMEN FINANCIERO (DERECHA) + NOTA DE ALCANCE (IZQUIERDA) ---
    fin_rows = [
        [Paragraph("Subtotal", td_st), Paragraph(_cop(data["subtotal"]), td_r)],
    ]
    if data["discount"] > 0:
        d_lbl = f"Descuento ({data['discount_value']:g}%)" if data["discount_type"] == "percent" else "Descuento"
        fin_rows.append([Paragraph(d_lbl, td_st), Paragraph("-" + _cop(data["discount"]), td_r)])
    if data["use_aiu"]:
        fin_rows.append([Paragraph(f"Administración ({data['aiu_a']:g}%)", td_st), Paragraph(_cop(data["v_a"]), td_r)])
        fin_rows.append([Paragraph(f"Imprevistos ({data['aiu_i']:g}%)", td_st), Paragraph(_cop(data["v_i"]), td_r)])
        fin_rows.append([Paragraph(f"Utilidad ({data['aiu_u']:g}%)", td_st), Paragraph(_cop(data["v_u"]), td_r)])
        fin_rows.append([Paragraph("IVA 19% s/Utilidad", td_st), Paragraph(_cop(data["iva_total"]), td_r)])
    else:
        iva_5 = float(data.get("iva_5") or 0)
        iva_19 = float(data.get("iva_19") or 0)
        if iva_5 > 0 and iva_19 > 0:
            fin_rows.append([Paragraph("IVA 5%", td_st), Paragraph(_cop(iva_5), td_r)])
            fin_rows.append([Paragraph("IVA 19%", td_st), Paragraph(_cop(iva_19), td_r)])
        elif iva_5 > 0:
            fin_rows.append([Paragraph("IVA 5%", td_st), Paragraph(_cop(iva_5), td_r)])
        elif iva_19 > 0:
            fin_rows.append([Paragraph("IVA 19%", td_st), Paragraph(_cop(iva_19), td_r)])
        else:
            fin_rows.append([Paragraph("IVA", td_st), Paragraph(_cop(data["iva_total"]), td_r)])
    if data["withholding"] > 0:
        fin_rows.append([Paragraph("Retenciones est.", td_st), Paragraph("-" + _cop(data["withholding"]), td_r)])
    tot_lbl = ParagraphStyle("TotLbl", fontName="Helvetica-Bold", fontSize=8.8, leading=11, textColor=colors.white)
    tot_val = ParagraphStyle("TotVal", parent=tot_lbl, alignment=TA_RIGHT, fontSize=9.6)
    fin_rows.append([Paragraph("TOTAL A PAGAR (COP)", tot_lbl), Paragraph(_cop(data["total"]), tot_val)])

    fin_tbl = Table(fin_rows, colWidths=[118, 86])
    fin_tbl.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -2), bg_soft),
        ("BACKGROUND", (0, -1), (-1, -1), brand),
        ("BOX", (0, 0), (-1, -1), 0.6, brand),
        ("INNERGRID", (0, 0), (-1, -2), 0.3, colors.HexColor("#E2E8F0")),
        ("TOPPADDING", (0, 0), (-1, -1), 3.5),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3.5),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))

    scope_parts = []
    if data.get("scope_includes"):
        scope_parts.append(f"<b>Incluye:</b> {html.escape(data['scope_includes'])}")
    if data.get("scope_excludes"):
        scope_parts.append(f"<b>NO incluye:</b> {html.escape(data['scope_excludes'])}")
    scope_txt = "<br/>".join(scope_parts) or "Según especificaciones técnicas descritas en la tabla."
    scope_box = Table(
        [[Paragraph("NOTA DE ALCANCE", sec_st)], [Paragraph(scope_txt, td_st)]],
        colWidths=[286],
    )
    scope_box.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
        ("BOX", (0, 0), (-1, -1), 0.5, border_c),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ("LEFTPADDING", (0, 0), (-1, -1), 6),
        ("RIGHTPADDING", (0, 0), (-1, -1), 6),
    ]))

    _, fh = fin_tbl.wrap(204, 240)
    _, sh = scope_box.wrap(286, 240)
    block_h = max(fh, sh)
    ensure_space(block_h + 12)
    scope_box.drawOn(c, margin_x, cursor_y - sh)
    fin_tbl.drawOn(c, width - margin_x - 204, cursor_y - fh)
    cursor_y -= block_h + 12

    # --- 4. CONDICIONES COMERCIALES Y LEGALES ---
    cond_lines = []
    if data.get("payment_terms"):
        cond_lines.append(f"<b>Forma de pago:</b> {html.escape(data['payment_terms'])}")
    if data.get("delivery_time"):
        cond_lines.append(f"<b>Tiempo de ejecución / entrega:</b> {html.escape(data['delivery_time'])}")
    if data.get("warranty"):
        cond_lines.append(f"<b>Garantía:</b> {html.escape(data['warranty'])}")
    if data.get("bank_info"):
        cond_lines.append(f"<b>Datos bancarios:</b> {html.escape(data['bank_info'])}")
    if cond_lines:
        cond_tbl = Table(
            [[Paragraph("CONDICIONES COMERCIALES Y LEGALES", sec_st)], [Paragraph("<br/>".join(cond_lines), td_st)]],
            colWidths=[text_width],
        )
        cond_tbl.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, -1), bg_soft),
            ("BOX", (0, 0), (-1, -1), 0.5, border_c),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
            ("LEFTPADDING", (0, 0), (-1, -1), 6),
            ("RIGHTPADDING", (0, 0), (-1, -1), 6),
        ]))
        _, cdh = cond_tbl.wrap(text_width, 180)
        ensure_space(cdh + 10)
        cursor_y -= cdh
        cond_tbl.drawOn(c, margin_x, cursor_y)
        cursor_y -= 10

    # --- 5. CIERRE Y APROBACIÓN (FIRMAS + VALIDEZ) ---
    ensure_space(132, 86.0)
    sig_line_y = max(164, cursor_y - 54)
    half_w = (text_width - 34) / 2
    lx, rx = margin_x, margin_x + half_w + 34

    c.setStrokeColorRGB(0.15, 0.19, 0.25)
    c.setLineWidth(0.75)
    c.line(lx, sig_line_y, lx + half_w, sig_line_y)
    c.line(rx, sig_line_y, rx + half_w, sig_line_y)

    def _fit_q(txt, fname, fsize, maxw):
        s = (txt or "").strip()
        sz = fsize
        while sz > 6.2 and c.stringWidth(s, fname, sz) > maxw:
            sz -= 0.3
        while len(s) > 3 and c.stringWidth(s, fname, sz) > maxw:
            s = s[:-4].rstrip() + "…"
        return s, sz

    adv_name, adv_ns = _fit_q((data.get("advisor_name") or "FIRMA COMERCIAL").upper(), "Helvetica-Bold", 8.0, half_w - 2)
    adv_role, adv_rs = _fit_q(data.get("advisor_role") or "Dirección Comercial", "Helvetica", 7.3, half_w - 2)
    adv_cont, adv_cs = _fit_q(data.get("advisor_contact") or f"{COMPANY_NAME} · {COMPANY_NIT}", "Helvetica", 7.3, half_w - 2)

    c.setFillColorRGB(0.06, 0.09, 0.14)
    c.setFont("Helvetica-Bold", adv_ns)
    c.drawString(lx, sig_line_y - 11, adv_name)
    c.setFont("Helvetica-Bold", 8.0)
    c.drawString(rx, sig_line_y - 11, "ACEPTACIÓN DEL CLIENTE")
    c.setFillColorRGB(0.30, 0.35, 0.42)
    c.setFont("Helvetica", adv_rs)
    c.drawString(lx, sig_line_y - 21, adv_role)
    c.setFont("Helvetica", 7.3)
    c.drawString(rx, sig_line_y - 21, "Nombre / Firma: _____________________________________")
    c.setFont("Helvetica", adv_cs)
    c.drawString(lx, sig_line_y - 31, adv_cont)
    c.setFont("Helvetica", 7.3)
    c.drawString(rx, sig_line_y - 31, "C.C. / NIT: ___________________   Fecha: ____/____/______")

    verif_hash = hashlib.sha256(f"{doc_code}|{data['client_name']}|{data['total']}|{data['issue_date']}".encode("utf-8")).hexdigest()[:12].upper()
    _draw_validity_notice(c, margin_x, text_width, max(84, sig_line_y - 72), doc_code, verif_hash)
    c.save()


def _quotation_form_context():
    clients = fetch_all("SELECT id, name, tax_id, contact_name, contact_phone, contact_email, address FROM clients WHERE status='active' ORDER BY name")
    catalog_items = fetch_all("SELECT * FROM quotation_catalog_items WHERE is_active=1 ORDER BY code, description")
    materials = fetch_all("SELECT id, sku, name, unit, unit_cost FROM materials WHERE status='active' AND deleted_at IS NULL ORDER BY sku, name")
    combined_catalog = [
        {
            "source": "catalog",
            "code": r["code"],
            "description": r["description"],
            "category": r["category"],
            "unit": r["unit"],
            "unit_price": float(r["unit_price"] or 0),
            "iva_pct": float(r["iva_pct"] or 19),
        }
        for r in catalog_items
    ]
    existing_codes = {r["code"].upper() for r in catalog_items if r["code"]}
    for m in materials:
        sku = (m["sku"] or "").strip()
        if sku and sku.upper() not in existing_codes:
            combined_catalog.append({
                "source": "inventory",
                "code": sku,
                "description": m["name"],
                "category": "insumo",
                "unit": m["unit"] or "Unid",
                "unit_price": float(m["unit_cost"] or 0),
                "iva_pct": 19.0,
            })
    return clients, combined_catalog


def _quotation_payload_from_db(q_row, item_rows) -> dict:
    subtotal = float(q_row["subtotal"] or 0)
    discount = float(q_row["discount_amount"] or 0)
    base = max(0.0, subtotal - discount)
    use_aiu = bool(q_row["use_aiu"])
    aiu_a = float(q_row["aiu_a"] or 0)
    aiu_i = float(q_row["aiu_i"] or 0)
    aiu_u = float(q_row["aiu_u"] or 0)
    return {
        "doc_code": q_row["doc_code"],
        "title": q_row["title"] or "",
        "issue_date": q_row["issue_date"],
        "valid_until": q_row["valid_until"],
        "client_name": q_row["client_name"],
        "client_tax_id": q_row["client_tax_id"] or "",
        "client_contact": q_row["client_contact"] or "",
        "client_phone": q_row["client_phone"] or "",
        "client_email": q_row["client_email"] or "",
        "client_address": q_row["client_address"] or "",
        "items": [
            {
                "code": it["code"] or "",
                "description": it["description"],
                "unit": it["unit"] or "Unid",
                "qty": float(it["qty"] or 0),
                "unit_price": float(it["unit_price"] or 0),
                "discount_pct": float(it["discount_pct"] or 0),
                "iva_pct": float(it["iva_pct"] or 0),
            }
            for it in item_rows
        ],
        "scope_includes": q_row["scope_includes"] or "",
        "scope_excludes": q_row["scope_excludes"] or "",
        "subtotal": subtotal,
        "discount_type": q_row["discount_type"] or "amount",
        "discount_value": float(q_row["discount_value"] or 0),
        "discount": discount,
        "use_aiu": use_aiu,
        "aiu_a": aiu_a,
        "aiu_i": aiu_i,
        "aiu_u": aiu_u,
        "v_a": base * aiu_a / 100.0 if use_aiu else 0.0,
        "v_i": base * aiu_i / 100.0 if use_aiu else 0.0,
        "v_u": base * aiu_u / 100.0 if use_aiu else 0.0,
        "iva_5": float(q_row["iva_5"] or 0),
        "iva_19": float(q_row["iva_19"] or 0),
        "iva_total": float(q_row["iva_total"] or 0),
        "withholding": float(q_row["withholding"] or 0),
        "total": float(q_row["total"] or 0),
        "payment_terms": q_row["payment_terms"] or "",
        "delivery_time": q_row["delivery_time"] or "",
        "warranty": q_row["warranty"] or "",
        "bank_info": q_row["bank_info"] or "",
        "advisor_name": q_row["advisor_name"] or "",
        "advisor_role": q_row["advisor_role"] or "",
        "advisor_contact": q_row["advisor_contact"] or "",
    }


def _handle_quotation_form(existing=None):
    clients, combined_catalog = _quotation_form_context()
    today = date.today()
    default_valid = (today + timedelta(days=15)).isoformat()
    existing_items = []
    if existing is not None:
        existing_items = [
            {
                "code": r["code"] or "",
                "description": r["description"],
                "unit": r["unit"] or "Unid",
                "qty": float(r["qty"] or 1),
                "unit_price": float(r["unit_price"] or 0),
                "discount_pct": float(r["discount_pct"] or 0),
                "iva_pct": float(r["iva_pct"] or 19),
                "save_to_catalog": False,
            }
            for r in fetch_all("SELECT * FROM quotation_items WHERE quotation_id=%s ORDER BY position, id", (existing["id"],))
        ]

    if request.method == "POST":
        client_name = (request.form.get("client_name") or "").strip()
        client_address = (request.form.get("client_address") or "").strip()
        title = (request.form.get("title") or "").strip() or f"Propuesta comercial · {client_name}"
        if not client_name:
            flash("Indica el nombre o razón social del cliente.", "danger")
            return render_template("documents/quotation_form.html", quotation=existing, existing_items=existing_items, clients=clients, catalog_items=combined_catalog, current_date=today.isoformat(), default_valid_until=default_valid)
        try:
            raw_items = json.loads(request.form.get("items_json") or "[]")
        except json.JSONDecodeError:
            raw_items = []
        items = []
        for idx_i, it in enumerate((raw_items if isinstance(raw_items, list) else []), 1):
            desc = str(it.get("description") or "").strip()
            if not desc:
                continue
            qty = max(0.0, float(it.get("qty") or 0))
            price = max(0.0, float(it.get("unit_price") or 0))
            dpct = max(0.0, min(100.0, float(it.get("discount_pct") or 0)))
            iva_pct = max(0.0, min(100.0, float(it.get("iva_pct") or 0)))
            code = str(it.get("code") or "").strip().upper()[:24]
            items.append({
                "code": code,
                "description": desc,
                "unit": str(it.get("unit") or "Unid").strip()[:16] or "Unid",
                "qty": qty,
                "unit_price": price,
                "discount_pct": dpct,
                "iva_pct": iva_pct,
                "line_subtotal": qty * price * (1.0 - dpct / 100.0),
                "save_to_catalog": bool(it.get("save_to_catalog")),
            })
        if not items:
            flash("Agrega al menos un ítem con descripción válida.", "danger")
            return render_template("documents/quotation_form.html", quotation=existing, existing_items=existing_items, clients=clients, catalog_items=combined_catalog, current_date=today.isoformat(), default_valid_until=default_valid)

        subtotal = sum(it["line_subtotal"] for it in items)
        disc_type = "percent" if request.form.get("discount_type") == "percent" else "amount"
        disc_val = max(0.0, float(request.form.get("discount_value") or 0))
        discount = subtotal * min(100.0, disc_val) / 100.0 if disc_type == "percent" else disc_val
        base = max(0.0, subtotal - discount)
        use_aiu = request.form.get("use_aiu") == "1"
        aiu_a = max(0.0, float(request.form.get("aiu_a") or 0))
        aiu_i = max(0.0, float(request.form.get("aiu_i") or 0))
        aiu_u = max(0.0, float(request.form.get("aiu_u") or 0))
        iva_5 = iva_19 = 0.0
        if use_aiu:
            v_a = base * aiu_a / 100.0
            v_i = base * aiu_i / 100.0
            v_u = base * aiu_u / 100.0
            iva_total = v_u * 0.19
            iva_19 = iva_total
            total = base + v_a + v_i + v_u + iva_total
        else:
            v_a = v_i = v_u = 0.0
            ratio = (base / subtotal) if subtotal > 0 else 0.0
            for it in items:
                tax = it["line_subtotal"] * ratio * it["iva_pct"] / 100.0
                if abs(it["iva_pct"] - 5.0) < 0.01:
                    iva_5 += tax
                elif abs(it["iva_pct"] - 19.0) < 0.01:
                    iva_19 += tax
            iva_total = sum(it["line_subtotal"] * ratio * it["iva_pct"] / 100.0 for it in items)
            total = base + iva_total
        withholding = max(0.0, float(request.form.get("withholding") or 0))
        total = max(0.0, total - withholding)

        issue_date = (request.form.get("issue_date") or today.isoformat()).strip()
        valid_until = (request.form.get("valid_until") or default_valid).strip()
        client_id_raw = (request.form.get("client_id") or "").strip()
        client_id = int(client_id_raw) if client_id_raw.isdigit() else None
        client_tax_id = (request.form.get("client_tax_id") or "").strip()
        client_contact = (request.form.get("client_contact") or "").strip()
        client_phone = (request.form.get("client_phone") or "").strip()
        client_email = (request.form.get("client_email") or "").strip()
        status_val = (request.form.get("status") or (existing["status"] if existing else "draft")).strip()
        if status_val not in QUOTATION_STATUS_LABELS:
            status_val = "draft"

        doc_code = existing["doc_code"] if existing else _next_doc_code("JDC-COM-COT")
        safe_client = secure_filename(client_name) or "cliente"
        filename = f"{doc_code}_{safe_client}.pdf"
        stored = (existing["pdf_stored_name"] if (existing and existing["pdf_stored_name"]) else f"{doc_code}_{uuid.uuid4().hex[:8]}_{filename}")
        output_path = _folder() / stored

        with transaction():
            if not client_id and request.form.get("save_client") == "1":
                created_cl = execute(
                    """INSERT INTO clients (name, tax_id, contact_name, contact_phone, contact_email, address, status)
                       VALUES (%s, %s, %s, %s, %s, %s, 'active') RETURNING id""",
                    (client_name, client_tax_id or None, client_contact or None, client_phone or None, client_email or None, client_address or None),
                )
                client_id = created_cl.lastrowid

            for idx_it, it in enumerate(items, 1):
                if it["save_to_catalog"]:
                    c_code = it["code"] or _next_catalog_code("servicio")
                    it["code"] = c_code
                    execute(
                        """INSERT INTO quotation_catalog_items (code, description, category, unit, unit_price, iva_pct, is_active, updated_at)
                           VALUES (%s, %s, 'servicio', %s, %s, %s, 1, CURRENT_TIMESTAMP)
                           ON CONFLICT (code) DO UPDATE SET
                               description = EXCLUDED.description,
                               unit = EXCLUDED.unit,
                               unit_price = EXCLUDED.unit_price,
                               iva_pct = EXCLUDED.iva_pct,
                               is_active = 1,
                               updated_at = CURRENT_TIMESTAMP""",
                        (c_code, it["description"], it["unit"], it["unit_price"], it["iva_pct"]),
                    )
                elif not it["code"]:
                    it["code"] = f"ITEM-{idx_it:02d}"

            common_vals = (
                title, client_id, client_name, client_tax_id, client_contact, client_phone, client_email, client_address,
                issue_date, valid_until, status_val,
                subtotal, disc_type, disc_val, discount,
                1 if use_aiu else 0, aiu_a, aiu_i, aiu_u,
                iva_5, iva_19, iva_total, withholding, total,
                (request.form.get("scope_includes") or "").strip(),
                (request.form.get("scope_excludes") or "").strip(),
                (request.form.get("payment_terms") or "").strip(),
                (request.form.get("delivery_time") or "").strip(),
                (request.form.get("warranty") or "").strip(),
                (request.form.get("bank_info") or "").strip(),
                (request.form.get("advisor_name") or "").strip(),
                (request.form.get("advisor_role") or "").strip(),
                (request.form.get("advisor_contact") or "").strip(),
                stored,
            )
            if existing:
                qid = existing["id"]
                execute(
                    """UPDATE quotations SET
                        title=%s, client_id=%s, client_name=%s, client_tax_id=%s, client_contact=%s, client_phone=%s, client_email=%s, client_address=%s,
                        issue_date=%s, valid_until=%s, status=%s,
                        subtotal=%s, discount_type=%s, discount_value=%s, discount_amount=%s,
                        use_aiu=%s, aiu_a=%s, aiu_i=%s, aiu_u=%s,
                        iva_5=%s, iva_19=%s, iva_total=%s, withholding=%s, total=%s,
                        scope_includes=%s, scope_excludes=%s, payment_terms=%s, delivery_time=%s, warranty=%s, bank_info=%s,
                        advisor_name=%s, advisor_role=%s, advisor_contact=%s, pdf_stored_name=%s, updated_at=CURRENT_TIMESTAMP
                       WHERE id=%s""",
                    (*common_vals, qid),
                )
                execute("DELETE FROM quotation_items WHERE quotation_id=%s", (qid,))
                action_name = "update_quotation"
            else:
                qid = execute(
                    """INSERT INTO quotations (
                        doc_code, title, client_id, client_name, client_tax_id, client_contact, client_phone, client_email, client_address,
                        issue_date, valid_until, status,
                        subtotal, discount_type, discount_value, discount_amount,
                        use_aiu, aiu_a, aiu_i, aiu_u,
                        iva_5, iva_19, iva_total, withholding, total,
                        scope_includes, scope_excludes, payment_terms, delivery_time, warranty, bank_info,
                        advisor_name, advisor_role, advisor_contact, pdf_stored_name, created_by
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s
                    ) RETURNING id""",
                    (doc_code, *common_vals, g.user["id"]),
                ).lastrowid
                action_name = "generate_quotation"

            for pos, it in enumerate(items, 1):
                execute(
                    """INSERT INTO quotation_items
                       (quotation_id, position, code, description, unit, qty, unit_price, discount_pct, iva_pct, line_subtotal)
                       VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                    (qid, pos, it["code"], it["description"], it["unit"], it["qty"], it["unit_price"], it["discount_pct"], it["iva_pct"], it["line_subtotal"]),
                )
            audit_event(action_name, "documents", "quotations", qid, metadata={"doc_code": doc_code, "client": client_name, "total": round(total), "items": len(items)})

        q_saved = fetch_one("SELECT * FROM quotations WHERE id=%s", (qid,))
        q_items = fetch_all("SELECT * FROM quotation_items WHERE quotation_id=%s ORDER BY position, id", (qid,))
        _build_quotation_pdf(output_path, _quotation_payload_from_db(q_saved, q_items))

        if request.form.get("submit_action") == "save":
            flash(f"Cotización {doc_code} guardada correctamente.", "success")
            return redirect(url_for("documents.quotations_list"))
        return send_file(output_path, mimetype="application/pdf", as_attachment=False, download_name=filename)

    return render_template(
        "documents/quotation_form.html",
        quotation=existing,
        existing_items=existing_items,
        clients=clients,
        catalog_items=combined_catalog,
        current_date=today.isoformat(),
        default_valid_until=default_valid,
    )


@bp.route("/cotizacion", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation():
    return _handle_quotation_form(existing=None)


@bp.route("/cotizaciones/<int:quotation_id>/editar", methods=("GET", "POST"))
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_edit(quotation_id):
    existing = fetch_one("SELECT * FROM quotations WHERE id=%s AND deleted_at IS NULL", (quotation_id,))
    if not existing:
        return render_template("error.html", code=404, message="Cotización no encontrada."), 404
    return _handle_quotation_form(existing=existing)


@bp.get("/cotizaciones")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotations_list():
    today_iso = date.today().isoformat()
    status_filter = (request.args.get("estado") or "").strip()
    tab = "catalogo" if request.args.get("tab") == "catalogo" else "cotizaciones"
    rows = fetch_all(
        """
        SELECT q.*, u.full_name AS created_by_name, p.code AS project_code,
               (SELECT COUNT(*) FROM quotation_items qi WHERE qi.quotation_id = q.id) AS items_count
        FROM quotations q
        LEFT JOIN users u ON u.id = q.created_by
        LEFT JOIN projects p ON p.id = q.project_id
        WHERE q.deleted_at IS NULL
        ORDER BY q.created_at DESC, q.id DESC
        """
    )
    quotations = []
    stats = {"count": len(rows), "total_amount": 0.0, "approved_amount": 0.0, "approved_count": 0, "pending_count": 0}
    for r in rows:
        item = dict(r)
        eff_status = item["status"]
        if eff_status in {"draft", "sent"} and item["valid_until"] and item["valid_until"] < today_iso:
            eff_status = "expired"
        item["effective_status"] = eff_status
        stats["total_amount"] += float(item["total"] or 0)
        if eff_status == "approved":
            stats["approved_count"] += 1
            stats["approved_amount"] += float(item["total"] or 0)
        elif eff_status in {"draft", "sent"}:
            stats["pending_count"] += 1
        if not status_filter or eff_status == status_filter:
            quotations.append(item)

    catalog = fetch_all("SELECT * FROM quotation_catalog_items WHERE is_active=1 ORDER BY code, description")
    return render_template(
        "documents/quotations_list.html",
        quotations=quotations,
        catalog=catalog,
        catalog_categories=QUOTATION_CATALOG_CATEGORIES,
        status_labels=QUOTATION_STATUS_LABELS,
        status_filter=status_filter,
        stats=stats,
        active_tab=tab,
    )


@bp.get("/cotizaciones/<int:quotation_id>/pdf")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_pdf(quotation_id):
    q = fetch_one("SELECT * FROM quotations WHERE id=%s AND deleted_at IS NULL", (quotation_id,))
    if not q:
        return render_template("error.html", code=404, message="Cotización no encontrada."), 404
    q_items = fetch_all("SELECT * FROM quotation_items WHERE quotation_id=%s ORDER BY position, id", (quotation_id,))
    safe_client = secure_filename(q["client_name"]) or "cliente"
    filename = f"{q['doc_code']}_{safe_client}.pdf"
    stored = q["pdf_stored_name"] or f"{q['doc_code']}_{uuid.uuid4().hex[:8]}_{filename}"
    output_path = _folder() / stored
    if not output_path.exists():
        _build_quotation_pdf(output_path, _quotation_payload_from_db(q, q_items))
        execute("UPDATE quotations SET pdf_stored_name=%s WHERE id=%s", (stored, quotation_id))
    as_att = request.args.get("download") == "1"
    return send_file(output_path, mimetype="application/pdf", as_attachment=as_att, download_name=filename)


@bp.post("/cotizaciones/<int:quotation_id>/estado")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_status_update(quotation_id):
    q = fetch_one("SELECT id, doc_code, status FROM quotations WHERE id=%s AND deleted_at IS NULL", (quotation_id,))
    if not q:
        flash("Cotización no encontrada.", "danger")
        return redirect(url_for("documents.quotations_list"))
    new_status = (request.form.get("status") or "").strip()
    if new_status not in QUOTATION_STATUS_LABELS:
        flash("Estado no válido.", "danger")
        return redirect(url_for("documents.quotations_list"))
    with transaction():
        execute("UPDATE quotations SET status=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (new_status, quotation_id))
        audit_event("change_status", "documents", "quotations", quotation_id, before={"status": q["status"]}, after={"status": new_status})
    flash(f"Cotización {q['doc_code']} marcada como {QUOTATION_STATUS_LABELS[new_status]}.", "success")
    return redirect(url_for("documents.quotations_list"))


@bp.post("/cotizaciones/<int:quotation_id>/duplicar")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_duplicate(quotation_id):
    q = fetch_one("SELECT * FROM quotations WHERE id=%s AND deleted_at IS NULL", (quotation_id,))
    if not q:
        flash("Cotización no encontrada.", "danger")
        return redirect(url_for("documents.quotations_list"))
    items = fetch_all("SELECT * FROM quotation_items WHERE quotation_id=%s ORDER BY position, id", (quotation_id,))
    today = date.today()
    valid_until = (today + timedelta(days=15)).isoformat()
    new_code = _next_doc_code("JDC-COM-COT")
    with transaction():
        new_id = execute(
            """INSERT INTO quotations (
                doc_code, title, client_id, client_name, client_tax_id, client_contact, client_phone, client_email, client_address,
                issue_date, valid_until, status,
                subtotal, discount_type, discount_value, discount_amount,
                use_aiu, aiu_a, aiu_i, aiu_u,
                iva_5, iva_19, iva_total, withholding, total,
                scope_includes, scope_excludes, payment_terms, delivery_time, warranty, bank_info,
                advisor_name, advisor_role, advisor_contact, created_by
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, 'draft',
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s
            ) RETURNING id""",
            (
                new_code, f"{q['title']} (Copia)", q["client_id"], q["client_name"], q["client_tax_id"], q["client_contact"],
                q["client_phone"], q["client_email"], q["client_address"], today.isoformat(), valid_until,
                q["subtotal"], q["discount_type"], q["discount_value"], q["discount_amount"],
                q["use_aiu"], q["aiu_a"], q["aiu_i"], q["aiu_u"],
                q["iva_5"], q["iva_19"], q["iva_total"], q["withholding"], q["total"],
                q["scope_includes"], q["scope_excludes"], q["payment_terms"], q["delivery_time"], q["warranty"], q["bank_info"],
                q["advisor_name"], q["advisor_role"], q["advisor_contact"], g.user["id"],
            ),
        ).lastrowid
        for it in items:
            execute(
                """INSERT INTO quotation_items (quotation_id, position, code, description, unit, qty, unit_price, discount_pct, iva_pct, line_subtotal)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (new_id, it["position"], it["code"], it["description"], it["unit"], it["qty"], it["unit_price"], it["discount_pct"], it["iva_pct"], it["line_subtotal"]),
            )
        audit_event("duplicate_quotation", "documents", "quotations", new_id, metadata={"source_id": quotation_id, "doc_code": new_code})
    flash(f"Se creó la copia {new_code}. Puedes ajustarla y generar su PDF.", "success")
    return redirect(url_for("documents.quotation_edit", quotation_id=new_id))


@bp.post("/cotizaciones/<int:quotation_id>/convertir-proyecto")
@login_required
@access_required(roles=("admin", "gerencia", "coordinador_operativo", "asistente_administrativa"))
def quotation_to_project(quotation_id):
    q = fetch_one("SELECT * FROM quotations WHERE id=%s AND deleted_at IS NULL", (quotation_id,))
    if not q:
        flash("Cotización no encontrada.", "danger")
        return redirect(url_for("documents.quotations_list"))
    if q["project_id"]:
        return redirect(url_for("projects.project_detail", project_id=q["project_id"]))

    year = date.today().year
    existing_prjs = fetch_all("SELECT code FROM projects WHERE code LIKE %s", (f"JDC-PRY-{year}-%",))
    max_seq = 0
    for pr in existing_prjs:
        m = re.search(r"-(\d+)$", pr["code"] or "")
        if m:
            max_seq = max(max_seq, int(m.group(1)))
    prj_code = f"JDC-PRY-{year}-{max_seq + 1:03d}"

    with transaction():
        client_id = q["client_id"]
        if not client_id:
            found_cl = fetch_one("SELECT id FROM clients WHERE LOWER(name)=LOWER(%s) LIMIT 1", (q["client_name"],))
            if found_cl:
                client_id = found_cl["id"]
            else:
                client_id = execute(
                    """INSERT INTO clients (name, tax_id, contact_name, contact_phone, contact_email, address, status)
                       VALUES (%s, %s, %s, %s, %s, %s, 'active') RETURNING id""",
                    (q["client_name"], q["client_tax_id"] or None, q["client_contact"] or None, q["client_phone"] or None, q["client_email"] or None, q["client_address"] or None),
                ).lastrowid

        prj_id = execute(
            """INSERT INTO projects (client_id, code, name, client_name, client_contact, description, location, start_date, budget, status, progress_mode)
               VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'planning', 'quantity') RETURNING id""",
            (
                client_id, prj_code, q["title"] or f"Obra {q['client_name']}", q["client_name"], q["client_contact"] or None,
                f"Generado desde cotización aprobada {q['doc_code']}.", q["client_address"] or "Cartagena",
                date.today().isoformat(), float(q["total"] or 0),
            ),
        ).lastrowid
        execute(
            """INSERT INTO project_contracts (project_id, contract_number, name, contract_type, progress_mode, start_date, contract_value, status, notes)
               VALUES (%s, %s, %s, 'main', 'quantity', %s, %s, 'active', %s)""",
            (prj_id, q["doc_code"], q["title"] or "Contrato principal", date.today().isoformat(), float(q["total"] or 0), f"Origen: Cotización {q['doc_code']}"),
        )
        execute("UPDATE quotations SET status='approved', client_id=%s, project_id=%s, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (client_id, prj_id, quotation_id))

        # Si existe el PDF de la cotización, copiarlo al expediente documental del proyecto
        if q["pdf_stored_name"] and (_folder() / q["pdf_stored_name"]).exists():
            import shutil
            src_pdf = _folder() / q["pdf_stored_name"]
            pdoc_folder = Path(current_app.instance_path) / "project_documents"
            pdoc_folder.mkdir(parents=True, exist_ok=True)
            dst_stored = f"prj_{prj_id}_{uuid.uuid4().hex[:10]}.pdf"
            shutil.copy2(src_pdf, pdoc_folder / dst_stored)
            execute(
                """INSERT INTO project_documents (project_id, category, title, reference_code, doc_date, original_name, stored_name, mime_type, file_size, uploaded_by)
                   VALUES (%s, 'contrato', %s, %s, %s, %s, %s, 'application/pdf', %s, %s)""",
                (prj_id, f"Cotización aprobada {q['doc_code']}", q["doc_code"], q["issue_date"], f"{q['doc_code']}.pdf", dst_stored, src_pdf.stat().st_size, g.user["id"]),
            )

        audit_event("convert_quotation_to_project", "projects", "projects", prj_id, metadata={"quotation_id": quotation_id, "doc_code": q["doc_code"], "project_code": prj_code})

    flash(f"Proyecto {prj_code} creado automáticamente desde la cotización {q['doc_code']}.", "success")
    return redirect(url_for("projects.project_detail", project_id=prj_id))


@bp.post("/cotizaciones/catalogo")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_catalog_save():
    """Permite crear uno o varios ítems con su código en una sola acción."""
    codes = request.form.getlist("code")
    descriptions = request.form.getlist("description")
    categories = request.form.getlist("category")
    units = request.form.getlist("unit")
    prices = request.form.getlist("unit_price")
    ivas = request.form.getlist("iva_pct")

    saved = 0
    valid_cats = dict(QUOTATION_CATALOG_CATEGORIES)
    with transaction():
        for i, raw_desc in enumerate(descriptions):
            desc = (raw_desc or "").strip()
            if not desc:
                continue
            cat = (categories[i] if i < len(categories) else "servicio").strip()
            if cat not in valid_cats:
                cat = "servicio"
            raw_code = (codes[i] if i < len(codes) else "").strip().upper()[:24]
            code = raw_code or _next_catalog_code(cat)
            unit = ((units[i] if i < len(units) else "Unid") or "Unid").strip()[:16]
            try:
                price = max(0.0, float(prices[i] if i < len(prices) and prices[i] != "" else 0))
            except ValueError:
                price = 0.0
            try:
                iva = max(0.0, min(100.0, float(ivas[i] if i < len(ivas) and ivas[i] != "" else 19)))
            except ValueError:
                iva = 19.0
            execute(
                """INSERT INTO quotation_catalog_items (code, description, category, unit, unit_price, iva_pct, is_active, updated_at)
                   VALUES (%s, %s, %s, %s, %s, %s, 1, CURRENT_TIMESTAMP)
                   ON CONFLICT (code) DO UPDATE SET
                       description = EXCLUDED.description,
                       category = EXCLUDED.category,
                       unit = EXCLUDED.unit,
                       unit_price = EXCLUDED.unit_price,
                       iva_pct = EXCLUDED.iva_pct,
                       is_active = 1,
                       updated_at = CURRENT_TIMESTAMP""",
                (code, desc, cat, unit, price, iva),
            )
            saved += 1
        if saved:
            audit_event("save_catalog_items", "documents", "quotation_catalog_items", metadata={"saved": saved})

    if saved:
        flash(f"{saved} ítem(s) guardados en el catálogo con su código.", "success")
    else:
        flash("Escribe al menos la descripción de un ítem.", "warning")
    return redirect(url_for("documents.quotations_list", tab="catalogo"))


@bp.post("/cotizaciones/catalogo/<int:item_id>/eliminar")
@login_required
@access_required(roles=MANAGER_ROLES, functions=("hr.certificados",))
def quotation_catalog_delete(item_id):
    item = fetch_one("SELECT id, code, description FROM quotation_catalog_items WHERE id=%s", (item_id,))
    if item:
        with transaction():
            execute("UPDATE quotation_catalog_items SET is_active=0, updated_at=CURRENT_TIMESTAMP WHERE id=%s", (item_id,))
            audit_event("archive_catalog_item", "documents", "quotation_catalog_items", item_id, before={"code": item["code"]})
        flash(f"Ítem {item['code']} retirado del catálogo activo.", "success")
    return redirect(url_for("documents.quotations_list", tab="catalogo"))
