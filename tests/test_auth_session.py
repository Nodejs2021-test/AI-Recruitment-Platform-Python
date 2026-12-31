from types import SimpleNamespace

import pytest
from supabase_auth.errors import AuthApiError

from app.core import security
from app.services import auth_service as auth
from tests.conftest import as_user

PDF = {"resume": ("cv.pdf", b"%PDF-1.7\nresume", "application/pdf")}
FORM = {"fullName": "New Person", "email": "New.Person@Example.com", "phoneNumber": "1234567890", "password": "longenough"}


def test_expired_token_is_401_and_wrong_role_is_403(client):
    assert client.get("/api/candidates/applications", headers=as_user("expired")).status_code == 401
    assert client.get("/api/candidates/applicants", headers=as_user("cand")).status_code == 403


def test_auth_outage_does_not_look_like_an_expired_session(client, db):
    db.auth.get_user = lambda _token: (_ for _ in ()).throw(ConnectionError("down"))
    assert client.get("/api/candidates/applications", headers=as_user("cand")).status_code == 503


def test_logout_revokes_session_and_forgets_cached_user(client, db):
    headers = as_user("cand")
    assert client.get("/api/candidates/applications", headers=headers).status_code == 200
    assert client.post("/api/auth/logout", headers=headers).status_code == 200
    assert db.revoked == [("cand", "local")]
    db.users_by_token.pop("cand")
    assert client.get("/api/candidates/applications", headers=headers).status_code == 401
    assert [row["action"] for row in db.rows("audit_logs")] == ["LOGOUT"]


def test_logout_succeeds_with_expired_missing_or_unrevokable_token(client, db):
    db.auth.admin.sign_out = lambda *_args: (_ for _ in ()).throw(AuthApiError("expired", 403, "bad_jwt"))
    assert client.post("/api/auth/logout", headers=as_user("expired")).status_code == 200
    assert client.post("/api/auth/logout").status_code == 200


def test_identity_is_looked_up_once_per_page_load(client, db):
    calls = []
    original = db.auth.get_user
    db.auth.get_user = lambda token: calls.append(token) or original(token)
    for _ in range(5):
        client.get("/api/candidates/applications", headers=as_user("cand"))
    assert calls == ["cand"]


def _session_client(result):
    def call(_argument):
        if isinstance(result, Exception):
            raise result
        return result
    return lambda: SimpleNamespace(auth=SimpleNamespace(refresh_session=call, sign_in_with_password=call))


def test_refresh_returns_the_rotated_refresh_token(client, monkeypatch):
    session = SimpleNamespace(session=SimpleNamespace(access_token="new-a", refresh_token="new-r"))
    monkeypatch.setattr(auth, "create_supabase_auth_client", _session_client(session))
    for _ in range(2):  # two tabs refreshing at once must not be rejected as duplicates
        response = client.post("/api/auth/refresh", json={"refreshToken": "old"})
        assert response.json() == {"accessToken": "new-a", "refreshToken": "new-r"}


@pytest.mark.parametrize(("error", "status"), [
    (AuthApiError("used", 400, "refresh_token_already_used"), 401), (ConnectionError("down"), 503),
])
def test_refresh_failures_are_distinguished(client, monkeypatch, error, status):
    monkeypatch.setattr(auth, "create_supabase_auth_client", _session_client(error))
    assert client.post("/api/auth/refresh", json={"refreshToken": "old"}).status_code == status


@pytest.mark.parametrize(("field", "value"), [
    ("email", "nope"), ("phoneNumber", "12345"), ("password", "short"), ("membershipType", "Gold"), ("fullName", "  "),
])
def test_registration_rules_are_enforced_on_the_server(client, db, field, value):
    response = client.post("/api/auth/register", data={**FORM, field: value}, files=PDF)
    assert response.status_code == 400
    assert response.json()["field"] == field
    assert len(db.rows("users")) == 3


@pytest.fixture
def registration(client, db, monkeypatch, outbox, background):
    db.tables["roles"] = [{"id": 9, "name": "CANDIDATE"}]
    session = SimpleNamespace(session=SimpleNamespace(access_token="a", refresh_token="r"))
    monkeypatch.setattr(auth, "create_supabase_auth_client", _session_client(session))
    monkeypatch.setattr(auth, "store_resume", lambda _b, name, cid: (f"https://x/resumes/{cid}/f.pdf", name, "application/pdf"))
    return client


def test_registration_normalises_email_and_does_not_grant_premium(registration, db):
    response = registration.post("/api/auth/register", data={**FORM, "membershipType": "Premium"}, files=PDF)
    assert response.status_code == 201
    assert response.json()["user"]["email"] == "new.person@example.com"
    assert db.rows("candidates")[0]["membershipType"] == "Non-Premium"


def test_failed_registration_leaves_nothing_behind(registration, db):
    def fail_on_candidates(query):
        if query.table == "candidates" and query.action == "insert":
            raise RuntimeError("database down")
    db.before_execute = fail_on_candidates
    assert registration.post("/api/auth/register", data=FORM, files=PDF).status_code == 500
    assert len(db.rows("users")) == 3
    assert db.deleted_auth_users == ["auth-1"]


def test_duplicate_email_is_reported_on_the_field(registration):
    response = registration.post("/api/auth/register", data={**FORM, "email": "CAND@example.com"}, files=PDF)
    assert (response.status_code, response.json()["field"]) == (400, "email")


def test_existing_mixed_case_accounts_can_still_be_found(db):
    db.tables["users"] = [{"id": 1, "email": "Old_User@Example.com"}, {"id": 2, "email": "oldxuser@example.com"}]
    assert security.find_user_by_email("old_user@example.com", "id")["id"] == 1


def test_premium_self_upgrade_is_disabled(client, db):
    db.tables["candidates"] = [{"id": 7, "userId": 1, "membershipType": "Non-Premium"}]
    assert client.post("/api/candidates/upgrade", headers=as_user("cand")).status_code == 403
    assert db.rows("candidates")[0]["membershipType"] == "Non-Premium"
