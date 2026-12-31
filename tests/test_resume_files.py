import io
import zipfile
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from app.services import auth_service, candidate_service
from app.services.application_service import ApplicationService
from app.services.auth_service import AuthService
from app.services.candidate_service import CandidateService
from tests.conftest import replace_everywhere
from app.utils.resume_files import (
    read_stored_resume,
    resume_access,
    resume_storage_key,
    validate_resume_upload,
)


def test_validate_pdf_resume_and_strip_client_path():
    file_name, content_type = validate_resume_upload(b"%PDF-1.7\nresume", r"C:\fakepath\resume.PDF")

    assert file_name == "resume.PDF"
    assert content_type == "application/pdf"


def test_validate_docx_requires_word_document_parts():
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as document:
        document.writestr("[Content_Types].xml", "<Types/>")
        document.writestr("word/document.xml", "<document/>")

    file_name, content_type = validate_resume_upload(archive.getvalue(), "resume.docx")

    assert file_name == "resume.docx"
    assert content_type == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


@pytest.mark.parametrize(
    ("file_bytes", "file_name", "status_code"),
    [
        (b"not a pdf", "resume.pdf", 400),
        (b"%PDF-1.7\nresume", "resume.exe", 400),
        (b"%PDF-1.7\n" + b"x" * (10 * 1024 * 1024), "resume.pdf", 413),
    ],
    # Explicit ids: by default the 10 MB value itself becomes the test name.
    ids=["wrong-signature", "wrong-extension", "too-large"],
)
def test_reject_invalid_resume_uploads(file_bytes, file_name, status_code):
    with pytest.raises(HTTPException) as error:
        validate_resume_upload(file_bytes, file_name)

    assert error.value.status_code == status_code


def test_extract_key_from_public_supabase_resume_url():
    key = resume_storage_key(
        "https://example.supabase.co/storage/v1/object/public/resumes/42/ab%20cd.pdf"
    )

    assert key == "42/ab cd.pdf"


def test_missing_local_resume_is_reported_as_unavailable(monkeypatch, tmp_path):
    (tmp_path / "uploads").mkdir()
    monkeypatch.chdir(tmp_path)
    resume = {"filePath": "missing-resume.pdf"}

    assert resume_access(resume) == (False, None)
    with pytest.raises(HTTPException) as error:
        read_stored_resume(resume)
    assert error.value.status_code == 409


def test_resume_availability_falls_back_to_an_older_available_file(monkeypatch):
    checked = []

    def check_file(resume):
        checked.append(resume["filePath"])
        return resume["filePath"] == "older.pdf", "signed-url" if resume["filePath"] == "older.pdf" else None

    monkeypatch.setattr(candidate_service, "resume_access", check_file)
    resumes = [
        {"filePath": "newer-missing.pdf"},
        {"filePath": "older.pdf"},
        {"filePath": "oldest.pdf"},
    ]

    is_available = CandidateService._annotate_resume_availability(resumes)

    assert is_available
    assert checked == ["newer-missing.pdf", "older.pdf"]
    assert resumes[1]["downloadUrl"] == "signed-url"
    assert resumes[2]["available"] is False


def test_registration_recovers_when_candidate_role_row_is_missing(monkeypatch):
    class FakeQuery:
        def __init__(self, table, fake_supabase):
            self.table = table
            self.fake_supabase = fake_supabase
            self.is_insert = False

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def maybe_single(self):
            return self

        def execute(self):
            if self.is_insert:
                self.fake_supabase.role_created = True
                return SimpleNamespace(data=[])
            if self.table == "roles" and self.fake_supabase.role_created:
                return SimpleNamespace(data={"id": 3})
            return SimpleNamespace(data=None)

        def insert(self, _data):
            self.is_insert = True
            return self

    class FakeSupabase:
        role_created = False
        auth = SimpleNamespace(admin=SimpleNamespace(create_user=lambda *_args, **_kwargs: (_ for _ in ()).throw(
            RuntimeError("Stop after role lookup")
        )))

        def table(self, name):
            return FakeQuery(name, self)

    replace_everywhere(monkeypatch, "supabase_admin", FakeSupabase())
    monkeypatch.setattr(auth_service, "find_user_by_email", lambda *_args: None)

    with pytest.raises(HTTPException) as error:
        import asyncio

        asyncio.run(AuthService.register_user(
            full_name="Candidate",
            email="candidate@example.com",
            phone_number="1234567890",
            password="securepassword",
            membership_type="Non-Premium",
            file_bytes=b"%PDF-1.7\nresume",
            file_name="resume.pdf",
            content_type="application/pdf",
        ))

    # Reaching account creation proves the role lookup recovered; the internal error is not shown to users.
    assert error.value.status_code == 502
    assert "Stop after role lookup" not in error.value.detail


def test_job_application_is_blocked_when_resume_record_is_missing(monkeypatch):
    class FakeQuery:
        def __init__(self, table, fake_supabase):
            self.table = table
            self.fake_supabase = fake_supabase
            self.writes = fake_supabase.writes
            self.operation = "select"
            self.selected_columns = ""

        def select(self, *_args, **_kwargs):
            self.selected_columns = _args[0] if _args else ""
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def maybe_single(self):
            return self

        def single(self):
            return self

        def execute(self):
            if self.operation == "insert":
                return SimpleNamespace(data=[{"id": 1}])
            if self.table == "candidates":
                return SimpleNamespace(data={"id": 7})
            if self.table == "jobs":
                return SimpleNamespace(data={"id": 9, "title": "Engineer"})
            if self.table == "resumes":
                return SimpleNamespace(data=self.fake_supabase.resume_data)
            return SimpleNamespace(data=[])

        def insert(self, *_args, **_kwargs):
            self.operation = "insert"
            self.writes.append(self.table)
            return self

    class FakeSupabase:
        def __init__(self):
            self.writes = []
            self.resume_data = []

        def table(self, name):
            return FakeQuery(name, self)

    fake_supabase = FakeSupabase()
    replace_everywhere(monkeypatch, "supabase_admin", fake_supabase)

    with pytest.raises(HTTPException) as error:
        import asyncio

        asyncio.run(ApplicationService.apply_for_job(job_id=9, user_id=3))

    assert error.value.status_code == 409
    assert "Upload a new CV" in error.value.detail
    assert "applications" not in fake_supabase.writes


def test_job_application_is_blocked_when_saved_resume_file_is_missing(monkeypatch):
    class FakeQuery:
        def __init__(self, table, fake_supabase):
            self.table = table
            self.fake_supabase = fake_supabase

        def select(self, *_args, **_kwargs):
            return self

        def eq(self, *_args, **_kwargs):
            return self

        def order(self, *_args, **_kwargs):
            return self

        def maybe_single(self):
            return self

        def single(self):
            return self

        def execute(self):
            if self.table == "candidates":
                return SimpleNamespace(data={"id": 7})
            if self.table == "jobs":
                return SimpleNamespace(data={"id": 9, "title": "Engineer"})
            if self.table == "resumes":
                return SimpleNamespace(data=[{"id": 5, "filePath": "resume.pdf"}])
            return SimpleNamespace(data=[])

    class FakeSupabase:
        def table(self, name):
            return FakeQuery(name, self)

    def missing_file(_resume):
        raise HTTPException(status_code=409, detail="The stored resume is unavailable.")

    replace_everywhere(monkeypatch, "supabase_admin", FakeSupabase())
    monkeypatch.setattr(candidate_service, "read_stored_resume", missing_file)

    with pytest.raises(HTTPException) as error:
        import asyncio

        asyncio.run(ApplicationService.apply_for_job(job_id=9, user_id=3))

    assert error.value.status_code == 409
    assert "Upload a new CV" in error.value.detail
