"""Motor editorial sobrio para generación de documentos y reportes PDF.

Diseño limpio, monocromático y de alta legibilidad pensado para impresión y archivo
contable/administrativo de Jardines de la Costa S.A.S.
"""

from __future__ import annotations

import html
import re
from datetime import date, datetime
from io import BytesIO
from pathlib import Path

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER, TA_JUSTIFY, TA_LEFT, TA_RIGHT
from reportlab.lib.pagesizes import letter
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.pdfgen import canvas
from reportlab.platypus import KeepTogether, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

COMPANY_NAME = "JARDINES DE LA COSTA S.A.S."
COMPANY_NIT = "NIT 900.657.271-4"
COMPANY_TAGLINE = "Diseño · Suministro · Instalación · Mantenimiento de Jardines y Sistemas de Riegos"
COMPANY_ADDRESS = "Manzanillo del Mar, Sector Zaragocilla Mza. A - Lote 5 · Cartagena de Indias"
COMPANY_CONTACT = "Cels.: 320 524 8997 – 304 210 5784 · dairomonsalve3311@hotmail.com"

# Paleta sobria (escala de grises y carbón)
COLOR_PRIMARY = colors.HexColor("#111827")      # Negro carbón (títulos y cifras)
COLOR_ACCENT = colors.HexColor("#374151")       # Gris grafito (subtítulos y líneas clave)
COLOR_INK = colors.HexColor("#111827")          # Texto principal
COLOR_SLATE = colors.HexColor("#374151")        # Texto secundario
COLOR_MUTED = colors.HexColor("#6B7280")        # Etiquetas y pies
COLOR_LINE = colors.HexColor("#E5E7EB")         # Divisores finos
COLOR_BORDER = colors.HexColor("#D1D5DB")       # Bordes exteriores suaves
COLOR_SURFACE = colors.HexColor("#F9FAFB")      # Fondo muy sutil
COLOR_HEADER_BG = colors.HexColor("#F3F4F6")    # Fondo encabezados de tabla
COLOR_TOTAL_BG = colors.HexColor("#F3F4F6")     # Fondo fila de totales

# Estados sobrios: texto oscuro con borde fino gris (solo rojo oscuro discreto en alertas críticas)
TONE_PALETTE = {
    "success": (colors.white, colors.HexColor("#111827"), colors.HexColor("#9CA3AF")),
    "warning": (colors.white, colors.HexColor("#374151"), colors.HexColor("#9CA3AF")),
    "danger": (colors.HexColor("#FEF2F2"), colors.HexColor("#991B1B"), colors.HexColor("#FCA5A5")),
    "info": (colors.white, colors.HexColor("#374151"), colors.HexColor("#D1D5DB")),
    "neutral": (colors.white, colors.HexColor("#4B5563"), colors.HexColor("#D1D5DB")),
}

MONTHS_ES = (
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
)

PAGE_WIDTH, PAGE_HEIGHT = letter  # 612 x 792 pt
CONTENT_MARGIN_X = 36
CONTENT_WIDTH = PAGE_WIDTH - (CONTENT_MARGIN_X * 2)  # 540 pt


def static_img_path(filename: str) -> Path:
    return Path(__file__).resolve().parent / "static" / "img" / filename


def fmt_cop(value, decimals: int = 0) -> str:
    """Formatea valores monetarios al estilo peso colombiano ($1.750.905)."""
    try:
        num = float(value or 0)
    except (TypeError, ValueError):
        return "$0"
    sign = "-" if num < 0 else ""
    num = abs(num)
    if decimals > 0:
        formatted = f"{num:,.{decimals}f}"
        int_part, dec_part = formatted.split(".")
        return f"{sign}${int_part.replace(',', '.')},{dec_part}"
    return f"{sign}${int(round(num)):,}".replace(",", ".")


def fmt_doc_id(raw) -> str:
    """Formatea cédulas o documentos numéricos con puntos de miles (73.199.422)."""
    text = str(raw or "").strip()
    if not text:
        return "—"
    cleaned = re.sub(r"[.\s]", "", text)
    if cleaned.isdigit() and 5 <= len(cleaned) <= 12:
        return f"{int(cleaned):,}".replace(",", ".")
    if re.fullmatch(r"\d{6,11}-\d", cleaned):
        base, dv = cleaned.split("-")
        return f"{int(base):,}".replace(",", ".") + f"-{dv}"
    return text


def fmt_date_es(raw) -> str:
    """Convierte YYYY-MM-DD en '15 de diciembre de 2026'."""
    if not raw:
        return "—"
    text = str(raw).strip()[:10]
    try:
        parsed = date.fromisoformat(text)
        return f"{parsed.day} de {MONTHS_ES[parsed.month - 1]} de {parsed.year}"
    except ValueError:
        return str(raw)


def get_corporate_styles() -> dict[str, ParagraphStyle]:
    base = getSampleStyleSheet()
    normal = base["Normal"]
    return {
        "Category": ParagraphStyle(
            "CorpCategory",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=7.2,
            leading=9.5,
            textColor=COLOR_MUTED,
            spaceAfter=2,
        ),
        "Title": ParagraphStyle(
            "CorpTitle",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=13.5,
            leading=17,
            textColor=COLOR_INK,
            spaceAfter=2,
        ),
        "Subtitle": ParagraphStyle(
            "CorpSubtitle",
            parent=normal,
            fontName="Helvetica",
            fontSize=8.5,
            leading=12,
            textColor=COLOR_MUTED,
        ),
        "Section": ParagraphStyle(
            "CorpSection",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=9.5,
            leading=13,
            textColor=COLOR_INK,
            spaceBefore=12,
            spaceAfter=5,
        ),
        "Body": ParagraphStyle(
            "CorpBody",
            parent=normal,
            fontName="Helvetica",
            fontSize=8.8,
            leading=12.5,
            textColor=COLOR_SLATE,
        ),
        "BodyJustified": ParagraphStyle(
            "CorpBodyJustified",
            parent=normal,
            fontName="Helvetica",
            fontSize=10.5,
            leading=16,
            alignment=TA_JUSTIFY,
            textColor=COLOR_INK,
        ),
        "MetaLabel": ParagraphStyle(
            "CorpMetaLabel",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=6.6,
            leading=8.5,
            textColor=COLOR_MUTED,
        ),
        "MetaValue": ParagraphStyle(
            "CorpMetaValue",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=8.4,
            leading=11,
            textColor=COLOR_INK,
        ),
        "KpiLabel": ParagraphStyle(
            "CorpKpiLabel",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=6.8,
            leading=9,
            textColor=COLOR_MUTED,
        ),
        "KpiValue": ParagraphStyle(
            "CorpKpiValue",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=11.5,
            leading=14.5,
            textColor=COLOR_INK,
        ),
        "KpiNote": ParagraphStyle(
            "CorpKpiNote",
            parent=normal,
            fontName="Helvetica",
            fontSize=6.8,
            leading=8.8,
            textColor=COLOR_MUTED,
        ),
        "Cell": ParagraphStyle(
            "CorpCell",
            parent=normal,
            fontName="Helvetica",
            fontSize=8,
            leading=10.5,
            textColor=COLOR_INK,
        ),
        "CellMuted": ParagraphStyle(
            "CorpCellMuted",
            parent=normal,
            fontName="Helvetica",
            fontSize=7.5,
            leading=9.5,
            textColor=COLOR_MUTED,
        ),
        "CellBold": ParagraphStyle(
            "CorpCellBold",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=8,
            leading=10.5,
            textColor=COLOR_INK,
        ),
        "CellRight": ParagraphStyle(
            "CorpCellRight",
            parent=normal,
            fontName="Helvetica",
            fontSize=8,
            leading=10.5,
            alignment=TA_RIGHT,
            textColor=COLOR_INK,
        ),
        "CellRightBold": ParagraphStyle(
            "CorpCellRightBold",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=8.2,
            leading=10.5,
            alignment=TA_RIGHT,
            textColor=COLOR_INK,
        ),
        "CellCenter": ParagraphStyle(
            "CorpCellCenter",
            parent=normal,
            fontName="Helvetica",
            fontSize=8,
            leading=10.5,
            alignment=TA_CENTER,
            textColor=COLOR_INK,
        ),
        "Badge": ParagraphStyle(
            "CorpBadge",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=7.4,
            leading=9.5,
            alignment=TA_CENTER,
        ),
        "SignName": ParagraphStyle(
            "CorpSignName",
            parent=normal,
            fontName="Helvetica-Bold",
            fontSize=8.3,
            leading=10.5,
            alignment=TA_CENTER,
            textColor=COLOR_INK,
        ),
        "SignRole": ParagraphStyle(
            "CorpSignRole",
            parent=normal,
            fontName="Helvetica",
            fontSize=7.3,
            leading=9.5,
            alignment=TA_CENTER,
            textColor=COLOR_MUTED,
        ),
    }


def _build_canvas_class(doc_code: str, doc_category: str, issued_by: str | None = None):
    issued_stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    logo_file = static_img_path("jdc-logo.png")

    class NumberedCorporateCanvas(canvas.Canvas):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self._saved_page_states = []

        def showPage(self):
            self._saved_page_states.append(dict(self.__dict__))
            self._startPage()

        def save(self):
            total_pages = len(self._saved_page_states)
            for state in self._saved_page_states:
                self.__dict__.update(state)
                self._draw_chrome(total_pages)
                super().showPage()
            super().save()

        def _draw_chrome(self, total_pages: int):
            self.saveState()
            width, height = self._pagesize

            # Encabezado limpio y sobrio (sin franjas de color ni cajas)
            text_x = CONTENT_MARGIN_X
            if logo_file.exists():
                try:
                    self.drawImage(
                        str(logo_file),
                        CONTENT_MARGIN_X,
                        height - 54,
                        width=32,
                        height=32,
                        preserveAspectRatio=True,
                        mask="auto",
                    )
                    text_x = CONTENT_MARGIN_X + 40
                except Exception:
                    pass

            self.setFillColor(COLOR_INK)
            self.setFont("Helvetica-Bold", 10)
            self.drawString(text_x, height - 30, COMPANY_NAME)

            self.setFillColor(COLOR_MUTED)
            self.setFont("Helvetica", 7.5)
            self.drawString(text_x, height - 41, f"{COMPANY_NIT} · Cartagena de Indias")

            # Metadatos de control a la derecha en texto plano sobrio
            self.setFillColor(COLOR_INK)
            self.setFont("Helvetica-Bold", 8.2)
            self.drawRightString(width - CONTENT_MARGIN_X, height - 30, (doc_code or "ERP-JDC")[:28])

            self.setFillColor(COLOR_MUTED)
            self.setFont("Helvetica", 7)
            self.drawRightString(width - CONTENT_MARGIN_X, height - 41, f"{(doc_category or 'DOCUMENTO').title()} · {issued_stamp}")

            # Línea divisoria simple
            self.setStrokeColor(COLOR_ACCENT)
            self.setLineWidth(0.75)
            self.line(CONTENT_MARGIN_X, height - 60, width - CONTENT_MARGIN_X, height - 60)

            # Pie de página discreto
            self.setStrokeColor(COLOR_BORDER)
            self.setLineWidth(0.6)
            self.line(CONTENT_MARGIN_X, 36, width - CONTENT_MARGIN_X, 36)

            self.setFillColor(COLOR_MUTED)
            self.setFont("Helvetica", 6.8)
            issuer_label = f" · Emitido por: {issued_by}" if issued_by else ""
            self.drawString(CONTENT_MARGIN_X, 24, f"{COMPANY_ADDRESS}{issuer_label}"[:135])
            self.drawString(CONTENT_MARGIN_X, 15, COMPANY_CONTACT)

            self.setFillColor(COLOR_SLATE)
            self.setFont("Helvetica-Bold", 7.2)
            self.drawRightString(width - CONTENT_MARGIN_X, 20, f"Página {self._pageNumber} de {total_pages}")

            self.restoreState()

    return NumberedCorporateCanvas


def build_status_pill(label: str, tone: str = "neutral", width: float = 92) -> Table:
    bg, fg, border = TONE_PALETTE.get(tone, TONE_PALETTE["neutral"])
    styles = get_corporate_styles()
    badge_style = ParagraphStyle("InlineBadge", parent=styles["Badge"], textColor=fg)
    tbl = Table([[Paragraph(html.escape(str(label).upper()), badge_style)]], colWidths=[width])
    tbl.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), bg),
                ("BOX", (0, 0), (-1, -1), 0.6, border),
                ("TOPPADDING", (0, 0), (-1, -1), 3),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
            ]
        )
    )
    return tbl


def build_title_banner(
    category: str,
    title: str,
    subtitle: str | None = None,
    *,
    badge_text: str | None = None,
    badge_tone: str = "neutral",
):
    styles = get_corporate_styles()
    left_flow = [
        Paragraph(html.escape(category.upper()), styles["Category"]),
        Paragraph(html.escape(title), styles["Title"]),
    ]
    if subtitle:
        left_flow.append(Paragraph(html.escape(subtitle), styles["Subtitle"]))

    if not badge_text:
        return left_flow

    pill = build_status_pill(badge_text, tone=badge_tone, width=106)
    wrapper = Table([[left_flow, pill]], colWidths=[CONTENT_WIDTH - 114, 114])
    wrapper.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("ALIGN", (1, 0), (1, 0), "RIGHT"),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("TOPPADDING", (0, 0), (-1, -1), 0),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 2),
            ]
        )
    )
    return [wrapper]


def build_metadata_grid(pairs: list[tuple[str, str]], cols: int = 4) -> Table:
    styles = get_corporate_styles()
    cols = max(1, min(cols, len(pairs) or 1))
    col_w = CONTENT_WIDTH / cols
    rows = []
    current_row = []
    for label, value in pairs:
        cell = [
            Paragraph(html.escape(str(label).upper()), styles["MetaLabel"]),
            Paragraph(html.escape(str(value if value not in (None, "") else "—")), styles["MetaValue"]),
        ]
        current_row.append(cell)
        if len(current_row) == cols:
            rows.append(current_row)
            current_row = []
    if current_row:
        while len(current_row) < cols:
            current_row.append([Paragraph("", styles["MetaLabel"])])
        rows.append(current_row)

    table = Table(rows, colWidths=[col_w] * cols)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), COLOR_SURFACE),
                ("LINEABOVE", (0, 0), (-1, 0), 0.6, COLOR_BORDER),
                ("LINEBELOW", (0, -1), (-1, -1), 0.6, COLOR_BORDER),
                ("INNERGRID", (0, 0), (-1, -1), 0.4, COLOR_LINE),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 5),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 5),
                ("LEFTPADDING", (0, 0), (-1, -1), 7),
                ("RIGHTPADDING", (0, 0), (-1, -1), 7),
            ]
        )
    )
    return table


def build_kpi_row(cards: list[dict]) -> Table:
    """Construye una barra sobria de indicadores clave en una sola fila."""
    styles = get_corporate_styles()
    count = max(1, len(cards))
    col_w = CONTENT_WIDTH / count

    cells = []
    for card in cards:
        inner = [
            Paragraph(html.escape(str(card.get("label", "")).upper()), styles["KpiLabel"]),
            Spacer(1, 2),
            Paragraph(html.escape(str(card.get("value", "0"))), styles["KpiValue"]),
        ]
        if card.get("note"):
            inner.extend([Spacer(1, 1), Paragraph(html.escape(str(card["note"])), styles["KpiNote"])])
        cells.append(inner)

    table = Table([cells], colWidths=[col_w] * count)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, -1), colors.white),
                ("BOX", (0, 0), (-1, -1), 0.6, COLOR_BORDER),
                ("LINEBEFORE", (1, 0), (-1, -1), 0.5, COLOR_LINE),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 8),
                ("RIGHTPADDING", (0, 0), (-1, -1), 8),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ]
        )
    )
    return table


def build_corporate_table(
    headers: list[str],
    rows: list[list],
    col_widths: list[float],
    *,
    right_cols: tuple[int, ...] = (),
    center_cols: tuple[int, ...] = (),
    total_row: bool = False,
) -> Table:
    # Ajustar proporcionalmente los anchos al CONTENT_WIDTH actual (540 pt)
    total_w = sum(col_widths) or CONTENT_WIDTH
    scaled_widths = [w * CONTENT_WIDTH / total_w for w in col_widths]

    styles = get_corporate_styles()
    header_cells = []
    for idx, head in enumerate(headers):
        align = TA_RIGHT if idx in right_cols else (TA_CENTER if idx in center_cols else TA_LEFT)
        h_style = ParagraphStyle(
            f"TblHead_{idx}",
            parent=styles["CellBold"],
            textColor=COLOR_INK,
            fontSize=7.5,
            leading=9.5,
            alignment=align,
        )
        header_cells.append(Paragraph(html.escape(str(head).upper()), h_style))

    body_rows = [header_cells]
    total_idx = len(rows) - 1 if (total_row and rows) else -1
    for r_idx, row in enumerate(rows):
        is_total = r_idx == total_idx
        formatted_row = []
        for c_idx, cell in enumerate(row):
            if isinstance(cell, (Paragraph, Table, list)):
                formatted_row.append(cell)
                continue
            if c_idx in right_cols:
                st = styles["CellRightBold"] if is_total else styles["CellRight"]
            elif c_idx in center_cols:
                st = ParagraphStyle("CellCenterBold", parent=styles["CellCenter"], fontName="Helvetica-Bold") if is_total else styles["CellCenter"]
            else:
                st = styles["CellBold"] if is_total else styles["Cell"]
            formatted_row.append(Paragraph(html.escape(str(cell if cell is not None else "—")), st))
        body_rows.append(formatted_row)

    table = Table(body_rows, colWidths=scaled_widths, repeatRows=1)
    cmds = [
        ("BACKGROUND", (0, 0), (-1, 0), COLOR_HEADER_BG),
        ("LINEABOVE", (0, 0), (-1, 0), 0.9, COLOR_ACCENT),
        ("LINEBELOW", (0, 0), (-1, 0), 0.9, COLOR_ACCENT),
        ("TOPPADDING", (0, 0), (-1, 0), 6),
        ("BOTTOMPADDING", (0, 0), (-1, 0), 6),
        ("TOPPADDING", (0, 1), (-1, -1), 5),
        ("BOTTOMPADDING", (0, 1), (-1, -1), 5),
        ("LEFTPADDING", (0, 0), (-1, -1), 5),
        ("RIGHTPADDING", (0, 0), (-1, -1), 5),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LINEBELOW", (0, 1), (-1, -1), 0.4, COLOR_LINE),
    ]
    for col in right_cols:
        cmds.append(("ALIGN", (col, 0), (col, -1), "RIGHT"))
    for col in center_cols:
        cmds.append(("ALIGN", (col, 0), (col, -1), "CENTER"))
    if total_row and len(body_rows) > 1:
        cmds.extend(
            [
                ("BACKGROUND", (0, -1), (-1, -1), COLOR_TOTAL_BG),
                ("LINEABOVE", (0, -1), (-1, -1), 0.9, COLOR_INK),
                ("LINEBELOW", (0, -1), (-1, -1), 1.1, COLOR_INK),
                ("TOPPADDING", (0, -1), (-1, -1), 6),
                ("BOTTOMPADDING", (0, -1), (-1, -1), 6),
            ]
        )
    table.setStyle(TableStyle(cmds))
    return table


def build_signature_row(signers: list[dict]) -> KeepTogether:
    """Construye bloques sobrios de firma y verificación."""
    styles = get_corporate_styles()
    count = max(1, len(signers))
    gap = 18
    box_w = (CONTENT_WIDTH - gap * (count - 1)) / count
    cells = []
    widths = []
    for idx, signer in enumerate(signers):
        raw_name = str(signer.get("name") or "").strip()
        if not raw_name or set(raw_name) <= {"_", "-", " "}:
            raw_name = "Firma autorizada"
        block_rows = [
            [Spacer(1, 22)],
            [Paragraph(html.escape(raw_name), styles["SignName"])],
            [Paragraph(html.escape(str(signer.get("role") or "")), styles["SignRole"])],
        ]
        if signer.get("detail"):
            block_rows.append([Paragraph(html.escape(str(signer["detail"])), styles["SignRole"])])
        sig_tbl = Table(block_rows, colWidths=[box_w])
        sig_tbl.setStyle(
            TableStyle(
                [
                    ("LINEBELOW", (0, 0), (0, 0), 0.7, COLOR_SLATE),
                    ("TOPPADDING", (0, 1), (0, 1), 4),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 1),
                    ("LEFTPADDING", (0, 0), (-1, -1), 4),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 4),
                ]
            )
        )
        cells.append(sig_tbl)
        widths.append(box_w)
        if idx < count - 1:
            cells.append("")
            widths.append(gap)

    outer = Table([cells], colWidths=widths)
    outer.setStyle(
        TableStyle(
            [
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
                ("VALIGN", (0, 0), (-1, -1), "BOTTOM"),
            ]
        )
    )
    return KeepTogether([Spacer(1, 16), outer])


def render_corporate_pdf(
    story: list,
    *,
    doc_code: str = "REP-ERP",
    doc_category: str = "REPORTE",
    title: str = "Jardines de la Costa S.A.S.",
    issued_by: str | None = None,
) -> BytesIO:
    buffer = BytesIO()
    actor_author = (issued_by or "").strip() or COMPANY_NAME
    doc = SimpleDocTemplate(
        buffer,
        pagesize=letter,
        leftMargin=CONTENT_MARGIN_X,
        rightMargin=CONTENT_MARGIN_X,
        topMargin=72,
        bottomMargin=48,
        title=title,
        author=actor_author,
        subject=f"Emitido por: {actor_author} · Radicado: {doc_code}",
        creator=f"RAÍZ ERP · {COMPANY_NAME}",
    )
    canvas_cls = _build_canvas_class(doc_code=doc_code, doc_category=doc_category, issued_by=issued_by)
    doc.build(story, canvasmaker=canvas_cls)
    buffer.seek(0)
    return buffer
