import json

import pytest

from app.services import application_service, candidate_service
from app.services import cv_analysis_service as cv_analysis
from app.utils import email
from app.services.ai import AIService
from app.services.ai.errors import AIErrorCode, AIServiceError
from tests.conftest import as_user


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
    assert [row["rating"] for row in db.rows("skill_ratings") if row.get("applicationId") == 50] == [4]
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
    monkeypatch.setattr(candidate_service, "read_stored_resume", lambda _resume: b"%PDF-1.7")

    async def text(_path):
        return "CV text"

    async def analyze(_text):
        if isinstance(ai_result, Exception):
            raise ai_result
        return ai_result
    monkeypatch.setattr(cv_analysis, "extract_text", text)
    monkeypatch.setattr(AIService, "parse_resume", staticmethod(analyze))
    assert client.post("/api/candidates/apply", json={"jobId": 5}, headers=as_user("cand")).status_code == 201
    return db.tables["applications"][0]


def test_application_is_analysed_in_the_background(client, db, application, monkeypatch, background, outbox):
    ai_result = {"skills": [{"name": "Python", "rating": 8}, {"name": "python", "rating": 2}, {"name": "", "rating": 3}]}
    created = apply_with(client, db, monkeypatch, background, ai_result)
    assert created["status"] == "APPLIED"
    background.run()
    assert created["status"] == "CV_ANALYZED"
    assert [row["rating"] for row in db.rows("skill_ratings") if row.get("applicationId") == created["id"]] == [8]
    assert outbox[0].to == "cand@example.com"


def test_failed_analysis_does_not_invent_skills(client, db, application, monkeypatch, background, outbox):
    created = apply_with(client, db, monkeypatch, background, AIServiceError(AIErrorCode.KEY_INVALID))
    background.run()
    assert created["status"] == "CV_ANALYZED"
    assert db.rows("skill_ratings") == []
    stored = json.loads(db.rows("resumes")[0]["parsedData"])
    assert (stored["analysisStatus"], stored["errorCode"]) == ("FAILED", "AI_KEY_INVALID")


def cv_with(*skills):
    return json.dumps({
        "analysisStatus": "COMPLETED", "analysisVersion": cv_analysis.ANALYSIS_VERSION,
        "skills": [{"name": name, "rating": rating} for name, rating in skills],
    })


def test_application_reuses_the_analysis_made_at_upload(client, db, application, monkeypatch, background, outbox):
    created = apply_with(client, db, monkeypatch, background, AIServiceError(AIErrorCode.QUOTA_EXCEEDED))
    background.pending.pop().close()
    db.tables["applications"].clear()
    db.rows("resumes")[0]["parsedData"] = cv_with(("React", 8), ("Docker", 4))
    client.post("/api/candidates/apply", json={"jobId": 5}, headers={**as_user("cand"), "X-Test": "2"})
    from app.core import security
    security._active_requests.clear()
    client.post("/api/candidates/apply", json={"jobId": 5}, headers=as_user("cand"))
    background.run()
    created = db.tables["applications"][0]
    assert sorted(r["rating"] for r in db.rows("skill_ratings") if r.get("applicationId") == created["id"]) == [4, 8]


def test_failed_analysis_can_be_repeated(client, db, application, monkeypatch):
    db.tables["resumes"] = [{"id": 1, "candidateId": 7, "filePath": "cv.pdf", "fileName": "cv.pdf", "parsedData": "{}"}]
    monkeypatch.setattr(candidate_service, "read_stored_resume", lambda _resume: b"%PDF-1.7")

    async def text(_path):
        return "Python"
    outcome = [AIServiceError(AIErrorCode.TIMEOUT), {"skills": [{"name": "Python", "rating": 7}]}]

    async def analyze(_text):
        result = outcome.pop(0)
        if isinstance(result, Exception):
            raise result
        return result
    monkeypatch.setattr(cv_analysis, "extract_text", text)
    monkeypatch.setattr(AIService, "parse_resume", staticmethod(analyze))
    retry = lambda token="cand": client.post("/api/candidates/analyze-cv", json={"applicationId": 50}, headers=as_user(token))
    failed = retry()
    assert (failed.status_code, failed.json()["code"], db.rows("skill_ratings")) == (504, "AI_TIMEOUT", [])
    assert retry().status_code == 200
    assert {r.get("applicationId") for r in db.rows("skill_ratings")} == {None, 50}
    assert retry("other").status_code == 404


def test_own_ratings_are_saved_for_the_application_and_the_profile(client, db, application):
    db.tables["resumes"] = [{"id": 1, "candidateId": 7, "parsedData": cv_with(("React", 9), ("Docker", 4))}]
    body = {"applicationId": 50, "ratings": [{"skillName": "React.js", "rating": 1}, {"skillName": "Rust", "rating": 6}]}
    assert client.post("/api/candidates/rate-skills", json=body, headers=as_user("cand")).status_code == 200
    names = {s["id"]: s["name"] for s in db.rows("skills")}
    saved = lambda application_id: {
        names[r["skillId"]]: r["rating"] for r in db.rows("skill_ratings") if r.get("applicationId") == application_id
    }
    assert saved(50) == {"React": 1, "Rust": 6}
    assert saved(None) == {"React": 1, "Rust": 6, "Docker": 4}
    note = db.rows("candidate_status_logs")[-1]["notes"]
    assert "Added: Rust." in note and "Not rated: Docker." in note


def test_saved_ratings_are_returned_to_the_candidate_and_hr(client, db, application):
    rating = {"id": 1, "applicationId": 50, "rating": 4, "skill": {"id": 1, "name": "reactjs"}}
    application["skill_ratings"] = application["skillRatings"] = [rating]
    application["candidate"] = {"userId": 1, "resumes": [{"id": 1, "candidateId": 7, "filePath": "cv.pdf", "parsedData": cv_with(("React", 9))}]}
    application["statusLogs"] = [{"id": 1, "newStatus": "SKILL_RATED", "notes": "", "changedById": 1}]
    mine = client.get("/api/candidates/applications", headers=as_user("cand")).json()[0]
    assert (mine["skill_ratings"][0]["skill"]["name"], mine["skill_ratings"][0]["rating"]) == ("React", 4)
    seen = client.get("/api/candidates/applicants/50", headers=as_user("hr")).json()
    assert (seen["skillRatings"][0]["rating"], seen["skillRatings"][0]["cvRating"], seen["skillsRated"]) == (4, 9, True)


def test_profile_shows_each_skill_once(client, db, application):
    row = lambda id, name, app: {"id": id, "rating": id, "applicationId": app, "skill": {"name": name}}
    db.tables["candidates"][0]["skillRatings"] = [row(1, "React", None), row(2, "ReactJS", None), row(3, "React", 50), row(4, "Vue", 51)]
    ratings = client.get("/api/candidates/profile", headers=as_user("cand")).json()["skillRatings"]
    assert [(r["id"], r["skill"]["name"]) for r in ratings] == [(2, "ReactJS")]


@pytest.mark.parametrize(("parsed", "status", "skills"), [
    (cv_with(("React", 8)), "COMPLETED", [{"name": "React", "rating": 8}]),
    ('{"analysisStatus": "COMPLETED", "skills": [{"name": "Problem Solving"}]}', "FAILED", []),  # an older version's analysis
    ('{"analysisStatus": "FAILED", "errorMessage": "Try later"}', "FAILED", []),
])
def test_profile_states_the_result_of_the_cv_analysis(client, db, application, parsed, status, skills):
    db.tables["candidates"][0]["resumes"] = [{"id": 1, "candidateId": 7, "filePath": "cv.pdf", "parsedData": parsed}]
    analysis = client.get("/api/candidates/profile", headers=as_user("cand")).json()["cvAnalysis"]
    assert (analysis["status"], analysis["skills"]) == (status, skills)


def test_generic_rejection_feedback_is_neither_shown_nor_saved(client, db, application, monkeypatch):
    application.update(status="REJECTED", rejectedFeedback=application_service.PLACEHOLDER_FEEDBACK_START + " end-to-end projects.")
    path = "/api/candidates/applications/50/rejection-feedback"
    before = application["rejectedFeedback"]
    assert client.get(path, headers=as_user("cand")).json()["code"] == "AI_UNAVAILABLE"
    assert application["rejectedFeedback"] == before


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
    monkeypatch.setattr(candidate_service, "read_stored_resume", lambda _resume: b"%PDF-1.7")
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
