import json
from datetime import datetime, timedelta, timezone

import pytest

from app.services import assessments
from app.services.ai import AIService
from app.services.ai.agents.assessment_generator import validate_question
from conftest import as_user


def minutes_ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def running(client, db):
    """A started assessment with only its first question generated."""
    assessments._assessments_generating.clear()
    owner = {"userId": 1, "user": {"fullName": "Cand One", "email": "cand@example.com"}}
    db.tables["applications"] = [{
        "id": 50, "candidateId": 7, "status": "ASSESSMENT_PENDING", "candidate": owner, "job": {"title": "Engineer"},
        "skill_ratings": [{"rating": 6, "skill": {"name": "Python"}}],
    }]
    db.tables["assessments"] = [{
        "id": 20, "applicationId": 50, "status": "PENDING", "totalQuestions": 10, "startTime": minutes_ago(1),
        "application": db.tables["applications"][0], "questions": [], "answers": [],
    }]
    return db.tables["assessments"][0]


def questions(count):
    return [{"id": i, "assessmentId": 20, "questionText": f"Q{i}", "options": '["a", "b"]', "correctAnswer": "a"} for i in range(1, count + 1)]


def right(count):
    return [{"id": 100 + i, "questionId": i, "selectedOption": "a", "isCorrect": True} for i in range(1, count + 1)]


def submit(client):
    return client.post("/api/assessments/submit", json={"assessmentId": 20}, headers=as_user("cand"))


def test_one_correct_answer_cannot_qualify(client, db, running, background):
    running.update(questions=questions(1), answers=right(1))
    assert submit(client).status_code == 409
    assert (running["status"], db.rows("applications")[0]["status"]) == ("PENDING", "ASSESSMENT_PENDING")


@pytest.mark.parametrize(("correct", "score", "status"), [
    (10, 100, "ASSESSMENT_QUALIFIED"), (7, 70, "ASSESSMENT_QUALIFIED"), (5, 50, "HR_REVIEW"), (4, 40, "REJECTED"), (0, 0, "REJECTED"),
])
def test_score_uses_the_full_question_set(client, running, background, correct, score, status):
    running.update(questions=questions(10), answers=right(correct))
    result = submit(client).json()
    assert (result["finalScore"], result["status"]) == (score, status)


def test_repeated_answers_count_once(client, running, background):
    running.update(questions=questions(10), answers=right(1) * 9)
    assert submit(client).json()["finalScore"] == 10


def test_incomplete_test_after_time_is_up_goes_to_hr(client, running, background):
    running.update(questions=questions(1), answers=right(1), startTime=minutes_ago(16))
    result = submit(client).json()
    assert (result["finalScore"], result["status"]) == (10, "HR_REVIEW")


def test_second_submit_is_rejected(client, db, running, background):
    running.update(questions=questions(10), answers=right(10))
    assert submit(client).status_code == 200
    assert submit(client).status_code in (400, 409)
    assert len(db.rows("results")) == 1


def test_answers_are_refused_after_the_deadline(client, db, running):
    db.tables["questions"] = questions(1)
    body = {"assessmentId": 20, "questionId": 1, "selectedOption": "a"}
    save = lambda: client.post("/api/assessments/save-answer", json=body, headers=as_user("cand")).status_code
    assert (save(), save()) == (200, 200)
    assert len(db.rows("answers")) == 1
    running["startTime"] = minutes_ago(17)
    assert save() == 409


def fake_generator(monkeypatch):
    async def generate(question_index, **_kwargs):
        return {"questionText": f"Generated {question_index}", "options": ["a", "b"], "correctAnswer": "a", "skill": "Python", "difficulty": "Easy"}
    monkeypatch.setattr(AIService, "generate_single_question", staticmethod(generate))


def start(client):
    return client.post("/api/assessments/start", json={"applicationId": 50}, headers=as_user("cand"))


def test_start_twice_creates_one_assessment_and_ten_questions(client, db, running, background, monkeypatch):
    fake_generator(monkeypatch)
    db.tables["assessments"].clear()
    db.rows("applications")[0]["status"] = "SKILL_RATED"
    first, second = start(client).json(), start(client).json()
    assert first["assessmentId"] == second["assessmentId"]
    assert "correctAnswer" not in json.dumps(first)
    background.run()
    assert len(db.rows("assessments")) == 1
    assert len(db.rows("questions")) == 10


def test_lost_generation_resumes_when_candidate_returns(client, db, running, background, monkeypatch):
    fake_generator(monkeypatch)
    db.tables["questions"] = questions(3)
    running["questions"] = questions(3)
    assert start(client).status_code == 200
    background.run()
    assert len(db.rows("questions")) == 10


@pytest.mark.parametrize("status", ["REJECTED", "SHORTLISTED", "HIRED"])
def test_assessment_cannot_start_at_a_later_stage(client, db, running, status):
    db.tables["assessments"].clear()
    db.rows("applications")[0]["status"] = status
    assert start(client).status_code == 409


def test_other_candidates_have_no_access(client, running):
    assert client.get("/api/assessments/20/questions", headers=as_user("other")).status_code == 403


@pytest.mark.parametrize("question", [
    {"questionText": "Q", "options": ["a", "b"], "correctAnswer": "z"},
    {"questionText": "Q", "options": ["a"], "correctAnswer": "a"},
    {"options": ["a", "b"], "correctAnswer": "a"},
    ["not", "a", "question"],
])
def test_unanswerable_questions_are_rejected(question):
    assert validate_question(question, "Python", "Easy") is None


def test_question_answer_is_aligned_with_its_option():
    question = validate_question({"questionText": "Q", "options": ["Alpha.", "Beta"], "correctAnswer": "alpha"}, "Python", "Easy")
    assert (question["correctAnswer"], question["skill"]) == ("Alpha.", "Python")


@pytest.fixture
def tested(client, db):
    def row(id, name, score, status):
        user = {"fullName": name, "email": f"{name.lower()}@example.com"}
        return {"id": id, "status": status, "score": score, "candidate": {"user": user}, "job": {"title": "Engineer"},
                "assessments": [{"id": id, "startTime": "2026-01-01T10:00:00+00:00", "endTime": "2026-01-01T10:05:30+00:00"}]}
    db.tables["applications"] = [
        row(1, "Ann", 90, "ASSESSMENT_QUALIFIED"), row(2, "Bob", 55, "HR_REVIEW"), row(3, "Cy", 0, "REJECTED"), row(4, "Di", None, "APPLIED"),
    ]
    return lambda **params: client.get("/api/assessments/admin/tests", params=params, headers=as_user("hr")).json()["tests"]


def test_hr_list_shows_everything_for_all_filters(tested):
    rows = tested(testStatus="ALL", passFail="ALL", jobTitle="ALL", candidateName="", minScore="")
    assert sorted((r["candidateName"], r["passFail"]) for r in rows) == [("Ann", "QUALIFIED"), ("Bob", "REVIEW"), ("Cy", "FAILED")]
    assert rows[0]["timeTaken"] == "5m 30s"
    assert all(r["testStatus"] and r["applicationId"] for r in rows)


@pytest.mark.parametrize(("params", "names"), [
    ({"passFail": "QUALIFIED"}, ["Ann"]), ({"passFail": "FAIL"}, ["Cy"]), ({"candidateName": "bob@example"}, ["Bob"]),
    ({"testStatus": "HR_REVIEW"}, ["Bob"]), ({"minScore": "60"}, ["Ann"]),
])
def test_hr_list_filters(tested, params, names):
    assert [r["candidateName"] for r in tested(**params)] == names
