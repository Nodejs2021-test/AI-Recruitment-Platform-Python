import asyncio
import logging
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query
from app.core.config import settings
from app.models.enums import InterviewStatus, InterviewMode, ApplicationStatus, JobStatus, Roles
from app.repositories.application_repository import application_repository, status_log_repository
from app.repositories.audit_repository import audit_log_repository
from app.repositories.base import Repository
from app.repositories.candidate_repository import candidate_repository
from app.repositories.interview_repository import interview_repository, interview_slot_repository, reminder_log_repository
from app.repositories.user_repository import user_repository
from app.services.audit_service import AuditService
from app.services.interview_session_service import InterviewSessionService
from app.utils.email import EmailService
from app.utils.parsing import load_json, parse_utc

logger = logging.getLogger("interviews_service")

AUDIT_LOG_LIMIT = 500
INTERVIEW_TIME_SLOTS = (
    "09:00 - 10:00", "10:00 - 11:00", "11:00 - 12:00",
    "13:00 - 14:00", "14:00 - 15:00", "15:00 - 16:00", "16:00 - 17:00",
)


def _resolve_slot(date_value: str, time_slot: str, time_zone: str) -> tuple[datetime, datetime]:
    try:
        if time_slot not in INTERVIEW_TIME_SLOTS:
            raise ValueError("Unsupported interview time slot")
        zone = ZoneInfo(time_zone)
        local_date = datetime.strptime(date_value, "%Y-%m-%d").date()
        start_text, end_text = [part.strip() for part in time_slot.split(" - ", 1)]
        start_time = datetime.strptime(start_text, "%H:%M").time()
        end_time = datetime.strptime(end_text, "%H:%M").time()
    except (ValueError, ZoneInfoNotFoundError) as exc:
        raise HTTPException(status_code=400, detail="Invalid date, time slot, or timezone") from exc

    start_local = datetime.combine(local_date, start_time, tzinfo=zone)
    end_local = datetime.combine(local_date, end_time, tzinfo=zone)
    if end_local <= start_local:
        raise HTTPException(status_code=400, detail="Interview end time must be after its start time")

    start_utc = start_local.astimezone(timezone.utc)
    end_utc = end_local.astimezone(timezone.utc)
    if start_utc <= datetime.now(timezone.utc):
        raise HTTPException(status_code=400, detail="Past interview dates and time slots are not allowed")
    return start_utc, end_utc


def _without_internal_data(interview: dict) -> dict:
    """Separate the AI evaluation and session transcript from the text HR may edit and send."""
    report = load_json(interview.get("additionalInstructions"))
    session = load_json(interview.get("venue"))
    cleaned = dict(interview)
    if report:
        cleaned["additionalInstructions"] = None
        cleaned["evaluationReport"] = report
    if session:
        cleaned["venue"] = None
        cleaned["sessionTranscript"] = session
    return cleaned


class InterviewService:
    @staticmethod
    async def submit_candidate_slots(slots: List[Any], user_id: int, ip: Optional[str] = None) -> List[dict]:
        candidate = await candidate_repository.get_or_create(user_id)
        if not candidate:
            raise HTTPException(status_code=500, detail="Candidate not found")

        candidate_id = candidate["id"]
        slots_to_insert = []
        for s in slots:
            date_val = getattr(s, "date", None) or (s.get("date") if isinstance(s, dict) else "")
            time_val = getattr(s, "timeSlot", None) or (s.get("timeSlot") if isinstance(s, dict) else "")
            time_zone = getattr(s, "timeZone", None) or (s.get("timeZone") if isinstance(s, dict) else "UTC")
            if date_val and time_val:
                start_at, end_at = _resolve_slot(date_val, time_val, time_zone)
                slots_to_insert.append({
                    "candidateId": candidate_id,
                    "date": date_val,
                    "timeSlot": time_val,
                    "timeZone": time_zone,
                    "startAt": start_at.isoformat(),
                    "endAt": end_at.isoformat(),
                    "status": "AVAILABLE"
                })

        if not slots_to_insert:
            raise HTTPException(status_code=400, detail="At least one valid future availability slot is required")

        await interview_slot_repository.delete(candidateId=candidate_id, status="AVAILABLE")
        created_slots = []
        if slots_to_insert:
            ins = await interview_slot_repository.insert(slots_to_insert)
            created_slots = ins or []

        AuditService.log(user_id, "SUBMIT_AVAILABILITY_SLOTS", ip, f"Candidate submitted {len(created_slots)} available slots")
        return created_slots

    @staticmethod
    async def get_candidate_slots(user_id: int) -> List[dict]:
        candidate = await candidate_repository.find_one("id", userId=user_id)
        if not candidate:
            return []
        res = await run_query(interview_slot_repository.table().select("*").eq("candidateId", candidate["id"]))
        return res.data or []

    @staticmethod
    async def get_applicant_slots(candidate_id: int) -> List[dict]:
        res = await run_query(interview_slot_repository.table().select("*").eq("candidateId", candidate_id).in_(
            "status", ["AVAILABLE", "PENDING_APPROVAL", "ALTERNATIVE_TIME_REQUIRED"]
        ))
        now = datetime.now(timezone.utc)
        active_slots = []
        for slot in res.data or []:
            try:
                start_at = parse_utc(slot["startAt"]) if slot.get("startAt") else _resolve_slot(
                    slot["date"], slot["timeSlot"], slot.get("timeZone", "UTC")
                )[0]
            except (KeyError, HTTPException, ValueError):
                continue
            if start_at > now:
                active_slots.append(slot)
        return active_slots

    @staticmethod
    async def schedule_interview(
        application_id: int,
        slot_id: int,
        interviewer_name: str,
        interviewer_email: str,
        meeting_link: str,
        hr_user_id: int,
        hr_user_email: str,
        ip: Optional[str] = None
    ) -> dict:
        slot = await interview_slot_repository.find_one(id=slot_id)
        if not slot:
            raise HTTPException(status_code=404, detail="Interview slot not found")
        if slot.get("status") != "AVAILABLE":
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        application = await application_repository.find_one("*, candidate:candidates(user:users(id, fullName, email, phoneNumber)), job:jobs(*)", id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        application_candidate_id = application.get("candidateId")
        if application_candidate_id is None or slot.get("candidateId") != application_candidate_id:
            raise HTTPException(status_code=400, detail="Selected availability does not belong to this candidate")

        interviewer_res = await run_query(user_repository.table().select("id, email, fullName, roles(name)").ilike(
            "email", interviewer_email.strip()
        ).maybe_single())
        interviewer = interviewer_res.data if interviewer_res else None
        interviewer_role = (interviewer or {}).get("roles", {})
        interviewer_role = interviewer_role.get("name") if isinstance(interviewer_role, dict) else None
        if not interviewer or interviewer_role not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=400, detail="Interviewer must have an active HR or administrator account")

        time_zone = slot.get("timeZone", "UTC")
        start_at, end_at = _resolve_slot(slot["date"], slot["timeSlot"], time_zone)
        interview_payload = {
            "applicationId": application_id,
            "candidateSlotId": slot_id,
            "date": slot["date"],
            "timeSlot": slot["timeSlot"],
            "timeZone": time_zone,
            "startAt": start_at.isoformat(),
            "endAt": end_at.isoformat(),
            "interviewerName": interviewer.get("fullName") or interviewer_name.strip(),
            "interviewerEmail": interviewer["email"].lower(),
            "requestedById": hr_user_id,
            "requestedByEmail": hr_user_email,
            "meetingLink": meeting_link,
        }
        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        job_title = application.get("job", {}).get("title", "Position") if isinstance(application.get("job"), dict) else "Position"

        availability = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interviewer["email"].lower()
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
            ],
        ).limit(1))
        proposed_availability = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interviewer["email"].lower()
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).limit(1))
        if availability.data or proposed_availability.data:
            return await asyncio.to_thread(
                InterviewService._create_unavailable_request,
                interview_payload, slot_id, interviewer, interviewer_name,
                cand_name, job_title, time_zone, meeting_link, hr_user_id, ip,
            )

        # Legacy scheduled interviews predate normalized interviewer email/time fields.
        legacy_busy = await run_query(interview_repository.table().select("id").eq(
            "interviewerName", interviewer.get("fullName") or interviewer_name.strip()
        ).eq("date", slot["date"]).eq("timeSlot", slot["timeSlot"]).eq(
            "status", InterviewStatus.SCHEDULED
        ).limit(1))
        if legacy_busy.data:
            return await asyncio.to_thread(
                InterviewService._create_unavailable_request,
                interview_payload, slot_id, interviewer, interviewer_name,
                cand_name, job_title, time_zone, meeting_link, hr_user_id, ip,
            )

        reserved = await interview_slot_repository.update({
            "status": InterviewStatus.PENDING_APPROVAL
        }, id=slot_id, status="AVAILABLE")
        if not reserved:
            raise HTTPException(status_code=409, detail="Candidate availability was just reserved by another request")

        interview_payload["status"] = InterviewStatus.PENDING_APPROVAL
        try:
            int_res = await interview_repository.insert(interview_payload)
            interview = int_res[0] if int_res else None
            if not interview:
                raise HTTPException(status_code=500, detail="Interview request could not be created")
        except Exception as exc:
            await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status=InterviewStatus.PENDING_APPROVAL)
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            if isinstance(exc, HTTPException):
                raise
            logger.exception("Could not create interview approval request")
            raise HTTPException(status_code=500, detail="Interview request could not be created") from exc

        InterviewService._notify_interviewer_request(
            interviewer=interviewer,
            interviewer_name=interviewer_name,
            candidate_name=cand_name,
            job_title=job_title,
            date=slot["date"],
            time_slot=slot["timeSlot"],
            time_zone=time_zone,
            meeting_link=meeting_link,
        )

        AuditService.log(hr_user_id, "REQUEST_INTERVIEW_APPROVAL", ip, f"Created interview request ID: {interview['id']}")

        return interview

    @staticmethod
    def _create_unavailable_request(
        interview_payload: dict,
        slot_id: int,
        interviewer: dict,
        interviewer_name: str,
        candidate_name: str,
        job_title: str,
        time_zone: str,
        meeting_link: str,
        requested_by_id: int,
        ip: Optional[str],
    ) -> dict:
        reserved = interview_slot_repository.table().update({
            "status": "ALTERNATIVE_TIME_REQUIRED"
        }).eq("id", slot_id).eq("status", "AVAILABLE").execute()
        if not reserved.data:
            raise HTTPException(status_code=409, detail="Candidate availability was just reserved by another request")

        interview_payload["status"] = InterviewStatus.UNAVAILABLE
        interview_payload["availabilityNote"] = "Interviewer already has an interview at this time"
        try:
            result = interview_repository.table().insert(interview_payload).execute()
            interview = result.data[0] if result.data else None
            if not interview:
                raise HTTPException(status_code=500, detail="Interview request could not be created")
        except Exception as exc:
            interview_slot_repository.table().update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", "ALTERNATIVE_TIME_REQUIRED").execute()
            if isinstance(exc, HTTPException):
                raise
            logger.exception("Could not create unavailable interview request")
            raise HTTPException(status_code=500, detail="Interview request could not be created") from exc

        AuditService.log(
            requested_by_id, "REQUEST_UNAVAILABLE_INTERVIEW", ip,
            f"Created unavailable interview request ID: {interview['id']}",
        )
        InterviewService._notify_interviewer_request(
            interviewer=interviewer,
            interviewer_name=interviewer_name,
            candidate_name=candidate_name,
            job_title=job_title,
            date=interview_payload["date"],
            time_slot=interview_payload["timeSlot"],
            time_zone=time_zone,
            meeting_link=meeting_link,
            availability_note="This time conflicts with an existing interview. Please suggest an alternative time.",
        )
        return interview

    @staticmethod
    def _notify_interviewer_request(
        interviewer: dict,
        interviewer_name: str,
        candidate_name: str,
        job_title: str,
        date: str,
        time_slot: str,
        time_zone: str,
        meeting_link: str,
        availability_note: Optional[str] = None,
    ) -> None:
        run_in_background(EmailService.send_interview_approval_request_email, interviewer_email=interviewer["email"],
            interviewer_name=interviewer.get("fullName") or interviewer_name,
            candidate_name=candidate_name,
            job_title=job_title,
            date=date,
            time_slot=time_slot,
            time_zone=time_zone,
            meeting_link=meeting_link,
            frontend_url=settings.FRONTEND_URL,
            availability_note=availability_note or "",
        )

    @staticmethod
    def _get_interview_for_interviewer(interview_id: int, user: dict) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can manage interviewer requests")
        result = interview_repository.table().select("*").eq("id", interview_id).maybe_single().execute()
        interview = result.data if result else None
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if (interview.get("interviewerEmail") or "").lower() != (user.get("email") or "").lower():
            raise HTTPException(status_code=403, detail="Only the assigned interviewer can respond to this request")
        return interview

    @staticmethod
    async def respond_to_interview_request(
        interview_id: int,
        decision: str,
        notes: Optional[str],
        user: dict,
        ip: Optional[str] = None,
    ) -> dict:
        interview = await asyncio.to_thread(InterviewService._get_interview_for_interviewer, interview_id, user)
        if interview.get("status") != InterviewStatus.PENDING_APPROVAL:
            raise HTTPException(status_code=409, detail="This interview request is no longer awaiting approval")

        next_status = InterviewStatus.ACCEPTED if decision == "ACCEPT" else InterviewStatus.REJECTED
        if decision == "ACCEPT":
            if interview.get("startAt") and parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
                slot_id = interview.get("candidateSlotId")
                if slot_id:
                    await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status=InterviewStatus.PENDING_APPROVAL)
                await interview_repository.update({
                    "status": InterviewStatus.UNAVAILABLE,
                    "availabilityNote": "The requested time passed before the interviewer approved it.",
                }, id=interview_id, status=InterviewStatus.PENDING_APPROVAL)
                raise HTTPException(status_code=409, detail="This interview time has passed; ask the recruiter for a new request")
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                slot_update = await interview_slot_repository.update({"status": "BOOKED"}, id=slot_id, status=InterviewStatus.PENDING_APPROVAL)
                if not slot_update:
                    raise HTTPException(status_code=409, detail="Candidate availability is no longer reserved")
        else:
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status=InterviewStatus.PENDING_APPROVAL)

        updated = await interview_repository.update({
            "status": next_status,
            "approvalNotes": notes,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }, id=interview_id, status=InterviewStatus.PENDING_APPROVAL)
        if not updated:
            raise HTTPException(status_code=409, detail="Interview request was updated by another user")

        AuditService.log(user["id"], f"INTERVIEW_{decision}", ip, f"Responded to interview request ID: {interview_id}")
        run_in_background(
            InterviewService._notify_requester_interview_update, interview, next_status, notes or ""
        )
        return updated[0]

    @staticmethod
    async def suggest_alternative_slot(
        interview_id: int,
        date: str,
        time_slot: str,
        time_zone: str,
        notes: Optional[str],
        user: dict,
        ip: Optional[str] = None,
    ) -> dict:
        interview = await asyncio.to_thread(InterviewService._get_interview_for_interviewer, interview_id, user)
        if interview.get("status") not in (
            InterviewStatus.PENDING_APPROVAL, InterviewStatus.UNAVAILABLE, InterviewStatus.REJECTED
        ):
            raise HTTPException(status_code=409, detail="An alternative cannot be suggested for this interview status")
        start_at, end_at = _resolve_slot(date, time_slot, time_zone)

        app_res = await application_repository.find_one("candidateId", id=interview["applicationId"])
        candidate_id = (app_res or {}).get("candidateId")
        slot_res = await run_query(interview_slot_repository.table().select("*").eq(
            "candidateId", candidate_id
        ).eq("date", date        ).eq("timeSlot", time_slot).eq(
            "status", "AVAILABLE"
        ).limit(1))
        candidate_slot = next(
            (s for s in (slot_res.data or []) if s.get("id") != interview.get("candidateSlotId")),
            None,
        )
        if not candidate_slot:
            raise HTTPException(
                status_code=400,
                detail="The candidate has not submitted this alternative as an available time slot",
            )

        conflicts = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
            ],
        ).neq("id", interview_id).limit(1))
        if conflicts.data:
            raise HTTPException(status_code=409, detail="Interviewer is unavailable at the suggested time")
        proposed_conflicts = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1))
        if proposed_conflicts.data:
            raise HTTPException(status_code=409, detail="Interviewer already has an alternative request at the suggested time")

        try:
            updated = await interview_repository.update({
                "status": InterviewStatus.ALTERNATIVE_TIME_SUGGESTED,
                "date": date,
                "timeSlot": time_slot,
                "timeZone": time_zone,
                "startAt": start_at.isoformat(),
                "endAt": end_at.isoformat(),
                "proposedCandidateSlotId": candidate_slot["id"],
                "proposedDate": date,
                "proposedTimeSlot": time_slot,
                "proposedTimeZone": time_zone,
                "proposedStartAt": start_at.isoformat(),
                "proposedEndAt": end_at.isoformat(),
                "alternativeNotes": notes,
                "respondedById": user["id"],
                "respondedAt": datetime.now(timezone.utc).isoformat(),
            }, id=interview_id, status=interview["status"])
        except Exception as exc:
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated:
            raise HTTPException(status_code=409, detail="Interview request changed before the alternative was saved")
        AuditService.log(user["id"], "SUGGEST_INTERVIEW_ALTERNATIVE", ip, f"Suggested alternative for interview ID: {interview_id}")
        run_in_background(
            InterviewService._notify_requester_interview_update,
            interview,
            InterviewStatus.ALTERNATIVE_TIME_SUGGESTED,
            f"{date}, {time_slot} ({time_zone})" + (f". {notes}" if notes else ""),
        )
        return updated[0]

    @staticmethod
    def _notify_requester_interview_update(interview: dict, status: str, notes: str) -> None:
        recipient = interview.get("requestedByEmail")
        if not recipient:
            return
        try:
            app_res = application_repository.table().select(
                "candidate:candidates(user:users(fullName))"
            ).eq("id", interview["applicationId"]).maybe_single().execute()
            application = (app_res.data if app_res else None) or {}
            candidate = application.get("candidate") or {}
            candidate_user = candidate.get("user") or {}
            run_in_background(EmailService.send_interview_request_update_email, recipient_email=recipient,
                candidate_name=candidate_user.get("fullName") or "the candidate",
                status=status,
                notes=notes,
                frontend_url=settings.FRONTEND_URL,
            )
        except Exception:
            logger.exception("Interview request status changed, but recruiter notification failed")

    @staticmethod
    async def accept_alternative_slot(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can accept an alternative")
        interview = await interview_repository.find_one(id=interview_id)
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("status") != InterviewStatus.ALTERNATIVE_TIME_SUGGESTED:
            raise HTTPException(status_code=409, detail="No interviewer alternative is awaiting review")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the recruiter who requested this interview can accept the alternative")

        start_at = parse_utc(interview["proposedStartAt"])
        if start_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="The suggested time has passed")

        start_conflict = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.RESCHEDULED, InterviewStatus.CONFIRMED,
                InterviewStatus.SCHEDULED,
            ],
        ).neq("id", interview_id).limit(1))
        proposed_conflict = await run_query(interview_repository.table().select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1))
        if start_conflict.data or proposed_conflict.data:
            raise HTTPException(status_code=409, detail="Interviewer is no longer available at the suggested time")

        slot_id = interview.get("proposedCandidateSlotId")
        slot_update = await interview_slot_repository.update({"status": "BOOKED"}, id=slot_id, status="AVAILABLE")
        if not slot_update:
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        try:
            updated = await interview_repository.update({
                "candidateSlotId": slot_id,
                "date": interview["proposedDate"],
                "timeSlot": interview["proposedTimeSlot"],
                "timeZone": interview["proposedTimeZone"],
                "startAt": interview["proposedStartAt"],
                "endAt": interview["proposedEndAt"],
                "status": InterviewStatus.RESCHEDULED,
                "confirmedAt": datetime.now(timezone.utc).isoformat(),
            }, id=interview_id, status=InterviewStatus.ALTERNATIVE_TIME_SUGGESTED)
        except Exception as exc:
            await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status="BOOKED")
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated:
            await interview_slot_repository.update({"status": "AVAILABLE"}, id=slot_id, status="BOOKED")
            raise HTTPException(status_code=409, detail="Alternative request changed while being accepted")

        old_slot_id = interview.get("candidateSlotId")
        if old_slot_id and old_slot_id != slot_id:
            await run_query(interview_slot_repository.table().update({"status": "AVAILABLE"}).eq(
                "id", old_slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"]))

        await InterviewService._mark_interview_scheduled(
            interview["applicationId"], user["id"],
            f"Interviewer suggested and recruiter accepted alternative for interview ID {interview_id}.",
        )
        AuditService.log(user["id"], "ACCEPT_INTERVIEW_ALTERNATIVE", ip, f"Accepted alternative for interview ID: {interview_id}")
        run_in_background(InterviewService._notify_candidate_interview_confirmed, updated[0])
        return updated[0]

    @staticmethod
    async def _mark_interview_scheduled(application_id: int, user_id: int, notes: str) -> None:
        app_res = await application_repository.find_one("status", id=application_id)
        previous_status = (app_res or {}).get("status", ApplicationStatus.SHORTLISTED)
        await application_repository.update({
            "status": ApplicationStatus.INTERVIEW_SCHEDULED
        }, id=application_id)
        await status_log_repository.add(
            application_id, previous_status, ApplicationStatus.INTERVIEW_SCHEDULED, user_id,
            notes,
        )

    @staticmethod
    async def confirm_accepted_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can confirm interviews")
        interview = await interview_repository.find_one(id=interview_id)
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("status") != InterviewStatus.ACCEPTED:
            raise HTTPException(status_code=409, detail="Only an accepted interview can be confirmed")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the requesting recruiter can confirm this interview")
        if interview.get("startAt") and parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
            raise HTTPException(status_code=409, detail="This interview time has started or passed and cannot be confirmed")

        updated = await interview_repository.update({
            "status": InterviewStatus.CONFIRMED,
            "confirmedAt": datetime.now(timezone.utc).isoformat(),
        }, id=interview_id, status=InterviewStatus.ACCEPTED)
        if not updated:
            raise HTTPException(status_code=409, detail="Interview status changed before confirmation")

        await InterviewService._mark_interview_scheduled(
            interview["applicationId"], user["id"],
            f"Interviewer approved and recruiter confirmed interview ID {interview_id}.",
        )
        AuditService.log(user["id"], "CONFIRM_INTERVIEW", ip, f"Confirmed interview ID: {interview_id}")
        run_in_background(InterviewService._notify_candidate_interview_confirmed, updated[0])
        return updated[0]

    @staticmethod
    async def cancel_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can cancel interviews")
        interview = await interview_repository.find_one(id=interview_id)
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the requesting recruiter can cancel this interview")
        cancellable_statuses = [
            InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
            InterviewStatus.UNAVAILABLE, InterviewStatus.REJECTED,
            InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
            InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
        ]
        if interview.get("status") not in cancellable_statuses:
            raise HTTPException(status_code=409, detail="This interview can no longer be cancelled")
        updated = await run_query(interview_repository.table().update({
            "status": InterviewStatus.CANCELLED,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).in_("status", cancellable_statuses))
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview status changed before cancellation")

        slot_id = interview.get("candidateSlotId")
        if slot_id:
            await run_query(interview_slot_repository.table().update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED", "BOOKED"]))

        app_res = await application_repository.find_one("status, candidate:candidates(user:users(fullName, email)), job:jobs(title)", id=interview["applicationId"])
        application = app_res or {}
        candidate = application.get("candidate") or {}
        candidate_user = candidate.get("user") or {}
        job = application.get("job") or {}
        if candidate_user.get("email"):
            run_in_background(EmailService.send_interview_cancellation_email, candidate_user["email"],
                candidate_user.get("fullName", "Candidate"),
                job.get("title", "Position"),
                interview["date"],
                interview["timeSlot"],
            )
        interviewer_email = interview.get("interviewerEmail")
        if interviewer_email and interviewer_email.lower() != (candidate_user.get("email") or "").lower():
            run_in_background(EmailService.send_interview_cancellation_email, interviewer_email,
                candidate_user.get("fullName", "Candidate"),
                job.get("title", "Position"),
                interview["date"],
                interview["timeSlot"],
            )

        if application.get("status") == ApplicationStatus.INTERVIEW_SCHEDULED:
            remaining = await run_query(interview_repository.table().select("id").eq(
                "applicationId", interview["applicationId"]
            ).neq("id", interview_id).in_(
                "status", [
                    InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                    InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                    InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
                ]
            ).limit(1))
            if not remaining.data:
                await application_repository.update({
                    "status": ApplicationStatus.SHORTLISTED
                }, id=interview["applicationId"])
                await status_log_repository.add(
                    interview["applicationId"], ApplicationStatus.INTERVIEW_SCHEDULED, ApplicationStatus.SHORTLISTED, user["id"],
                    f"Interview ID {interview_id} was cancelled; application returned to Shortlisted.",
                )
        AuditService.log(user["id"], "CANCEL_INTERVIEW", ip, f"Cancelled interview ID: {interview_id}")
        return updated.data[0]

    @staticmethod
    def _notify_candidate_interview_confirmed(interview: dict) -> None:
        app_res = application_repository.table().select(
            "candidate:candidates(user:users(id, fullName, email, phoneNumber)), job:jobs(*)"
        ).eq("id", interview["applicationId"]).maybe_single().execute()
        application = (app_res.data if app_res else None) or {}
        candidate_user = (application.get("candidate") or {}).get("user") or {}
        if candidate_user.get("email"):
            run_in_background(EmailService.send_interview_scheduled_email, candidate_user.get("fullName", "Candidate"),
                candidate_user["email"],
                (application.get("job") or {}).get("title", "Position"),
                interview["date"],
                interview["timeSlot"],
                interview["interviewerName"],
                interview["meetingLink"],
                interview.get("timeZone", ""),
            )

    @staticmethod
    async def get_audit_logs() -> List[dict]:
        res = await run_query(audit_log_repository.table().select("*, user:users(email, fullName)").order("timestamp", desc=True).limit(AUDIT_LOG_LIMIT))
        return res.data or []

    @staticmethod
    async def get_dashboard_metrics() -> dict:
        def count(table: str):
            return Repository(table).table().select("id", count="exact").limit(1)

        jobs, open_jobs, candidates, interviews, applications = await asyncio.gather(
            run_query(count("jobs")),
            run_query(count("jobs").eq("status", JobStatus.OPEN)),
            run_query(count("candidates")),
            run_query(count("interviews").in_("status", [
                InterviewStatus.SCHEDULED, InterviewStatus.ACCEPTED,
                InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            ])),
            fetch_all(lambda: application_repository.table().select("id, status").order("id")),
        )
        status_counts = Counter(application.get("status") or "UNKNOWN" for application in applications)

        status_distribution = [{"status": k, "count": v} for k, v in status_counts.items()]

        return {
            "metrics": {
                "totalJobs": jobs.count or 0,
                "activeJobs": open_jobs.count or 0,
                "totalCandidates": candidates.count or 0,
                "newApplications": status_counts[ApplicationStatus.APPLIED],
                "shortlisted": status_counts[ApplicationStatus.SHORTLISTED],
                "rejected": status_counts[ApplicationStatus.REJECTED],
                "scheduledInterviews": interviews.count or 0
            },
            "statusDistribution": status_distribution
        }

    @staticmethod
    async def get_scheduled_interviews() -> List[dict]:
        await InterviewSessionService.auto_update_past_interviews()
        res = await run_query(interview_repository.table().select("""
            *,
            application:applications(
              status,
              candidate:candidates(
                id,
                user:users(id, fullName, email, phoneNumber)
              ),
              job:jobs(*)
            )
        """).order("date"))
        return [_without_internal_data(interview) for interview in res.data or []]

    @staticmethod
    async def send_interview_reminder(
        interview_id: int,
        date: Optional[str],
        time_slot: Optional[str],
        interview_round: Optional[str],
        interview_mode: Optional[str],
        meeting_link: Optional[str],
        venue: Optional[str],
        additional_instructions: Optional[str],
        custom_message: Optional[str],
        hr_user_id: int,
        ip: Optional[str] = None
    ) -> dict:
        interview = await interview_repository.find_one("""
            *,
            application:applications(
              candidate:candidates(
                user:users(id, fullName, email, phoneNumber)
              ),
              job:jobs(*)
            )
        """, id=interview_id)
        if not interview:
            raise HTTPException(status_code=404, detail="Interview not found")
        if (
            (date and date != interview.get("date"))
            or (time_slot and time_slot != interview.get("timeSlot"))
        ):
            raise HTTPException(
                status_code=400,
                detail="Use the interviewer approval workflow to change an interview date or time",
            )

        update_data = {"updatedAt": datetime.now(timezone.utc).isoformat()}
        if interview_round: update_data["interviewRound"] = interview_round
        if interview_mode: update_data["interviewMode"] = interview_mode
        if interview_mode == InterviewMode.ONLINE and meeting_link is not None:
            update_data["meetingLink"] = meeting_link
        if interview_mode == InterviewMode.OFFLINE and venue is not None:
            update_data["meetingLink"] = venue
            update_data["venue"] = venue
        elif venue is not None:
            update_data["venue"] = venue
        # After the interview these columns hold the AI evaluation and the transcript. Never overwrite or email them.
        has_report = bool(load_json(interview.get("additionalInstructions")))
        has_session = bool(load_json(interview.get("venue")))
        saved_instructions = "" if has_report else (interview.get("additionalInstructions") or "")
        saved_venue = "" if has_session else (interview.get("venue") or "")
        if has_session:
            update_data.pop("venue", None)
        if additional_instructions is not None and not has_report:
            update_data["additionalInstructions"] = additional_instructions

        await interview_repository.update(update_data, id=interview_id)

        cand_user = interview.get("application", {}).get("candidate", {}).get("user", {})
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = interview.get("application", {}).get("job", {}).get("title", "Position")

        final_date = date or interview.get("date", "")
        final_time = time_slot or interview.get("timeSlot", "")
        final_mode = interview_mode or interview.get("interviewMode", InterviewMode.ONLINE)
        final_loc = (final_mode == InterviewMode.ONLINE and (meeting_link or interview.get("meetingLink"))) or (venue or saved_venue) or ""

        # Sent before responding: HR needs to know whether this email really went out.
        sent = await asyncio.to_thread(
            EmailService.send_interview_reminder_email,
            candidate_name=cand_name,
            recipient_email=cand_email,
            job_title=job_title,
            date=final_date,
            time_slot=final_time,
            interview_mode=final_mode,
            meeting_link_or_venue=final_loc,
            additional_instructions=additional_instructions or saved_instructions,
            custom_message=custom_message or "",
            time_zone=interview.get("timeZone", "UTC"),
        )
        status_str = "SENT" if sent else "FAILED"

        log_res = await reminder_log_repository.insert({
            "interviewId": interview_id,
            "message": custom_message or f"Reminder for {job_title} interview.",
            "sentBy": hr_user_id,
            "status": status_str
        })

        AuditService.log(hr_user_id, "SEND_INTERVIEW_REMINDER", ip, f"Reminder for interview ID {interview_id}: {status_str}")
        return log_res[0] if log_res else {}

    @staticmethod
    async def get_reminder_logs(interview_id: int) -> List[dict]:
        res = await run_query(reminder_log_repository.table().select("*, sender:users(fullName)").eq("interviewId", interview_id).order("sentAt", desc=True))
        return res.data or []

    @staticmethod
    async def submit_final_decision(application_id: int, status: str, hr_user_id: int, ip: Optional[str] = None) -> dict:
        if status not in (ApplicationStatus.SELECTED, ApplicationStatus.REJECTED):
            raise HTTPException(status_code=400, detail="Invalid decision status. Must be SELECTED or REJECTED.")

        application = await application_repository.find_one("*, candidate:candidates(user:users(id, fullName, email, phoneNumber)), job:jobs(*)", id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        await application_repository.update({"status": status}, id=application_id)

        await status_log_repository.add(
            application_id, prev_status, status, hr_user_id,
            f"Final HR Decision: Candidate has been {status.lower()}.",
        )

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position")

        if cand_email:
            if status == ApplicationStatus.SELECTED:
                run_in_background(EmailService.send_selection_email, cand_name, cand_email, job_title)
            else:
                run_in_background(EmailService.send_rejection_email, cand_name, cand_email, job_title)

        AuditService.log(hr_user_id, "FINAL_DECISION", ip, f"Updated decision status to {status} for application ID: {application_id}")
        return {"message": f"Candidate {status.lower()} successfully."}
