import asyncio
import time

import httpx

from app.core import concurrency, security
from app.services.job_service import JobService
from tests.conftest import as_user

ORIGIN = "http://localhost:5174"


def cors(response):
    return response.headers.get("access-control-allow-origin")


def test_duplicate_response_has_cors_headers(client):
    body = {"email": "bad", "password": ""}
    client.post("/api/auth/register", json=body, headers={"Origin": ORIGIN})
    repeated = client.post("/api/auth/register", json=body, headers={"Origin": ORIGIN})
    assert (repeated.status_code, cors(repeated)) == (409, ORIGIN)


def test_different_content_or_user_is_not_a_duplicate(client):
    first = client.post("/api/auth/register", json={"email": "a", "password": ""})
    second = client.post("/api/auth/register", json={"email": "b", "password": ""})
    assert (first.status_code, second.status_code) == (400, 400)
    path = "/api/candidates/upgrade"
    assert client.post(path, headers=as_user("cand")).status_code == 403
    assert client.post(path, headers=as_user("other")).status_code == 403


def test_unhandled_error_has_cors_headers_and_can_be_retried(client, monkeypatch):
    async def broken(**_kwargs):
        raise RuntimeError("secret detail")
    monkeypatch.setattr(JobService, "create_job", staticmethod(broken))
    job = {
        "title": "Engineer", "department": "Eng", "experienceRequired": "3", "employmentType": "Full-time",
        "location": "Remote", "salaryRange": "10", "description": "x" * 30, "requiredSkills": "Python",
    }
    for _ in range(2):
        response = client.post("/api/jobs", json=job, headers=as_user("hr"))
        assert (response.status_code, cors(response)) == (500, ORIGIN)
        assert "secret" not in response.text


def test_oversized_upload_is_refused(client):
    response = client.post("/api/auth/login", content=b"x", headers={"content-length": str(50 * 1024 * 1024)})
    assert response.status_code == 413


def test_missing_records_are_404(client):
    assert client.get("/api/jobs/999").status_code == 404
    assert client.get("/api/candidates/applicants/999", headers=as_user("hr")).status_code == 404
    assert client.get("/api/assessments/report/999", headers=as_user("hr")).status_code == 404


def test_uploads_are_not_public(client):
    assert client.get("/uploads/.gitkeep").status_code == 404


def test_slow_queries_do_not_block_other_requests(client, db):
    from app.main import app
    db.before_execute = lambda _query: time.sleep(0.4)

    async def scenario():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as http:
            start = time.perf_counter()

            async def finish(path):
                await http.get(path)
                return time.perf_counter() - start
            return await asyncio.gather(*[finish("/api/jobs") for _ in range(4)], finish("/health"))

    *slow, health = asyncio.run(scenario())
    assert health < 0.3
    assert max(slow) < 1.2  # one after another would take at least 1.6s


def test_fetch_all_reads_past_the_page_limit(db):
    db.tables["applications"] = [{"id": i} for i in range(2500)]
    rows = asyncio.run(concurrency.fetch_all(lambda: db.table("applications").select("id").order("id")))
    assert len({row["id"] for row in rows}) == 2500


def test_user_cache_expires(client, db, monkeypatch):
    client.get("/api/candidates/applications", headers=as_user("cand"))
    now = time.monotonic()
    monkeypatch.setattr(security.time, "monotonic", lambda: now + security.USER_CACHE_SECONDS + 1)
    db.users_by_token.clear()
    assert client.get("/api/candidates/applications", headers=as_user("cand")).status_code == 401


def test_signing_in_again_at_once_is_not_a_duplicate(client, monkeypatch):
    def offline():
        raise ConnectionError("offline")
    monkeypatch.setattr("app.services.auth_service.create_supabase_auth_client", offline)
    bodies = [client.post("/api/auth/login", json={"email": "a@example.com", "password": "same"}) for _ in range(2)]
    assert [response.status_code for response in bodies] == [503, 503]
