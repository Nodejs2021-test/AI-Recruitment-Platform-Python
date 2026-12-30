"""In-memory stand-ins so tests never reach Supabase, the mail server or the AI provider."""
import asyncio
import copy
import itertools
import re
from types import SimpleNamespace

import pytest
from postgrest.exceptions import APIError
from fastapi.testclient import TestClient

from app.core import concurrency, security
from app.services import assessments, audit, auth, candidates, email, interviews, jobs, question_bank, resume_files, skills
from app.services.ai import client as ai_client
from app.services.ai.errors import AIErrorCode, AIServiceError

MODULES = (security, assessments, audit, auth, candidates, email, interviews, jobs, question_bank, resume_files, skills)


class FakeQuery:
    def __init__(self, db, table):
        self.db, self.table = db, table
        self.filters, self.payload, self.action = [], None, "select"
        self.one, self.window, self.sort, self.negate, self.conflict = False, None, [], False, None

    def select(self, *_columns, count=None, **_kwargs):
        return self

    def _filter(self, test):
        negate, self.negate = self.negate, False
        self.filters.append((lambda row: not test(row)) if negate else test)
        return self

    @property
    def not_(self):
        self.negate = True
        return self

    def eq(self, column, value): return self._filter(lambda row: row.get(column) == value)
    def neq(self, column, value): return self._filter(lambda row: row.get(column) != value)
    def in_(self, column, values): return self._filter(lambda row: row.get(column) in values)
    def is_(self, column, _null): return self._filter(lambda row: row.get(column) is None)

    def ilike(self, column, pattern):
        parts = re.split(r"(\\.|%|_)", pattern)
        regex = "".join({"%": ".*", "_": "."}.get(p, re.escape(p[1:] if p.startswith("\\") else p)) for p in parts)
        return self._filter(lambda row: re.fullmatch(regex, str(row.get(column) or ""), re.I | re.S) is not None)

    def or_(self, expression):
        self.db.or_filters.append(expression)
        return self

    def order(self, column, desc=False):
        self.sort.append((column, desc))
        return self

    def limit(self, count):
        self.window = (0, count - 1)
        return self

    def range(self, start, end):
        self.window = (start, end)
        return self

    def maybe_single(self):
        self.one = True
        return self

    def _write(self, action, payload=None, on_conflict=None):
        self.action, self.payload, self.conflict = action, payload, on_conflict
        return self

    def insert(self, payload): return self._write("insert", payload)
    def update(self, payload): return self._write("update", payload)
    def delete(self): return self._write("delete")
    def upsert(self, payload, on_conflict="id", ignore_duplicates=False): return self._write("upsert", payload, on_conflict)

    def execute(self):
        self.db.before_execute(self)
        rows = self.db.tables.setdefault(self.table, [])
        if self.action in ("insert", "upsert"):
            saved = []
            for item in self.payload if isinstance(self.payload, list) else [self.payload]:
                keys = (self.conflict or "").split(",")
                match = next((r for r in rows if all(r.get(k) == item.get(k) for k in keys)), None) \
                    if self.action == "upsert" else None
                fingerprint = item.get("fingerprint")
                if fingerprint and any(row.get("fingerprint") == fingerprint for row in rows):
                    raise APIError({"code": "23505", "message": "duplicate key value"})
                if match is None:
                    match = {"id": next(self.db.ids)}
                    rows.append(match)
                match.update(copy.deepcopy(item))
                saved.append(copy.deepcopy(match))
            return SimpleNamespace(data=saved, count=len(saved))

        matched = [row for row in rows if all(test(row) for test in self.filters)]
        if self.action == "update":
            for row in matched:
                row.update(copy.deepcopy(self.payload))
        elif self.action == "delete":
            self.db.tables[self.table] = [row for row in rows if row not in matched]
        for column, desc in reversed(self.sort):
            matched.sort(key=lambda row: (row.get(column) is not None, row.get(column)), reverse=desc)
        total = len(matched)
        if self.window:
            matched = matched[self.window[0]:self.window[1] + 1]
        if self.one:
            # The real client returns None, not an empty response, when nothing matches.
            return SimpleNamespace(data=copy.deepcopy(matched[0]), count=1) if matched else None
        return SimpleNamespace(data=copy.deepcopy(matched), count=total)


class FakeDb:
    def __init__(self):
        self.tables, self.or_filters, self.ids = {}, [], itertools.count(1000)
        self.before_execute = lambda _query: None
        self.revoked = []
        self.deleted_auth_users = []
        self.users_by_token = {}
        self.auth = SimpleNamespace(
            get_user=self._get_user,
            admin=SimpleNamespace(
                sign_out=lambda token, scope: self.revoked.append((token, scope)),
                create_user=lambda data: SimpleNamespace(user=SimpleNamespace(id="auth-1", email=data["email"])),
                delete_user=self.deleted_auth_users.append,
                update_user_by_id=lambda *_args: None,
            ),
        )

    def _get_user(self, token):
        from supabase_auth.errors import AuthApiError
        email_address = self.users_by_token.get(token)
        if not email_address:
            raise AuthApiError("invalid JWT", 403, "bad_jwt")
        return SimpleNamespace(user=SimpleNamespace(id=f"auth-{token}", email=email_address))

    def table(self, name):
        return FakeQuery(self, name)

    def rows(self, name):
        return self.tables.get(name, [])


@pytest.fixture(autouse=True)
def reset_state(monkeypatch):
    security._active_requests.clear()
    security._ip_request_map.clear()
    security._user_cache.clear()
    monkeypatch.setattr(interviews, "_next_status_refresh", 0.0)
    question_bank._claimed_without_table.clear()

    def no_provider():
        raise AIServiceError(AIErrorCode.UNAVAILABLE, "blocked in tests")
    monkeypatch.setattr(ai_client, "get_ai_client", no_provider)


@pytest.fixture
def db(monkeypatch):
    fake = FakeDb()
    for module in MODULES:
        if hasattr(module, "supabase_admin"):
            monkeypatch.setattr(module, "supabase_admin", fake)

    def run_now(func, *args, **kwargs):
        func(*args, **kwargs)

    for module in MODULES + (concurrency,):
        if hasattr(module, "run_in_background"):
            monkeypatch.setattr(module, "run_in_background", run_now)
    return fake


@pytest.fixture
def outbox(monkeypatch):
    sent = []

    def send(to, subject, html, log_body=True):
        sent.append(SimpleNamespace(to=to, subject=subject, html=html, log_body=log_body))
        return True

    monkeypatch.setattr(email.EmailService, "_send_mail", staticmethod(send))
    return sent


@pytest.fixture
def background(monkeypatch):
    """Collect background coroutines so a test decides when they run."""
    pending = []
    for module in (assessments, auth, candidates, interviews):
        monkeypatch.setattr(module, "spawn", pending.append)

    async def run_all():
        while pending:
            await pending.pop(0)

    yield SimpleNamespace(pending=pending, run=lambda: asyncio.run(run_all()))
    for coroutine in pending:
        coroutine.close()


@pytest.fixture
def client(db):
    from app.main import app
    db.tables["users"] = [
        {"id": 1, "email": "cand@example.com", "fullName": "Cand One", "phoneNumber": "1", "roles": {"name": "CANDIDATE"}},
        {"id": 2, "email": "other@example.com", "fullName": "Cand Two", "phoneNumber": "2", "roles": {"name": "CANDIDATE"}},
        {"id": 3, "email": "hr@example.com", "fullName": "Hana HR", "phoneNumber": "3", "roles": {"name": "HR"}},
    ]
    db.users_by_token = {"cand": "cand@example.com", "other": "other@example.com", "hr": "hr@example.com"}
    return TestClient(app, raise_server_exceptions=False)


def as_user(token):
    return {"Authorization": f"Bearer {token}", "Origin": "http://localhost:5174"}
