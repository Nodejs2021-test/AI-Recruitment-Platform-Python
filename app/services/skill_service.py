from typing import Any, List, Optional

from app.core.concurrency import fetch_all, run_query
from app.repositories.base import Repository
from app.repositories.skill_repository import skill_repository
from app.utils.skill_names import display_name, skill_key


DEFAULT_RATING = 5


def normalize_skills(skills: Any) -> dict:
    """Turn AI or user supplied skills into {name: rating 1-10}, dropping blanks and equivalent names."""
    normalized: dict = {}
    seen = set()
    for item in skills if isinstance(skills, list) else []:
        name = display_name(item.get("name") if isinstance(item, dict) else item)
        if not name or skill_key(name) in seen:
            continue
        try:
            rating = round(float(item.get("rating", DEFAULT_RATING))) if isinstance(item, dict) else DEFAULT_RATING
        except (TypeError, ValueError, OverflowError):
            rating = DEFAULT_RATING
        seen.add(skill_key(name))
        normalized[name] = min(10, max(1, rating))
    return normalized


def unique_skill_ratings(rows: List[dict]) -> List[dict]:
    """One rating per skill, keeping the newest when a skill was stored under two spellings."""
    newest: dict = {}
    for row in sorted(rows, key=lambda row: row.get("id") or 0):
        newest[skill_key((row.get("skill") or {}).get("name") or "")] = row
    return sorted(newest.values(), key=lambda row: -(row.get("rating") or 0))


async def _skill_ids(names: List[str]) -> dict:
    """Ids of existing skill records, matched on meaning rather than spelling. Missing ones are created."""
    async def stored() -> dict:
        rows = await fetch_all(lambda: skill_repository.table().select("id, name").order("id"))
        by_key: dict = {}
        for row in rows:
            key = skill_key(row["name"])
            # Prefer the record that already carries the preferred spelling.
            if key not in by_key or row["name"] == display_name(row["name"]) != by_key[key]["name"]:
                by_key[key] = row
        return by_key

    known = await stored()
    missing = [name for name in names if skill_key(name) not in known]
    if missing:
        await run_query(skill_repository.table().upsert(
            [{"name": name} for name in missing], on_conflict="name", ignore_duplicates=True
        ))
        known = await stored()
    return {name: known[skill_key(name)]["id"] for name in names if skill_key(name) in known}


async def save_candidate_skills(candidate_id: int, skills: Any, application_id: Optional[int] = None) -> List[str]:
    """Replace the skills and ratings of a profile, or of one application. Returns the saved names."""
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
        previous = Repository(table).table().delete().eq("candidateId", candidate_id)
        await run_query(
            previous.eq("applicationId", application_id) if application_id is not None else previous.is_("applicationId", "null")
        )
        await run_query(Repository(table).table().insert(rows))
    return list(ids)
