import re
from typing import Any, Dict, List


def normalize_answer_string(val: str) -> str:
    if not val:
        return ""
    val = val.strip().lower()
    val = re.sub(r'^["\'`]|["\'`]$', '', val)
    val = re.sub(r'\.$', '', val)
    val = re.sub(r'\s+', ' ', val)
    return val


def is_answer_correct(selected: str, correct: str) -> bool:
    if not selected or not correct:
        return False
    return normalize_answer_string(selected) == normalize_answer_string(correct)


def grade_answers(questions: List[Dict[str, Any]], answers: List[Dict[str, Any]]) -> List[dict]:
    """The result of every question, in the order it was asked. No AI involved."""
    selected = {answer.get("questionId"): answer.get("selectedOption") or "" for answer in answers}
    return [
        {
            "questionText": question.get("questionText", ""),
            "skill": question.get("skill") or "General",
            "difficulty": question.get("difficulty") or "Medium",
            "selected": selected.get(question.get("id"), ""),
            "correct": question.get("correctAnswer", ""),
            "isCorrect": is_answer_correct(selected.get(question.get("id"), ""), question.get("correctAnswer", "")),
        }
        for question in sorted(questions, key=lambda question: question.get("id") or 0)
    ]


def rate_skills(graded: List[dict]) -> List[dict]:
    """Rating per skill: the share of its questions answered correctly, out of 10."""
    totals: Dict[str, List[int]] = {}
    for result in graded:
        entry = totals.setdefault(result["skill"], [0, 0])
        entry[0] += result["isCorrect"]
        entry[1] += 1
    return [
        {"skill": skill, "correct": correct, "total": total, "rating": round(correct / total * 10, 1)}
        for skill, (correct, total) in totals.items()
    ]
