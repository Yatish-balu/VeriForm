"""
VeriForm — /api/summary routes
Owned by: Bhanuprasad
Endpoints:
  GET /api/summary/room/{room_no}       – room-wise summary across sessions
  GET /api/summary/branch/{branch}      – branch-wise summary across all rooms
"""

from __future__ import annotations

import re
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app.db.auth import require_user
from app.db.database import get_db
from app.db import service as svc
from app.models.schemas import BranchSummaryOut, RoomSummaryOut, SessionSummaryOut, SummaryOptionsOut
from app.services.room_summary_export import RoomExportFormat, generate_room_session_export

router = APIRouter(dependencies=[Depends(require_user)])
ExamYear = Annotated[int | None, Query(ge=1, le=9999)]
Semester = Annotated[int | None, Query(ge=1, le=99)]


@router.get("/options", response_model=SummaryOptionsOut, response_model_exclude_unset=True)
async def summary_options(
    form_id: UUID | None = None,
    exam_year: ExamYear = None,
    semester: Semester = None,
    default_for: Literal["room", "branch"] | None = None,
    db: AsyncSession = Depends(get_db),
) -> SummaryOptionsOut:
    options = await svc.get_summary_options(db, form_id=form_id, exam_year=exam_year, semester=semester)
    result = SummaryOptionsOut(**options)
    if default_for == "room" and result.rooms:
        room = result.rooms[0]
        sessions = await svc.get_room_summary(db, room, form_id=form_id, exam_year=exam_year, semester=semester)
        result.initial_summary = RoomSummaryOut(room_no=room, sessions=sessions)
    elif default_for == "branch" and result.branches:
        branch = result.branches[0]
        sessions = await svc.get_branch_summary(db, branch, form_id=form_id, exam_year=exam_year, semester=semester)
        result.initial_summary = BranchSummaryOut(branch=branch, sessions=sessions)
    return result


# ─────────────────────────────────────────────────────────────
# GET /api/summary/room/{room_no}
# ─────────────────────────────────────────────────────────────
@router.get("/room/{room_no}", response_model=RoomSummaryOut)
async def room_summary(
    room_no: str,
    form_id: UUID | None = None,
    exam_year: ExamYear = None,
    semester: Semester = None,
    db: AsyncSession = Depends(get_db),
) -> RoomSummaryOut:
    """
    Room-wise attendance summary.

    Returns counts, student lists, and verification status for each paper.
    """
    room_no = room_no.strip().upper()
    sessions = await svc.get_room_summary(db, room_no, form_id=form_id, exam_year=exam_year, semester=semester)
    if not sessions:
        raise HTTPException(
            status_code=404,
            detail=f"No saved attendance sessions match room '{room_no}' and the selected filters.",
        )
    return RoomSummaryOut(room_no=room_no, sessions=sessions)


@router.get("/room/{room_no}/sessions/{session_id}/export")
async def export_room_session(
    room_no: str,
    session_id: UUID,
    form_id: UUID,
    format: RoomExportFormat = "pdf",
    db: AsyncSession = Depends(get_db),
) -> Response:
    """Download the exact session shown on a Room Summaries card."""
    room_no = room_no.strip().upper()
    sessions = await svc.get_room_summary(db, room_no, form_id=form_id, session_id=session_id)
    if not sessions:
        raise HTTPException(404, "This exam session is no longer available for this room and Form-B.")
    session = SessionSummaryOut.model_validate(sessions[0])
    await db.rollback()

    content = await run_in_threadpool(generate_room_session_export, room_no, session, format)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", f"{room_no}_{session.subject_code}_{session.exam_date}")[:160]
    return Response(
        content,
        media_type="application/pdf" if format == "pdf" else "image/png",
        headers={"Content-Disposition": f'attachment; filename="{stem}.{format}"', "Cache-Control": "private, no-store"},
    )


# ─────────────────────────────────────────────────────────────
# GET /api/summary/branch/{branch}
# ─────────────────────────────────────────────────────────────
@router.get("/branch/{branch}", response_model=BranchSummaryOut)
async def branch_summary(
    branch: str,
    form_id: UUID | None = None,
    exam_year: ExamYear = None,
    semester: Semester = None,
    db: AsyncSession = Depends(get_db),
) -> BranchSummaryOut:
    """
    Branch-wise attendance summary.

    Groups student attendance data across all rooms by branch code
    (derived from USN, e.g. 'CY', 'CS', 'IS').
    """
    branch = branch.strip().upper()
    sessions = await svc.get_branch_summary(db, branch, form_id=form_id, exam_year=exam_year, semester=semester)
    if not sessions:
        raise HTTPException(
            status_code=404,
            detail=f"No attendance data found for branch '{branch}'.",
        )
    return BranchSummaryOut(branch=branch, sessions=sessions)
