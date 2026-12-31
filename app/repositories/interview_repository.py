from typing import Optional

from app.core.concurrency import run_query
from app.models.enums import InterviewStatus
from app.repositories.base import Repository

OPEN_STATUSES = (
    InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED, InterviewStatus.IN_PROGRESS,
)


class InterviewRepository(Repository):
    async def latest(self, application_id: int, statuses: tuple = OPEN_STATUSES) -> Optional[dict]:
        """The newest interview of an application that is in one of the given statuses."""
        return (await run_query(
            self.table().select("*").eq("applicationId", application_id).in_("status", list(statuses))
            .order("id", desc=True).limit(1).maybe_single()
        )).data


interview_repository = InterviewRepository("interviews")
interview_slot_repository = Repository("interview_slots")
reminder_log_repository = Repository("reminder_logs")
