import itertools
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from app.services.ai import AIService
from app.services.ai.agents.assessment_generator import validate_question
from app.services.ai.errors import AIErrorCode, AIServiceError
from tests.conftest import as_user


def minutes_ago(minutes):
    return (datetime.now(timezone.utc) - timedelta(minutes=minutes)).isoformat()


@pytest.fixture
def running(client, db):
    """A started assessment with only its first question generated."""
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


def fake_generator(monkeypatch, fail=None):
    counter = itertools.count(1)

    async def write(requests, **_kwargs):
        if fail:
            raise fail
        return [
            {"questionText": f"{uuid.uuid4().hex} {next(counter)}", "options": ["a", "b", "c", "d"], "correctAnswer": "a",
             "topic": "", "skill": r["skill"], "difficulty": r["difficulty"]}
            for r in requests for _ in range(r["count"])
        ]

    async def review(questions, _similar):
        return [True] * len(questions)
    monkeypatch.setattr(AIService, "write_questions", staticmethod(write))
    monkeypatch.setattr(AIService, "review_questions", staticmethod(review))


def start(client):
    return client.post("/api/assessments/start", json={"applicationId": 50}, headers=as_user("cand"))


def test_start_twice_creates_one_assessment_and_ten_questions(client, db, running, background, monkeypatch):
    fake_generator(monkeypatch)
    db.tables["assessments"].clear()
    db.rows("applications")[0]["status"] = "SKILL_RATED"
    first = start(client).json()
    db.rows("assessments")[0]["questions"] = db.rows("questions")  # the fake database does not join tables
    second = start(client).json()
    assert first["assessmentId"] == second["assessmentId"]
    assert len(first["questions"]) == len(second["questions"]) == 10
    assert "correctAnswer" not in json.dumps(first)
    assert len(db.rows("assessments")) == 1
    assert len(db.rows("questions")) == 10


def test_lost_generation_resumes_when_candidate_returns(client, db, running, background, monkeypatch):
    fake_generator(monkeypatch)
    db.tables["questions"] = questions(3)
    running["questions"] = questions(3)
    assert len(start(client).json()["questions"]) == 10
    assert len(db.rows("questions")) == 10


@pytest.mark.parametrize(("code", "http_status"), [
    (AIErrorCode.KEY_INVALID, 503), (AIErrorCode.QUOTA_EXCEEDED, 503), (AIErrorCode.TIMEOUT, 504),
    (AIErrorCode.UNAVAILABLE, 503), (AIErrorCode.INCOMPLETE, 502),
])
def test_failed_generation_starts_nothing_and_can_be_repeated(client, db, running, monkeypatch, code, http_status):
    db.tables["assessments"].clear()
    application = db.rows("applications")[0]
    application["status"] = "SKILL_RATED"
    fake_generator(monkeypatch, fail=AIServiceError(code))
    failed = start(client)
    assert (failed.status_code, failed.json()["code"]) == (http_status, code)
    assert (db.rows("assessments"), db.rows("questions"), application["status"]) == ([], [], "SKILL_RATED")
    fake_generator(monkeypatch)
    assert len(start(client).json()["questions"]) == 10


def test_rating_oneself_below_the_cv_does_not_make_the_test_easier(client, db, running, monkeypatch):
    fake_generator(monkeypatch)
    db.tables["assessments"].clear()
    analysis = {"analysisStatus": "COMPLETED", "analysisVersion": 2, "skills": [{"name": "Python", "rating": 10}, {"name": "SQL", "rating": 9}]}
    application = db.rows("applications")[0]
    application.update(status="SKILL_RATED", skill_ratings=[{"rating": 2, "skill": {"name": "Python"}}])
    application["candidate"]["resumes"] = [{"id": 1, "parsedData": json.dumps(analysis)}]
    asked = start(client).json()["questions"]
    assert {(q["skill"], q["difficulty"]) for q in asked} == {("Python", "Hard")}  # SQL was not rated, so it is not tested


def test_questions_that_cannot_be_stored_leave_no_test_behind(client, db, running, monkeypatch):
    db.tables["assessments"].clear()
    db.rows("applications")[0]["status"] = "SKILL_RATED"
    fake_generator(monkeypatch)

    def fail(query):
        if query.table == "questions" and query.action == "insert":
            raise RuntimeError("database down")
    db.before_execute = fail
    assert start(client).status_code == 500
    assert db.rows("assessments") == []


def test_skill_ratings_come_from_the_answers(client, db, running, background, outbox):
    asked = questions(10)
    for index, question in enumerate(asked):
        question["skill"] = "Python" if index < 6 else "SQL"
    running.update(questions=asked, answers=right(3) + right(8)[7:])
    db.tables["skill_ratings"] = [
        {"id": 1, "applicationId": 50, "rating": 8, "skill": {"name": "Python"}}, {"id": 2, "applicationId": 50, "rating": 3, "skill": {"name": "Docker"}},
    ]
    results = submit(client).json()["skillResults"]
    assert [(r["skill"], r["correct"], r["total"], r["rating"], r["candidateRating"]) for r in results] == [
        ("Python", 3, 6, 5.0, 8), ("SQL", 1, 4, 2.5, None), ("Docker", None, 0, None, 3),
    ]
    assert json.loads(db.rows("results")[0]["skillScores"]) == {"Python": 50, "SQL": 25}
    background.run()  # the AI is unavailable: score and emails must not depend on it
    assert json.loads(db.rows("results")[0]["reportJson"]) == {"analysisStatus": "FAILED", "errorCode": "AI_UNAVAILABLE"}
    assert len(outbox) == 2
    retry = client.post("/api/assessments/report/50/analysis", headers=as_user("hr"))
    assert (retry.status_code, retry.json()["code"]) == (503, "AI_UNAVAILABLE")
    assert client.post("/api/assessments/report/50/analysis", headers=as_user("cand")).status_code == 403


@pytest.mark.parametrize("status", ["REJECTED", "SHORTLISTED", "HIRED"])
def test_assessment_cannot_start_at_a_later_stage(client, db, running, status):
    db.tables["assessments"].clear()
    db.rows("applications")[0]["status"] = status
    assert start(client).status_code == 409


def test_other_candidates_have_no_access(client, running):
    assert client.get("/api/assessments/20/questions", headers=as_user("other")).status_code == 403


@pytest.mark.parametrize("question", [
    {"questionText": "Q", "options": ["a", "b", "c", "d"], "correctAnswer": "z"},
    {"questionText": "Q", "options": ["a", "b", "c"], "correctAnswer": "a"},
    {"questionText": "Q", "options": ["a", "b", "c", "A."], "correctAnswer": "b"},
    {"questionText": "Q", "options": ["a", "b", "c", "All of the above"], "correctAnswer": "a"},
    {"options": ["a", "b", "c", "d"], "correctAnswer": "a"},
    ["not", "a", "question"],
])
def test_unanswerable_questions_are_rejected(question):
    assert validate_question(question, "Python", "Easy") is None


def test_question_answer_is_aligned_with_its_option():
    question = validate_question({"questionText": "Q", "options": ["Alpha.", "Beta", "C", "D"], "correctAnswer": "alpha", "skill": "Python Programming"}, "Python", "Easy")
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
