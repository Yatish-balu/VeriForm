"""
VeriForm — Backend Tests  (skeleton for Mahadev to fill in)
Run with:  pytest backend/tests/ -v
"""

from datetime import date
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
import pytest_asyncio
from httpx import AsyncClient, ASGITransport

from app.db.auth import require_user
from app.db.database import get_db
from app.main import app
from app.routes import summary


@pytest_asyncio.fixture
async def client(monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, require_user, uuid4)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
        yield ac


@pytest.mark.asyncio
async def test_health(client):
    response = await client.get("/health")
    assert response.status_code == 200
    assert response.json()["status"] == "ok"


@pytest.mark.asyncio
async def test_form_history_requires_authentication():
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        response = await client.get("/api/forms")
    assert response.status_code == 401
    assert response.headers["WWW-Authenticate"] == "Bearer"


@pytest.mark.asyncio
async def test_chat_rejects_a_different_user_id(client):
    response = await client.post(
        "/api/chat",
        json={"user_id": str(uuid4()), "message": "How many students were absent in room 101?"},
    )
    assert response.status_code == 403


@pytest.mark.asyncio
async def test_list_forms_empty(client):
    """Should return an empty list when no forms exist."""
    response = await client.get("/api/forms/")
    assert response.status_code == 200
    assert isinstance(response.json(), list)


@pytest.mark.asyncio
async def test_get_nonexistent_form(client):
    """Should return 404 for a random UUID."""
    response = await client.get(f"/api/forms/{uuid4()}")
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_summary_options_include_filtered_default_branch(client, monkeypatch):
    monkeypatch.setitem(app.dependency_overrides, get_db, lambda: None)
    options = {"rooms": ["R101"], "branches": ["CY"], "exam_years": [2026], "semesters": ["5"]}
    monkeypatch.setattr(summary.svc, "get_summary_options", AsyncMock(return_value=options))
    session_id = uuid4()
    sessions = [{
        "session_id": session_id,
        "session_ids": [session_id],
        "exam_date": date(2026, 11, 2),
        "subject_code": "22CY51",
        "total": 1,
        "present": 1,
        "absent": 0,
        "unclear": 0,
        "verified": True,
        "percentage": 100.0,
    }]
    get_summary = AsyncMock(return_value=sessions)
    monkeypatch.setattr(summary.svc, "get_branch_summary", get_summary)
    response = await client.get("/api/summary/options?default_for=branch&semester=5&exam_year=2026")
    assert response.status_code == 200
    result = response.json()
    assert result["semesters"] == ["5"]
    assert result["initial_summary"]["branch"] == "CY"
    assert result["initial_summary"]["sessions"][0]["session_id"] == str(session_id)
    get_summary.assert_awaited_once_with(None, "CY", form_id=None, exam_year=2026, semester=5)


# TODO (Mahadev): add tests for:
#   - upload a valid form image (mock extract_form)
#   - resolve a doubt
#   - finalize blocked when doubts remain
#   - finalize succeeds after all doubts resolved
#   - room summary
#   - branch summary
#   - chatbot Q&A
