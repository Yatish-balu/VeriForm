"""
VeriForm — Gemini Vision Extraction Service
Extracts attendance and reports document issues for Form-B uploads.

PDF uploads are passed directly to Gemini as application/pdf.
Raster images (JPEG/PNG) are EXIF-corrected, resized to ≤2000 px, and
blur-scored before being forwarded.
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import field
from datetime import date
from pathlib import Path
from typing import Annotated, List, Literal, Optional

from google import genai
from google.genai import types as genai_types
from pydantic import BaseModel, BeforeValidator, Field, model_validator
from pydantic.dataclasses import dataclass
from starlette.concurrency import run_in_threadpool

from app.core.config import settings
from app.models.schemas import AttendanceStatus
from app.services.preprocess import preprocess_image

logger = logging.getLogger(__name__)

_MODELS = (
    ("gemini-3.5-flash-lite", genai_types.ThinkingLevel.MINIMAL),
    ("gemini-3.8-flash", genai_types.ThinkingLevel.LOW),
)
_EXTRACTION_SECONDS = 70  # Reserve time in the upload request for auth and persistence.
_PROMPT = (Path(__file__).parent / "prompts" / "extraction_prompt.txt").read_text(encoding="utf-8")
_PDF_MIME = "application/pdf"
DocumentIssue = Literal["unsigned", "unreadable", "not_form_b"]
_DOCUMENT_MESSAGES: dict[DocumentIssue, str] = {
    "unsigned": "No student signatures found. Upload a signed or marked Form-B.",
    "unreadable": "The attendance table is unreadable. Upload a clearer image or PDF of the whole Form-B.",
    "not_form_b": "This file does not contain a Form-B attendance sheet. Upload the correct form.",
}


class FormDocumentError(ValueError):
    def __init__(self, issue: DocumentIssue) -> None:
        super().__init__(_DOCUMENT_MESSAGES[issue])


class ExtractionUnavailableError(RuntimeError):
    """Gemini could not return a usable result within the request budget."""


def _empty_label(value: object) -> object:
    return "" if value is None else value


DocumentLabel = Annotated[str, BeforeValidator(_empty_label)]


# ─────────────────────────────────────────────────────────────
# Data contracts  (agreed between Yatish & Bhanuprasad on Day 1)
# ─────────────────────────────────────────────────────────────

@dataclass
class ExtractedCell:
    subject_code: str           # links to a Session
    status: AttendanceStatus
    confidence: Annotated[float, Field(ge=0, le=1)]
    ai_note: Optional[str] = None
    mark_type: Optional[Literal["signature", "absence_mark", "blank", "ambiguous", "unknown"]] = None
    mark_text: str | None = None


@dataclass
class ExtractedStudent:
    sl_no: int
    usn: str
    name: DocumentLabel
    cells: List[ExtractedCell] = field(default_factory=list)


@dataclass
class ExtractedSession:
    exam_date: date
    subject_code: str
    footer_present_raw: str | None = None
    footer_absent_raw: str | None = None


@dataclass
class ExtractedForm:
    room_no: DocumentLabel
    exam_name: DocumentLabel = ""
    semester: DocumentLabel = ""
    department: DocumentLabel = ""
    footer_present_raw: Optional[str] = None
    footer_absent_raw: Optional[str] = None
    sessions: List[ExtractedSession] = field(default_factory=list)
    students: List[ExtractedStudent] = field(default_factory=list)


class ExtractionResult(BaseModel):
    issue: DocumentIssue | None = None
    form: ExtractedForm | None = None

    @model_validator(mode="after")
    def require_one_result(self) -> ExtractionResult:
        if (self.form is None) == (self.issue is None):
            raise ValueError("Return either the extracted form or a document issue.")
        return self


# ─────────────────────────────────────────────────────────────
# Internal helpers
# ─────────────────────────────────────────────────────────────

def _build_image_part(image_bytes: bytes, content_type: str) -> genai_types.Part:
    """
    For PDFs → pass raw bytes directly as application/pdf.
    For raster images → run EXIF correction + resize + blur check first,
    then wrap the resulting JPEG bytes as a Part.
    """
    if content_type == _PDF_MIME:
        return genai_types.Part.from_bytes(data=image_bytes, mime_type=_PDF_MIME)

    # Raster path — preprocess before sending
    prep = preprocess_image(image_bytes)
    if prep.blur_score < 100:
        logger.warning(
            "Blurry image detected (Laplacian=%.1f) — extraction accuracy may be reduced.",
            prep.blur_score,
        )
    return genai_types.Part.from_bytes(data=prep.image_bytes, mime_type="image/jpeg")


def _parse_response(raw: str) -> ExtractionResult:
    """Validate Gemini's structured response, stripping any Markdown fence first."""
    cleaned = re.sub(r"^```[a-zA-Z]*\s*", "", raw.strip())
    cleaned = re.sub(r"\s*```$", "", cleaned.strip())
    return ExtractionResult.model_validate_json(cleaned, strict=True)


# ─────────────────────────────────────────────────────────────
# Main extraction function
# ─────────────────────────────────────────────────────────────

async def extract_form(image_bytes: bytes, content_type: str) -> ExtractedForm:
    """Extract the attendance table or report the first confirmed document issue."""
    last_exc: Exception | None = None
    try:
        async with asyncio.timeout(_EXTRACTION_SECONDS):
            image_part = await run_in_threadpool(_build_image_part, image_bytes, content_type)
            options = genai_types.HttpOptions(
                timeout=52_000,
                retry_options=genai_types.HttpRetryOptions(attempts=1),
            )
            async with genai.Client(api_key=settings.GEMINI_API_KEY, http_options=options).aio as client:
                for model, thinking_level in _MODELS:
                    try:
                        response = await client.models.generate_content(
                            model=model,
                            contents=[_PROMPT, image_part],
                            config=genai_types.GenerateContentConfig(
                                temperature=0.0,
                                thinking_config=genai_types.ThinkingConfig(thinking_level=thinking_level),
                                response_mime_type="application/json",
                            ),
                        )
                        result = _parse_response(response.text or "")
                    except Exception as exc:
                        last_exc = exc
                        logger.warning("Gemini extraction failed (%s, %s)", model, type(exc).__name__)
                        continue
                    if result.issue is not None:
                        raise FormDocumentError(result.issue)
                    if result.form is not None:
                        return result.form
    except TimeoutError as exc:
        last_exc = exc
    raise ExtractionUnavailableError from last_exc
