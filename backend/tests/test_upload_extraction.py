from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from PIL import Image
from reportlab.lib import colors
from reportlab.pdfgen import canvas
from reportlab.platypus import Table, TableStyle

from app.db.auth import require_user
from app.db.database import get_db
from app.routes import forms
from app.services import gemini_extraction as extraction
from app.services.pdf_attendance import is_unsigned_roster
from app.services.validation import generate_doubts


def _make_roster(*attendance_cells: str) -> bytes:
    output = BytesIO()
    pdf = canvas.Canvas(output)
    for attendance in attendance_cells:
        pdf.drawString(50, 800, "Form-B")
        table = Table([
            ["Sl. No", "USN", "STUDENT NAME", "25-11-2026"],
            ["", "", "", "22CY51"],
            ["1", "1DS23CY001", "Example Student", attendance],
            ["No. of Students Present", "", "", ""],
        ], colWidths=(140, 95, 130, 80))
        table.setStyle(TableStyle([
            ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
            ("TEXTCOLOR", (3, 2), (3, 2), colors.Color(0.6, 0.6, 0.6)),
        ]))
        table.wrapOn(pdf, 450, 300)
        table.drawOn(pdf, 50, 630)
        pdf.showPage()
    pdf.save()
    return output.getvalue()


def test_digital_precheck_requires_all_pages_to_be_unsigned() -> None:
    assert is_unsigned_roster(_make_roster("—", ""))
    assert not is_unsigned_roster(_make_roster("—", "AB"))
    assert not is_unsigned_roster(_make_roster("—", "A. Student"))


def test_missing_exam_name_does_not_block_attendance_extraction() -> None:
    result = extraction.ExtractionResult.model_validate_json(
        '{"form":{"room_no":"R101","exam_name":null,"sessions":['
        '{"exam_date":"2026-11-25","subject_code":"22CY51"}],"students":['
        '{"sl_no":1,"usn":"1DS23CY001","name":"Example Student","cells":['
        '{"subject_code":"22CY51","status":"present","confidence":0.98,"mark_type":"signature"}]}]}}',
        strict=True,
    )
    assert result.form is not None
    assert result.form.exam_name == ""
    assert result.form.students[0].cells[0].status == "present"


@pytest.mark.parametrize("name,mark_text,confidence,expected", [
    ("Abinav Rao", "Abinav", 0.98, "present"),
    ("Abinav Rao", "Ab", 0.98, "unclear"),
    ("Anil Bhat", "A.B.", 0.98, "unclear"),
    ("Abinav Rao", "Abinav?", 0.98, "unclear"),
    ("Abinav Rao", "Abinav", 0.55, "unclear"),
    ("Kiran Rao", "Abinav", 0.98, "unclear"),
    ("Kiran Rao", None, 0.98, "unclear"),
    ("Kiran Rao", "Ab", 0.98, "absent"),
])
def test_upload_checks_entire_absence_mark(
    name: str,
    mark_text: str | None,
    confidence: float,
    expected: str,
) -> None:
    extracted = extraction.ExtractedForm(
        room_no="R101",
        sessions=[extraction.ExtractedSession(date(2026, 11, 25), "22CY51", footer_absent_raw="1")],
        students=[extraction.ExtractedStudent(1, "1DS23CY001", name, [
            extraction.ExtractedCell("22CY51", "absent", confidence, mark_type="absence_mark", mark_text=mark_text),
        ])],
    )
    _, aligned = forms._align_extraction(extracted)
    cell = aligned.students[0].cells[0]
    assert cell.status == expected
    if expected == "present":
        assert cell.mark_type == "signature"


def test_zero_absentees_flags_a_conflicting_mark_in_its_own_exam() -> None:
    first = date(2026, 11, 25)
    second = date(2026, 11, 26)
    extracted = extraction.ExtractedForm(
        room_no="R101",
        sessions=[
            extraction.ExtractedSession(first, "22CY51", footer_absent_raw="0"),
            extraction.ExtractedSession(second, "22CY51", footer_absent_raw="1"),
        ],
        students=[extraction.ExtractedStudent(1, "1DS23CY001", "Kiran Rao", [
            extraction.ExtractedCell("22CY51", "absent", 0.98, mark_type="absence_mark", mark_text="AB"),
            extraction.ExtractedCell("22CY51", "absent", 0.98, mark_type="absence_mark", mark_text="AB"),
        ])],
    )
    _, aligned = forms._align_extraction(extracted)
    conflicting, supported = aligned.students[0].cells
    assert conflicting.status == "unclear" and "total for this exam is zero" in (conflicting.ai_note or "")
    assert supported.status == "absent"
    assert all(doubt["type"] != "footer_mismatch" for doubt in generate_doubts(aligned, []))


def test_absentee_total_mismatch_is_reported_without_changing_signatures() -> None:
    extracted = extraction.ExtractedForm(
        room_no="R101",
        sessions=[
            extraction.ExtractedSession(date(2026, 11, 25), "22CY51", footer_absent_raw="0"),
            extraction.ExtractedSession(date(2026, 11, 26), "22CY51", footer_absent_raw="1"),
        ],
        students=[extraction.ExtractedStudent(1, "1DS23CY001", "Abinav Rao", [
            extraction.ExtractedCell("22CY51", "present", 0.98, mark_type="signature", mark_text="Abinav"),
            extraction.ExtractedCell("22CY51", "present", 0.98, mark_type="signature", mark_text="Abinav"),
        ])],
    )
    _, aligned = forms._align_extraction(extracted)
    assert [cell.status for cell in aligned.students[0].cells] == ["present", "present"]
    assert [doubt["message"] for doubt in generate_doubts(aligned, [])] == [
        "2026-11-26 22CY51: Written absent total is 1. Counted 0, with 0 unclear.",
    ]


@pytest.mark.asyncio
async def test_unsigned_upload_returns_reason_before_db_or_gemini(monkeypatch: pytest.MonkeyPatch) -> None:
    app = FastAPI()
    app.include_router(forms.router, prefix="/api/forms")
    app.dependency_overrides[require_user] = lambda: uuid4()
    app.dependency_overrides[get_db] = lambda: None
    lookup = AsyncMock(return_value=uuid4())
    recognize = AsyncMock()
    monkeypatch.setattr(forms.svc, "find_upload", lookup)
    monkeypatch.setattr(forms, "extract_form", recognize)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.post(
            "/api/forms/upload", files={"file": ("roster.pdf", _make_roster("—"), "application/pdf")}
        )
    assert result.status_code == 422
    assert "No student signatures found" in result.json()["detail"]
    lookup.assert_not_awaited()
    recognize.assert_not_awaited()


def _mock_gemini(monkeypatch: pytest.MonkeyPatch, generate: AsyncMock) -> None:
    @asynccontextmanager
    async def client() -> AsyncIterator[SimpleNamespace]:
        yield SimpleNamespace(models=SimpleNamespace(generate_content=generate))

    monkeypatch.setattr(extraction.genai, "Client", Mock(return_value=SimpleNamespace(aio=client())))


@pytest.mark.asyncio
@pytest.mark.parametrize("issue, detail", [
    ("unsigned", "No student signatures found"),
    ("unreadable", "attendance table is unreadable"),
    ("not_form_b", "does not contain a Form-B"),
])
async def test_image_document_issue_does_not_retry(monkeypatch: pytest.MonkeyPatch, issue: str, detail: str) -> None:
    generate = AsyncMock(return_value=SimpleNamespace(text=f'{{"issue":"{issue}"}}'))
    _mock_gemini(monkeypatch, generate)
    image = BytesIO()
    Image.new("RGB", (100, 140), "white").save(image, "PNG")
    with pytest.raises(extraction.FormDocumentError, match=detail):
        await extraction.extract_form(image.getvalue(), "image/png")
    generate.assert_awaited_once()


@pytest.mark.asyncio
async def test_extraction_enforces_overall_deadline(monkeypatch: pytest.MonkeyPatch) -> None:
    async def stalled_request(**_: object) -> None:
        await asyncio.sleep(1)

    _mock_gemini(monkeypatch, AsyncMock(side_effect=stalled_request))
    monkeypatch.setattr(extraction, "_EXTRACTION_SECONDS", 0.05)
    with pytest.raises(extraction.ExtractionUnavailableError):
        await extraction.extract_form(b"%PDF-", "application/pdf")
