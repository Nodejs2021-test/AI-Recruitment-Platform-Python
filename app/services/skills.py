import logging
from typing import Any, List, Optional

from app.core.concurrency import run_query
from app.core.supabase import supabase_admin

logger = logging.getLogger("skills")

DEFAULT_RATING = 5


def normalize_skills(skills: Any) -> dict:
    """Turn AI or user supplied skills into {name: rating 1-10}, dropping blanks and repeats."""
    normalized: dict = {}
    seen = set()
    for item in skills if isinstance(skills, list) else []:
        name = item.get("name") if isinstance(item, dict) else item
        name = str(name or "").strip()[:100]
        if not name or name.lower() in seen:
            continue
        try:
            rating = round(float(item.get("rating", DEFAULT_RATING))) if isinstance(item, dict) else DEFAULT_RATING
        except (TypeError, ValueError, OverflowError):
            rating = DEFAULT_RATING
        seen.add(name.lower())
        normalized[name] = min(10, max(1, rating))
    return normalized


async def _skill_ids(names: List[str]) -> dict:
    await run_query(supabase_admin.table("skills").upsert(
        [{"name": name} for name in names], on_conflict="name", ignore_duplicates=True
    ))
    rows = (await run_query(supabase_admin.table("skills").select("id, name").in_("name", names))).data or []
    return {row["name"]: row["id"] for row in rows}


async def save_candidate_skills(candidate_id: int, skills: Any, application_id: Optional[int] = None) -> List[str]:
    """Store skills and ratings for a profile, or for one application. Returns the saved names."""
    ratings = normalize_skills(skills)
    if not ratings:
        return []

    ids = await _skill_ids(list(ratings))
    base = {"candidateId": candidate_id}
    if application_id is not None:
        base["applicationId"] = application_id
    links = [{**base, "skillId": skill_id} for skill_id in ids.values()]
    rated = [{**base, "skillId": skill_id, "rating": ratings[name]} for name, skill_id in ids.items()]

    for table, rows in (("candidate_skills", links), ("skill_ratings", rated)):
        if application_id is not None:
            await run_query(supabase_admin.table(table).upsert(rows, on_conflict="applicationId,skillId"))
        else:
            # Profile-level rows have no applicationId, so there is no key to upsert on: replace them.
            await run_query(
                supabase_admin.table(table).delete().eq("candidateId", candidate_id)
                .is_("applicationId", "null").in_("skillId", list(ids.values()))
            )
            await run_query(supabase_admin.table(table).insert(rows))
    return list(ids)
