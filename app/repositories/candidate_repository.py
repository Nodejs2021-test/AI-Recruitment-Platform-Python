from typing import Optional

from app.core.concurrency import run_query
from app.repositories.base import Repository


class CandidateRepository(Repository):
    async def get_or_create(self, user_id: int) -> Optional[dict]:
        candidate = await self.find_one(userId=user_id)
        if candidate:
            return candidate
        created = await self.insert({"userId": user_id})
        return created[0] if created else None


class ResumeRepository(Repository):
    async def latest(self, candidate_id: int, columns: str = "*") -> Optional[dict]:
        return (await run_query(
            self.table().select(columns).eq("candidateId", candidate_id).order("id", desc=True).limit(1).maybe_single()
        )).data


candidate_repository = CandidateRepository("candidates")
resume_repository = ResumeRepository("resumes")
