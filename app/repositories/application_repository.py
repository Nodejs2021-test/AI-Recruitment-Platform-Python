from typing import Optional

from app.repositories.base import Repository

INTERVIEW_CONTEXT = """
    *,
    candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
    job:jobs(*)
"""


class ApplicationRepository(Repository):
    async def find_with_interview_context(self, application_id: int) -> Optional[dict]:
        """The application with the job, CV and skill ratings an interview is based on."""
        return await self.find_one(INTERVIEW_CONTEXT, id=application_id)


class StatusLogRepository(Repository):
    async def add(
        self, application_id: int, previous: Optional[str], new: str, changed_by: Optional[int], notes: str
    ) -> None:
        await self.insert({
            "applicationId": application_id,
            "previousStatus": previous,
            "newStatus": new,
            "changedById": changed_by,
            "notes": notes,
        })


application_repository = ApplicationRepository("applications")
status_log_repository = StatusLogRepository("candidate_status_logs")
