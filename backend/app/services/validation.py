"""
VeriForm — Validation & Doubt Generation Service
Called by forms.py route after extraction.
Returns a list of raw doubt dicts ready for svc.save_doubts_bulk().
"""

from __future__ import annotations

import re
from collections import Counter, defaultdict
from dataclasses import replace
from typing import Dict, List, Literal, Optional, Tuple
from uuid import UUID

from app.core.config import settings
from app.models.orm import Attendance
from app.services.gemini_extraction import ExtractedCell, ExtractedForm

_USN_RE = re.compile(r"^1DS\d{2}[A-Z]{2}\d{3}$")
_AB_NOTE_RE = re.compile(r"\bab\b|cross|scribbl", re.IGNORECASE)
_AMBIGUOUS_MARK_RE = re.compile(r"\b(?:cross(?:ed)?|scribbl\w*|ambiguous|unclear|illegible|uncertain)\b", re.IGNORECASE)
_ABSENCE_MARK_RE = re.compile(r"(?:ab\.?|a\.\s*b\.?|absent\.?|[-–—])", re.IGNORECASE)
_NAME_SEPARATOR_RE = re.compile(r"[\s.'’-]+")
_NUMERIC_RE = re.compile(r"\d+")
_SUM_FOOTER_RE = re.compile(r"\d+(?:\s*\+\s*\d+)*")
_UNREADABLE_NAMES = {"unreadable", "illegible", "unknown", "n/a", "na", "-"}
FooterStatus = Literal["present", "absent"]


def identity_needs_review(usn: str, name: str) -> bool:
    usn, name = usn.strip(), name.strip()
    return (
        not _USN_RE.fullmatch(usn)
        or not name
        or "?" in name
        or name.lower() in _UNREADABLE_NAMES
    )


def _parse_footer_int(raw: Optional[str]) -> Optional[int]:
    """Parse an integer count from a footer string (handles 'NIL' and '30+1')."""
    if raw is None:
        return None
    text = raw.strip()
    if not text:
        return None
    if text.upper() == "NIL":
        return 0
    if _SUM_FOOTER_RE.fullmatch(text):
        return sum(int(part.strip()) for part in text.split("+"))
    return None


def _is_unusual_footer(raw: Optional[str]) -> bool:
    """Return True if a non-empty footer string contains non-numeric characters."""
    if raw is None:
        return False
    text = raw.strip()
    if not text:
        return False
    return not bool(_NUMERIC_RE.fullmatch(text))


def _session_footers(extracted: ExtractedForm, status: FooterStatus) -> list[str | None]:
    """Read totals by column, with a fallback for ordered legacy footer strings."""
    if status == "present":
        raw = extracted.footer_present_raw
        columns = [session.footer_present_raw for session in extracted.sessions]
    else:
        raw = extracted.footer_absent_raw
        columns = [session.footer_absent_raw for session in extracted.sessions]
    legacy = re.split(r"[,;\n]", raw or "")
    if len(legacy) != len(columns):
        legacy = [""] * len(columns)
    return [(column or fallback).strip() or None for column, fallback in zip(columns, legacy)]


def _name_words(text: str) -> list[str]:
    return [word for word in _NAME_SEPARATOR_RE.split(text.casefold()) if word]


def _matches_student_name(mark: str, name: str) -> bool:
    if name.strip().casefold() in _UNREADABLE_NAMES:
        return False
    words = _name_words(mark)
    name_words = _name_words(name)
    return bool(words and len(words[0]) >= 3 and all(word.isalpha() for word in words) and (
        words == name_words or (len(words) == 1 and words[0] in name_words)
    ))


def _check_cell_mark(cell: ExtractedCell, name: str, absent_total: int | None) -> ExtractedCell:
    if (
        cell.status == "unclear"
        or cell.confidence < settings.CONFIDENCE_THRESHOLD
        or cell.mark_type in (None, "ambiguous", "unknown")
        or _AMBIGUOUS_MARK_RE.search(cell.ai_note or "")
    ):
        return replace(cell, status="unclear")

    mark = (cell.mark_text or "").strip()
    standalone_absence = _ABSENCE_MARK_RE.fullmatch(mark) is not None
    if cell.status == "absent" and not standalone_absence and _matches_student_name(mark, name):
        return replace(cell, status="present", mark_type="signature", ai_note=None)

    if cell.mark_type == "absence_mark" and (not standalone_absence or cell.status != "absent"):
        return replace(
            cell, status="unclear", mark_type="ambiguous", confidence=0.0,
            ai_note="The full mark does not confirm a standalone absence notation. Check the handwriting.",
        )
    if (cell.mark_type == "signature" and cell.status == "absent") or (
        cell.mark_type == "blank" and (cell.status == "present" or mark)
    ):
        return replace(
            cell, status="unclear", mark_type="ambiguous", confidence=0.0,
            ai_note="The written mark conflicts with the proposed attendance status. Check the handwriting.",
        )
    if cell.status == "absent" and absent_total == 0:
        return replace(
            cell, status="unclear", confidence=0.0,
            ai_note="The written absentee total for this exam is zero. Recheck this mark against the signatures.",
        )
    if cell.mark_type == "absence_mark" and re.sub(r"[.\s]+", "", mark.casefold()) == "ab":
        words = _name_words(name)
        if any(word.startswith("ab") for word in words) or "".join(word[0] for word in words[:2]) == "ab":
            return replace(
                cell, status="unclear", mark_type="ambiguous", confidence=0.0,
                ai_note="Ab could be part of this student's signature or an absence mark. Check the full handwriting.",
            )
    return cell


def validate_attendance_marks(extracted: ExtractedForm) -> ExtractedForm:
    """Check each aligned reading against its complete mark and exam footer."""
    absent_totals = [_parse_footer_int(value) for value in _session_footers(extracted, "absent")]
    return replace(extracted, students=[
        replace(student, cells=[
            _check_cell_mark(cell, student.name, absent_total)
            for cell, absent_total in zip(student.cells, absent_totals, strict=True)
        ])
        for student in extracted.students
    ])


def _footer_doubts(extracted: ExtractedForm) -> list[dict]:
    doubts: list[dict] = []
    counts: dict[str, Counter[str]] = defaultdict(Counter)
    for student in extracted.students:
        for cell in student.cells:
            counts[cell.subject_code][cell.status] += 1

    unusual = False
    statuses: tuple[FooterStatus, ...] = ("present", "absent")
    for status in statuses:
        values = _session_footers(extracted, status)
        if any(value is not None for value in values):
            checks = [
                (f"{session.exam_date} {session.subject_code.removeprefix(f'{session.exam_date} ')}", value, counts[session.subject_code])
                for session, value in zip(extracted.sessions, values)
            ]
        else:
            raw = extracted.footer_present_raw if status == "present" else extracted.footer_absent_raw
            checks = [("", raw, sum(counts.values(), Counter()))]

        for label, raw, column in checks:
            unusual |= _is_unusual_footer(raw)
            expected = _parse_footer_int(raw)
            counted = column[status]
            unclear = column["unclear"]
            if expected is not None and not counted <= expected <= counted + unclear:
                context = f"{label}: " if label else ""
                doubts.append({
                    "attendance_id": None,
                    "type": "footer_mismatch",
                    "message": f"{context}Written {status} total is {raw}. Counted {counted}, with {unclear} unclear.",
                    "ai_guess": None,
                })
    if unusual:
        doubts.append({
            "attendance_id": None,
            "type": "unusual_footer",
            "message": "Unusual footer, please explain",
            "ai_guess": None,
        })
    return doubts


def _build_attendance_id_map(
    extracted: ExtractedForm,
    attendance_objs: List[Attendance],
) -> Dict[Tuple[int, int], UUID]:
    """Map (student_index, cell_index) to saved Attendance.id when available."""
    if not attendance_objs:
        return {}

    valid_subjects = {s.subject_code for s in extracted.sessions}
    filtered_pairs: List[Tuple[int, int]] = []
    all_pairs: List[Tuple[int, int]] = []

    for s_idx, student in enumerate(extracted.students):
        for c_idx, cell in enumerate(student.cells):
            all_pairs.append((s_idx, c_idx))
            if not valid_subjects or cell.subject_code in valid_subjects:
                filtered_pairs.append((s_idx, c_idx))

    if len(filtered_pairs) == len(attendance_objs):
        return {
            pair: att.id
            for pair, att in zip(filtered_pairs, attendance_objs)
            if att.id is not None
        }

    if len(all_pairs) == len(attendance_objs):
        return {
            pair: att.id
            for pair, att in zip(all_pairs, attendance_objs)
            if att.id is not None
        }

    by_sl_no: Dict[Optional[int], List[Attendance]] = defaultdict(list)
    for att in attendance_objs:
        by_sl_no[att.sl_no].append(att)

    mapping: Dict[Tuple[int, int], UUID] = {}
    for s_idx, student in enumerate(extracted.students):
        group = by_sl_no.get(student.sl_no, [])
        valid_cells = [
            c_idx
            for c_idx, cell in enumerate(student.cells)
            if not valid_subjects or cell.subject_code in valid_subjects
        ]
        for c_idx, att in zip(valid_cells, group):
            if att.id is not None:
                mapping[(s_idx, c_idx)] = att.id
    return mapping


def generate_doubts(
    extracted: ExtractedForm,
    attendance_objs: List[Attendance],
) -> List[dict]:
    """
    Run all 6 validation rules against the extracted data and saved attendance rows.
    Returns a list of doubt dicts: { attendance_id, type, message, ai_guess }.
    """
    doubts: List[dict] = []
    att_id_map = _build_attendance_id_map(extracted, attendance_objs)

    # ── Rules 1, 2, 5: Per-student and per-cell checks ───────
    for s_idx, student in enumerate(extracted.students):
        if identity_needs_review(student.usn or "", student.name or ""):
            attendance_id = next(
                (att_id_map[(s_idx, c_idx)] for c_idx in range(len(student.cells))
                 if (s_idx, c_idx) in att_id_map),
                None,
            )
            doubts.append({
                "attendance_id": attendance_id,
                "type": "unreadable_usn",
                "message": "Check the USN and student name against the original sheet.",
                "ai_guess": None,
            })

        for c_idx, cell in enumerate(student.cells):
            att_id = att_id_map.get((s_idx, c_idx))

            # 1. Low confidence or unclear status
            if cell.confidence < settings.CONFIDENCE_THRESHOLD or cell.status == "unclear":
                doubts.append({
                    "attendance_id": att_id,
                    "type": "low_confidence",
                    "message": cell.ai_note or "Is this a signature?",
                    "ai_guess": cell.status,
                })

            # Keep legacy notes usable while new readings supply a structured mark.
            if cell.mark_type in ("absence_mark", "ambiguous") or (
                cell.mark_type is None and cell.ai_note and _AB_NOTE_RE.search(cell.ai_note)
            ):
                doubts.append({
                    "attendance_id": att_id,
                    "type": "ab_mark",
                    "message": "Marked absent or unclear, please confirm",
                    "ai_guess": cell.status,
                })
            elif cell.status == "absent" and cell.mark_type not in (None, "blank"):
                doubts.append({
                    "attendance_id": att_id,
                    "type": "unconfirmed_absence",
                    "message": "Check whether this cell is blank or has a written absence mark.",
                    "ai_guess": cell.status,
                })

    doubts.extend(_footer_doubts(extracted))

    # ── Rule 6: Present in earlier session, absent in later ──
    ordered_sessions = sorted(
        enumerate(extracted.sessions),
        key=lambda item: (item[1].exam_date, item[0]),
    )
    ordered_codes = [session.subject_code for _, session in ordered_sessions]
    if len(ordered_codes) >= 2:
        for s_idx, student in enumerate(extracted.students):
            cell_by_subj = {
                cell.subject_code: (c_idx, cell)
                for c_idx, cell in enumerate(student.cells)
            }
            seen_present = False
            for code in ordered_codes:
                entry = cell_by_subj.get(code)
                if entry is None:
                    continue
                c_idx, cell = entry
                if cell.status == "present":
                    seen_present = True
                elif cell.status == "absent" and seen_present:
                    doubts.append({
                        "attendance_id": att_id_map.get((s_idx, c_idx)),
                        "type": "present_then_absent",
                        "message": "Check this student",
                        "ai_guess": cell.status,
                    })
                    break

    return doubts
