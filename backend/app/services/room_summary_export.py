"""Render downloadable reports for a single room and exam session."""

from __future__ import annotations

from contextlib import closing
from io import BytesIO
from math import ceil
from threading import Lock
from typing import Literal
from xml.sax.saxutils import escape

import pypdfium2 as pdfium
from PIL import Image
from reportlab.lib.colors import HexColor
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.pdfgen.canvas import Canvas
from reportlab.platypus import Flowable, LongTable, Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

from app.models.schemas import SessionSummaryOut

RoomExportFormat = Literal["pdf", "png"]
_PDFIUM_LOCK = Lock()
_INK = HexColor("#111827")
_MUTED = HexColor("#475569")
_ACCENT = HexColor("#293F2D")


def _build_pdf(room_no: str, session: SessionSummaryOut) -> bytes:
    output = BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=A4, leftMargin=40, rightMargin=40, topMargin=40, bottomMargin=42,
        title=f"Attendance Summary - {room_no} - {session.subject_code}",
    )
    title = ParagraphStyle("RoomReportTitle", fontName="Helvetica-Bold", fontSize=21, leading=25, textColor=_INK)
    subtitle = ParagraphStyle("RoomReportSubtitle", fontSize=11, leading=16, textColor=_MUTED)
    row_text = ParagraphStyle("RoomReportCell", fontSize=9, leading=12, textColor=_INK)
    verified = "Verified" if session.verified else "Awaiting review"
    context = f"{room_no}   /   {session.subject_code}   /   {session.exam_date.isoformat()}"
    metrics = Table([
        ["Total students", "Present", "Absent", "Unclear", "Attendance rate"],
        [session.total, session.present, session.absent, session.unclear, f"{session.percentage:g}%"],
    ], colWidths=[document.width / 5] * 5, hAlign="LEFT")
    metrics.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, -1), HexColor("#EDF3ED")),
        ("TEXTCOLOR", (0, 0), (-1, 0), _ACCENT),
        ("FONTNAME", (0, 1), (-1, 1), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, 0), 9),
        ("FONTSIZE", (0, 1), (-1, 1), 14),
        ("TOPPADDING", (0, 0), (-1, 0), 8),
        ("BOTTOMPADDING", (0, 1), (-1, 1), 10),
    ]))

    content: list[Flowable] = [
        Paragraph("Room Attendance Summary", title),
        Spacer(1, 5),
        Paragraph(escape(f"{context}   /   {verified}"), subtitle),
        Spacer(1, 14),
        metrics,
        Spacer(1, 14),
    ]
    rows = [["USN", "Student name", "Status"]]
    for students, status in ((session.present_students, "Present"), (session.absent_students, "Absent")):
        rows.extend([
            Paragraph(escape(student.usn), row_text),
            Paragraph(escape(student.name), row_text),
            status,
        ] for student in students)

    if len(rows) > 1:
        roster = LongTable(rows, colWidths=[110, document.width - 190, 80], repeatRows=1, hAlign="LEFT")
        roster.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), _ACCENT),
            ("TEXTCOLOR", (0, 0), (-1, 0), HexColor("#FFFFFF")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 9),
            ("VALIGN", (0, 0), (-1, -1), "TOP"),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [HexColor("#FFFFFF"), HexColor("#F5F7F5")]),
            ("TOPPADDING", (0, 0), (-1, -1), 4),
            ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
        ]))
        content.append(roster)
    else:
        content.append(Paragraph("No present or absent student records for this session.", subtitle))

    def add_footer(canvas: Canvas, report: SimpleDocTemplate) -> None:
        canvas.setFont("Helvetica", 9)
        canvas.setFillColor(_MUTED)
        canvas.drawString(report.leftMargin, 24, "VeriForm")
        canvas.drawRightString(A4[0] - report.rightMargin, 24, f"Page {canvas.getPageNumber()}")

    document.build(content, onFirstPage=add_footer, onLaterPages=add_footer)
    return output.getvalue()


def _render_png(pdf_bytes: bytes) -> bytes:
    # PDFium calls must be serialized, even for separate documents.
    with _PDFIUM_LOCK, closing(pdfium.PdfDocument(pdf_bytes)) as document:
        page_count = len(document)
        scale = min(1.5, 24000 / (A4[1] * page_count))
        stride = ceil(A4[1] * scale) + 10
        with Image.new("RGB", (ceil(A4[0] * scale), stride * page_count - 10), "#E5E7EB") as image:
            for index in range(page_count):
                with closing(document.get_page(index)) as page, closing(page.render(scale=scale)) as bitmap:
                    with bitmap.to_pil() as rendered:
                        image.paste(rendered, (0, index * stride))
            output = BytesIO()
            image.save(output, format="PNG")
            return output.getvalue()


def generate_room_session_export(room_no: str, session: SessionSummaryOut, format: RoomExportFormat) -> bytes:
    pdf_bytes = _build_pdf(room_no, session)
    return pdf_bytes if format == "pdf" else _render_png(pdf_bytes)
