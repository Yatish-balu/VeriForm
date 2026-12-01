"""
VeriForm — Database Service Layer
All database operations go through this module.
Routes and services NEVER write raw SQL — they call these functions.
Author: Bhanuprasad
"""

from __future__ import annotations

import re
from datetime import date, datetime, timezone
from typing import Dict, List, Literal, Optional
from uuid import UUID

from sqlalchemy import and_, case, distinct, func, or_, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload, selectinload
from sqlalchemy.sql.selectable import Subquery

from app.models.orm import Attendance, ChatMessage, Doubt, Form, Session, Student


# ══════════════════════════════════════════════════════════════
# FORMS
# ══════════════════════════════════════════════════════════════

async def save_form(
    db: AsyncSession,
    *,
    room_no: str,
    exam_name: str,
    semester: str,
    department: str,
    uploaded_by: UUID,
    source_sha256: str,
    image_url: Optional[str] = None,
    footer_present_raw: Optional[str] = None,
    footer_absent_raw: Optional[str] = None,
) -> Optional[Form]:
    """Insert a processing form unless another request saved the same upload."""
    stmt = insert(Form).values(
        room_no=room_no,
        exam_name=exam_name,
        semester=semester,
        department=department,
        image_url=image_url,
        footer_present_raw=footer_present_raw,
        footer_absent_raw=footer_absent_raw,
        uploaded_by=uploaded_by,
        source_sha256=source_sha256,
        status="processing",
    ).on_conflict_do_nothing(
        index_elements=[Form.uploaded_by, Form.source_sha256],
        index_where=and_(Form.duplicate_of.is_(None), Form.source_sha256.is_not(None)),
    ).returning(Form)
    return (await db.scalars(stmt)).one_or_none()


async def find_upload(db: AsyncSession, user_id: UUID, source_sha256: str) -> Optional[UUID]:
    """Find the saved form for a byte-identical upload by this user."""
    return await db.scalar(select(Form.id).where(
        Form.uploaded_by == user_id,
        Form.source_sha256 == source_sha256,
        Form.duplicate_of.is_(None),
    ))


async def get_form(db: AsyncSession, form_id: UUID) -> Optional[Form]:
    """Fetch a form with all related sessions, attendance (+ student), and doubts."""
    stmt = (
        select(Form)
        .where(Form.id == form_id)
        .options(
            selectinload(Form.sessions),
            selectinload(Form.attendance).joinedload(Attendance.student),
            selectinload(Form.doubts),
        )
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none()


async def get_review_forms(db: AsyncSession, form_id: UUID | None = None) -> list[Form]:
    """Load review details for the visible queue with a fixed set of queries."""
    has_doubts = select(Doubt.id).where(Doubt.form_id == Form.id)
    stmt = select(Form).options(
        selectinload(Form.doubts),
        selectinload(Form.attendance).joinedload(Attendance.student),
        selectinload(Form.sessions),
    )
    if form_id is not None:
        stmt = stmt.where(Form.id == form_id, has_doubts.exists())
    else:
        stmt = stmt.where(
            Form.duplicate_of.is_(None),
            has_doubts.exists(),
        )
    return list(await db.scalars(stmt.order_by(Form.created_at.desc(), Form.id)))


async def form_exists(db: AsyncSession, form_id: UUID) -> bool:
    return await db.scalar(select(Form.id).where(Form.id == form_id)) is not None


async def list_forms(
    db: AsyncSession,
    uploaded_by: Optional[UUID] = None,
    status: Optional[str] = None,
) -> List[Dict]:
    """
    Returns a lightweight list of forms with open-doubt counts and finalization eligibility.
    Optionally filtered by uploader or status.
    """
    category = case(
        (Doubt.type == "unreadable_usn", Doubt.type),
        (Doubt.attendance_id.is_not(None), ":attendance"),
        else_=Doubt.type,
    )
    group_message = case((and_(Doubt.attendance_id.is_(None), Doubt.type != "unreadable_usn"), Doubt.message))
    # Use the same grouping as the Review Queue cards.
    open_doubt_count = func.count(distinct(tuple_(category, Doubt.attendance_id, group_message))).filter(Doubt.id.is_not(None))
    has_unclear_attendance = select(Attendance.id).where(
        Attendance.form_id == Form.id,
        Attendance.status == "unclear",
    ).exists()
    stmt = select(
        Form.id,
        Form.room_no,
        Form.exam_name,
        Form.status,
        Form.created_at,
        open_doubt_count.label("open_doubts"),
        (
            (Form.status == "needs_review")
            & (open_doubt_count == 0)
            & ~has_unclear_attendance
        ).label("can_finalize"),
    ).outerjoin(Doubt, and_(Doubt.form_id == Form.id, Doubt.resolved.is_(False))).where(
        Form.duplicate_of.is_(None)
    ).group_by(Form.id)

    if uploaded_by:
        stmt = stmt.where(Form.uploaded_by == uploaded_by)
    if status:
        stmt = stmt.where(Form.status == status)

    stmt = stmt.order_by(Form.created_at.desc(), Form.id)
    result = await db.execute(stmt)
    return [row._asdict() for row in result.all()]


async def set_form_status(db: AsyncSession, form_id: UUID, status: str) -> Optional[Form]:
    """Update a form's status field."""
    await db.execute(
        update(Form).where(Form.id == form_id).values(status=status)
    )
    return await get_form(db, form_id)


async def set_form_image_url(db: AsyncSession, form_id: UUID, image_url: str) -> None:
    """Store the private object key for a form's image."""
    await db.execute(update(Form).where(Form.id == form_id).values(image_url=image_url))


# ══════════════════════════════════════════════════════════════
# SESSIONS
# ══════════════════════════════════════════════════════════════

async def save_sessions(
    db: AsyncSession,
    form_id: UUID,
    sessions: List[Dict],   # [{"exam_date": date, "subject_code": str}, ...]
) -> List[Session]:
    """Bulk-insert exam session columns for a form."""
    objs = [
        Session(form_id=form_id, exam_date=s["exam_date"], subject_code=s["subject_code"])
        for s in sessions
    ]
    db.add_all(objs)
    await db.flush()
    return objs


async def get_sessions(db: AsyncSession, form_id: UUID) -> List[Session]:
    result = await db.execute(select(Session).where(Session.form_id == form_id))
    return list(result.scalars().all())


# ══════════════════════════════════════════════════════════════
# STUDENTS
# ══════════════════════════════════════════════════════════════

def _extract_branch(usn: str) -> str:
    """Derive the branch from a USN such as '1DS23CY037'."""
    match = re.fullmatch(r"[0-9][A-Z]{2}[0-9]{2}([A-Z]{2})[0-9]{3}", usn.upper())
    return match[1] if match else "UNKNOWN"


async def save_or_get_student(
    db: AsyncSession,
    usn: str,
    name: str,
    branch: Optional[str] = None,
) -> Student:
    """
    Upsert a student by USN.
    If the student already exists, return the existing row.
    Branch is auto-derived from the USN if not provided.
    """
    stmt = (
        insert(Student)
        .values(usn=usn, name=name, branch=branch or _extract_branch(usn))
        .on_conflict_do_nothing(index_elements=[Student.usn])
        .returning(Student)
    )
    student = (await db.execute(stmt)).scalar_one_or_none()
    if student is not None:
        return student
    return (await db.execute(select(Student).where(Student.usn == usn))).scalar_one()


async def get_student_by_usn(db: AsyncSession, usn: str) -> Optional[Student]:
    result = await db.execute(select(Student).where(Student.usn == usn))
    return result.scalar_one_or_none()


async def save_or_get_students(db: AsyncSession, names_by_usn: dict[str, str]) -> dict[str, Student]:
    """Insert missing students in batches while keeping existing roster entries."""
    ordered_usns = sorted(names_by_usn)
    students: dict[str, Student] = {}
    batch_size = 500
    for start in range(0, len(ordered_usns), batch_size):
        batch = ordered_usns[start : start + batch_size]
        inserted = await db.scalars(
            insert(Student)
            .values([{"usn": usn, "name": names_by_usn[usn], "branch": _extract_branch(usn)} for usn in batch])
            .on_conflict_do_nothing(index_elements=[Student.usn])
            .returning(Student)
        )
        students.update((student.usn, student) for student in inserted)
        existing_usns = [usn for usn in batch if usn not in students]
        if existing_usns:
            existing = await db.scalars(select(Student).where(Student.usn.in_(existing_usns)))
            students.update((student.usn, student) for student in existing)
    return students


# ══════════════════════════════════════════════════════════════
# ATTENDANCE
# ══════════════════════════════════════════════════════════════

async def save_attendance_bulk(
    db: AsyncSession,
    records: List[Dict],
) -> List[Attendance]:
    """
    Bulk-insert attendance rows.
    Each dict must contain: form_id, session_id, student_id, sl_no,
                             status, confidence, ai_note
    """
    objs = [
        Attendance(
            form_id=r["form_id"],
            session_id=r["session_id"],
            student_id=r["student_id"],
            sl_no=r.get("sl_no"),
            status=r["status"],
            confidence=r.get("confidence"),
            ai_note=r.get("ai_note"),
        )
        for r in records
    ]
    db.add_all(objs)
    await db.flush()
    return objs


async def get_attendance(
    db: AsyncSession,
    form_id: UUID,
    session_id: Optional[UUID] = None,
) -> List[Attendance]:
    """Fetch attendance rows for a form, optionally filtered by session."""
    stmt = (
        select(Attendance)
        .where(Attendance.form_id == form_id)
        .options(selectinload(Attendance.student))
    )
    if session_id:
        stmt = stmt.where(Attendance.session_id == session_id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def update_attendance_status(
    db: AsyncSession,
    attendance_id: UUID,
    status: str,
    resolved_by: UUID,
) -> Optional[Attendance]:
    """
    Mark an attendance cell as present/absent/unclear after human review.
    Records who resolved it and when.
    """
    result = await db.execute(
        update(Attendance)
        .where(Attendance.id == attendance_id)
        .values(
            status=status,
            resolved_by=resolved_by,
            resolved_at=datetime.now(timezone.utc),
        )
        .returning(Attendance)
    )
    return result.scalar_one_or_none()


# ══════════════════════════════════════════════════════════════
# DOUBTS
# ══════════════════════════════════════════════════════════════

async def save_doubts_bulk(
    db: AsyncSession,
    form_id: UUID,
    doubts: List[Dict],
) -> List[Doubt]:
    """
    Bulk-insert doubt rows generated by the validation engine.
    Each dict: attendance_id (opt), type, message, ai_guess
    """
    objs = [
        Doubt(
            form_id=form_id,
            attendance_id=d.get("attendance_id"),
            type=d["type"],
            message=d["message"],
            ai_guess=d.get("ai_guess"),
            resolved=False,
        )
        for d in doubts
    ]
    db.add_all(objs)
    await db.flush()
    return objs


async def get_doubts(
    db: AsyncSession,
    form_id: UUID,
    resolved: Optional[bool] = None,
) -> List[Doubt]:
    """List doubts for a form. Pass resolved=False to get only open doubts."""
    stmt = select(Doubt).where(Doubt.form_id == form_id)
    if resolved is not None:
        stmt = stmt.where(Doubt.resolved == resolved)
    stmt = stmt.order_by(Doubt.created_at.asc(), Doubt.id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


class ReviewConflict(Exception):
    pass


class InvalidResolution(Exception):
    pass


async def review_attendance(
    db: AsyncSession,
    form_id: UUID,
    attendance_id: UUID,
    attendance_status: Literal["present", "absent"],
    reviewer: UUID,
) -> list[UUID] | None:
    """Confirm a cell and resolve its attendance doubts under the form review lock."""
    form = await db.get(Form, form_id, with_for_update=True)
    if form is None:
        return None
    if form.duplicate_of is not None or form.status != "needs_review":
        raise ReviewConflict("Only the original Form-B awaiting review can be edited.")
    attendance = await db.scalar(select(Attendance).where(
        Attendance.id == attendance_id, Attendance.form_id == form_id,
    ))
    if attendance is None:
        return None
    if attendance.status != attendance_status or attendance.resolved_at is None:
        await update_attendance_status(db, attendance_id, attendance_status, reviewer)
    resolved = await db.scalars(update(Doubt).where(
        Doubt.form_id == form_id,
        Doubt.attendance_id == attendance_id,
        Doubt.type != "unreadable_usn",
        or_(Doubt.resolved.is_(False), Doubt.resolution.in_(("present", "absent"))),
    ).values(resolved=True, resolution=attendance_status).returning(Doubt.id))
    return list(resolved)


async def resolve_doubt(
    db: AsyncSession,
    doubt_id: UUID,
    resolution: str,
    *,
    resolved_by: UUID,
    attendance_status: Optional[str] = None,
    resolve_related: bool = False,
) -> tuple[Optional[Doubt], list[UUID]]:
    """Save the review decision and any attendance correction in one transaction."""
    form = await db.scalar(
        select(Form).join(Doubt, Doubt.form_id == Form.id)
        .where(Doubt.id == doubt_id)
        .with_for_update(of=Form)
    )
    if form is None:
        return None, []
    if form.duplicate_of is not None:
        raise ReviewConflict("This upload is linked to the original Form-B. Review the original form.")

    # Read both rows after taking the form lock so a queued reviewer sees the latest decision.
    result = await db.execute(
        select(Doubt, Attendance)
        .outerjoin(Attendance, Attendance.id == Doubt.attendance_id)
        .where(Doubt.id == doubt_id)
    )
    review = result.one_or_none()
    if review is None:
        return None, []
    doubt, attendance = review
    identity_doubt = doubt.type == "unreadable_usn"
    if attendance is not None and attendance.form_id != form.id:
        raise InvalidResolution("This doubt references an attendance cell from another form.")
    if attendance_status and attendance is None:
        raise InvalidResolution("This doubt has no attendance cell to update.")
    if identity_doubt and (attendance_status or resolution.lower() in ("present", "absent")):
        raise InvalidResolution("Record an identity review note for this doubt.")
    if not identity_doubt and attendance is not None and not attendance_status and resolution in ("present", "absent"):
        attendance_status = resolution

    related = None
    if resolve_related:
        if identity_doubt:
            related = and_(Doubt.type == doubt.type, Doubt.attendance_id == doubt.attendance_id)
        elif attendance_status:
            related = and_(Doubt.attendance_id == doubt.attendance_id, Doubt.type != "unreadable_usn")
        elif doubt.attendance_id is None:
            related = and_(Doubt.attendance_id.is_(None), Doubt.type == doubt.type, Doubt.message == doubt.message)

    if doubt.resolved:
        if doubt.resolution == resolution and (
            attendance_status is None or attendance.status == attendance_status
        ):
            if related is None:
                return doubt, [doubt.id]
            confirmed = await db.scalars(
                select(Doubt.id).where(
                    Doubt.form_id == form.id, related, Doubt.resolved.is_(True), Doubt.resolution == resolution
                )
            )
            return doubt, list(confirmed)
        if attendance is None or attendance.status != "unclear" or attendance_status is None:
            raise ReviewConflict("This doubt has already been resolved.")
    if form.status != "needs_review":
        raise ReviewConflict("Only forms awaiting review can be edited.")
    if not identity_doubt and attendance is not None and attendance.status == "unclear" and attendance_status is None:
        raise InvalidResolution("Choose present or absent for the unclear attendance cell.")

    if attendance_status:
        await update_attendance_status(db, attendance.id, attendance_status, resolved_by)
    target = Doubt.id == doubt.id
    if related is not None:
        target = or_(target, and_(related, Doubt.resolved.is_(False)))
    resolved = await db.scalars(
        update(Doubt)
        .where(Doubt.form_id == form.id, target)
        .values(resolved=True, resolution=resolution)
        .returning(Doubt.id)
    )
    return doubt, list(resolved)


# ══════════════════════════════════════════════════════════════
# FINALIZE
# ══════════════════════════════════════════════════════════════

async def finalize_form(db: AsyncSession, form_id: UUID) -> tuple[bool, str, Optional[Form]]:
    """
    Mark a verified form as final while holding the same lock used to resolve doubts.
    The caller commits the transaction before returning success.
    """
    form = await db.get(Form, form_id, with_for_update=True)
    if form is None:
        return False, "Form not found.", None
    if form.duplicate_of is not None:
        return False, "This upload is linked to the original Form-B. Finalize the original form.", form
    if form.status == "final":
        return True, "Form already finalized.", form
    if form.status == "processing":
        return False, "Cannot finalize a form that is still processing.", form

    # Read the review state after acquiring the lock so a concurrent resolution is visible.
    open_doubt_count = (
        select(func.count(Doubt.id))
        .where(Doubt.form_id == form_id, Doubt.resolved.is_(False))
        .scalar_subquery()
    )
    unclear_attendance = select(Attendance.id).where(
        Attendance.form_id == form_id,
        Attendance.status == "unclear",
    ).exists()
    open_count, has_unclear = (await db.execute(select(open_doubt_count, unclear_attendance))).one()
    if open_count > 0:
        return False, f"Cannot finalize: {open_count} open doubt(s) must be resolved first.", form

    if has_unclear:
        return False, "Cannot finalize while an attendance cell is still unclear.", form

    form.status = "final"
    return True, "Form finalized successfully.", form


# ══════════════════════════════════════════════════════════════
# SUMMARIES
# ══════════════════════════════════════════════════════════════

def _current_sessions(
    room_no: Optional[str] = None,
    *,
    form_id: Optional[UUID] = None,
    exam_year: Optional[int] = None,
    semester: int | None = None,
) -> Subquery:
    """Pick one source per room and paper, preferring a verified upload."""
    room = func.upper(func.trim(Form.room_no))
    ranked = (
        select(
            Session.id.label("session_id"),
            Form.status.label("form_status"),
            func.row_number().over(
                partition_by=(room, Session.exam_date, func.upper(func.trim(Session.subject_code))),
                order_by=(
                    case((Form.status == "final", 0), else_=1),
                    Form.created_at.desc(),
                    Form.id,
                    Session.id,
                ),
            ).label("source_rank"),
        )
        .join(Form, Form.id == Session.form_id)
        .where(Form.status.in_(("final", "needs_review")))
    )
    if room_no is not None:
        ranked = ranked.where(room == room_no.strip().upper())
    if form_id is not None:
        ranked = ranked.where(Form.id == form_id)
    else:
        ranked = ranked.where(Form.duplicate_of.is_(None))
    if exam_year is not None:
        ranked = ranked.where(Session.exam_date >= date(exam_year, 1, 1))
        if exam_year < 9999:
            ranked = ranked.where(Session.exam_date < date(exam_year + 1, 1, 1))
    if semester is not None:
        ranked = ranked.where(Form.semesters == [semester])
    sources = ranked.subquery()
    return (
        select(sources.c.session_id, sources.c.form_status)
        .where(sources.c.source_rank == 1)
        .subquery()
    )


def _percentage(present: int, total: int) -> float:
    return round(present / total * 100, 2) if total else 0.0


async def get_summary_options(
    db: AsyncSession,
    *,
    form_id: Optional[UUID] = None,
    exam_year: Optional[int] = None,
    semester: int | None = None,
) -> dict[str, list[str] | list[int]]:
    """Keep all filter choices discoverable without scanning unrelated attendance."""
    sources = _current_sessions(form_id=form_id, exam_year=exam_year, semester=semester)
    available_filters = (
        select(func.extract("year", Session.exam_date).label("year"), Form.semesters)
        .select_from(Session)
        .join(Form, Form.id == Session.form_id)
        .where(Form.status.in_(("final", "needs_review")))
        .where(Form.id == form_id if form_id is not None else Form.duplicate_of.is_(None))
        .distinct()
        .cte()
    )
    semester_choices = select(func.unnest(available_filters.c.semesters).label("semester")).subquery()
    matching = (
        select(func.upper(func.trim(Form.room_no)).label("room"), func.upper(func.trim(Student.branch)).label("branch"))
        .select_from(Session)
        .join(sources, sources.c.session_id == Session.id)
        .join(Form, Form.id == Session.form_id)
        .outerjoin(Attendance, Attendance.session_id == Session.id)
        .outerjoin(Student, Student.id == Attendance.student_id)
        .distinct()
        .cte()
    )
    years, semesters, rooms, branches = (await db.execute(select(
        select(func.array_agg(func.distinct(available_filters.c.year))).scalar_subquery(),
        select(func.array_agg(func.distinct(semester_choices.c.semester))).scalar_subquery(),
        select(func.array_agg(func.distinct(matching.c.room))).scalar_subquery(),
        select(func.array_agg(func.distinct(matching.c.branch))).scalar_subquery(),
    ))).one()
    return {
        "exam_years": sorted(map(int, years or []), reverse=True),
        "semesters": [str(number) for number in sorted(semesters or [])],
        "rooms": sorted(room for room in rooms or [] if room),
        "branches": sorted(branch for branch in branches or [] if branch),
    }


async def get_room_summary(
    db: AsyncSession,
    room_no: str,
    *,
    form_id: Optional[UUID] = None,
    exam_year: Optional[int] = None,
    semester: int | None = None,
    session_id: UUID | None = None,
) -> List[Dict]:
    """Return attendance and verification status for each paper in a room."""
    sources = _current_sessions(room_no, form_id=form_id, exam_year=exam_year, semester=semester)
    stmt = (
        select(Session, sources.c.form_status)
        .join(sources, sources.c.session_id == Session.id)
        .options(selectinload(Session.attendance).joinedload(Attendance.student))
        .order_by(Session.exam_date, Session.subject_code, Session.id)
    )
    if session_id is not None:
        stmt = stmt.where(Session.id == session_id)
    result = await db.execute(stmt)

    summary = []
    for session, form_status in result:
        rows = sorted(session.attendance, key=lambda row: (row.sl_no is None, row.sl_no, row.student.usn))
        present = [r.student for r in rows if r.status == "present"]
        absent = [r.student for r in rows if r.status == "absent"]
        summary.append({
            "session_id": session.id,
            "form_id": session.form_id,
            "exam_date": session.exam_date,
            "subject_code": session.subject_code,
            "total": len(rows),
            "present": len(present),
            "absent": len(absent),
            "unclear": len(rows) - len(present) - len(absent),
            "verified": form_status == "final",
            "percentage": _percentage(len(present), len(rows)),
            "present_students": present,
            "absent_students": absent,
        })
    return summary


async def get_branch_summary(
    db: AsyncSession,
    branch: str,
    *,
    form_id: Optional[UUID] = None,
    exam_year: Optional[int] = None,
    semester: int | None = None,
) -> List[Dict]:
    """Aggregate a branch's attendance by paper across rooms."""
    sources = _current_sessions(form_id=form_id, exam_year=exam_year, semester=semester)
    subject_code = func.upper(func.trim(Session.subject_code))
    result = await db.execute(
        select(
            Session.id,
            Session.exam_date,
            subject_code,
            sources.c.form_status,
            func.count(Attendance.id),
            func.count(Attendance.id).filter(Attendance.status == "present"),
            func.count(Attendance.id).filter(Attendance.status == "absent"),
        )
        .join(sources, sources.c.session_id == Session.id)
        .join(Attendance, Attendance.session_id == Session.id)
        .join(Student, Student.id == Attendance.student_id)
        .where(func.upper(func.trim(Student.branch)) == branch.strip().upper())
        .group_by(Session.id, Session.exam_date, subject_code, sources.c.form_status)
        .order_by(Session.exam_date, subject_code, Session.id)
    )

    papers: Dict[tuple[date, str], Dict] = {}
    for session_id, exam_date, code, form_status, total, present, absent in result:
        paper = papers.setdefault((exam_date, code), {
            "session_id": session_id,
            "session_ids": [],
            "exam_date": exam_date,
            "subject_code": code,
            "total": 0,
            "present": 0,
            "absent": 0,
            "unclear": 0,
            "verified": True,
        })
        paper["session_ids"].append(session_id)
        paper["total"] += total
        paper["present"] += present
        paper["absent"] += absent
        paper["unclear"] += total - present - absent
        paper["verified"] = paper["verified"] and form_status == "final"

    for paper in papers.values():
        paper["percentage"] = _percentage(paper["present"], paper["total"])
    return list(papers.values())


# ══════════════════════════════════════════════════════════════
# CHAT HISTORY
# ══════════════════════════════════════════════════════════════

async def save_chat_message(
    db: AsyncSession,
    user_id: UUID,
    role: str,
    content: str,
) -> ChatMessage:
    msg = ChatMessage(user_id=user_id, role=role, content=content)
    db.add(msg)
    await db.flush()
    return msg


async def get_chat_history(
    db: AsyncSession,
    user_id: UUID,
    limit: int = 50,
) -> List[ChatMessage]:
    result = await db.execute(
        select(ChatMessage)
        .where(ChatMessage.user_id == user_id)
        .order_by(ChatMessage.created_at.desc(), ChatMessage.id.desc())
        .limit(limit)
    )
    return list(reversed(result.scalars().all()))
