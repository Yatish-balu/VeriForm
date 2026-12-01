"""Recognize unfilled digital Form-B rosters without a vision request."""

from __future__ import annotations

import re
from io import BytesIO

import pdfplumber
from pdfminer.pdfdocument import PDFException
from pdfplumber.page import Page
from pdfplumber.table import Table
from pdfplumber.utils.exceptions import PdfminerException

MAX_PREFLIGHT_BYTES = 2 * 1024 * 1024
MAX_PREFLIGHT_PAGES = 25


def _contains_ink_in_grid(page: Page, table: Table) -> bool:
    """Allow the grid and row backgrounds. Defer other drawings to vision."""
    left, top, right, bottom = table.bbox
    grid_x = {edge for x0, _, x1, _ in table.cells for edge in (x0, x1)}
    grid_y = {edge for _, y0, _, y1 in table.cells for edge in (y0, y1)}
    for obj in [*page.lines, *page.rects]:
        x0, y0, x1, y1 = (obj[key] for key in ("x0", "top", "x1", "bottom"))
        if x1 <= left or x0 >= right or y1 <= top or y0 >= bottom:
            continue
        if obj["object_type"] == "line" and (
            (x0 == x1 and x0 in grid_x) or (y0 == y1 and y0 in grid_y)
        ):
            continue
        color = obj.get("non_stroking_color")
        if (
            x0 == left and x1 == right and y0 in grid_y and y1 in grid_y
            and obj.get("fill") and not obj.get("stroke")
            and isinstance(color, tuple) and len(color) == 3
            and color[0] == color[1] == color[2] and color[0] >= 0.90
        ):
            continue
        return True
    return False


def is_unsigned_roster(data: bytes) -> bool:
    """Identify fully blank attendance grids with empty totals across all pages."""
    if len(data) > MAX_PREFLIGHT_BYTES:
        return False
    has_footer = False
    try:
        with pdfplumber.open(BytesIO(data)) as pdf:
            if not 1 <= len(pdf.pages) <= MAX_PREFLIGHT_PAGES:
                return False
            for page in pdf.pages:
                if page.images or page.curves or page.annots:
                    return False
                tables = page.find_tables()
                if not tables:
                    return False
                table = tables[0]
                if table.bbox[1] <= 0 or _contains_ink_in_grid(page, table):
                    return False
                header = page.crop((0, 0, page.width, table.bbox[1])).extract_text() or ""
                if not re.search(r"\bform\s*[-–]?\s*b\b", header, re.IGNORECASE):
                    return False
                rows = table.extract()
                if len(rows) < 3 or len(rows[0]) < 4 or rows[0][1] != "USN" or rows[0][2] != "STUDENT NAME":
                    return False
                first_attendance_cell = table.rows[2].cells[3]
                if first_attendance_cell is None:
                    return False
                attendance_area = (*first_attendance_cell[:2], *table.bbox[2:])
                if any(
                    char["text"] == "—" and char.get("non_stroking_color") != (0.6, 0.6, 0.6)
                    for char in page.crop(attendance_area).chars
                ):
                    return False
                student_rows = 0
                for row, cells in zip(rows[2:], table.rows[2:]):
                    first = row[0] or ""
                    if first.isdecimal() and row[1] and row[2]:
                        student_rows += 1
                        if any(bbox is None or value not in ("", "—") for value, bbox in zip(row[3:], cells.cells[3:])):
                            return False
                    elif first in {"No. of Students Present", "No. of Students Absent", "Initials of Invigilator",
                                  "Signature of Invigilator", "Signature of Squad"} and all(
                        value == "" for value in row[3:]
                    ):
                        has_footer = has_footer or first == "No. of Students Present"
                    else:
                        return False
                if not student_rows:
                    return False
    except (PDFException, PdfminerException, KeyError, TypeError, ValueError):
        return False
    return has_footer
