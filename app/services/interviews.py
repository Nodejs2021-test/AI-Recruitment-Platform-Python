import asyncio
import json
import logging
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query, spawn
from app.core.config import settings
from app.core.constants import InterviewStatus, InterviewMode, ApplicationStatus, JobStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.ai.errors import AIServiceError

logger = logging.getLogger("interviews_service")

# A candidate who is still talking when the slot ends may finish; after this the session is closed.
SESSION_GRACE = timedelta(minutes=30)
STATUS_REFRESH_SECONDS = 60
FAILED_EVALUATION = "FAILED"
AUDIT_LOG_LIMIT = 500
_next_status_refresh = 0.0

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


def _parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _load_json(value: Any) -> dict:
    """The venue and additionalInstructions columns hold either plain text or a JSON object."""
    try:
        parsed = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _without_internal_data(interview: dict) -> dict:
    """Separate the AI evaluation and session transcript from the text HR may edit and send."""
    report = _load_json(interview.get("additionalInstructions"))
    session = _load_json(interview.get("venue"))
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
        cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            c_ins = await run_query(supabase_admin.table("candidates").insert({"userId": user_id}))
            candidate = c_ins.data[0] if c_ins.data else None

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

        await run_query(supabase_admin.table("interview_slots").delete().eq("candidateId", candidate_id).eq("status", "AVAILABLE"))
        created_slots = []
        if slots_to_insert:
            ins = await run_query(supabase_admin.table("interview_slots").insert(slots_to_insert))
            created_slots = ins.data or []

        AuditService.log(user_id, "SUBMIT_AVAILABILITY_SLOTS", ip, f"Candidate submitted {len(created_slots)} available slots")
        return created_slots

    @staticmethod
    async def get_candidate_slots(user_id: int) -> List[dict]:
        cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []
        res = await run_query(supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate["id"]))
        return res.data or []

    @staticmethod
    async def get_applicant_slots(candidate_id: int) -> List[dict]:
        res = await run_query(supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate_id).in_(
            "status", ["AVAILABLE", "PENDING_APPROVAL", "ALTERNATIVE_TIME_REQUIRED"]
        ))
        now = datetime.now(timezone.utc)
        active_slots = []
        for slot in res.data or []:
            try:
                start_at = _parse_utc(slot["startAt"]) if slot.get("startAt") else _resolve_slot(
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
        slot_res = await run_query(supabase_admin.table("interview_slots").select("*").eq("id", slot_id).maybe_single())
        slot = slot_res.data
        if not slot:
            raise HTTPException(status_code=404, detail="Interview slot not found")
        if slot.get("status") != "AVAILABLE":
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        app_res = await run_query(supabase_admin.table("applications").select("*, candidate:candidates(user:users(id, fullName, email, phoneNumber)), job:jobs(*)").eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        application_candidate_id = application.get("candidateId")
        if application_candidate_id is None or slot.get("candidateId") != application_candidate_id:
            raise HTTPException(status_code=400, detail="Selected availability does not belong to this candidate")

        interviewer_res = await run_query(supabase_admin.table("users").select("id, email, fullName, roles(name)").ilike(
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

        availability = await run_query(supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interviewer["email"].lower()
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
            ],
        ).limit(1))
        proposed_availability = await run_query(supabase_admin.table("interviews").select("id").eq(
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
        legacy_busy = await run_query(supabase_admin.table("interviews").select("id").eq(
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

        reserved = await run_query(supabase_admin.table("interview_slots").update({
            "status": InterviewStatus.PENDING_APPROVAL
        }).eq("id", slot_id).eq("status", "AVAILABLE"))
        if not reserved.data:
            raise HTTPException(status_code=409, detail="Candidate availability was just reserved by another request")

        interview_payload["status"] = InterviewStatus.PENDING_APPROVAL
        try:
            int_res = await run_query(supabase_admin.table("interviews").insert(interview_payload))
            interview = int_res.data[0] if int_res.data else None
            if not interview:
                raise HTTPException(status_code=500, detail="Interview request could not be created")
        except Exception as exc:
            await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", InterviewStatus.PENDING_APPROVAL))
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
        reserved = supabase_admin.table("interview_slots").update({
            "status": "ALTERNATIVE_TIME_REQUIRED"
        }).eq("id", slot_id).eq("status", "AVAILABLE").execute()
        if not reserved.data:
            raise HTTPException(status_code=409, detail="Candidate availability was just reserved by another request")

        interview_payload["status"] = InterviewStatus.UNAVAILABLE
        interview_payload["availabilityNote"] = "Interviewer already has an interview at this time"
        try:
            result = supabase_admin.table("interviews").insert(interview_payload).execute()
            interview = result.data[0] if result.data else None
            if not interview:
                raise HTTPException(status_code=500, detail="Interview request could not be created")
        except Exception as exc:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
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
        result = supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single().execute()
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
            if interview.get("startAt") and _parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
                slot_id = interview.get("candidateSlotId")
                if slot_id:
                    await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                        "id", slot_id
                    ).eq("status", InterviewStatus.PENDING_APPROVAL))
                await run_query(supabase_admin.table("interviews").update({
                    "status": InterviewStatus.UNAVAILABLE,
                    "availabilityNote": "The requested time passed before the interviewer approved it.",
                }).eq("id", interview_id).eq("status", InterviewStatus.PENDING_APPROVAL))
                raise HTTPException(status_code=409, detail="This interview time has passed; ask the recruiter for a new request")
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                slot_update = await run_query(supabase_admin.table("interview_slots").update({"status": "BOOKED"}).eq(
                    "id", slot_id
                ).eq("status", InterviewStatus.PENDING_APPROVAL))
                if not slot_update.data:
                    raise HTTPException(status_code=409, detail="Candidate availability is no longer reserved")
        else:
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                    "id", slot_id
                ).eq("status", InterviewStatus.PENDING_APPROVAL))

        updated = await run_query(supabase_admin.table("interviews").update({
            "status": next_status,
            "approvalNotes": notes,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).eq("status", InterviewStatus.PENDING_APPROVAL))
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview request was updated by another user")

        AuditService.log(user["id"], f"INTERVIEW_{decision}", ip, f"Responded to interview request ID: {interview_id}")
        run_in_background(
            InterviewService._notify_requester_interview_update, interview, next_status, notes or ""
        )
        return updated.data[0]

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

        app_res = await run_query(supabase_admin.table("applications").select("candidateId").eq(
            "id", interview["applicationId"]
        ).maybe_single())
        candidate_id = (app_res.data or {}).get("candidateId")
        slot_res = await run_query(supabase_admin.table("interview_slots").select("*").eq(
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

        conflicts = await run_query(supabase_admin.table("interviews").select("id").eq(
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
        proposed_conflicts = await run_query(supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1))
        if proposed_conflicts.data:
            raise HTTPException(status_code=409, detail="Interviewer already has an alternative request at the suggested time")

        try:
            updated = await run_query(supabase_admin.table("interviews").update({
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
            }).eq("id", interview_id).eq("status", interview["status"]))
        except Exception as exc:
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview request changed before the alternative was saved")
        AuditService.log(user["id"], "SUGGEST_INTERVIEW_ALTERNATIVE", ip, f"Suggested alternative for interview ID: {interview_id}")
        run_in_background(
            InterviewService._notify_requester_interview_update,
            interview,
            InterviewStatus.ALTERNATIVE_TIME_SUGGESTED,
            f"{date}, {time_slot} ({time_zone})" + (f". {notes}" if notes else ""),
        )
        return updated.data[0]

    @staticmethod
    def _notify_requester_interview_update(interview: dict, status: str, notes: str) -> None:
        recipient = interview.get("requestedByEmail")
        if not recipient:
            return
        try:
            app_res = supabase_admin.table("applications").select(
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
        result = await run_query(supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single())
        interview = result.data if result else None
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("status") != InterviewStatus.ALTERNATIVE_TIME_SUGGESTED:
            raise HTTPException(status_code=409, detail="No interviewer alternative is awaiting review")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the recruiter who requested this interview can accept the alternative")

        start_at = _parse_utc(interview["proposedStartAt"])
        if start_at <= datetime.now(timezone.utc):
            raise HTTPException(status_code=400, detail="The suggested time has passed")

        start_conflict = await run_query(supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.RESCHEDULED, InterviewStatus.CONFIRMED,
                InterviewStatus.SCHEDULED,
            ],
        ).neq("id", interview_id).limit(1))
        proposed_conflict = await run_query(supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1))
        if start_conflict.data or proposed_conflict.data:
            raise HTTPException(status_code=409, detail="Interviewer is no longer available at the suggested time")

        slot_id = interview.get("proposedCandidateSlotId")
        slot_update = await run_query(supabase_admin.table("interview_slots").update({"status": "BOOKED"}).eq(
            "id", slot_id
        ).eq("status", "AVAILABLE"))
        if not slot_update.data:
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        try:
            updated = await run_query(supabase_admin.table("interviews").update({
                "candidateSlotId": slot_id,
                "date": interview["proposedDate"],
                "timeSlot": interview["proposedTimeSlot"],
                "timeZone": interview["proposedTimeZone"],
                "startAt": interview["proposedStartAt"],
                "endAt": interview["proposedEndAt"],
                "status": InterviewStatus.RESCHEDULED,
                "confirmedAt": datetime.now(timezone.utc).isoformat(),
            }).eq("id", interview_id).eq("status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED))
        except Exception as exc:
            await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", "BOOKED"))
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated.data:
            await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", "BOOKED"))
            raise HTTPException(status_code=409, detail="Alternative request changed while being accepted")

        old_slot_id = interview.get("candidateSlotId")
        if old_slot_id and old_slot_id != slot_id:
            await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", old_slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"]))

        await InterviewService._mark_interview_scheduled(
            interview["applicationId"], user["id"],
            f"Interviewer suggested and recruiter accepted alternative for interview ID {interview_id}.",
        )
        AuditService.log(user["id"], "ACCEPT_INTERVIEW_ALTERNATIVE", ip, f"Accepted alternative for interview ID: {interview_id}")
        run_in_background(InterviewService._notify_candidate_interview_confirmed, updated.data[0])
        return updated.data[0]

    @staticmethod
    async def _mark_interview_scheduled(application_id: int, user_id: int, notes: str) -> None:
        app_res = await run_query(
            supabase_admin.table("applications").select("status").eq("id", application_id).maybe_single()
        )
        previous_status = (app_res.data or {}).get("status", ApplicationStatus.SHORTLISTED)
        await run_query(supabase_admin.table("applications").update({
            "status": ApplicationStatus.INTERVIEW_SCHEDULED
        }).eq("id", application_id))
        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": previous_status,
            "newStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
            "changedById": user_id,
            "notes": notes,
        }))

    @staticmethod
    async def confirm_accepted_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can confirm interviews")
        result = await run_query(supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single())
        interview = result.data if result else None
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("status") != InterviewStatus.ACCEPTED:
            raise HTTPException(status_code=409, detail="Only an accepted interview can be confirmed")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the requesting recruiter can confirm this interview")
        if interview.get("startAt") and _parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
            raise HTTPException(status_code=409, detail="This interview time has started or passed and cannot be confirmed")

        updated = await run_query(supabase_admin.table("interviews").update({
            "status": InterviewStatus.CONFIRMED,
            "confirmedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).eq("status", InterviewStatus.ACCEPTED))
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview status changed before confirmation")

        await InterviewService._mark_interview_scheduled(
            interview["applicationId"], user["id"],
            f"Interviewer approved and recruiter confirmed interview ID {interview_id}.",
        )
        AuditService.log(user["id"], "CONFIRM_INTERVIEW", ip, f"Confirmed interview ID: {interview_id}")
        run_in_background(InterviewService._notify_candidate_interview_confirmed, updated.data[0])
        return updated.data[0]

    @staticmethod
    async def cancel_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can cancel interviews")
        result = await run_query(supabase_admin.table("interviews").select("*").eq(
            "id", interview_id
        ).maybe_single())
        interview = result.data if result else None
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
        updated = await run_query(supabase_admin.table("interviews").update({
            "status": InterviewStatus.CANCELLED,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).in_("status", cancellable_statuses))
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview status changed before cancellation")

        slot_id = interview.get("candidateSlotId")
        if slot_id:
            await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED", "BOOKED"]))

        app_res = await run_query(supabase_admin.table("applications").select(
            "status, candidate:candidates(user:users(fullName, email)), job:jobs(title)"
        ).eq("id", interview["applicationId"]).maybe_single())
        application = app_res.data or {}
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
            remaining = await run_query(supabase_admin.table("interviews").select("id").eq(
                "applicationId", interview["applicationId"]
            ).neq("id", interview_id).in_(
                "status", [
                    InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                    InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                    InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
                ]
            ).limit(1))
            if not remaining.data:
                await run_query(supabase_admin.table("applications").update({
                    "status": ApplicationStatus.SHORTLISTED
                }).eq("id", interview["applicationId"]))
                await run_query(supabase_admin.table("candidate_status_logs").insert({
                    "applicationId": interview["applicationId"],
                    "previousStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
                    "newStatus": ApplicationStatus.SHORTLISTED,
                    "changedById": user["id"],
                    "notes": f"Interview ID {interview_id} was cancelled; application returned to Shortlisted.",
                }))
        AuditService.log(user["id"], "CANCEL_INTERVIEW", ip, f"Cancelled interview ID: {interview_id}")
        return updated.data[0]

    @staticmethod
    def _notify_candidate_interview_confirmed(interview: dict) -> None:
        app_res = supabase_admin.table("applications").select(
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
        res = await run_query(supabase_admin.table("audit_logs").select("*, user:users(email, fullName)").order("timestamp", desc=True).limit(AUDIT_LOG_LIMIT))
        return res.data or []

    @staticmethod
    async def get_dashboard_metrics() -> dict:
        def count(table: str):
            return supabase_admin.table(table).select("id", count="exact").limit(1)

        jobs, open_jobs, candidates, interviews, applications = await asyncio.gather(
            run_query(count("jobs")),
            run_query(count("jobs").eq("status", JobStatus.OPEN)),
            run_query(count("candidates")),
            run_query(count("interviews").in_("status", [
                InterviewStatus.SCHEDULED, InterviewStatus.ACCEPTED,
                InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            ])),
            fetch_all(lambda: supabase_admin.table("applications").select("id, status").order("id")),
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
        res = await run_query(supabase_admin.table("interviews").select(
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
                    start_at = _parse_utc(start_value)
                    end_at = _parse_utc(end_value)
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
                    slot_result = await run_query(supabase_admin.table("interview_slots").select("status").eq(
                        "id", slot_id
                    ).maybe_single())
                    slot_status = (slot_result.data or {}).get("status")
                    if slot_status in (InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"):
                        await run_query(supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                            "id", slot_id
                        ).eq("status", slot_status))
                if interview["status"] != InterviewStatus.UNAVAILABLE:
                    await run_query(supabase_admin.table("interviews").update({
                        "status": InterviewStatus.UNAVAILABLE,
                        "availabilityNote": "The requested time passed before the interview was approved.",
                    }).eq("id", interview["id"]).eq("status", interview["status"]))
            elif interview["status"] == InterviewStatus.IN_PROGRESS:
                if end_at + SESSION_GRACE <= now:
                    await InterviewService._close_abandoned_session(interview)
            elif not is_awaiting_approval and end_at <= now:
                await run_query(supabase_admin.table("interviews").update({
                    "status": InterviewStatus.NOT_ATTENDED
                }).eq("id", interview["id"]).eq("status", interview["status"]))

    @staticmethod
    async def _close_abandoned_session(interview: dict) -> None:
        """The candidate left mid-interview: keep and evaluate what they answered, otherwise mark it missed."""
        answered = bool(_load_json(interview.get("venue")).get("answers"))
        closed = await run_query(supabase_admin.table("interviews").update({
            "status": InterviewStatus.COMPLETED if answered else InterviewStatus.NOT_ATTENDED
        }).eq("id", interview["id"]).eq("status", InterviewStatus.IN_PROGRESS))
        if answered and closed.data:
            await InterviewService.evaluate_interview(
                application_id=interview["applicationId"], ip=None, hr_user_id=interview.get("requestedById") or 0
            )

    @staticmethod
    async def get_scheduled_interviews() -> List[dict]:
        await InterviewService.auto_update_past_interviews()
        res = await run_query(supabase_admin.table("interviews").select("""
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
        int_res = await run_query(supabase_admin.table("interviews").select("""
            *,
            application:applications(
              candidate:candidates(
                user:users(id, fullName, email, phoneNumber)
              ),
              job:jobs(*)
            )
        """).eq("id", interview_id).maybe_single())
        interview = int_res.data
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
        has_report = bool(_load_json(interview.get("additionalInstructions")))
        has_session = bool(_load_json(interview.get("venue")))
        saved_instructions = "" if has_report else (interview.get("additionalInstructions") or "")
        saved_venue = "" if has_session else (interview.get("venue") or "")
        if has_session:
            update_data.pop("venue", None)
        if additional_instructions is not None and not has_report:
            update_data["additionalInstructions"] = additional_instructions

        await run_query(supabase_admin.table("interviews").update(update_data).eq("id", interview_id))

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

        log_res = await run_query(supabase_admin.table("reminder_logs").insert({
            "interviewId": interview_id,
            "message": custom_message or f"Reminder for {job_title} interview.",
            "sentBy": hr_user_id,
            "status": status_str
        }))

        AuditService.log(hr_user_id, "SEND_INTERVIEW_REMINDER", ip, f"Reminder for interview ID {interview_id}: {status_str}")
        return log_res.data[0] if log_res.data else {}

    @staticmethod
    async def get_reminder_logs(interview_id: int) -> List[dict]:
        res = await run_query(supabase_admin.table("reminder_logs").select("*, sender:users(fullName)").eq("interviewId", interview_id).order("sentAt", desc=True))
        return res.data or []

    @staticmethod
    def _verify_application_owner(application_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = supabase_admin.table("applications").select(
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
        await asyncio.to_thread(InterviewService._verify_application_owner, application_id, user_id)
        await InterviewService.auto_update_past_interviews()

        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = await run_query(supabase_admin.table("interviews").select("*").eq(
            "applicationId", application_id
        ).in_("status", [
            InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            InterviewStatus.IN_PROGRESS, InterviewStatus.COMPLETED, InterviewStatus.NOT_ATTENDED,
            InterviewStatus.CANCELLED,
        ]).order("id", desc=True).limit(1).maybe_single())
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No scheduled interview found for this application")

        st = interview.get("status")
        if st in (InterviewStatus.COMPLETED, InterviewStatus.NOT_ATTENDED, InterviewStatus.CANCELLED):
            return {"interviewId": interview["id"], "status": st}

        # Time window check. A session already in progress may run over the end of its slot.
        try:
            if interview.get("startAt") and interview.get("endAt"):
                start_dt = _parse_utc(interview["startAt"])
                end_dt = _parse_utc(interview["endAt"])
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

        session_data = _load_json(interview.get("venue"))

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
            await run_query(supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]))

        # Only now, so an interview whose first question could not be generated has not been used up.
        if st in scheduled_statuses:
            await run_query(supabase_admin.table("interviews").update({"status": InterviewStatus.IN_PROGRESS}).eq("id", interview["id"]))
            interview["status"] = InterviewStatus.IN_PROGRESS

        return {
            "interviewId": interview["id"],
            "status": interview["status"],
            "technicalQuestions": session_data.get("questions", []),
            "answers": session_data.get("answers", [])
        }

    @staticmethod
    async def generate_next_question(application_id: int, answers: List[Any], time_greeting: Optional[str] = "Hello", user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewService._verify_application_owner, application_id, user_id)
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = await run_query(supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_(
            "status", [InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED, InterviewStatus.IN_PROGRESS]
        ).order("id", desc=True).limit(1).maybe_single())
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active scheduled interview found")

        session_data = _load_json(interview.get("venue"))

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
        await run_query(supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]))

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

        await run_query(supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]))

        return {
            "acknowledgement": result.get("acknowledgement", ""),
            "nextQuestion": result.get("nextQuestion", ""),
            "isFinished": result.get("isFinished", False)
        }

    @staticmethod
    async def submit_interview_answers(application_id: int, answers: List[Any], user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewService._verify_application_owner, application_id, user_id)
        int_res = await run_query(supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_(
            "status", [InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED, InterviewStatus.IN_PROGRESS]
        ).order("id", desc=True).limit(1).maybe_single())
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active interview found")

        session_data = _load_json(interview.get("venue"))

        session_data["answers"] = answers
        await run_query(supabase_admin.table("interviews").update({
            "venue": json.dumps(session_data),
            "status": InterviewStatus.COMPLETED
        }).eq("id", interview["id"]))

        return {"message": "Answers submitted successfully"}

    @staticmethod
    async def evaluate_interview(application_id: int, ip: Optional[str], hr_user_id: int, user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(InterviewService._verify_application_owner, application_id, user_id)
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = await run_query(supabase_admin.table("interviews").select("*").eq("applicationId", application_id).eq("status", InterviewStatus.COMPLETED).order("id", desc=True).limit(1).maybe_single())
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="Completed interview record not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        already_evaluated = bool(_load_json(interview.get("additionalInstructions")))
        if already_evaluated or prev_status in (
            ApplicationStatus.SELECTED, ApplicationStatus.REJECTED, ApplicationStatus.HIRED
        ):
            # Repeating this call must not reopen an application HR has already decided on.
            return {
                "message": "This interview has already been submitted.",
                "status": prev_status,
                "recommendation": "REVIEW"
            }
        await run_query(supabase_admin.table("applications").update({"status": ApplicationStatus.HR_REVIEW}).eq("id", application_id))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": ApplicationStatus.HR_REVIEW,
            "changedById": hr_user_id,
            "notes": "Round 2 Video Interview completed. Status set to HR Review. Background AI evaluation started."
        }))

        AuditService.log(hr_user_id or None, "EVALUATE_INTERVIEW", ip, f"Submitted video interview for application ID: {application_id}")

        spawn(InterviewService._process_video_interview_evaluation_async(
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
        session_data = _load_json(interview.get("venue"))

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
        await run_query(supabase_admin.table("interviews").update({
            "additionalInstructions": json.dumps(report)
        }).eq("id", interview_id))
        logger.info(f"[BACKGROUND] Video interview {interview_id} evaluation finished.")

    @staticmethod
    async def retry_interview_evaluation(interview_id: int) -> dict:
        """Evaluate a completed interview whose automatic evaluation failed. An AI failure changes nothing."""
        res = await run_query(supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single())
        interview = res.data
        if not interview or interview.get("status") != InterviewStatus.COMPLETED:
            raise HTTPException(status_code=404, detail="Completed interview not found")
        report = _load_json(interview.get("additionalInstructions"))
        if report and report.get("evaluationStatus") not in (FAILED_EVALUATION, "PENDING_RETRY"):
            raise HTTPException(status_code=409, detail="This interview has already been evaluated")
        app_res = await run_query(supabase_admin.table("applications").select(
            "*, candidate:candidates(*, resumes(*)), job:jobs(*)"
        ).eq("id", interview["applicationId"]).maybe_single())
        await InterviewService._process_video_interview_evaluation_async(
            interview_id, app_res.data or {}, interview, raise_errors=True
        )
        return {"message": "The interview evaluation is ready."}

    @staticmethod
    async def submit_final_decision(application_id: int, status: str, hr_user_id: int, ip: Optional[str] = None) -> dict:
        if status not in (ApplicationStatus.SELECTED, ApplicationStatus.REJECTED):
            raise HTTPException(status_code=400, detail="Invalid decision status. Must be SELECTED or REJECTED.")

        app_res = await run_query(supabase_admin.table("applications").select("*, candidate:candidates(user:users(id, fullName, email, phoneNumber)), job:jobs(*)").eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        await run_query(supabase_admin.table("applications").update({"status": status}).eq("id", application_id))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": status,
            "changedById": hr_user_id,
            "notes": f"Final HR Decision: Candidate has been {status.lower()}."
        }))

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
