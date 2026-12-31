import asyncio
import json
import logging
import time
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.concurrency import run_query, spawn
from app.models.enums import InterviewStatus, ApplicationStatus
from app.repositories.application_repository import application_repository, status_log_repository
from app.repositories.interview_repository import interview_repository, interview_slot_repository
from app.services.ai import AIService
from app.services.ai.errors import AIServiceError
from app.services.audit_service import AuditService
from app.utils.parsing import load_json, parse_utc

logger = logging.getLogger("interviews_service")

# A candidate who is still talking when the slot ends may finish; after this the session is closed.
SESSION_GRACE = timedelta(minutes=30)
STATUS_REFRESH_SECONDS = 60
FAILED_EVALUATION = "FAILED"
_next_status_refresh = 0.0

class InterviewSessionService:
    @staticmethod
    async def auto_update_past_interviews():
        """Close interviews whose time has passed. Runs at most once a minute, not on every page load."""
        global _next_status_refresh
        if time.monotonic() < _next_status_refresh:
            return
        _next_status_refresh = time.monotonic() + STATUS_REFRESH_SECONDS

        active_statuses = [
            InterviewStatus.PENDING_APPROVAL, InterviewStatus.UNAVAILABLE, InterviewStatus.ACCEPTED,
            InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
            InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED, InterviewStatus.IN_PROGRESS,
        ]
        res = await run_query(interview_repository.table().select(
            "id, applicationId, requestedById, venue, date, timeSlot, timeZone, startAt, endAt, proposedStartAt, proposedEndAt, status, candidateSlotId"
        ).in_("status", active_statuses))
        now = datetime.now(timezone.utc)
        for interview in res.data or []:
            is_awaiting_approval = interview["status"] in (
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.UNAVAILABLE,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
            )
            try:
                start_value = (
                    interview.get("proposedStartAt")
                    if interview["status"] == InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
                    else interview.get("startAt")
                )
                end_value = (
                    interview.get("proposedEndAt")
                    if interview["status"] == InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
                    else interview.get("endAt")
                )
                if start_value and end_value:
                    start_at = parse_utc(start_value)
                    end_at = parse_utc(end_value)
                else:
                    zone = ZoneInfo(interview.get("timeZone", "UTC"))
                    date_value = datetime.strptime(interview["date"], "%Y-%m-%d").date()
                    start_text, end_text = interview["timeSlot"].split(" - ", 1)
                    start_at = datetime.combine(
                        date_value, datetime.strptime(start_text, "%H:%M").time(), tzinfo=zone
                    ).astimezone(timezone.utc)
                    end_at = datetime.combine(
                        date_value, datetime.strptime(end_text, "%H:%M").time(), tzinfo=zone
                    ).astimezone(timezone.utc)
            except (KeyError, ValueError, ZoneInfoNotFoundError):
                logger.warning("Cannot determine the scheduled UTC window for interview ID %s", interview.get("id"))
                continue

            if is_awaiting_approval and start_at <= now:
                slot_id = interview.get("candidateSlotId")
                if slot_id:
                    slot_result = await interview_slot_repository.find_one("status", id=slot_id)
                    slot_status = (slot_result or {}).get("status")
                    if slot_status in (InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"):
                        await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status=slot_status)
                if interview["status"] != InterviewStatus.UNAVAILABLE:
                    await interview_repository.update({
                        "status": InterviewStatus.UNAVAILABLE,
                        "availabilityNote": "The requested time passed before the interview was approved.",
                    }, id=interview["id"], status=interview["status"])
            elif interview["status"] == InterviewStatus.IN_PROGRESS:
                if end_at + SESSION_GRACE <= now:
                    await InterviewSessionService._close_abandoned_session(interview)
            elif not is_awaiting_approval and end_at <= now:
                await interview_repository.update({
                    "status": InterviewStatus.NOT_ATTENDED
                }, id=interview["id"], status=interview["status"])

    @staticmethod
    async def _close_abandoned_session(interview: dict) -> None:
        """The candidate left mid-interview: keep and evaluate what they answered, otherwise mark it missed."""
        answered = bool(load_json(interview.get("venue")).get("answers"))
        closed = await interview_repository.update({
            "status": InterviewStatus.COMPLETED if answered else InterviewStatus.NOT_ATTENDED
        }, id=interview["id"], status=InterviewStatus.IN_PROGRESS)
        if answered and closed:
            await InterviewSessionService.evaluate_interview(
                application_id=interview["applicationId"], ip=None, hr_user_id=interview.get("requestedById") or 0
            )

    @staticmethod
    def _verify_application_owner(application_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = application_repository.table().select(
            "id, candidate:candidates(userId)"
        ).eq("id", application_id).maybe_single().execute()
        app = res.data if res else None
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        owner_id = (app.get("candidate") or {}).get("userId")
        if owner_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

    @staticmethod
    async def get_interview_session(application_id: int, greeting: Optional[str] = None, start_session: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewSessionService._verify_application_owner, application_id, user_id)
        await InterviewSessionService.auto_update_past_interviews()

        application = await application_repository.find_with_interview_context(application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        interview = await interview_repository.latest(application_id, (
            InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            InterviewStatus.IN_PROGRESS, InterviewStatus.COMPLETED, InterviewStatus.NOT_ATTENDED,
            InterviewStatus.CANCELLED,
        ))
        if not interview:
            raise HTTPException(status_code=404, detail="No scheduled interview found for this application")

        st = interview.get("status")
        if st in (InterviewStatus.COMPLETED, InterviewStatus.NOT_ATTENDED, InterviewStatus.CANCELLED):
            return {"interviewId": interview["id"], "status": st}

        # Time window check. A session already in progress may run over the end of its slot.
        try:
            if interview.get("startAt") and interview.get("endAt"):
                start_dt = parse_utc(interview["startAt"])
                end_dt = parse_utc(interview["endAt"])
            else:
                zone = ZoneInfo(interview.get("timeZone", "UTC"))
                local_date = datetime.strptime(interview["date"], "%Y-%m-%d").date()
                start_text, end_text = interview["timeSlot"].split(" - ", 1)
                start_dt = datetime.combine(
                    local_date, datetime.strptime(start_text, "%H:%M").time(), tzinfo=zone
                ).astimezone(timezone.utc)
                end_dt = datetime.combine(
                    local_date, datetime.strptime(end_text, "%H:%M").time(), tzinfo=zone
                ).astimezone(timezone.utc)
                if end_dt <= start_dt:
                    raise ValueError("Invalid interview time range")
            now = datetime.now(timezone.utc)

            if now < start_dt:
                raise HTTPException(status_code=403, detail=f"This interview is scheduled for {interview['date']} at {interview['timeSlot']}. Not accessible yet.")
            if now > end_dt + (SESSION_GRACE if st == InterviewStatus.IN_PROGRESS else timedelta(0)):
                raise HTTPException(status_code=403, detail="The scheduled time slot for this interview has passed.")
        except HTTPException:
            raise
        except Exception as err:
            logger.warning(f"Time validation check error: {err}")

        scheduled_statuses = (
            InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED
        )
        if st in scheduled_statuses and start_session != "true":
            return {
                "interviewId": interview["id"],
                "status": InterviewStatus.SCHEDULED,
                "date": interview.get("date"),
                "timeSlot": interview.get("timeSlot")
            }

        session_data = load_json(interview.get("venue"))

        if not session_data.get("questions"):
            cand = application.get("candidate", {})
            resumes = cand.get("resumes", [])
            cv_text = ""
            if resumes:
                pd = max(resumes, key=lambda r: r.get("id") or 0).get("parsedData")
                cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

            skills_with_ratings = [
                {"skill": sr.get("skill", {}).get("name", "Skill"), "rating": sr.get("rating", 4)}
                for sr in (cand.get("skillRatings") or [])
                if sr.get("applicationId") == application_id
            ]

            next_q_obj = await AIService.generate_video_interview_next_question(
                job_title=application.get("job", {}).get("title", "Position"),
                job_description=application.get("job", {}).get("description", ""),
                cv_text=cv_text,
                skills_with_ratings=skills_with_ratings,
                round1_score=application.get("score") or 0,
                history=[],
                time_greeting=greeting or "Hello"
            )

            session_data = {
                "questions": [next_q_obj["nextQuestion"]],
                "answers": []
            }
            await interview_repository.update({"venue": json.dumps(session_data)}, id=interview["id"])

        # Only now, so an interview whose first question could not be generated has not been used up.
        if st in scheduled_statuses:
            await interview_repository.update({"status": InterviewStatus.IN_PROGRESS}, id=interview["id"])
            interview["status"] = InterviewStatus.IN_PROGRESS

        return {
            "interviewId": interview["id"],
            "status": interview["status"],
            "technicalQuestions": session_data.get("questions", []),
            "answers": session_data.get("answers", [])
        }

    @staticmethod
    async def generate_next_question(application_id: int, answers: List[Any], time_greeting: Optional[str] = "Hello", user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewSessionService._verify_application_owner, application_id, user_id)
        application = await application_repository.find_with_interview_context(application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        interview = await interview_repository.latest(application_id)
        if not interview:
            raise HTTPException(status_code=404, detail="No active scheduled interview found")

        session_data = load_json(interview.get("venue"))

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = max(resumes, key=lambda r: r.get("id") or 0).get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        skills_with_ratings = [
            {"skill": sr.get("skill", {}).get("name", "Skill"), "rating": sr.get("rating", 4)}
            for sr in (cand.get("skillRatings") or [])
            if sr.get("applicationId") == application_id
        ]

        history = []
        questions_list = session_data.get("questions", [])
        for idx, ans in enumerate(answers):
            q_text = questions_list[idx] if idx < len(questions_list) else str(ans.get("questionText") or "")
            history.append({
                "questionText": q_text,
                "answerText": ans.get("answerText", "") if isinstance(ans, dict) else ""
            })

        # Saved first: if the AI fails, the candidate's latest answer is safe and only the question is retried.
        session_data["answers"] = answers
        await interview_repository.update({"venue": json.dumps(session_data)}, id=interview["id"])

        result = await AIService.generate_video_interview_next_question(
            job_title=application.get("job", {}).get("title", "Position"),
            job_description=application.get("job", {}).get("description", ""),
            cv_text=cv_text,
            skills_with_ratings=skills_with_ratings,
            round1_score=application.get("score") or 0,
            history=history,
            time_greeting=time_greeting or "Hello"
        )

        if not result["isFinished"] and result.get("nextQuestion"):
            if result["nextQuestion"] not in session_data.setdefault("questions", []):
                session_data["questions"].append(result["nextQuestion"])

        await interview_repository.update({"venue": json.dumps(session_data)}, id=interview["id"])

        return {
            "acknowledgement": result.get("acknowledgement", ""),
            "nextQuestion": result.get("nextQuestion", ""),
            "isFinished": result.get("isFinished", False)
        }

    @staticmethod
    async def submit_interview_answers(application_id: int, answers: List[Any], user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewSessionService._verify_application_owner, application_id, user_id)
        interview = await interview_repository.latest(application_id)
        if not interview:
            raise HTTPException(status_code=404, detail="No active interview found")

        session_data = load_json(interview.get("venue"))

        session_data["answers"] = answers
        await interview_repository.update({
            "venue": json.dumps(session_data),
            "status": InterviewStatus.COMPLETED
        }, id=interview["id"])

        return {"message": "Answers submitted successfully"}

    @staticmethod
    async def evaluate_interview(application_id: int, ip: Optional[str], hr_user_id: int, user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewSessionService._verify_application_owner, application_id, user_id)
        application = await application_repository.find_with_interview_context(application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = await run_query(interview_repository.table().select("*").eq("applicationId", application_id).eq("status", InterviewStatus.COMPLETED).order("id", desc=True).limit(1).maybe_single())
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="Completed interview record not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        already_evaluated = bool(load_json(interview.get("additionalInstructions")))
        if already_evaluated or prev_status in (
            ApplicationStatus.SELECTED, ApplicationStatus.REJECTED, ApplicationStatus.HIRED
        ):
            # Repeating this call must not reopen an application HR has already decided on.
            return {
                "message": "This interview has already been submitted.",
                "status": prev_status,
                "recommendation": "REVIEW"
            }
        await application_repository.update({"status": ApplicationStatus.HR_REVIEW}, id=application_id)

        await status_log_repository.add(
            application_id, prev_status, ApplicationStatus.HR_REVIEW, hr_user_id,
            "Round 2 Video Interview completed. Status set to HR Review. Background AI evaluation started.",
        )

        AuditService.log(hr_user_id or None, "EVALUATE_INTERVIEW", ip, f"Submitted video interview for application ID: {application_id}")

        spawn(InterviewSessionService._process_video_interview_evaluation_async(
            interview_id=interview["id"],
            application=application,
            interview=interview
        ))

        return {
            "message": "Video interview submitted successfully. Evaluation processing.",
            "status": ApplicationStatus.HR_REVIEW,
            "recommendation": "REVIEW"
        }

    @staticmethod
    async def _process_video_interview_evaluation_async(
        interview_id: int, application: dict, interview: dict, raise_errors: bool = False
    ):
        logger.info(f"[BACKGROUND] Starting video interview evaluation for Interview ID {interview_id}...")
        session_data = load_json(interview.get("venue"))

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = max(resumes, key=lambda r: r.get("id") or 0).get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        try:
            report = await AIService.evaluate_video_interview(
                job_title=application.get("job", {}).get("title", "Position"),
                job_description=application.get("job", {}).get("description", ""),
                cv_text=cv_text,
                round1_score=application.get("score") or 0,
                responses=session_data.get("answers", [])
            )
        except AIServiceError as err:
            if raise_errors:
                raise
            report = {"evaluationStatus": FAILED_EVALUATION, "errorCode": err.code, "recommendation": "Needs Manual Review"}
        await interview_repository.update({
            "additionalInstructions": json.dumps(report)
        }, id=interview_id)
        logger.info(f"[BACKGROUND] Video interview {interview_id} evaluation finished.")

    @staticmethod
    async def retry_interview_evaluation(interview_id: int) -> dict:
        """Evaluate a completed interview whose automatic evaluation failed. An AI failure changes nothing."""
        interview = await interview_repository.find_one(id=interview_id)
        if not interview or interview.get("status") != InterviewStatus.COMPLETED:
            raise HTTPException(status_code=404, detail="Completed interview not found")
        report = load_json(interview.get("additionalInstructions"))
        if report and report.get("evaluationStatus") not in (FAILED_EVALUATION, "PENDING_RETRY"):
            raise HTTPException(status_code=409, detail="This interview has already been evaluated")
        application = await application_repository.find_one("*, candidate:candidates(*, resumes(*)), job:jobs(*)", id=interview["applicationId"])
        await InterviewSessionService._process_video_interview_evaluation_async(
            interview_id, application or {}, interview, raise_errors=True
        )
        return {"message": "The interview evaluation is ready."}
