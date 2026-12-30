import json
import random
import re
from typing import Any, Dict, List, Optional

from app.services.ai.agents.assessment_evaluator import normalize_answer_string
from app.services.ai.client import generate_json
from app.services.skill_names import skill_key

OPTION_COUNT = 4
_SYSTEM = "You write and review technical assessment questions. Return pure JSON only."
_POSITIONAL_OPTION = re.compile(r"\b(?:all|none|both|neither|any)\b.*\b(?:above|below|options?|a and b)\b", re.I)


def validate_question(question: Any, skill: str, difficulty: str) -> Optional[dict]:
    """Return a usable question, or None unless it has four different options and exactly one is correct."""
    if not isinstance(question, dict) or not isinstance(question.get("options"), list):
        return None
    text = str(question.get("questionText") or "").strip()
    options = [str(option).strip() for option in question["options"] if str(option).strip()]
    answer = normalize_answer_string(str(question.get("correctAnswer") or ""))
    matching = [option for option in options if normalize_answer_string(option) == answer]
    if not text or len(options) != OPTION_COUNT or len(matching) != 1:
        return None
    if len({normalize_answer_string(option) for option in options}) != OPTION_COUNT:
        return None
    # Options are shuffled, so one that refers to the others would lose its meaning.
    if any(_POSITIONAL_OPTION.search(option) for option in options):
        return None
    return {
        "questionText": text,
        "options": random.sample(options, OPTION_COUNT),
        "correctAnswer": matching[0],
        "topic": str(question.get("topic") or "").strip()[:150],
        # Never the AI's own label: a renamed skill would split that skill's score.
        "skill": skill[:100],
        "difficulty": difficulty,
    }


async def write_questions(
    requests: List[Dict[str, Any]],
    avoid: Dict[str, List[str]],
    experience_years: Optional[float],
    job_title: str,
    projects: List[str],
) -> List[dict]:
    """Draft questions for [{skill, difficulty, count, evidence}]. Unusable drafts are left out."""
    wanted = [
        {
            "skill": request["skill"], "difficulty": request["difficulty"], "numberOfQuestions": request["count"],
            "howTheCandidateUsedIt": request.get("evidence") or "",
            "alreadyAsked": avoid.get(request["skill"], []),
        }
        for request in requests
    ]
    prompt = f"""Write multiple-choice questions for a candidate applying for the role "{job_title}".
Candidate experience: {f"{experience_years} years" if experience_years else "not stated"}.
Background from the CV: {json.dumps([str(project)[:200] for project in projects[:5]])}

For each entry write exactly the requested number of questions:
{json.dumps(wanted, indent=1)}

RULES:
1. Each question tests practical knowledge of its skill through a concrete, realistic scenario with its own specific details. Fit the scenario to the candidate's background.
2. Easy = core concepts. Medium = applying them to a real problem. Hard = trade-offs, internals, debugging or design.
3. Cover a different topic in every question. Never repeat, reword or closely resemble anything in "alreadyAsked".
4. Exactly {OPTION_COUNT} different, plausible options of similar length. Exactly one is correct. No "all of the above" style options.
5. Be technically accurate and unambiguous. State versions when the answer depends on them.
6. Never mention the candidate, or any person, employer, client or project name.
7. "skill" must repeat the given skill name exactly. "correctAnswer" must repeat the correct option exactly.

Return ONLY a valid JSON object:
{{"questions": [{{"skill": "...", "topic": "3-6 word topic", "questionText": "...", "options": ["...", "...", "...", "..."], "correctAnswer": "..."}}]}}"""
    by_key = {skill_key(request["skill"]): request for request in requests}

    def validate(parsed: Any) -> Optional[List[dict]]:
        drafts = parsed.get("questions") if isinstance(parsed, dict) else parsed
        usable = []
        for draft in drafts if isinstance(drafts, list) else []:
            request = by_key.get(skill_key(draft.get("skill"))) if isinstance(draft, dict) else None
            question = validate_question(draft, request["skill"], request["difficulty"]) if request else None
            if question:
                usable.append(question)
        return usable or None

    return await generate_json("assessment_questions", _SYSTEM, prompt, validate, temperature=0.9, timeout=60)


async def review_questions(questions: List[dict], similar: List[List[str]]) -> List[bool]:
    """A second, independent look: is the answer right, and is the question really new?"""
    listed = [
        {"number": number, "skill": q["skill"], "question": q["questionText"], "options": q["options"], "earlierQuestions": earlier}
        for number, (q, earlier) in enumerate(zip(questions, similar), 1)
    ]
    prompt = f"""Answer each multiple-choice question yourself, then judge it.
- "answer": the exact text of the correct option.
- "valid": false if it is inaccurate or ambiguous, if it has no correct option or more than one, or if it does not test the stated skill.
- "repeated": true if it asks essentially the same thing as one of its "earlierQuestions" or as another question in this list with a lower number.

{json.dumps(listed, indent=1)}

Return ONLY a valid JSON object with one entry for every question:
{{"reviews": [{{"number": 1, "answer": "...", "valid": true, "repeated": false}}]}}"""

    def validate(parsed: Any) -> Optional[List[bool]]:
        reviews = parsed.get("reviews") if isinstance(parsed, dict) else None
        if not isinstance(reviews, list):
            return None
        verdicts = {review.get("number"): review for review in reviews if isinstance(review, dict)}
        if not verdicts:
            return None
        return [
            (review := verdicts.get(number, {})).get("valid") is True
            and review.get("repeated") is False
            and normalize_answer_string(str(review.get("answer") or "")) == normalize_answer_string(q["correctAnswer"])
            for number, q in enumerate(questions, 1)
        ]

    return await generate_json("assessment_review", _SYSTEM, prompt, validate, temperature=0.0, timeout=60)
