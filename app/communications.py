"""Módulo operativo de Comunicaciones (Todo tipo de Correos y SMS con auto-relleno y adjuntos).

Separado del módulo administrativo de configuración (`/admin/integraciones`):
aquí los usuarios autorizados redactan y envían cualquier tipo de correo electrónico
(a colaboradores masivos/filtrados, clientes, contratistas o destinatarios externos,
con plantilla corporativa HTML, CC/CCO, adjuntos subidos o documentos PDF del ERP)
y mensajes SMS masivos o individuales con campos de relleno automático.
"""

from __future__ import annotations

import base64
from datetime import date
from email.message import EmailMessage
import html
import json
import mimetypes
from pathlib import Path
import re
import smtplib
import socket
import ssl
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen
import uuid

from flask import Blueprint, current_app, flash, g, redirect, render_template, request, url_for
from werkzeug.utils import secure_filename

from .db import execute, fetch_all, fetch_one, transaction
from .pdf_theme import COMPANY_ADDRESS, COMPANY_CONTACT, COMPANY_NAME, COMPANY_NIT, fmt_date_es, fmt_doc_id
from .settings_store import get_setting, get_smtp_config, get_twilio_config
from .utils import audit_event, login_required, roles_required

bp = Blueprint("communications", __name__, url_prefix="/comunicaciones")

COMMUNICATION_ROLES = (
    "admin",
    "gerencia",
    "rrhh",
    "coordinador_operativo",
    "asistente_administrativa",
    "contabilidad",
    "sst",
)

EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$")
PHONE_RE = re.compile(r"^\+?[0-9]{7,15}$")
ALLOWED_ATTACHMENT_EXT = {
    ".pdf", ".png", ".jpg", ".jpeg", ".webp",
    ".doc", ".docx", ".xls", ".xlsx", ".csv", ".txt", ".zip",
}
MAX_TOTAL_ATTACHMENTS_BYTES = 15 * 1024 * 1024  # 15 MB

AUTOFILL_FIELDS = [
    ("nombre", "Primer nombre", "Luis"),
    ("nombre_completo", "Nombre completo / Razón social", "Luis Campo"),
    ("cedula", "Cédula / NIT", "73.199.422"),
    ("cargo", "Cargo", "Jardinero"),
    ("proyecto", "Proyecto actual", "Parque Norte"),
    ("cuadrilla", "Cuadrilla", "Cuadrilla Norte"),
    ("supervisor", "Supervisor", "Ana Supervisora"),
    ("fecha_ingreso", "Fecha de ingreso", "15 de marzo de 2025"),
    ("eps", "EPS", "Sura EPS"),
    ("arl", "ARL", "Sura ARL"),
    ("pension", "Fondo de pensión", "Porvenir"),
    ("correo", "Correo destinatario", "luis@empresa.com"),
    ("celular", "Celular destinatario", "+573001112233"),
    ("fecha_hoy", "Fecha de hoy", ""),
    ("empresa", "Empresa", COMPANY_NAME),
    ("nit_empresa", "NIT empresa", COMPANY_NIT),
    ("remitente", "Nombre remitente", ""),
    ("cargo_remitente", "Cargo remitente", ""),
]


def normalize_sms_phone(raw_phone: str | None) -> str | None:
    cleaned = re.sub(r"[\s\-().]+", "", str(raw_phone or "").strip())
    if not cleaned:
        return None
    if len(cleaned) == 10 and cleaned.isdigit() and cleaned.startswith("3"):
        prefix = get_setting("DEFAULT_SMS_COUNTRY_CODE", "+57").strip() or "+57"
        cleaned = f"{prefix}{cleaned}"
    if not PHONE_RE.match(cleaned):
        return None
    return cleaned


def parse_email_list(raw_text: str | None) -> tuple[list[str], list[str]]:
    """Separa correos por coma, punto y coma o salto de línea. Retorna `(validos, invalidos)`."""
    if not raw_text:
        return [], []
    tokens = [t.strip().lower() for t in re.split(r"[,;\n]+", str(raw_text)) if t.strip()]
    valid, invalid, seen = [], [], set()
    for tok in tokens:
        if EMAIL_RE.match(tok):
            if tok not in seen:
                seen.add(tok)
                valid.append(tok)
        else:
            invalid.append(tok)
    return valid, invalid


def sender_identity() -> tuple[str, str]:
    user = g.get("user")
    sender_name = (user["full_name"] if user else "") or COMPANY_NAME
    role_labels = {
        "admin": "Administración del Sistema",
        "gerencia": "Gerencia General",
        "rrhh": "Gestión Humana",
        "contabilidad": "Contabilidad y Finanzas",
        "coordinador_operativo": "Coordinación Operativa",
        "asistente_administrativa": "Administración",
        "sst": "Seguridad y Salud en el Trabajo (SST)",
    }
    user_roles = [r["name"] for r in g.get("user_roles", [])]
    sender_role = next((role_labels[r] for r in role_labels if r in user_roles), "Equipo Administrativo")
    return sender_name, sender_role


def base_autofill_context() -> dict[str, str]:
    s_name, s_role = sender_identity()
    today_es = fmt_date_es(date.today().isoformat())
    return {
        "nombre": "Colaborador",
        "nombre_completo": "Colaborador",
        "colaborador": "Colaborador",
        "cedula": "—",
        "cargo": "Colaborador Operativo",
        "proyecto": "Operación general",
        "cuadrilla": "General",
        "supervisor": "Coordinación Operativa",
        "fecha_ingreso": "Registrada",
        "eps": "N/A",
        "arl": "N/A",
        "pension": "N/A",
        "correo": "",
        "celular": "",
        "fecha_hoy": today_es,
        "hoy": today_es,
        "empresa": COMPANY_NAME,
        "nit_empresa": COMPANY_NIT,
        "remitente": s_name,
        "cargo_remitente": s_role,
    }


def render_autofill_tokens(text: str | None, ctx: dict[str, str]) -> str:
    """Reemplaza `{campo}` y `{{campo}}` de forma segura sin `str.format`."""
    if not text:
        return ""
    lowered = {str(k).lower(): str(v if v is not None else "") for k, v in ctx.items()}

    def _repl(match):
        key = match.group(1).strip().lower()
        return lowered.get(key, match.group(0))

    out = re.sub(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}", _repl, str(text))
    out = re.sub(r"\{\s*([a-zA-Z0-9_]+)\s*\}", _repl, out)
    return out


def fetch_employees_with_autofill(where_clause: str = "e.status = 'active' AND e.deleted_at IS NULL", args=()) -> list[dict]:
    """Obtiene colaboradores enriquecidos con su cuadrilla, supervisor, proyecto y seguridad social."""
    rows = fetch_all(
        f"""
        SELECT e.id, e.identification_number, e.first_name, e.last_name,
               e.position, e.hire_date, e.email, e.phone, e.status,
               COALESCE(eps_r.name, e.eps) AS eps_display,
               COALESCE(arl_r.name, e.arl) AS arl_display,
               COALESCE(pen_r.name, e.pension_fund) AS pension_display,
               (
                   SELECT c.name FROM crew_members cm
                   JOIN crews c ON c.id = cm.crew_id
                   WHERE cm.employee_id = e.id AND c.deleted_at IS NULL AND c.status = 'active'
                   ORDER BY c.id DESC LIMIT 1
               ) AS crew_name,
               (
                   SELECT sup.first_name || ' ' || sup.last_name
                   FROM crew_members cm
                   JOIN crews c ON c.id = cm.crew_id
                   LEFT JOIN employees sup ON sup.id = c.supervisor_employee_id
                   WHERE cm.employee_id = e.id AND c.deleted_at IS NULL AND c.status = 'active'
                   ORDER BY c.id DESC LIMIT 1
               ) AS supervisor_name,
               COALESCE(
                   (
                       SELECT p.name FROM crew_members cm
                       JOIN crews c ON c.id = cm.crew_id
                       JOIN projects p ON p.id = c.project_id
                       WHERE cm.employee_id = e.id AND c.deleted_at IS NULL AND p.deleted_at IS NULL
                       ORDER BY c.id DESC LIMIT 1
                   ),
                   (
                       SELECT p2.name FROM project_assignments pa
                       JOIN projects p2 ON p2.id = pa.project_id
                       WHERE pa.employee_id = e.id AND p2.deleted_at IS NULL
                       ORDER BY pa.id DESC LIMIT 1
                   )
               ) AS project_name
        FROM employees e
        LEFT JOIN reference_items eps_r ON eps_r.id = e.eps_reference_id
        LEFT JOIN reference_items arl_r ON arl_r.id = e.arl_reference_id
        LEFT JOIN reference_items pen_r ON pen_r.id = e.pension_fund_reference_id
        WHERE {where_clause}
        ORDER BY e.last_name, e.first_name
        """,
        args,
    )
    base = base_autofill_context()
    enriched = []
    for r in rows:
        first = (r["first_name"] or "").strip()
        last = (r["last_name"] or "").strip()
        full = f"{first} {last}".strip()
        norm_phone = normalize_sms_phone(r["phone"]) or (r["phone"] or "").strip()
        ctx = {
            **base,
            "nombre": first or full,
            "nombre_completo": full,
            "colaborador": full,
            "cedula": fmt_doc_id(r["identification_number"]),
            "cargo": (r["position"] or "Colaborador Operativo").strip(),
            "proyecto": (r["project_name"] or "Operación general").strip(),
            "cuadrilla": (r["crew_name"] or "General").strip(),
            "supervisor": (r["supervisor_name"] or "Coordinación Operativa").strip(),
            "fecha_ingreso": fmt_date_es(r["hire_date"]) if r["hire_date"] else "Registrada",
            "eps": (r["eps_display"] or "N/A").strip(),
            "arl": (r["arl_display"] or "N/A").strip(),
            "pension": (r["pension_display"] or "N/A").strip(),
            "correo": (r["email"] or "").strip().lower(),
            "celular": norm_phone,
        }
        enriched.append({**dict(r), "full_name": full, "autofill": ctx})
    return enriched


def wrap_corporate_email_html(subject: str, plain_body: str) -> str:
    """Convierte el texto del correo en una pieza HTML institucional sobria y compatible."""
    paragraphs_html = []
    for block in re.split(r"\n\s*\n", (plain_body or "").strip()):
        lines_out = []
        is_list = True
        raw_lines = [ln for ln in block.splitlines() if ln.strip() != ""]
        if not raw_lines:
            continue
        for ln in raw_lines:
            s = ln.strip()
            if not (s.startswith("- ") or s.startswith("• ")):
                is_list = False
        if is_list:
            items = []
            for ln in raw_lines:
                txt = html.escape(ln.strip()[2:].strip())
                txt = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", txt)
                items.append(f"<li style='margin-bottom:4px;'>{txt}</li>")
            paragraphs_html.append("<ul style='margin:0 0 14px 18px;padding:0;'>" + "".join(items) + "</ul>")
        else:
            for ln in raw_lines:
                txt = html.escape(ln)
                txt = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", txt)
                lines_out.append(txt)
            paragraphs_html.append(
                "<p style='margin:0 0 14px 0;line-height:1.62;color:#1e293b;font-size:14.5px;'>"
                + "<br>".join(lines_out)
                + "</p>"
            )
    inner = "".join(paragraphs_html)
    esc_subj = html.escape(subject or COMPANY_NAME)
    return f"""<!doctype html>
<html lang="es">
<body style="margin:0;padding:20px 12px;background:#f1f5f9;font-family:'Segoe UI',Arial,sans-serif;">
  <table role="presentation" width="100%" cellspacing="0" cellpadding="0" style="max-width:620px;margin:0 auto;background:#ffffff;border:1px solid #cbd5e1;border-radius:8px;overflow:hidden;">
    <tr>
      <td style="background:#065f46;padding:16px 24px;color:#ffffff;">
        <div style="font-size:16px;font-weight:700;letter-spacing:0.02em;">{html.escape(COMPANY_NAME)}</div>
        <div style="font-size:11.5px;opacity:0.88;margin-top:2px;">{html.escape(COMPANY_NIT)} · Cartagena de Indias</div>
      </td>
    </tr>
    <tr>
      <td style="padding:24px;">
        <div style="font-size:12px;font-weight:700;color:#065f46;text-transform:uppercase;letter-spacing:0.04em;margin-bottom:12px;">{esc_subj}</div>
        {inner}
      </td>
    </tr>
    <tr>
      <td style="background:#f8fafc;border-top:1px solid #e2e8f0;padding:12px 24px;font-size:11.5px;color:#64748b;text-align:center;">
        {html.escape(COMPANY_ADDRESS)}<br>{html.escape(COMPANY_CONTACT)}
      </td>
    </tr>
  </table>
</body>
</html>"""


def build_mime_email(
    cfg: dict,
    to_addr: str,
    subject: str,
    plain_body: str,
    *,
    use_html: bool = True,
    cc: list[str] | tuple[str, ...] = (),
    bcc: list[str] | tuple[str, ...] = (),
    reply_to: str = "",
    attachments: list[tuple[str, str, bytes]] | tuple = (),
) -> EmailMessage:
    msg = EmailMessage()
    msg["From"] = cfg["sender"]
    msg["To"] = to_addr
    msg["Subject"] = subject
    if cc:
        msg["Cc"] = ", ".join(cc)
    if bcc:
        msg["Bcc"] = ", ".join(bcc)
    eff_reply = (reply_to or cfg.get("reply_to") or "").strip()
    if eff_reply and EMAIL_RE.match(eff_reply):
        msg["Reply-To"] = eff_reply

    msg.set_content(plain_body)
    if use_html:
        msg.add_alternative(wrap_corporate_email_html(subject, plain_body), subtype="html")

    for filename, mime_type, raw_bytes in attachments:
        mtype = mime_type or mimetypes.guess_type(filename)[0] or "application/octet-stream"
        maintype, _, subtype = mtype.partition("/")
        msg.add_attachment(
            raw_bytes,
            maintype=maintype or "application",
            subtype=subtype or "octet-stream",
            filename=filename,
        )
    return msg


def _open_smtp_client(cfg: dict, timeout: int = 12):
    """Abre conexión SMTP soportando tanto SSL implícito (puerto 465) como STARTTLS (587/25)."""
    host = cfg["host"]
    port = int(cfg["port"])
    if port == 465:
        client = smtplib.SMTP_SSL(host, port, timeout=timeout, context=ssl.create_default_context())
        client.ehlo()
    else:
        client = smtplib.SMTP(host, port, timeout=timeout)
        client.ehlo()
        if cfg["use_tls"]:
            client.starttls(context=ssl.create_default_context())
            client.ehlo()
    if cfg["user"] and cfg["password"]:
        client.login(cfg["user"], cfg["password"])
    return client


def _friendly_smtp_error(exc: Exception, cfg: dict) -> str:
    host, port = cfg.get("host"), cfg.get("port")
    if isinstance(exc, smtplib.SMTPAuthenticationError):
        return (
            "El servidor SMTP rechazó el usuario o contraseña. "
            "Si usas Gmail, Outlook o Zoho, genera y pega una 'Contraseña de aplicación' (no tu clave normal)."
        )
    if isinstance(exc, socket.gaierror):
        return f"No se encontró el servidor SMTP '{host}'. Verifica que el host esté bien escrito."
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return f"Tiempo de espera agotado al conectar con {host}:{port}. Verifica tu internet o prueba con puerto 587 (STARTTLS) o 465 (SSL)."
    if isinstance(exc, ConnectionRefusedError):
        return f"El servidor {host}:{port} rechazó la conexión. Verifica el puerto (587 o 465)."
    if isinstance(exc, ssl.SSLError):
        return f"Error de cifrado SSL/TLS con {host}:{port}. Usa puerto 465 (SSL) o 587 con STARTTLS activado."
    return f"No se pudo conectar con el servidor SMTP ({host}:{port}). Verifica host, puerto, cifrado y credenciales."


def test_smtp_connection() -> tuple[bool, str]:
    cfg = get_smtp_config()
    if cfg is None:
        return False, "Configura primero el servidor SMTP (SMTP_HOST)."
    try:
        with _open_smtp_client(cfg, timeout=12) as client:
            client.noop()
        return True, f"Conexión SMTP verificada correctamente con {cfg['host']}:{cfg['port']}."
    except Exception as exc:
        current_app.logger.exception("Fallo en prueba de conexión SMTP")
        return False, _friendly_smtp_error(exc, cfg)


def dispatch_smtp_batch(
    items: list[dict],
    *,
    use_html: bool = True,
    cc: list[str] = (),
    bcc: list[str] = (),
    reply_to: str = "",
    attachments: list[tuple[str, str, bytes]] = (),
) -> tuple[list[tuple[str, str | None]] | None, str | None, str | None]:
    """Envía una lista de correos `{'to': ..., 'subject': ..., 'body': ...}` reutilizando una sesión SMTP."""
    cfg = get_smtp_config()
    if cfg is None:
        return None, "provider_not_configured", "El servidor SMTP no está configurado. Configúralo en Administración → API e integraciones."
    results = []
    try:
        with _open_smtp_client(cfg, timeout=20) as client:
            for idx, item in enumerate(items):
                msg = build_mime_email(
                    cfg,
                    item["to"],
                    item["subject"],
                    item["body"],
                    use_html=use_html,
                    # CC/CCO solo en el primer mensaje o en envíos individuales para no duplicar copias N veces
                    cc=cc if idx == 0 else (),
                    bcc=bcc if idx == 0 else (),
                    reply_to=reply_to,
                    attachments=attachments,
                )
                try:
                    client.send_message(msg)
                    results.append(("sent", None))
                except Exception:
                    current_app.logger.exception("Error enviando correo individual en lote SMTP")
                    results.append(("failed", "delivery_failed"))
        return results, None, None
    except Exception as exc:
        current_app.logger.exception("Error abriendo sesión SMTP")
        return None, "delivery_failed", _friendly_smtp_error(exc, cfg)


def dispatch_twilio_sms(recipient: str, body: str) -> tuple[bool, str, str | None]:
    cfg = get_twilio_config()
    if cfg is None:
        return (
            False,
            "provider_not_configured",
            "El proveedor de SMS no está configurado. Configúralo en Administración → API e integraciones.",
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


def _load_erp_attachment(doc_id: int | None = None, quotation_id: int | None = None) -> list[tuple[str, str, bytes]]:
    folder = Path(current_app.instance_path) / "documents"
    out = []
    if doc_id:
        doc = fetch_one("SELECT doc_code, original_name, stored_name FROM generated_documents WHERE id = %s", (doc_id,))
        if doc and doc["stored_name"]:
            fpath = folder / doc["stored_name"]
            if fpath.exists():
                fname = doc["original_name"] or f"{doc['doc_code']}.pdf"
                mtype = mimetypes.guess_type(fname)[0] or "application/pdf"
                out.append((fname, mtype, fpath.read_bytes()))
    if quotation_id:
        q = fetch_one("SELECT * FROM quotations WHERE id = %s AND deleted_at IS NULL", (quotation_id,))
        if q:
            safe_client = secure_filename(q["client_name"]) or "cliente"
            fname = f"{q['doc_code']}_{safe_client}.pdf"
            stored = q["pdf_stored_name"]
            fpath = folder / stored if stored else None
            if not fpath or not fpath.exists():
                from .documents import _build_quotation_pdf, _quotation_payload_from_db
                folder.mkdir(parents=True, exist_ok=True)
                stored = stored or f"{q['doc_code']}_{uuid.uuid4().hex[:8]}_{fname}"
                fpath = folder / stored
                q_items = fetch_all("SELECT * FROM quotation_items WHERE quotation_id = %s ORDER BY position, id", (quotation_id,))
                _build_quotation_pdf(fpath, _quotation_payload_from_db(q, q_items))
                execute("UPDATE quotations SET pdf_stored_name = %s WHERE id = %s", (stored, quotation_id))
            if fpath and fpath.exists():
                out.append((fname, "application/pdf", fpath.read_bytes()))
    return out


@bp.get("")
@login_required
@roles_required(*COMMUNICATION_ROLES)
def index():
    providers = {
        "smtp": get_smtp_config() is not None,
        "sms": get_twilio_config() is not None,
    }
    templates = fetch_all(
        "SELECT id, code, name, category, channel, subject, body, created_by FROM communication_templates WHERE is_active = 1 ORDER BY id ASC"
    )
    employees = fetch_employees_with_autofill()
    clients = fetch_all(
        "SELECT id, name, tax_id, contact_name, contact_email, contact_phone FROM clients WHERE status = 'active' ORDER BY name"
    )
    contractors = fetch_all(
        "SELECT id, legal_name, tax_id, contact_name, email, phone FROM contractors WHERE status = 'active' AND deleted_at IS NULL ORDER BY legal_name"
    )
    projects = fetch_all(
        "SELECT id, code, name FROM projects WHERE deleted_at IS NULL AND status IN ('planning', 'active') ORDER BY code"
    )
    crews = fetch_all(
        """
        SELECT c.id, c.name, COALESCE(p.code, '') AS project_code
        FROM crews c LEFT JOIN projects p ON p.id = c.project_id
        WHERE c.deleted_at IS NULL AND c.status = 'active'
        ORDER BY c.name
        """
    )
    recent_docs = fetch_all(
        """
        SELECT d.id, d.doc_code, d.original_name, e.id AS employee_id,
               e.first_name || ' ' || e.last_name AS employee_name, COALESCE(e.email, '') AS employee_email
        FROM generated_documents d
        JOIN employees e ON e.id = d.employee_id
        ORDER BY d.id DESC LIMIT 40
        """
    )
    recent_quotations = fetch_all(
        """
        SELECT id, doc_code, title, client_name, COALESCE(client_email, '') AS client_email
        FROM quotations
        WHERE deleted_at IS NULL
        ORDER BY id DESC LIMIT 40
        """
    )
    recent_messages = fetch_all(
        """
        SELECT m.id, m.channel, m.recipient, m.subject, m.provider, m.status, m.created_at,
               u.full_name AS actor_name
        FROM api_outbound_messages m
        LEFT JOIN users u ON u.id = m.created_by
        ORDER BY m.id DESC LIMIT 30
        """
    )

    prefill = {
        "audience": "all_active",
        "selected_emp_id": None,
        "free_recipients": "",
        "subject": "",
        "body": "",
        "attach_doc_id": request.args.get("attach_doc", type=int),
        "attach_quotation_id": request.args.get("attach_quotation", type=int),
    }
    if prefill["attach_doc_id"]:
        drow = fetch_one(
            """
            SELECT d.id, d.doc_code, t.name AS template_name, e.id AS emp_id, e.email
            FROM generated_documents d
            JOIN document_templates t ON t.id = d.template_id
            JOIN employees e ON e.id = d.employee_id
            WHERE d.id = %s
            """,
            (prefill["attach_doc_id"],),
        )
        if drow:
            prefill["audience"] = "selected_employees"
            prefill["selected_emp_id"] = drow["emp_id"]
            prefill["subject"] = f"{drow['template_name']} ({drow['doc_code']}) — {COMPANY_NAME}"
            prefill["body"] = (
                "Hola {nombre},\n\n"
                f"Adjunto remitimos el documento oficial **{drow['template_name']}** con radicado **{drow['doc_code']}**.\n\n"
                "Cordialmente,\n{remitente}\n{cargo_remitente}"
            )
    elif prefill["attach_quotation_id"]:
        qrow = fetch_one("SELECT * FROM quotations WHERE id = %s AND deleted_at IS NULL", (prefill["attach_quotation_id"],))
        if qrow:
            prefill["audience"] = "free"
            prefill["free_recipients"] = qrow["client_email"] or ""
            prefill["subject"] = f"Cotización {qrow['doc_code']} · {qrow['title']} — {COMPANY_NAME}"
            prefill["body"] = (
                f"Estimado(a) {qrow['client_contact'] or qrow['client_name']},\n\n"
                f"Reciba un cordial saludo de **{COMPANY_NAME}** ({COMPANY_NIT}).\n\n"
                f"Adjunto enviamos nuestra propuesta comercial **{qrow['doc_code']} — {qrow['title']}**. "
                "Quedamos atentos a sus comentarios o aprobación.\n\n"
                "Atentamente,\n{remitente}\n{cargo_remitente}"
            )

    stats = {
        "active_employees": len(employees),
        "with_email": sum(1 for e in employees if e["autofill"]["correo"] and EMAIL_RE.match(e["autofill"]["correo"])),
        "with_phone": sum(1 for e in employees if normalize_sms_phone(e["phone"])),
    }
    sample_ctx = employees[0]["autofill"] if employees else base_autofill_context()

    return render_template(
        "communications/index.html",
        providers=providers,
        templates=templates,
        employees=employees,
        clients=clients,
        contractors=contractors,
        projects=projects,
        crews=crews,
        recent_docs=recent_docs,
        recent_quotations=recent_quotations,
        recent_messages=recent_messages,
        autofill_fields=AUTOFILL_FIELDS,
        sample_ctx=sample_ctx,
        prefill=prefill,
        stats=stats,
    )


@bp.post("/enviar")
@login_required
@roles_required(*COMMUNICATION_ROLES)
def send_communication():
    channel = (request.form.get("channel") or "email").strip().lower()
    if channel not in {"email", "sms"}:
        flash("Canal inválido. Selecciona Correo electrónico o SMS.", "danger")
        return redirect(url_for("communications.index"))

    audience = (request.form.get("audience") or "all_active").strip().lower()
    subject_tpl = (request.form.get("subject") or "").strip()
    body_tpl = (request.form.get("body") or "").strip()
    dry_run = request.form.get("dry_run") == "1"
    use_html = request.form.get("use_html", "1") == "1"

    if not body_tpl:
        flash("Escribe el contenido del mensaje antes de enviar.", "danger")
        return redirect(url_for("communications.index"))
    if channel == "email" and not subject_tpl:
        flash("El asunto es obligatorio para enviar correos electrónicos.", "danger")
        return redirect(url_for("communications.index"))
    if channel == "sms" and len(body_tpl) > 480:
        flash("El mensaje SMS no debe superar 480 caracteres.", "danger")
        return redirect(url_for("communications.index"))

    cc_list, bad_cc = parse_email_list(request.form.get("cc")) if channel == "email" else ([], [])
    bcc_list, bad_bcc = parse_email_list(request.form.get("bcc")) if channel == "email" else ([], [])
    reply_to = (request.form.get("reply_to") or "").strip() if channel == "email" else ""
    if bad_cc or bad_bcc:
        flash(f"Revisa los correos en CC/CCO: {', '.join(bad_cc + bad_bcc)}", "danger")
        return redirect(url_for("communications.index"))
    if reply_to and not EMAIL_RE.match(reply_to):
        flash("El correo de 'Responder a' no tiene un formato válido.", "danger")
        return redirect(url_for("communications.index"))

    if not dry_run:
        if channel == "email" and get_smtp_config() is None:
            flash("El servidor SMTP aún no está configurado. Configúralo en Administración → API e integraciones o activa 'Modo prueba'.", "warning")
            return redirect(url_for("communications.index"))
        if channel == "sms" and get_twilio_config() is None:
            flash("El proveedor SMS aún no está configurado. Configúralo en Administración → API e integraciones o activa 'Modo prueba'.", "warning")
            return redirect(url_for("communications.index"))

    # Adjuntos (solo para correo electrónico)
    attachments: list[tuple[str, str, bytes]] = []
    if channel == "email":
        attach_doc_id = request.form.get("attach_doc_id", type=int)
        attach_quotation_id = request.form.get("attach_quotation_id", type=int)
        attachments.extend(_load_erp_attachment(attach_doc_id, attach_quotation_id))

        total_bytes = sum(len(b) for _, _, b in attachments)
        for fobj in request.files.getlist("attachments"):
            if not fobj or not fobj.filename:
                continue
            safe_name = secure_filename(fobj.filename) or "adjunto.bin"
            ext = Path(safe_name).suffix.lower()
            if ext not in ALLOWED_ATTACHMENT_EXT:
                flash(f"Tipo de adjunto no permitido: {safe_name}.", "danger")
                return redirect(url_for("communications.index"))
            raw = fobj.read()
            total_bytes += len(raw)
            if total_bytes > MAX_TOTAL_ATTACHMENTS_BYTES:
                flash("Los archivos adjuntos superan el límite total de 15 MB.", "danger")
                return redirect(url_for("communications.index"))
            attachments.append((safe_name, fobj.mimetype or "application/octet-stream", raw))

    # Resolver audiencia y contextos de auto-relleno
    base_ctx = base_autofill_context()
    candidates: list[dict] = []

    if audience == "all_active":
        for emp in fetch_employees_with_autofill():
            candidates.append({"label": emp["full_name"], "email": emp["email"], "phone": emp["phone"], "ctx": emp["autofill"]})
    elif audience == "project":
        pid = request.form.get("project_id", type=int)
        if not pid:
            flash("Selecciona un proyecto válido.", "danger")
            return redirect(url_for("communications.index"))
        emps = fetch_employees_with_autofill(
            """e.status = 'active' AND e.deleted_at IS NULL AND (
                EXISTS (SELECT 1 FROM project_assignments pa WHERE pa.project_id = %s AND pa.employee_id = e.id)
                OR EXISTS (SELECT 1 FROM crews c JOIN crew_members cm ON cm.crew_id = c.id WHERE c.project_id = %s AND cm.employee_id = e.id AND c.deleted_at IS NULL)
            )""",
            (pid, pid),
        )
        for emp in emps:
            candidates.append({"label": emp["full_name"], "email": emp["email"], "phone": emp["phone"], "ctx": emp["autofill"]})
    elif audience == "crew":
        cid = request.form.get("crew_id", type=int)
        if not cid:
            flash("Selecciona una cuadrilla válida.", "danger")
            return redirect(url_for("communications.index"))
        emps = fetch_employees_with_autofill(
            "e.status = 'active' AND e.deleted_at IS NULL AND EXISTS (SELECT 1 FROM crew_members cm WHERE cm.crew_id = %s AND cm.employee_id = e.id)",
            (cid,),
        )
        for emp in emps:
            candidates.append({"label": emp["full_name"], "email": emp["email"], "phone": emp["phone"], "ctx": emp["autofill"]})
    elif audience == "selected_employees":
        ids = [int(x) for x in request.form.getlist("employee_ids") if str(x).isdigit()]
        if not ids:
            flash("Marca al menos un colaborador en la lista.", "warning")
            return redirect(url_for("communications.index"))
        ph = ", ".join("%s" for _ in ids)
        for emp in fetch_employees_with_autofill(f"e.id IN ({ph}) AND e.deleted_at IS NULL", ids):
            candidates.append({"label": emp["full_name"], "email": emp["email"], "phone": emp["phone"], "ctx": emp["autofill"]})
    elif audience == "clients":
        cids = [int(x) for x in request.form.getlist("client_ids") if str(x).isdigit()]
        if cids:
            ph = ", ".join("%s" for _ in cids)
            crows = fetch_all(f"SELECT * FROM clients WHERE id IN ({ph}) ORDER BY name", cids)
        else:
            crows = fetch_all("SELECT * FROM clients WHERE status = 'active' ORDER BY name")
        for cl in crows:
            cname = (cl["contact_name"] or cl["name"] or "Cliente").strip()
            ctx = {
                **base_ctx,
                "nombre": cname.split()[0] if cname else "Cliente",
                "nombre_completo": cl["name"] or cname,
                "colaborador": cl["name"] or cname,
                "cedula": cl["tax_id"] or "—",
                "cargo": "Cliente",
                "correo": (cl["contact_email"] or "").strip().lower(),
                "celular": normalize_sms_phone(cl["contact_phone"]) or "",
            }
            candidates.append({"label": cl["name"], "email": cl["contact_email"], "phone": cl["contact_phone"], "ctx": ctx})
    elif audience == "contractors":
        kids = [int(x) for x in request.form.getlist("contractor_ids") if str(x).isdigit()]
        if kids:
            ph = ", ".join("%s" for _ in kids)
            krows = fetch_all(f"SELECT * FROM contractors WHERE id IN ({ph}) AND deleted_at IS NULL ORDER BY legal_name", kids)
        else:
            krows = fetch_all("SELECT * FROM contractors WHERE status = 'active' AND deleted_at IS NULL ORDER BY legal_name")
        for ct in krows:
            cname = (ct["contact_name"] or ct["legal_name"] or "Contratista").strip()
            ctx = {
                **base_ctx,
                "nombre": cname.split()[0] if cname else "Contratista",
                "nombre_completo": ct["legal_name"] or cname,
                "colaborador": ct["legal_name"] or cname,
                "cedula": ct["tax_id"] or "—",
                "cargo": ct["service_type"] or "Contratista",
                "correo": (ct["email"] or "").strip().lower(),
                "celular": normalize_sms_phone(ct["phone"]) or "",
            }
            candidates.append({"label": ct["legal_name"], "email": ct["email"], "phone": ct["phone"], "ctx": ctx})
    elif audience == "free":
        raw_dest = (request.form.get("free_recipients") or "").strip()
        custom_name = (request.form.get("free_recipient_name") or "").strip()
        if not raw_dest:
            flash("Escribe al menos un correo o número destinatario.", "warning")
            return redirect(url_for("communications.index"))
        tokens = [t.strip() for t in re.split(r"[,;\n]+", raw_dest) if t.strip()]
        for tok in tokens:
            fallback_name = custom_name or (tok.split("@")[0].replace(".", " ").title() if "@" in tok else "Destinatario")
            ctx = {
                **base_ctx,
                "nombre": fallback_name.split()[0] if fallback_name else "Estimado(a)",
                "nombre_completo": custom_name or fallback_name,
                "colaborador": custom_name or fallback_name,
                "correo": tok.lower() if "@" in tok else "",
                "celular": tok if "@" not in tok else "",
            }
            candidates.append({"label": custom_name or tok, "email": tok if channel == "email" else None, "phone": tok if channel == "sms" else None, "ctx": ctx})
    else:
        flash("Audiencia seleccionada no válida.", "danger")
        return redirect(url_for("communications.index"))

    # Permitir además escribir correo(s) o celular(es) destino directamente al momento de enviar
    raw_extra = (request.form.get("extra_recipients") or "").strip()
    if raw_extra and audience != "free":
        for tok in [t.strip() for t in re.split(r"[,;\n]+", raw_extra) if t.strip()]:
            fallback_name = tok.split("@")[0].replace(".", " ").title() if "@" in tok else "Destinatario"
            ctx = {
                **base_ctx,
                "nombre": fallback_name.split()[0] if fallback_name else "Estimado(a)",
                "nombre_completo": fallback_name,
                "colaborador": fallback_name,
                "correo": tok.lower() if "@" in tok else "",
                "celular": tok if "@" not in tok else "",
            }
            candidates.append({
                "label": tok,
                "email": tok if channel == "email" else None,
                "phone": tok if channel == "sms" else None,
                "ctx": ctx,
            })

    prepared = []
    skipped = []
    seen = set()
    for cand in candidates:
        if channel == "email":
            contact = (cand["email"] or "").strip().lower()
            if not contact or not EMAIL_RE.match(contact):
                skipped.append(cand["label"])
                continue
        else:
            contact = normalize_sms_phone(cand["phone"])
            if not contact:
                skipped.append(cand["label"])
                continue
        if contact in seen:
            continue
        seen.add(contact)
        ctx = {**cand["ctx"], ("correo" if channel == "email" else "celular"): contact}
        p_subj = render_autofill_tokens(subject_tpl, ctx) if channel == "email" else None
        p_body = render_autofill_tokens(body_tpl, ctx)
        prepared.append({"to": contact, "label": cand["label"], "subject": p_subj, "body": p_body})

    if not prepared:
        msg = "Ninguno de los destinatarios elegidos tiene un correo válido." if channel == "email" else "Ninguno de los destinatarios elegidos tiene un celular válido."
        if skipped:
            msg += f" Omitidos: {', '.join(skipped[:6])}{'...' if len(skipped) > 6 else ''}."
        flash(msg, "warning")
        return redirect(url_for("communications.index"))

    batch_id = f"com_{uuid.uuid4().hex[:10]}"
    if dry_run:
        provider = "smtp_dry_run" if channel == "email" else "sms_dry_run"
        outcomes = [("queued", None) for _ in prepared]
    elif channel == "email":
        provider = "smtp"
        outcomes, err_code, err_msg = dispatch_smtp_batch(
            prepared,
            use_html=use_html,
            cc=cc_list,
            bcc=bcc_list,
            reply_to=reply_to,
            attachments=attachments,
        )
        if outcomes is None:
            flash(err_msg or f"Error de envío ({err_code}).", "danger")
            return redirect(url_for("communications.index"))
    else:
        provider = "twilio_sms"
        outcomes = []
        for item in prepared:
            ok, st_or_err, _ = dispatch_twilio_sms(item["to"], item["body"])
            outcomes.append(("sent", None) if ok else ("failed", st_or_err))

    sent_n = queued_n = failed_n = 0
    with transaction():
        for item, (st, err_tag) in zip(prepared, outcomes):
            if st == "sent":
                sent_n += 1
            elif st == "queued":
                queued_n += 1
            else:
                failed_n += 1
            meta = {
                "batch_id": batch_id,
                "audience": audience,
                "dry_run": dry_run,
                "attachments": [fn for fn, _, _ in attachments],
                "cc": cc_list,
            }
            if err_tag:
                meta["error"] = err_tag
            execute(
                """
                INSERT INTO api_outbound_messages (channel, recipient, subject, body, provider, status, metadata_json, created_by)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (channel, item["to"], item["subject"], item["body"], provider, st, json.dumps(meta, ensure_ascii=False), g.user["id"]),
            )
        audit_event(
            "communications_dispatch",
            "communications",
            "api_outbound_messages",
            metadata={
                "batch_id": batch_id,
                "channel": channel,
                "audience": audience,
                "dry_run": dry_run,
                "sent": sent_n,
                "queued": queued_n,
                "failed": failed_n,
                "skipped": len(skipped),
                "attachments_count": len(attachments),
            },
        )

    summary = (
        f"Comunicación procesada ({'Modo prueba' if dry_run else 'Envío real'}): "
        f"{sent_n} enviado(s), {queued_n} en cola, {failed_n} fallido(s)"
    )
    if skipped:
        summary += f", {len(skipped)} omitido(s) sin contacto ({', '.join(skipped[:4])}{'...' if len(skipped) > 4 else ''})"
    flash(summary + ".", "success" if failed_n == 0 else "warning")
    return redirect(url_for("communications.index"))


@bp.post("/plantillas/guardar")
@login_required
@roles_required(*COMMUNICATION_ROLES)
def save_template():
    name = (request.form.get("name") or "").strip()
    channel = (request.form.get("channel") or "both").strip().lower()
    if channel not in {"email", "sms", "both"}:
        channel = "both"
    category = (request.form.get("category") or "general").strip().lower() or "general"
    subject = (request.form.get("subject") or "").strip() or None
    body = (request.form.get("body") or "").strip()
    if not name or not body:
        flash("Indica un nombre y el texto del mensaje para guardar la plantilla.", "danger")
        return redirect(url_for("communications.index"))
    code = f"USR-{uuid.uuid4().hex[:8].upper()}"
    with transaction():
        created = execute(
            """
            INSERT INTO communication_templates (code, name, category, channel, subject, body, is_active, created_by)
            VALUES (%s, %s, %s, %s, %s, %s, 1, %s)
            RETURNING id
            """,
            (code, name[:120], category[:40], channel, subject, body, g.user["id"]),
        )
        audit_event("create_comm_template", "communications", "communication_templates", created.lastrowid, after={"name": name, "channel": channel})
    flash(f"Plantilla «{name}» guardada y disponible para futuros envíos.", "success")
    return redirect(url_for("communications.index"))


@bp.post("/plantillas/<int:tpl_id>/eliminar")
@login_required
@roles_required("admin", "gerencia", "rrhh")
def delete_template(tpl_id):
    row = fetch_one("SELECT id, code, name FROM communication_templates WHERE id = %s", (tpl_id,))
    if row:
        execute("UPDATE communication_templates SET is_active = 0, updated_at = CURRENT_TIMESTAMP WHERE id = %s", (tpl_id,))
        audit_event("archive_comm_template", "communications", "communication_templates", tpl_id, before={"name": row["name"]})
        flash(f"Plantilla «{row['name']}» retirada de la lista activa.", "success")
    return redirect(url_for("communications.index"))
