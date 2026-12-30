import asyncio

import pytest
from docx import Document
from postgrest.exceptions import APIError

from app.services.ai import AIService
from app.services.ai.agents.resume_parser import consolidate_skills
from app.services.ai.errors import AIErrorCode, AIServiceError
from app.services.ai.extractor import extract_text_from_file
from app.services.question_bank import difficulty_for, is_repeat, plan_skills, prepare_questions
from app.services.skills import save_candidate_skills

CV = """Jane Doe
Technical Skills
Languages: Python, C++, C#
Databases: Postgres | Redis
Work Experience
Built NodeJS services with ReactJS, deployed on Kubernetes. Go live support for the rest of the team.
"""


def test_word_tables_headers_and_text_order_are_read(tmp_path):
    document = Document()
    document.sections[0].header.paragraphs[0].text = "AWS certified"
    document.add_paragraph("Technical Skills")
    table = document.add_table(rows=1, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = "Databases", "PostgreSQL, Redis"
    document.add_paragraph("Experience")
    document.save(tmp_path / "cv.docx")
    assert extract_text_from_file(str(tmp_path / "cv.docx")).splitlines() == [
        "AWS certified", "Technical Skills", "Databases", "PostgreSQL, Redis", "Experience",
    ]


def test_skills_are_merged_completed_and_checked_against_the_cv():
    reported = [{"name": "React", "rating": 6}, {"name": "React.js", "rating": 8}, {"name": "Angular", "rating": 9}, {"name": "Python", "rating": 7}]
    skills = {s["name"]: s["rating"] for s in consolidate_skills(reported, CV)}
    assert skills == {"React": 8, "Python": 7, "C++": 4, "C#": 4, "PostgreSQL": 4, "Redis": 4, "Node.js": 4, "Kubernetes": 4}


def test_existing_skill_records_are_reused(db):
    db.tables["skills"] = [{"id": 1, "name": "reactjs"}, {"id": 2, "name": "Python"}]
    asyncio.run(save_candidate_skills(7, [{"name": "React", "rating": 8}, {"name": "Python", "rating": 5}, {"name": "Go", "rating": 3}]))
    assert [s["name"] for s in db.rows("skills")] == ["reactjs", "Python", "Go"]
    asyncio.run(save_candidate_skills(7, [{"name": "Go", "rating": 4}]))
    assert [r["rating"] for r in db.rows("skill_ratings")] == [4]  # a new CV replaces the old skills


def skills(*pairs):
    return [{"skill": name, "rating": rating} for name, rating in pairs]


@pytest.mark.parametrize(("count", "shares"), [
    (2, [5, 5]), (4, [3, 3, 2, 2]), (5, [2] * 5), (7, [2, 2, 2, 1, 1, 1, 1]), (12, [2, 2, 2, 1, 1, 1, 1]),
])
def test_ten_questions_are_shared_between_skills(count, shares):
    plan = plan_skills(skills(*[(f"S{i:02}", 5) for i in range(count)]), [], 10)
    assert [entry["count"] for entry in plan] == shares


def test_strongest_skills_come_first_and_ties_follow_the_job():
    plan = plan_skills(skills(("A", 5), ("Vue", 5), ("Python", 9)), ["VueJS"], 10)
    assert [entry["skill"] for entry in plan] == ["Python", "Vue", "A"]


def test_a_single_skill_is_completed_with_job_skills():
    plan = plan_skills(skills(("React", 8)), ["React.js", "SQL", "Docker"], 10)
    assert [(entry["skill"], entry["count"]) for entry in plan] == [("React", 4), ("SQL", 3), ("Docker", 3)]


def test_difficulty_follows_rating_and_experience():
    assert [difficulty_for(r, y) for r, y in ((4, 9), (8, 9), (9, 9), (10, 1), (9, None))] == ["Easy", "Medium", "Hard", "Medium", "Hard"]


def test_reworded_questions_are_repeats():
    first = {"questionText": "Which Python keyword is used to define a generator function that yields values lazily?", "topic": "generators"}
    reworded = {"questionText": "Which keyword in Python defines a generator function yielding values lazily?", "topic": "yield"}
    other = {"questionText": "How does the GIL affect a CPU-bound program with eight threads?", "topic": "concurrency"}
    assert is_repeat(reworded, [first])
    assert not is_repeat(other, [first])


PLAN = [{"skill": "Python", "rating": 8, "count": 2}, {"skill": "SQL", "rating": 5, "count": 1}]


def question(text, skill="Python"):
    return {"questionText": text, "options": list("abcd"), "correctAnswer": "a", "topic": text[:12], "skill": skill, "difficulty": "Easy"}


def ai(monkeypatch, *rounds, reject=()):
    queue = list(rounds)

    async def write(**_kwargs):
        result = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(result, Exception):
            raise result
        return [dict(q) for q in result]

    async def review(drafts, _similar):
        return [q["questionText"] not in reject for q in drafts]
    monkeypatch.setattr(AIService, "write_questions", staticmethod(write))
    monkeypatch.setattr(AIService, "review_questions", staticmethod(review))


def prepare():
    return asyncio.run(prepare_questions(PLAN, 4, "Engineer", []))


GIL = question("How does the GIL limit CPU bound threads?")
SLOTS = question("What memory saving do class slots provide?")
DESCRIPTOR = question("When does a descriptor intercept attribute lookup?")
JOIN = question("Which join keeps unmatched left rows?", "SQL")


def test_rejected_and_repeated_drafts_are_replaced(db, monkeypatch):
    ai(monkeypatch, [GIL, GIL, SLOTS, JOIN], [DESCRIPTOR], reject={SLOTS["questionText"]})
    assert [q["questionText"] for q in prepare()] == [q["questionText"] for q in (GIL, DESCRIPTOR, JOIN)]


def test_another_candidate_never_gets_the_same_questions(db, monkeypatch):
    ai(monkeypatch, [GIL, SLOTS, JOIN])
    prepare()
    assert len(db.rows("question_history")) == 3
    with pytest.raises(AIServiceError) as raised:  # the AI only repeats itself: no test rather than an old question
        prepare()
    assert raised.value.code == AIErrorCode.INCOMPLETE


def test_questions_from_before_the_history_table_count(db, monkeypatch):
    db.tables["questions"] = [{"id": 1, "assessmentId": 1, "questionText": GIL["questionText"].upper(), "skill": "Python"}]
    ai(monkeypatch, [GIL, SLOTS, JOIN], [DESCRIPTOR])
    assert GIL["questionText"] not in [q["questionText"] for q in prepare()]


def test_simultaneous_candidates_get_different_questions(db, monkeypatch):
    ai(monkeypatch, [GIL, SLOTS, JOIN], [GIL, SLOTS, JOIN], [
        DESCRIPTOR, question("Why might asyncio gather hide a cancelled task?"), question("What does a covering index avoid?", "SQL"),
    ])

    async def both():
        return await asyncio.gather(prepare_questions(PLAN, 4, "E", []), prepare_questions(PLAN, 4, "E", []))
    first, second = asyncio.run(both())
    assert len({q["questionText"] for q in first + second}) == 6


def test_uniqueness_survives_a_missing_history_table(db, monkeypatch):
    def missing(query):
        if query.table == "question_history":
            raise APIError({"code": "PGRST205", "message": "table not found"})
    db.before_execute = missing
    ai(monkeypatch, [GIL, SLOTS, JOIN])
    assert len(prepare()) == 3
    with pytest.raises(AIServiceError):
        prepare()


def test_provider_errors_stop_at_once(db, monkeypatch):
    ai(monkeypatch, AIServiceError(AIErrorCode.QUOTA_EXCEEDED))
    with pytest.raises(AIServiceError) as raised:
        prepare()
    assert raised.value.code == AIErrorCode.QUOTA_EXCEEDED
    assert db.rows("question_history") == []
