"""Every way Gemini can fail, seen through the real client layer."""
import asyncio
import json
from types import SimpleNamespace

import httpx
import openai
import pytest

from app.core.config import settings
from app.services.ai import client as ai_client
from app.services.ai import parser
from app.services.ai.agents import job_description, resume_optimizer
from app.services.ai.errors import AIServiceError
from tests.conftest import as_user

KEY = "AIzaSyFakeKeyForTests1234567890"
REQUEST = httpx.Request("POST", "https://example.test")


def http_error(kind, status, message):
    return kind(message, response=httpx.Response(status, request=REQUEST), body=None)


FAILURES = {
    "invalid key (400)": (http_error(openai.BadRequestError, 400, f"API key not valid: {KEY}"), "AI_KEY_INVALID"),
    "expired key (400)": (http_error(openai.BadRequestError, 400, "API key expired. Please renew the API key."), "AI_KEY_INVALID"),
    "rejected key (401)": (http_error(openai.AuthenticationError, 401, "API key not valid"), "AI_KEY_INVALID"),
    "revoked key (403)": (http_error(openai.PermissionDeniedError, 403, "Your API key was reported as leaked"), "AI_KEY_INVALID"),
    "quota (429)": (http_error(openai.RateLimitError, 429, "RESOURCE_EXHAUSTED"), "AI_QUOTA_EXCEEDED"),
    "timeout": (openai.APITimeoutError(REQUEST), "AI_TIMEOUT"),
    "no connection": (openai.APIConnectionError(request=REQUEST), "AI_UNAVAILABLE"),
    "overloaded (503)": (http_error(openai.InternalServerError, 503, "overloaded"), "AI_UNAVAILABLE"),
    "unknown model (404)": (http_error(openai.NotFoundError, 404, "model not found"), "AI_UNAVAILABLE"),
    "other bad request": (http_error(openai.BadRequestError, 400, "invalid argument"), "AI_UNAVAILABLE"),
}


def provider(monkeypatch, *outcomes):
    """Make Gemini answer with each outcome in turn; the last one repeats."""
    calls, queue = [], list(outcomes)

    async def create(**kwargs):
        calls.append(kwargs)
        outcome = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(outcome, Exception):
            raise outcome
        content, finish_reason = outcome if isinstance(outcome, tuple) else (outcome, "stop")
        return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content), finish_reason=finish_reason)])
    fake = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
    monkeypatch.setattr(ai_client, "get_ai_client", lambda: fake)
    return calls


@pytest.fixture
def document(monkeypatch):
    async def text(_path):
        return "Some text"
    monkeypatch.setattr(job_description, "extract_text", text)
    monkeypatch.setattr(resume_optimizer, "extract_text", text)


def parse_jd(client):
    files = {"jdFile": ("jd.pdf", b"%PDF-1.7", "application/pdf")}
    return client.post("/api/jobs/parse-jd", files=files, headers=as_user("hr"))


@pytest.mark.parametrize("name", FAILURES)
def test_each_failure_has_its_own_message_and_no_secrets(client, document, monkeypatch, caplog, name):
    error, code = FAILURES[name]
    monkeypatch.setattr(settings, "GEMINI_API_KEY", KEY)
    provider(monkeypatch, error)
    response = parse_jd(client)
    assert response.json()["code"] == code
    assert response.status_code in (502, 503, 504)  # never 401/403: that would end the user's session
    assert KEY not in response.text and "Traceback" not in response.text
    assert "[AI:job_description]" in caplog.text and code in caplog.text
    assert KEY not in caplog.text


def test_staff_and_candidates_get_a_fitting_key_message(client, document, monkeypatch):
    provider(monkeypatch, FAILURES["expired key (400)"][0])
    assert "API key is invalid or expired" in parse_jd(client).json()["error"]
    body = {"jobDescription": "JD", "originalResumeText": "CV"}
    candidate = client.post("/api/candidates/optimize-resume", json=body, headers=as_user("cand"))
    assert candidate.json() == {"error": "AI features are temporarily unavailable. Please try again later.", "code": "AI_KEY_INVALID"}


def test_a_missing_key_is_reported_like_an_invalid_one(monkeypatch):
    monkeypatch.undo()
    monkeypatch.setattr(settings, "GEMINI_API_KEY", "")
    with pytest.raises(AIServiceError) as raised:
        asyncio.run(ai_client.generate_text("test", "s", "p"))
    assert raised.value.code == "AI_KEY_INVALID"


@pytest.mark.parametrize("answer", ["", "not json", "[]", "{}", '{"title": "Engineer"}', ('{"title": "E", "description": "D"}', "length")])
def test_incomplete_answers_are_never_a_success(client, document, monkeypatch, answer):
    calls = provider(monkeypatch, answer)
    response = parse_jd(client)
    assert (response.status_code, response.json()["code"], len(calls)) == (502, "AI_INCOMPLETE_RESPONSE", 2)


def test_a_good_second_answer_is_used(client, document, monkeypatch):
    provider(monkeypatch, "oops", json.dumps({"title": "Engineer", "description": "Build"}))
    assert parse_jd(client).json()["title"] == "Engineer"


def test_rejected_keys_are_not_retried(client, document, monkeypatch):
    calls = provider(monkeypatch, FAILURES["rejected key (401)"][0])
    parse_jd(client)
    assert len(calls) == 1


def test_unreadable_answers_are_not_logged(caplog):
    with pytest.raises(ValueError):
        parser.clean_and_parse_json("Jane Doe, jane@example.com")
    assert "jane" not in caplog.text.lower()


def test_other_features_work_while_the_ai_is_down(client, db, monkeypatch):
    provider(monkeypatch, FAILURES["quota (429)"][0])
    db.tables["jobs"] = [{"id": 1, "title": "Engineer", "status": "OPEN", "requiredSkills": "[]"}]
    assert client.get("/api/jobs").status_code == 200
    assert client.get("/api/interviews/dashboard-metrics", headers=as_user("hr")).status_code == 200
