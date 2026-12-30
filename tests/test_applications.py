import json

import pytest

from app.services import candidates, email
from app.services.ai import AIService
from conftest import as_user


@pytest.fixture
def application(client, db):
    db.tables["candidates"] = [{"id": 7, "userId": 1}, {"id": 8, "userId": 2}]
    db.tables["jobs"] = [{"id": 5, "title": "Engineer", "status": "OPEN", "requiredSkills": '["Python"]'}]
    db.tables["applications"] = [{"id": 50, "candidateId": 7, "jobId": 5, "status": "CV_ANALYZED", "candidate": {"userId": 1}}]
    return db.tables["applications"][0]


def test_candidate_list_never_asks_for_questions_or_answers(client, db, application, monkeypatch):
    selected = []
    query_class = type(db.table("x"))
    monkeypatch.setattr(query_class, "select", lambda self, *c, **_k: selected.extend(c) or self)
    assert client.get("/api/candidates/applications", headers=as_user("cand")).status_code == 200
    columns = " ".join(selected)
    for private in ("questions", "correctAnswer", "answers"):
        assert private not in columns


def test_candidate_list_hides_evaluations_and_works_without_scheduling_columns(client, application):
    application["interviews"] = [{
        "id": 1, "status": "COMPLETED", "date": "2026-12-01", "timeSlot": "10:00 - 11:00",
        "venue": "secret answers", "additionalInstructions": "secret evaluation",
    }]
    response = client.get("/api/candidates/applications", headers=as_user("cand"))
    assert response.status_code == 200 and "secret" not in response.text
    interview = response.json()[0]["interviews"][0]
    assert (interview["date"], interview["timeZone"], interview["startAt"]) == ("2026-12-01", None, None)


def test_live_interview_is_listed_before_newer_cancelled_one(client, application):
    application["interviews"] = [{"id": 1, "status": "CONFIRMED"}, {"id": 2, "status": "CANCELLED"}]
    listed = client.get("/api/candidates/applications", headers=as_user("cand")).json()
    assert [i["id"] for i in listed[0]["interviews"]] == [1, 2]


def test_closed_job_cannot_be_applied_to(client, db, application):
    db.tables["jobs"].append({"id": 6, "title": "Old", "status": "CLOSED"})
    assert client.post("/api/candidates/apply", json={"jobId": 6}, headers=as_user("cand")).status_code == 409


def rate(client, rating=4, token="cand"):
    body = {"applicationId": 50, "ratings": [{"skillName": "Python", "rating": rating}]}
    return client.post("/api/candidates/rate-skills", json=body, headers=as_user(token))


def test_low_ratings_are_stored_as_sent(client, db, application):
    assert rate(client, 4).status_code == 200
    assert [row["rating"] for row in db.rows("skill_ratings")] == [4]
    assert application["status"] == "SKILL_RATED"


@pytest.mark.parametrize("status", ["REJECTED", "ASSESSMENT_PENDING", "SHORTLISTED", "HIRED"])
def test_later_stages_cannot_be_reset_by_rating_skills(client, application, status):
    application["status"] = status
    assert rate(client).status_code == 409
    assert application["status"] == status


def test_ratings_are_validated_and_owned(client, application):
    assert rate(client, 11).status_code == 400
    assert rate(client, 4, token="other").status_code == 403


def apply_with(client, db, monkeypatch, background, ai_result):
    db.tables["resumes"] = [{"id": 1, "candidateId": 7, "filePath": "cv.pdf", "fileName": "cv.pdf"}]
    db.tables["applications"].clear()
    monkeypatch.setattr(candidates, "read_stored_resume", lambda _resume: b"%PDF-1.7")

    async def analyze(_path, _job):
        return ai_result
    monkeypatch.setattr(AIService, "analyze_resume", staticmethod(analyze))
    assert client.post("/api/candidates/apply", json={"jobId": 5}, headers=as_user("cand")).status_code == 201
    return db.tables["applications"][0]


def test_application_is_analysed_in_the_background(client, db, application, monkeypatch, background, outbox):
    ai_result = {"skills": [{"name": "Python", "rating": 8}, {"name": "python", "rating": 2}, {"name": "", "rating": 3}]}
    created = apply_with(client, db, monkeypatch, background, ai_result)
    assert created["status"] == "APPLIED"
    background.run()
    assert created["status"] == "CV_ANALYZED"
    assert [row["rating"] for row in db.rows("skill_ratings")] == [8]
    assert outbox[0].to == "cand@example.com"


def test_failed_analysis_does_not_invent_skills(client, db, application, monkeypatch, background, outbox):
    created = apply_with(client, db, monkeypatch, background, {"analysisStatus": "FAILED", "skills": []})
    background.run()
    assert created["status"] == "CV_ANALYZED"
    assert db.rows("skill_ratings") == []


def test_analysis_does_not_undo_an_hr_decision(client, db, application, monkeypatch, background, outbox):
    created = apply_with(client, db, monkeypatch, background, {"skills": []})
    created["status"] = "REJECTED"
    background.run()
    assert created["status"] == "REJECTED"
    assert outbox == []


def test_hr_notes_are_returned_with_their_author(client, db, application):
    path = "/api/candidates/applicants/50"
    assert client.post(f"{path}/notes", json={"note": "Strong SQL"}, headers=as_user("hr")).status_code == 201
    application["statusLogs"] = db.rows("candidate_status_logs") + [{"id": 1, "changedById": 3, "notes": "Status updated by HR."}]
    notes = client.get(path, headers=as_user("hr")).json()["notes"]
    assert [(n["note"], n["author"]["fullName"]) for n in notes] == [("Strong SQL", "Hana HR")]


def test_hr_can_mark_a_candidate_as_hired(client, application):
    response = client.put("/api/candidates/applicants/50/status", json={"status": "HIRED"}, headers=as_user("hr"))
    assert (response.status_code, application["status"]) == (200, "HIRED")


def test_resume_download_is_limited_to_owner_and_hr(client, db, application, monkeypatch):
    db.tables["resumes"] = [{
        "id": 1, "candidateId": 7, "candidate": {"userId": 1}, "filePath": "cv.pdf",
        "fileName": "my cv é.pdf", "fileType": "application/pdf",
    }]
    monkeypatch.setattr(candidates, "read_stored_resume", lambda _resume: b"%PDF-1.7")
    path = "/api/candidates/resumes/1/download"
    assert client.get(path).status_code == 401
    assert client.get(path, headers=as_user("other")).status_code == 404
    for token in ("cand", "hr"):
        assert client.get(path, headers=as_user(token)).content == b"%PDF-1.7"


JOB = {
    "title": "Engineer", "department": "Eng", "experienceRequired": "3", "employmentType": "Full-time",
    "location": "Remote", "salaryRange": "10", "description": "x" * 30, "requiredSkills": "Python, SQL",
}


def test_job_is_created_with_the_chosen_status(client, db):
    created = client.post("/api/jobs", json={**JOB, "status": "CLOSED"}, headers=as_user("hr")).json()
    assert created["status"] == "CLOSED"
    assert json.loads(created["requiredSkills"]) == ["Python", "SQL"]


def test_search_text_cannot_change_the_filter(client, db):
    client.get("/api/jobs", params={"keyword": 'C++ (senior),status.eq."CLOSED"'})
    assert db.or_filters == [
        'title.ilike."%C++ (senior),status.eq.\\"CLOSED\\"%",description.ilike."%C++ (senior),status.eq.\\"CLOSED\\"%"'
    ]


def test_job_description_name_cannot_choose_a_path(client, monkeypatch, tmp_path):
    seen = []

    async def parse(path):
        seen.append(path)
        return {}
    monkeypatch.setattr(AIService, "generate_job_from_jd", staticmethod(parse))
    monkeypatch.chdir(tmp_path)
    files = {"jdFile": ("x/../../escaped.pdf", b"%PDF-1.7", "application/pdf")}
    assert client.post("/api/jobs/parse-jd", files=files, headers=as_user("hr")).status_code == 200
    assert "escaped" not in seen[0]
    assert list(tmp_path.iterdir()) == []
    bad = {"jdFile": ("run.exe", b"MZ", "application/octet-stream")}
    assert client.post("/api/jobs/parse-jd", files=bad, headers=as_user("hr")).status_code == 400


def test_email_escapes_user_text_but_not_headers(outbox):
    email.EmailService.send_rejection_email("<script>x</script>", "o'brien@example.com", "R&D\r\nBcc: a@b.c")
    assert "<script>" not in outbox[0].html
    assert outbox[0].to  # delivered through the stub


class BrokenServer:
    def __init__(self, *_args, **_kwargs):
        raise OSError("unreachable")


def test_failed_email_is_recorded_as_failed(db, monkeypatch):
    monkeypatch.setattr(email.settings, "SMTP_USER", "u")
    monkeypatch.setattr(email.settings, "SMTP_PASS", "p")
    monkeypatch.setattr(email.smtplib, "SMTP", BrokenServer)
    monkeypatch.setattr(email.smtplib, "SMTP_SSL", BrokenServer)
    assert email.EmailService.send_password_reset_email("o'b@example.com", "https://x/reset?token=abc") is False
    log = db.rows("email_logs")[0]
    assert (log["status"], log["recipient"]) == ("FAILED", "o'b@example.com")
    assert "token=abc" not in log["body"]
