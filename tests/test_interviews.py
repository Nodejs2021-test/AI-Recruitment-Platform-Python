import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services.ai import AIService
from tests.conftest import as_user

REPORT = json.dumps({"technicalKnowledge": "3/10", "recommendation": "Not Recommended"})


def at(minutes):
    return (datetime.now(timezone.utc) + timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def interview(client, db):
    user = {"fullName": "Cand One", "email": "cand@example.com"}
    db.tables["applications"] = [{
        "id": 50, "candidateId": 7, "status": "SHORTLISTED", "score": 80, "job": {"title": "Engineer"},
        "candidate": {"userId": 1, "user": user, "resumes": [], "skillRatings": []},
    }]
    db.tables["interviews"] = [{
        "id": 30, "applicationId": 50, "status": "CONFIRMED", "date": "2030-01-01", "timeSlot": "09:00 - 10:00", "timeZone": "UTC",
        "startAt": at(-5), "endAt": at(55), "interviewerName": "Hana", "interviewerEmail": "hr@example.com", "meetingLink": "https://meet/x",
        "requestedById": 3, "requestedByEmail": "hr@example.com", "application": db.tables["applications"][0],
    }]
    return db.tables["interviews"][0]


def log_notes(db):
    return [row["notes"] for row in db.rows("candidate_status_logs")]


def test_confirming_writes_one_accurate_log(client, db, interview, outbox):
    interview.update(status="ACCEPTED", startAt=at(60), endAt=at(120))
    assert client.post("/api/interviews/30/confirm", headers=as_user("hr")).status_code == 200
    assert log_notes(db) == ["Interviewer approved and recruiter confirmed interview ID 30."]
    assert db.rows("applications")[0]["status"] == "INTERVIEW_SCHEDULED"
    assert [mail.to for mail in outbox] == ["cand@example.com"]


def test_accepting_an_alternative_is_logged(client, db, interview, outbox):
    db.tables["interview_slots"] = [{"id": 90, "status": "AVAILABLE"}]
    interview.update(
        status="ALTERNATIVE_TIME_SUGGESTED", proposedCandidateSlotId=90, proposedDate="2030-01-02", proposedTimeSlot="10:00 - 11:00",
        proposedTimeZone="UTC", proposedStartAt=at(60), proposedEndAt=at(120),
    )
    assert client.post("/api/interviews/30/accept-alternative", headers=as_user("hr")).status_code == 200
    assert log_notes(db) == ["Interviewer suggested and recruiter accepted alternative for interview ID 30."]


def test_reminder_never_sends_or_replaces_the_evaluation(client, interview, outbox):
    transcript = json.dumps({"questions": ["Q"], "answers": []})
    interview.update(additionalInstructions=REPORT, venue=transcript)
    body = {"interviewMode": "Offline", "additionalInstructions": "Bring ID", "venue": "Office"}
    log = client.post("/api/interviews/30/reminder", json=body, headers=as_user("hr")).json()["log"]
    assert log["status"] == "SENT"
    assert "Not Recommended" not in outbox[0].html and "Bring ID" in outbox[0].html
    assert (interview["additionalInstructions"], interview["venue"]) == (REPORT, transcript)


def test_unsent_reminder_is_reported(client, interview, monkeypatch):
    from app.utils.email import EmailService
    monkeypatch.setattr(EmailService, "_send_mail", staticmethod(lambda *_a, **_k: False))
    assert client.post("/api/interviews/30/reminder", json={}, headers=as_user("hr")).json()["log"]["status"] == "FAILED"


def test_hr_list_separates_the_evaluation_from_instructions(client, interview):
    interview["additionalInstructions"] = REPORT
    row = client.get("/api/interviews/scheduled", headers=as_user("hr")).json()[0]
    assert row["additionalInstructions"] is None
    assert row["evaluationReport"]["recommendation"] == "Not Recommended"


def session(client, **params):
    return client.get("/api/interviews/session/50", params=params, headers=as_user("cand"))


def test_completed_interview_reports_its_status_after_the_slot(client, interview):
    interview.update(status="COMPLETED", startAt=at(-120), endAt=at(-60))
    assert session(client).json()["status"] == "COMPLETED"


def test_running_session_may_overrun_but_a_late_start_may_not(client, interview):
    interview.update(startAt=at(-70), endAt=at(-10), status="IN_PROGRESS", venue=json.dumps({"questions": ["Q1"]}))
    assert session(client).json()["technicalQuestions"] == ["Q1"]
    interview["status"] = "CONFIRMED"
    late = session(client, start="true")
    assert late.status_code == 403 or late.json()["status"] == "NOT_ATTENDED"


@pytest.mark.parametrize(("answers", "status"), [([], "NOT_ATTENDED"), ([{"questionText": "Q", "answerText": "A"}], "COMPLETED")])
def test_abandoned_sessions_are_closed(client, db, interview, background, monkeypatch, answers, status):
    async def evaluate(**_kwargs):
        return json.loads(REPORT)
    monkeypatch.setattr(AIService, "evaluate_video_interview", staticmethod(evaluate))
    interview.update(status="IN_PROGRESS", startAt=at(-200), endAt=at(-140), venue=json.dumps({"questions": ["Q"], "answers": answers}))
    client.get("/api/interviews/scheduled", headers=as_user("hr"))
    background.run()
    assert interview["status"] == status
    assert db.rows("applications")[0]["status"] == ("HR_REVIEW" if answers else "SHORTLISTED")


@pytest.mark.parametrize("status", ["SELECTED", "REJECTED", "HIRED"])
def test_candidate_cannot_reopen_a_decision(client, db, interview, background, status):
    interview["status"] = "COMPLETED"
    db.rows("applications")[0]["status"] = status
    assert client.post("/api/interviews/evaluate/50", headers=as_user("cand")).status_code == 200
    assert db.rows("applications")[0]["status"] == status


def test_metrics_count_every_status(client, db, interview):
    db.tables["jobs"] = [{"id": 1, "status": "OPEN"}, {"id": 2, "status": "CLOSED"}]
    db.tables["candidates"] = [{"id": 7}]
    metrics = client.get("/api/interviews/dashboard-metrics", headers=as_user("hr")).json()
    assert metrics["metrics"] == {
        "totalJobs": 2, "activeJobs": 1, "totalCandidates": 1, "newApplications": 0, "shortlisted": 1, "rejected": 0, "scheduledInterviews": 1,
    }
    assert metrics["statusDistribution"] == [{"status": "SHORTLISTED", "count": 1}]


def test_meeting_link_must_be_a_web_address(client):
    body = {"applicationId": 1, "slotId": 1, "interviewerName": "H", "interviewerEmail": "hr@example.com", "meetingLink": "javascript:alert(1)"}
    response = client.post("/api/interviews/schedule", json=body, headers=as_user("hr"))
    assert (response.status_code, response.json()["error"]) == (400, "Enter a meeting link that starts with https://")


def test_failed_question_keeps_the_interview_and_the_answer(client, db, interview):
    interview.update(status="CONFIRMED", startAt=at(-5), endAt=at(55), venue=None)
    failed = session(client, start="true")
    assert (failed.status_code, failed.json()["code"], interview["status"]) == (503, "AI_UNAVAILABLE", "CONFIRMED")
    interview.update(status="IN_PROGRESS", venue=json.dumps({"questions": ["Q1"], "answers": []}))
    body = {"applicationId": 50, "answers": [{"questionText": "Q1", "answerText": "My answer"}], "timeGreeting": "Hello"}
    assert client.post("/api/interviews/next-question", json=body, headers=as_user("cand")).status_code == 503
    saved = json.loads(interview["venue"])
    assert (saved["questions"], saved["answers"][0]["answerText"]) == (["Q1"], "My answer")


def test_failed_evaluation_is_marked_and_can_be_repeated(client, db, interview, background, monkeypatch):
    interview.update(status="COMPLETED", additionalInstructions=None, venue=json.dumps({"questions": ["Q"], "answers": []}))
    client.post("/api/interviews/evaluate/50", headers=as_user("cand"))
    background.run()
    assert json.loads(interview["additionalInstructions"])["evaluationStatus"] == "FAILED"
    retry = lambda: client.post("/api/interviews/30/evaluation", headers=as_user("hr"))
    assert retry().json()["code"] == "AI_UNAVAILABLE"

    async def evaluate(**_kwargs):
        return json.loads(REPORT)
    monkeypatch.setattr(AIService, "evaluate_video_interview", staticmethod(evaluate))
    assert retry().status_code == 200
    assert json.loads(interview["additionalInstructions"]) == json.loads(REPORT)
    assert retry().status_code == 409
