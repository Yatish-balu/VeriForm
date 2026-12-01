"""Upload and retrieve Form-B sheets and their review queues."""

from __future__ import annotations

import asyncio
import logging
from collections import defaultdict
from dataclasses import replace
from hashlib import sha256
from uuid import UUID

from fastapi import APIRouter, Depends, File, Form, HTTPException, Response, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.db import service as svc
from app.db.auth import require_user
from app.db.database import get_db
from app.db.supabase_client import delete_image, sign_form_image, upload_image
from app.models.orm import Form as StoredForm
from app.models.schemas import (
    AttendanceReviewIn,
    AttendanceReviewOut,
    DoubtOut,
    FormDetailOut,
    FormListItem,
    FormStatus,
    IdentityReviewRow,
    ReviewQueueItem,
)
from app.services.export import generate_form_pdf
from app.services.gemini_extraction import (
    ExtractedCell,
    ExtractedForm,
    ExtractionUnavailableError,
    FormDocumentError,
    extract_form,
)
from app.services.pdf_attendance import is_unsigned_roster
from app.services.validation import generate_doubts, identity_needs_review, validate_attendance_marks

router = APIRouter(dependencies=[Depends(require_user)])
logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 20 * 1024 * 1024
FILE_FORMATS = {
    "image/jpeg": ("jpg", bytes.fromhex("ffd8ff")),
    "image/png": ("png", bytes.fromhex("89504e470d0a1a0a")),
    "application/pdf": ("pdf", b"%PDF-"),
}


def _align_extraction(extracted: ExtractedForm) -> tuple[list[dict], ExtractedForm]:
    """Align each student row with the paper columns before saving and validating."""
    sessions = [
        {"exam_date": session.exam_date, "subject_code": session.subject_code.strip().upper()}
        for session in extracted.sessions
    ]
    if not extracted.room_no.strip() or not sessions or not extracted.students:
        raise HTTPException(422, "No room, exam sessions, or students were found on this Form-B.")
    if any(not session["subject_code"] for session in sessions):
        raise HTTPException(422, "A Form-B exam column has no subject code.")
    if len({(s["exam_date"], s["subject_code"]) for s in sessions}) != len(sessions):
        raise HTTPException(422, "Two Form-B exam columns have the same date and subject code.")

    columns: dict[str, list[int]] = defaultdict(list)
    for index, session in enumerate(sessions):
        columns[session["subject_code"]].append(index)

    # Validation keys cells by subject; include the date to distinguish repeated codes.
    validation_codes = [f"{s['exam_date']} {s['subject_code']}" for s in sessions]
    validation_sessions = [
        replace(session, subject_code=code)
        for session, code in zip(extracted.sessions, validation_codes)
    ]
    students = []
    usns = set()
    for student in extracted.students:
        usn = student.usn.strip().upper()
        if not usn or usn in usns:
            raise HTTPException(422, "The sheet contains missing or duplicate student USNs.")
        usns.add(usn)
        row: list[ExtractedCell | None] = [None] * len(sessions)
        cells_by_code: dict[str, list[ExtractedCell]] = defaultdict(list)
        for cell in student.cells:
            cells_by_code[cell.subject_code.strip().upper()].append(cell)
            if cell.status not in ("present", "absent", "unclear") or not 0 <= cell.confidence <= 1:
                raise HTTPException(422, f"Invalid attendance reading on row {student.sl_no}.")

        for code, cells in cells_by_code.items():
            positions = columns.get(code, [])
            # The extraction contract returns repeated subject codes in sheet-column order.
            if len(cells) != len(positions):
                raise HTTPException(422, f"Cannot match the {code} attendance cells on row {student.sl_no}.")
            for index, cell in zip(positions, cells):
                row[index] = cell

        cells = [
            replace(cell, subject_code=code) if cell else ExtractedCell(
                code, "unclear", 0.0, "No attendance reading was returned for this cell."
            )
            for code, cell in zip(validation_codes, row)
        ]
        students.append(replace(student, usn=usn, cells=cells))

    aligned = replace(extracted, sessions=validation_sessions, students=students)
    return sessions, validate_attendance_marks(aligned)


async def form_detail(form: StoredForm, *, include_preview: bool = True) -> FormDetailOut:
    """Serialize a form and supply a fresh private preview link when available."""
    detail = FormDetailOut.model_validate(form)
    if any(doubt.type == "unreadable_usn" and doubt.attendance_id is None for doubt in detail.doubts):
        rows = {}
        for cell in detail.attendance:
            if cell.student and identity_needs_review(cell.student.usn, cell.student.name):
                rows[(cell.sl_no, cell.student_id)] = IdentityReviewRow(
                    student_id=cell.student_id,
                    sl_no=cell.sl_no,
                    usn=cell.student.usn,
                    name=cell.student.name,
                )
        detail.identity_review_rows = sorted(
            rows.values(), key=lambda row: (row.sl_no is None, row.sl_no or 0, row.usn)
        )
    if not include_preview:
        detail.image_url = None
    elif form.image_url:
        try:
            detail.image_url = await run_in_threadpool(sign_form_image, form.image_url, form.id)
        except Exception:
            logger.warning("Cannot sign the preview for form %s", form.id)
            detail.image_url = None
    return detail


async def _reuse_upload(db: AsyncSession, form_id: UUID | None, response: Response) -> FormDetailOut:
    form = await svc.get_form(db, form_id) if form_id is not None else None
    if form is None:
        raise HTTPException(409, "The existing upload changed. Try uploading again.")
    await db.commit()
    response.status_code = status.HTTP_200_OK
    return await form_detail(form)


@router.post(
    "/upload",
    response_model=FormDetailOut,
    status_code=status.HTTP_201_CREATED,
    responses={200: {"model": FormDetailOut, "description": "Already uploaded"}},
)
async def upload_form(
    response: Response,
    file: UploadFile = File(..., description="JPG, PNG, or PDF of the B-form sheet"),
    uploaded_by: UUID | None = Form(None, description="Optional authenticated user UUID"),
    user_id: UUID = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> FormDetailOut:
    if uploaded_by is not None and uploaded_by != user_id:
        raise HTTPException(403, "The uploader must match the authenticated user.")

    content_type = file.content_type
    file_format = FILE_FORMATS.get(content_type)
    if file_format is None:
        raise HTTPException(400, "Unsupported file type. Use JPG, PNG, or PDF.")

    extension, signature = file_format
    file_bytes = await file.read(MAX_UPLOAD_BYTES + 1)
    if len(file_bytes) > MAX_UPLOAD_BYTES:
        raise HTTPException(413, "File too large. Maximum size is 20 MB.")
    if not file_bytes.startswith(signature):
        raise HTTPException(400, "The file contents do not match the selected JPG, PNG, or PDF type.")
    if content_type == "application/pdf" and await run_in_threadpool(is_unsigned_roster, file_bytes):
        raise HTTPException(422, str(FormDocumentError("unsigned")))

    source_sha256 = sha256(file_bytes).hexdigest()
    existing_id = await svc.find_upload(db, user_id, source_sha256)
    if existing_id is not None:
        return await _reuse_upload(db, existing_id, response)
    # Release the database connection while Gemini processes the upload.
    await db.rollback()

    try:
        extracted = await extract_form(file_bytes, content_type)
    except FormDocumentError as exc:
        raise HTTPException(422, str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(422, "Unable to read this Form-B. Check that the whole sheet is legible.") from exc
    except ExtractionUnavailableError as exc:
        raise HTTPException(503, "The attendance recognition service did not return a result. Try uploading again.") from exc
    except NotImplementedError as exc:
        raise HTTPException(503, "Form-B extraction is not available.") from exc
    except Exception as exc:
        logger.warning("Form-B extraction failed (%s)", type(exc).__name__)
        raise HTTPException(502, "Form-B extraction failed. Try uploading again.") from exc

    sessions_data, extracted = _align_extraction(extracted)

    form = await svc.save_form(
        db,
        room_no=extracted.room_no.strip(),
        exam_name=extracted.exam_name,
        semester=extracted.semester,
        department=extracted.department,
        footer_present_raw=extracted.footer_present_raw,
        footer_absent_raw=extracted.footer_absent_raw,
        uploaded_by=user_id,
        source_sha256=source_sha256,
    )
    if form is None:
        existing_id = await svc.find_upload(db, user_id, source_sha256)
        return await _reuse_upload(db, existing_id, response)
    sessions = await svc.save_sessions(db, form.id, sessions_data)
    students = await svc.save_or_get_students(db, {student.usn: student.name for student in extracted.students})

    records = []
    for student in extracted.students:
        for session, cell in zip(sessions, student.cells):
            records.append({
                "form_id": form.id,
                "session_id": session.id,
                "student_id": students[student.usn].id,
                "sl_no": student.sl_no,
                "status": cell.status,
                "confidence": cell.confidence,
                "ai_note": cell.ai_note,
            })

    attendance = await svc.save_attendance_bulk(db, records)
    doubts = list(generate_doubts(extracted, attendance))
    flagged = {doubt.get("attendance_id") for doubt in doubts}
    doubts.extend(
        {
            "attendance_id": cell.id,
            "type": "unclear_attendance",
            "message": f"Confirm the attendance status for row {cell.sl_no}.",
            "ai_guess": "unclear",
        }
        for cell in attendance
        if cell.status == "unclear" and cell.id not in flagged
    )
    await svc.save_doubts_bulk(db, form.id, doubts)

    filename = f"{form.id}.{extension}"
    image_path = f"forms/{filename}"
    await svc.set_form_image_url(db, form.id, image_path)
    detail = FormDetailOut.model_validate(await svc.set_form_status(db, form.id, "needs_review"))

    try:
        await run_in_threadpool(upload_image, file_bytes, filename, content_type)
    except Exception as exc:
        logger.warning("Cannot upload the preview for form %s", form.id)
        raise HTTPException(503, "Form-B storage is unavailable. Try uploading again.") from exc

    try:
        try:
            detail.image_url = await run_in_threadpool(sign_form_image, image_path, form.id)
        except Exception as exc:
            raise HTTPException(503, "Cannot create a preview link. Try uploading again.") from exc
        await db.commit()
    except Exception:
        try:
            await run_in_threadpool(delete_image, filename)
        except Exception:
            logger.warning("Cannot remove the unused preview for form %s", form.id)
        raise
    return detail


@router.get("/", response_model=list[FormListItem], include_in_schema=False)
@router.get("", response_model=list[FormListItem])
async def list_forms(status: FormStatus | None = None, db: AsyncSession = Depends(get_db)):
    """List uploads with their open doubt count and finalization eligibility."""
    return await svc.list_forms(db, status=status)


@router.get("/review-queue", response_model=list[ReviewQueueItem])
async def review_queue(form_id: UUID | None = None, db: AsyncSession = Depends(get_db)) -> list[ReviewQueueItem]:
    """Return review items and previews in one request."""
    forms = await svc.get_review_forms(db, form_id)
    await db.commit()
    items: list[ReviewQueueItem] = []
    for start in range(0, len(forms), 8):
        details = await asyncio.gather(*(
            form_detail(form, include_preview=form_id is not None or form.status != "final")
            for form in forms[start : start + 8]
        ))
        for detail in details:
            cells = {cell.id: cell for cell in detail.attendance}
            sessions = {session.id: session for session in detail.sessions}
            for doubt in detail.doubts:
                cell = cells.get(doubt.attendance_id) if doubt.attendance_id else None
                student = cell.student if cell else None
                session = sessions.get(cell.session_id) if cell else None
                items.append(ReviewQueueItem(
                    **doubt.model_dump(),
                    room_no=detail.room_no,
                    exam_name=detail.exam_name,
                    uploaded_at=detail.created_at,
                    image_url=detail.image_url,
                    usn=student.usn if student else None,
                    student_name=student.name if student else None,
                    sl_no=cell.sl_no if cell else None,
                    exam_date=session.exam_date if session else None,
                    subject_code=session.subject_code if session else None,
                    confidence=cell.confidence if cell else None,
                    identity_review_rows=detail.identity_review_rows if doubt.type == "unreadable_usn" and not doubt.attendance_id else [],
                ))
    return items


@router.get("/{form_id}", response_model=FormDetailOut)
async def get_form(form_id: UUID, db: AsyncSession = Depends(get_db)):
    """Retrieve the sheet, exam sessions, attendance, and review history."""
    form = await svc.get_form(db, form_id)
    if form is None:
        raise HTTPException(404, "Form not found.")
    return await form_detail(form)


@router.get("/{form_id}/doubts", response_model=list[DoubtOut])
async def list_form_doubts(
    form_id: UUID,
    resolved: bool | None = None,
    db: AsyncSession = Depends(get_db),
):
    """List all doubts or filter by whether they have been resolved."""
    if not await svc.form_exists(db, form_id):
        raise HTTPException(404, "Form not found.")
    return await svc.get_doubts(db, form_id, resolved=resolved)


@router.patch("/{form_id}/attendance/{attendance_id}", response_model=AttendanceReviewOut)
async def review_attendance(
    form_id: UUID,
    attendance_id: UUID,
    body: AttendanceReviewIn,
    user_id: UUID = Depends(require_user),
    db: AsyncSession = Depends(get_db),
) -> AttendanceReviewOut:
    """Save the reviewer decision for a cell and its related doubts."""
    try:
        resolved = await svc.review_attendance(db, form_id, attendance_id, body.status, user_id)
    except svc.ReviewConflict as exc:
        raise HTTPException(409, str(exc)) from exc
    if resolved is None:
        raise HTTPException(404, "Attendance cell not found on this Form-B.")
    await db.commit()
    return AttendanceReviewOut(id=attendance_id, status=body.status, resolved_doubt_ids=resolved)


# ─────────────────────────────────────────────────────────────
# GET /api/forms/{id}/export
# ─────────────────────────────────────────────────────────────
@router.get("/{form_id}/export")
async def export_form_pdf(form_id: UUID, draft: bool = False, db: AsyncSession = Depends(get_db)) -> Response:
    """Export a form's attendance sheet as a downloadable PDF."""
    form = await svc.get_form(db, form_id)
    if not form:
        raise HTTPException(status_code=404, detail="Form not found.")
    if form.status != "final" and not draft:
        raise HTTPException(409, "Finish reviewing and finalize this Form-B before exporting the verified PDF.")

    pdf_bytes = generate_form_pdf(form)
    safe_room = "".join(c if c.isalnum() or c in "-_" else "_" for c in (form.room_no or "unknown"))
    suffix = "_draft" if form.status != "final" else ""
    filename = f"form_b_{safe_room}_{form_id}{suffix}.pdf"
    return Response(
        content=pdf_bytes,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
