"""Chooses the skills to test and supplies questions no candidate has seen before."""
import asyncio
import hashlib
import logging
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from postgrest.exceptions import APIError

from app.core.concurrency import fetch_all, run_query
from app.core.supabase import supabase_admin
from app.services.ai import AIService
from app.services.ai.errors import AIErrorCode, AIServiceError
from app.services.skill_names import skill_key, spellings

logger = logging.getLogger("question_bank")

MAX_TESTED_SKILLS = 7
MAX_ROUNDS = 5
EXPERT_YEARS = 3
# How many earlier questions per skill the AI is told about; the code compares against all of them.
PROMPT_HISTORY = 40

_STOP_WORDS = set(
    "a an the of to in on for and or is are was be been with which what how when where who why you your do does would should could can "
    "will that this these those it its as by from at if into using use used following best most likely".split()
)
# Without the history table two simultaneous assessments could accept the same question.
_claim_lock = asyncio.Lock()
_claimed_without_table: set = set()


def normalise(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9+#]+", text.lower()))


def fingerprint(text: str) -> str:
    return hashlib.sha256(normalise(text).encode()).hexdigest()


def _words(text: str) -> set:
    return {word for word in normalise(text).split() if word not in _STOP_WORDS}


def similarity(first: str, second: str) -> float:
    a, b = _words(first), _words(second)
    overlap = len(a & b) / len(a | b) if a | b else 1.0
    if overlap < 0.4:
        return overlap
    return max(overlap, SequenceMatcher(None, normalise(first), normalise(second)).ratio())


def is_repeat(question: dict, earlier: List[dict]) -> bool:
    topic = normalise(question.get("topic") or "")
    for other in earlier:
        score = similarity(question["questionText"], other["questionText"])
        same_topic = bool(topic) and topic == normalise(other.get("topic") or "")
        if score >= 0.7 or (same_topic and score >= 0.4):
            return True
    return False


def difficulty_for(rating: float, experience_years: Optional[float]) -> str:
    if rating <= 4:
        return "Easy"
    if rating <= 8 or (experience_years is not None and experience_years < EXPERT_YEARS):
        return "Medium"
    return "Hard"


def plan_skills(skills: List[Dict[str, Any]], required: List[str], total: int) -> List[dict]:
    """Share `total` questions between the strongest skills: [{skill, rating, count}], strongest first."""
    wanted = {skill_key(name) for name in required}
    ranked = sorted(skills, key=lambda s: (-s["rating"], skill_key(s["skill"]) not in wanted, s["skill"].lower()))
    if len(ranked) < 2:
        # One skill alone would not say much, so the job's own requirements complete the test.
        known = {skill_key(s["skill"]) for s in ranked}
        for name in required:
            if skill_key(name) not in known:
                known.add(skill_key(name))
                ranked.append({"skill": name, "rating": 5})
    tested = ranked[:min(MAX_TESTED_SKILLS, total)]
    if not tested:
        return []
    share, extra = divmod(total, len(tested))
    return [{**skill, "count": share + (index < extra)} for index, skill in enumerate(tested)]


def _history_missing(error: APIError) -> bool:
    return error.code in ("42P01", "PGRST205")


async def _earlier_questions(skills: List[str]) -> Dict[str, List[dict]]:
    """Every question ever asked about these skills, to any candidate, newest last."""
    names = sorted({spelling for skill in skills for spelling in spellings(skill)})
    keys = sorted({skill_key(skill) for skill in skills})
    earlier: Dict[str, List[dict]] = {key: [] for key in keys}
    # Assessment questions are read too, because they may predate the history table.
    for row in await fetch_all(lambda: supabase_admin.table("questions").select("questionText, skill").in_("skill", names).order("id")):
        earlier.setdefault(skill_key(row["skill"]), []).append(row)
    try:
        for row in await fetch_all(
            lambda: supabase_admin.table("question_history").select("questionText, skillKey, topic").in_("skillKey", keys).order("id")
        ):
            earlier.setdefault(row["skillKey"], []).append(row)
    except APIError as error:
        if not _history_missing(error):
            raise
        logger.warning("Table question_history is missing: run migrations/phase3_question_history.sql")
    return earlier


async def _claim(question: dict) -> bool:
    """Reserve a question for one assessment. The unique fingerprint decides between simultaneous requests."""
    try:
        await run_query(supabase_admin.table("question_history").insert({
            "fingerprint": fingerprint(question["questionText"]),
            "skillKey": skill_key(question["skill"]),
            "topic": question.get("topic") or None,
            "questionText": question["questionText"],
        }))
    except APIError as error:
        if error.code == "23505":
            return False
        if not _history_missing(error):
            raise
        mark = fingerprint(question["questionText"])
        if mark in _claimed_without_table:
            return False
        _claimed_without_table.add(mark)
    return True


async def prepare_questions(
    plan: List[dict], experience_years: Optional[float], job_title: str, projects: List[str]
) -> List[dict]:
    """Exactly the planned questions, new and checked, grouped by skill. Raises AIServiceError otherwise."""
    earlier = await _earlier_questions([entry["skill"] for entry in plan])
    accepted: Dict[str, List[dict]] = {entry["skill"]: [] for entry in plan}

    for _round in range(MAX_ROUNDS):
        missing = [
            {
                **entry, "difficulty": difficulty_for(entry["rating"], experience_years),
                # One spare per skill saves a round when a draft is rejected.
                "count": entry["count"] - len(accepted[entry["skill"]]) + 1,
            }
            for entry in plan if len(accepted[entry["skill"]]) < entry["count"]
        ]
        if not missing:
            break
        avoid = {
            entry["skill"]: [q["questionText"][:200] for q in earlier[skill_key(entry["skill"])][-PROMPT_HISTORY:]] for entry in missing
        }
        try:
            drafts = await AIService.write_questions(
                requests=missing, avoid=avoid, experience_years=experience_years, job_title=job_title, projects=projects,
            )
            drafts = [q for q in drafts if not is_repeat(q, earlier[skill_key(q["skill"])])]
            if not drafts:
                continue
            nearest = [
                [o["questionText"][:300] for o in sorted(
                    earlier[skill_key(q["skill"])], key=lambda o: similarity(q["questionText"], o["questionText"]), reverse=True
                )[:3]]
                for q in drafts
            ]
            verdicts = await AIService.review_questions(drafts, nearest)
        except AIServiceError as error:
            if error.code != AIErrorCode.INCOMPLETE:
                raise
            continue

        needed = {entry["skill"]: entry["count"] for entry in plan}
        for question, approved in zip(drafts, verdicts):
            asked = earlier[skill_key(question["skill"])]
            if not approved or len(accepted[question["skill"]]) >= needed[question["skill"]]:
                continue
            if any(is_repeat(question, others) for others in accepted.values()) or is_repeat(question, asked):
                continue
            async with _claim_lock:
                claimed = await _claim(question)
            asked.append(question)
            if claimed:
                accepted[question["skill"]].append(question)

    if any(len(accepted[entry["skill"]]) < entry["count"] for entry in plan):
        failure = AIServiceError(AIErrorCode.INCOMPLETE, f"questions still missing after {MAX_ROUNDS} rounds")
        logger.error("[AI:assessment_questions] %s", failure)
        raise failure
    return [question for entry in plan for question in accepted[entry["skill"]]]
