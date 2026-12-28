import json
import asyncio
import logging
from datetime import datetime, timezone
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.config import settings
from app.core.constants import InterviewStatus, InterviewMode, ApplicationStatus, JobStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService

logger = logging.getLogger("interviews_service")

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


class InterviewService:
    @staticmethod
    async def submit_candidate_slots(slots: List[Any], user_id: int, ip: Optional[str] = None) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            c_ins = supabase_admin.table("candidates").insert({"userId": user_id}).execute()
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

        supabase_admin.table("interview_slots").delete().eq("candidateId", candidate_id).eq("status", "AVAILABLE").execute()
        created_slots = []
        if slots_to_insert:
            ins = supabase_admin.table("interview_slots").insert(slots_to_insert).execute()
            created_slots = ins.data or []

        AuditService.log(user_id, "SUBMIT_AVAILABILITY_SLOTS", ip, f"Candidate submitted {len(created_slots)} available slots")
        return created_slots

    @staticmethod
    async def get_candidate_slots(user_id: int) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []
        res = supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate["id"]).execute()
        return res.data or []

    @staticmethod
    async def get_applicant_slots(candidate_id: int) -> List[dict]:
        res = supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate_id).in_(
            "status", ["AVAILABLE", "PENDING_APPROVAL", "ALTERNATIVE_TIME_REQUIRED"]
        ).execute()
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
        slot_res = supabase_admin.table("interview_slots").select("*").eq("id", slot_id).single().execute()
        slot = slot_res.data
        if not slot:
            raise HTTPException(status_code=404, detail="Interview slot not found")
        if slot.get("status") != "AVAILABLE":
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        app_res = supabase_admin.table("applications").select("*, candidate:candidates(user:users(*)), job:jobs(*)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        application_candidate_id = application.get("candidateId")
        if application_candidate_id is None or slot.get("candidateId") != application_candidate_id:
            raise HTTPException(status_code=400, detail="Selected availability does not belong to this candidate")

        interviewer_res = supabase_admin.table("users").select("id, email, fullName, roles(name)").ilike(
            "email", interviewer_email.strip()
        ).maybe_single().execute()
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

        availability = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interviewer["email"].lower()
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
            ],
        ).limit(1).execute()
        proposed_availability = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interviewer["email"].lower()
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).limit(1).execute()
        if availability.data or proposed_availability.data:
            return InterviewService._create_unavailable_request(
                interview_payload, slot_id, interviewer, interviewer_name,
                cand_name, job_title, time_zone, meeting_link, hr_user_id, ip,
            )

        # Legacy scheduled interviews predate normalized interviewer email/time fields.
        legacy_busy = supabase_admin.table("interviews").select("id").eq(
            "interviewerName", interviewer.get("fullName") or interviewer_name.strip()
        ).eq("date", slot["date"]).eq("timeSlot", slot["timeSlot"]).eq(
            "status", InterviewStatus.SCHEDULED
        ).limit(1).execute()
        if legacy_busy.data:
            return InterviewService._create_unavailable_request(
                interview_payload, slot_id, interviewer, interviewer_name,
                cand_name, job_title, time_zone, meeting_link, hr_user_id, ip,
            )

        reserved = supabase_admin.table("interview_slots").update({
            "status": InterviewStatus.PENDING_APPROVAL
        }).eq("id", slot_id).eq("status", "AVAILABLE").execute()
        if not reserved.data:
            raise HTTPException(status_code=409, detail="Candidate availability was just reserved by another request")

        interview_payload["status"] = InterviewStatus.PENDING_APPROVAL
        try:
            int_res = supabase_admin.table("interviews").insert(interview_payload).execute()
            interview = int_res.data[0] if int_res.data else None
            if not interview:
                raise HTTPException(status_code=500, detail="Interview request could not be created")
        except Exception as exc:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", InterviewStatus.PENDING_APPROVAL).execute()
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
        try:
            EmailService.send_interview_approval_request_email(
                interviewer_email=interviewer["email"],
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
        except Exception:
            logger.exception("Interview request created, but interviewer notification failed")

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
        interview = InterviewService._get_interview_for_interviewer(interview_id, user)
        if interview.get("status") != InterviewStatus.PENDING_APPROVAL:
            raise HTTPException(status_code=409, detail="This interview request is no longer awaiting approval")

        next_status = InterviewStatus.ACCEPTED if decision == "ACCEPT" else InterviewStatus.REJECTED
        if decision == "ACCEPT":
            if interview.get("startAt") and _parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
                slot_id = interview.get("candidateSlotId")
                if slot_id:
                    supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                        "id", slot_id
                    ).eq("status", InterviewStatus.PENDING_APPROVAL).execute()
                supabase_admin.table("interviews").update({
                    "status": InterviewStatus.UNAVAILABLE,
                    "availabilityNote": "The requested time passed before the interviewer approved it.",
                }).eq("id", interview_id).eq("status", InterviewStatus.PENDING_APPROVAL).execute()
                raise HTTPException(status_code=409, detail="This interview time has passed; ask the recruiter for a new request")
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                slot_update = supabase_admin.table("interview_slots").update({"status": "BOOKED"}).eq(
                    "id", slot_id
                ).eq("status", InterviewStatus.PENDING_APPROVAL).execute()
                if not slot_update.data:
                    raise HTTPException(status_code=409, detail="Candidate availability is no longer reserved")
        else:
            slot_id = interview.get("candidateSlotId")
            if slot_id:
                supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                    "id", slot_id
                ).eq("status", InterviewStatus.PENDING_APPROVAL).execute()

        updated = supabase_admin.table("interviews").update({
            "status": next_status,
            "approvalNotes": notes,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).eq("status", InterviewStatus.PENDING_APPROVAL).execute()
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview request was updated by another user")

        AuditService.log(user["id"], f"INTERVIEW_{decision}", ip, f"Responded to interview request ID: {interview_id}")
        InterviewService._notify_requester_interview_update(
            interview, next_status, notes or ""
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
        interview = InterviewService._get_interview_for_interviewer(interview_id, user)
        if interview.get("status") not in (
            InterviewStatus.PENDING_APPROVAL, InterviewStatus.UNAVAILABLE, InterviewStatus.REJECTED
        ):
            raise HTTPException(status_code=409, detail="An alternative cannot be suggested for this interview status")
        start_at, end_at = _resolve_slot(date, time_slot, time_zone)

        app_res = supabase_admin.table("applications").select("candidateId").eq(
            "id", interview["applicationId"]
        ).single().execute()
        candidate_id = (app_res.data or {}).get("candidateId")
        slot_res = supabase_admin.table("interview_slots").select("*").eq(
            "candidateId", candidate_id
        ).eq("date", date        ).eq("timeSlot", time_slot).eq(
            "status", "AVAILABLE"
        ).limit(1).execute()
        candidate_slot = next(
            (s for s in (slot_res.data or []) if s.get("id") != interview.get("candidateSlotId")),
            None,
        )
        if not candidate_slot:
            raise HTTPException(
                status_code=400,
                detail="The candidate has not submitted this alternative as an available time slot",
            )

        conflicts = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
            ],
        ).neq("id", interview_id).limit(1).execute()
        if conflicts.data:
            raise HTTPException(status_code=409, detail="Interviewer is unavailable at the suggested time")
        proposed_conflicts = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1).execute()
        if proposed_conflicts.data:
            raise HTTPException(status_code=409, detail="Interviewer already has an alternative request at the suggested time")

        try:
            updated = supabase_admin.table("interviews").update({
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
            }).eq("id", interview_id).eq("status", interview["status"]).execute()
        except Exception as exc:
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview request changed before the alternative was saved")
        AuditService.log(user["id"], "SUGGEST_INTERVIEW_ALTERNATIVE", ip, f"Suggested alternative for interview ID: {interview_id}")
        InterviewService._notify_requester_interview_update(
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
            application = supabase_admin.table("applications").select(
                "candidate:candidates(user:users(fullName))"
            ).eq("id", interview["applicationId"]).single().execute().data or {}
            candidate = application.get("candidate") or {}
            candidate_user = candidate.get("user") or {}
            EmailService.send_interview_request_update_email(
                recipient_email=recipient,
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
        result = supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single().execute()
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

        start_conflict = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("startAt", start_at.isoformat()).in_(
            "status",
            [
                InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                InterviewStatus.RESCHEDULED, InterviewStatus.CONFIRMED,
                InterviewStatus.SCHEDULED,
            ],
        ).neq("id", interview_id).limit(1).execute()
        proposed_conflict = supabase_admin.table("interviews").select("id").eq(
            "interviewerEmail", interview["interviewerEmail"]
        ).eq("proposedStartAt", start_at.isoformat()).eq(
            "status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED
        ).neq("id", interview_id).limit(1).execute()
        if start_conflict.data or proposed_conflict.data:
            raise HTTPException(status_code=409, detail="Interviewer is no longer available at the suggested time")

        slot_id = interview.get("proposedCandidateSlotId")
        slot_update = supabase_admin.table("interview_slots").update({"status": "BOOKED"}).eq(
            "id", slot_id
        ).eq("status", "AVAILABLE").execute()
        if not slot_update.data:
            raise HTTPException(status_code=409, detail="Candidate availability is no longer available")

        try:
            updated = supabase_admin.table("interviews").update({
                "candidateSlotId": slot_id,
                "date": interview["proposedDate"],
                "timeSlot": interview["proposedTimeSlot"],
                "timeZone": interview["proposedTimeZone"],
                "startAt": interview["proposedStartAt"],
                "endAt": interview["proposedEndAt"],
                "status": InterviewStatus.RESCHEDULED,
                "confirmedAt": datetime.now(timezone.utc).isoformat(),
            }).eq("id", interview_id).eq("status", InterviewStatus.ALTERNATIVE_TIME_SUGGESTED).execute()
        except Exception as exc:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", "BOOKED").execute()
            message = str(exc).lower()
            if "duplicate key" in message or "interviewer_schedule" in message:
                raise HTTPException(status_code=409, detail="Interviewer time was just booked. Select another slot") from exc
            raise
        if not updated.data:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).eq("status", "BOOKED").execute()
            raise HTTPException(status_code=409, detail="Alternative request changed while being accepted")

        old_slot_id = interview.get("candidateSlotId")
        if old_slot_id and old_slot_id != slot_id:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", old_slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"]).execute()

        supabase_admin.table("applications").update({
            "status": ApplicationStatus.INTERVIEW_SCHEDULED
        }).eq("id", interview["applicationId"]).execute()
        AuditService.log(user["id"], "ACCEPT_INTERVIEW_ALTERNATIVE", ip, f"Accepted alternative for interview ID: {interview_id}")
        InterviewService._notify_candidate_interview_confirmed(updated.data[0])
        return updated.data[0]

    @staticmethod
    async def confirm_accepted_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can confirm interviews")
        result = supabase_admin.table("interviews").select("*").eq("id", interview_id).maybe_single().execute()
        interview = result.data if result else None
        if not interview:
            raise HTTPException(status_code=404, detail="Interview request not found")
        if interview.get("status") != InterviewStatus.ACCEPTED:
            raise HTTPException(status_code=409, detail="Only an accepted interview can be confirmed")
        if interview.get("requestedById") != user.get("id") and user.get("role") != Roles.ADMIN:
            raise HTTPException(status_code=403, detail="Only the requesting recruiter can confirm this interview")
        if interview.get("startAt") and _parse_utc(interview["startAt"]) <= datetime.now(timezone.utc):
            raise HTTPException(status_code=409, detail="This interview time has started or passed and cannot be confirmed")

        updated = supabase_admin.table("interviews").update({
            "status": InterviewStatus.CONFIRMED,
            "confirmedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).eq("status", InterviewStatus.ACCEPTED).execute()
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview status changed before confirmation")

        app_res = supabase_admin.table("applications").select("status").eq(
            "id", interview["applicationId"]
        ).single().execute()
        previous_status = (app_res.data or {}).get("status", ApplicationStatus.SHORTLISTED)
        application_res = supabase_admin.table("applications").select("status").eq(
            "id", interview["applicationId"]
        ).single().execute()
        previous_status = (application_res.data or {}).get("status", ApplicationStatus.SHORTLISTED)
        supabase_admin.table("applications").update({
            "status": ApplicationStatus.INTERVIEW_SCHEDULED
        }).eq("id", interview["applicationId"]).execute()
        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": interview["applicationId"],
            "previousStatus": previous_status,
            "newStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
            "changedById": user["id"],
            "notes": f"Interviewer suggested and recruiter accepted alternative for interview ID {interview_id}.",
        }).execute()
        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": interview["applicationId"],
            "previousStatus": previous_status,
            "newStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
            "changedById": user["id"],
            "notes": f"Interviewer approved and recruiter confirmed interview ID {interview_id}.",
        }).execute()
        AuditService.log(user["id"], "CONFIRM_INTERVIEW", ip, f"Confirmed interview ID: {interview_id}")
        InterviewService._notify_candidate_interview_confirmed(updated.data[0])
        return updated.data[0]

    @staticmethod
    async def cancel_interview(interview_id: int, user: dict, ip: Optional[str] = None) -> dict:
        if user.get("role") not in (Roles.HR, Roles.ADMIN):
            raise HTTPException(status_code=403, detail="Only HR or administrators can cancel interviews")
        result = supabase_admin.table("interviews").select("*").eq(
            "id", interview_id
        ).maybe_single().execute()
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
        updated = supabase_admin.table("interviews").update({
            "status": InterviewStatus.CANCELLED,
            "respondedById": user["id"],
            "respondedAt": datetime.now(timezone.utc).isoformat(),
        }).eq("id", interview_id).in_("status", cancellable_statuses).execute()
        if not updated.data:
            raise HTTPException(status_code=409, detail="Interview status changed before cancellation")

        slot_id = interview.get("candidateSlotId")
        if slot_id:
            supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                "id", slot_id
            ).in_("status", [InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED", "BOOKED"]).execute()

        app_res = supabase_admin.table("applications").select(
            "status, candidate:candidates(user:users(fullName, email)), job:jobs(title)"
        ).eq("id", interview["applicationId"]).single().execute()
        application = app_res.data or {}
        candidate = application.get("candidate") or {}
        candidate_user = candidate.get("user") or {}
        job = application.get("job") or {}
        if candidate_user.get("email"):
            try:
                EmailService.send_interview_cancellation_email(
                    candidate_user["email"],
                    candidate_user.get("fullName", "Candidate"),
                    job.get("title", "Position"),
                    interview["date"],
                    interview["timeSlot"],
                )
            except Exception:
                logger.exception("Interview cancelled, but candidate notification failed")
        interviewer_email = interview.get("interviewerEmail")
        if interviewer_email and interviewer_email.lower() != (candidate_user.get("email") or "").lower():
            try:
                EmailService.send_interview_cancellation_email(
                    interviewer_email,
                    candidate_user.get("fullName", "Candidate"),
                    job.get("title", "Position"),
                    interview["date"],
                    interview["timeSlot"],
                )
            except Exception:
                logger.exception("Interview cancelled, but interviewer notification failed")

        if application.get("status") == ApplicationStatus.INTERVIEW_SCHEDULED:
            remaining = supabase_admin.table("interviews").select("id").eq(
                "applicationId", interview["applicationId"]
            ).neq("id", interview_id).in_(
                "status", [
                    InterviewStatus.PENDING_APPROVAL, InterviewStatus.ACCEPTED,
                    InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
                    InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
                ]
            ).limit(1).execute()
            if not remaining.data:
                supabase_admin.table("applications").update({
                    "status": ApplicationStatus.SHORTLISTED
                }).eq("id", interview["applicationId"]).execute()
                supabase_admin.table("candidate_status_logs").insert({
                    "applicationId": interview["applicationId"],
                    "previousStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
                    "newStatus": ApplicationStatus.SHORTLISTED,
                    "changedById": user["id"],
                    "notes": f"Interview ID {interview_id} was cancelled; application returned to Shortlisted.",
                }).execute()
        AuditService.log(user["id"], "CANCEL_INTERVIEW", ip, f"Cancelled interview ID: {interview_id}")
        return updated.data[0]

    @staticmethod
    def _notify_candidate_interview_confirmed(interview: dict) -> None:
        app_res = supabase_admin.table("applications").select(
            "candidate:candidates(user:users(*)), job:jobs(*)"
        ).eq("id", interview["applicationId"]).single().execute()
        application = app_res.data or {}
        candidate_user = (application.get("candidate") or {}).get("user") or {}
        if candidate_user.get("email"):
            try:
                EmailService.send_interview_scheduled_email(
                    candidate_user.get("fullName", "Candidate"),
                    candidate_user["email"],
                    (application.get("job") or {}).get("title", "Position"),
                    interview["date"],
                    interview["timeSlot"],
                    interview["interviewerName"],
                    interview["meetingLink"],
                    interview.get("timeZone", ""),
                )
            except Exception:
                logger.exception("Interview was confirmed but candidate notification failed")

    @staticmethod
    async def get_audit_logs() -> List[dict]:
        res = supabase_admin.table("audit_logs").select("*, user:users(email, fullName)").order("timestamp", desc=True).execute()
        return res.data or []

    @staticmethod
    async def get_dashboard_metrics() -> dict:
        jobs_res = supabase_admin.table("jobs").select("id, status").execute()
        jobs = jobs_res.data or []
        total_jobs = len(jobs)
        active_jobs = sum(1 for j in jobs if j.get("status") == JobStatus.OPEN)

        cand_res = supabase_admin.table("candidates").select("id").execute()
        total_candidates = len(cand_res.data or [])

        apps_res = supabase_admin.table("applications").select("status").execute()
        apps = apps_res.data or []
        new_apps = sum(1 for a in apps if a.get("status") == ApplicationStatus.APPLIED)
        shortlisted = sum(1 for a in apps if a.get("status") == ApplicationStatus.SHORTLISTED)
        rejected = sum(1 for a in apps if a.get("status") == ApplicationStatus.REJECTED)

        int_res = supabase_admin.table("interviews").select("id").in_(
            "status", [
                InterviewStatus.SCHEDULED, InterviewStatus.ACCEPTED,
                InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            ]
        ).execute()
        scheduled_interviews = len(int_res.data or [])

        status_counts = {}
        for a in apps:
            st = a.get("status", "UNKNOWN")
            status_counts[st] = status_counts.get(st, 0) + 1

        status_distribution = [{"status": k, "count": v} for k, v in status_counts.items()]

        return {
            "metrics": {
                "totalJobs": total_jobs,
                "activeJobs": active_jobs,
                "totalCandidates": total_candidates,
                "newApplications": new_apps,
                "shortlisted": shortlisted,
                "rejected": rejected,
                "scheduledInterviews": scheduled_interviews
            },
            "statusDistribution": status_distribution
        }

    @staticmethod
    async def auto_update_past_interviews():
        active_statuses = [
            InterviewStatus.PENDING_APPROVAL, InterviewStatus.UNAVAILABLE, InterviewStatus.ACCEPTED,
            InterviewStatus.ALTERNATIVE_TIME_SUGGESTED, InterviewStatus.RESCHEDULED,
            InterviewStatus.CONFIRMED, InterviewStatus.SCHEDULED,
        ]
        res = supabase_admin.table("interviews").select(
            "id, date, timeSlot, timeZone, startAt, endAt, proposedStartAt, proposedEndAt, status, candidateSlotId"
        ).in_("status", active_statuses).execute()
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
                    slot_result = supabase_admin.table("interview_slots").select("status").eq(
                        "id", slot_id
                    ).maybe_single().execute()
                    slot_status = (slot_result.data or {}).get("status")
                    if slot_status in (InterviewStatus.PENDING_APPROVAL, "ALTERNATIVE_TIME_REQUIRED"):
                        supabase_admin.table("interview_slots").update({"status": "AVAILABLE"}).eq(
                            "id", slot_id
                        ).eq("status", slot_status).execute()
                if interview["status"] != InterviewStatus.UNAVAILABLE:
                    supabase_admin.table("interviews").update({
                        "status": InterviewStatus.UNAVAILABLE,
                        "availabilityNote": "The requested time passed before the interview was approved.",
                    }).eq("id", interview["id"]).eq("status", interview["status"]).execute()
            elif not is_awaiting_approval and end_at <= now:
                supabase_admin.table("interviews").update({
                    "status": InterviewStatus.NOT_ATTENDED
                }).eq("id", interview["id"]).eq("status", interview["status"]).execute()

    @staticmethod
    async def get_scheduled_interviews() -> List[dict]:
        await InterviewService.auto_update_past_interviews()
        res = supabase_admin.table("interviews").select("""
            *,
            application:applications(
              status,
              candidate:candidates(
                id,
                user:users(*)
              ),
              job:jobs(*)
            )
        """).order("date").execute()
        return res.data or []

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
        int_res = supabase_admin.table("interviews").select("""
            *,
            application:applications(
              candidate:candidates(
                user:users(*)
              ),
              job:jobs(*)
            )
        """).eq("id", interview_id).single().execute()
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
        if additional_instructions is not None:
            update_data["additionalInstructions"] = additional_instructions

        supabase_admin.table("interviews").update(update_data).eq("id", interview_id).execute()

        cand_user = interview.get("application", {}).get("candidate", {}).get("user", {})
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = interview.get("application", {}).get("job", {}).get("title", "Position")

        final_date = date or interview.get("date", "")
        final_time = time_slot or interview.get("timeSlot", "")
        final_mode = interview_mode or interview.get("interviewMode", InterviewMode.ONLINE)
        final_loc = (final_mode == InterviewMode.ONLINE and (meeting_link or interview.get("meetingLink"))) or (venue or interview.get("venue", "")) or ""

        status_str = "SENT"
        try:
            EmailService.send_interview_reminder_email(
                candidate_name=cand_name,
                recipient_email=cand_email,
                job_title=job_title,
                date=final_date,
                time_slot=final_time,
                interview_mode=final_mode,
                meeting_link_or_venue=final_loc,
                additional_instructions=additional_instructions or interview.get("additionalInstructions", ""),
                custom_message=custom_message or "",
                time_zone=interview.get("timeZone", "UTC"),
            )
        except Exception as e:
            logger.error(f"Failed to dispatch reminder email: {e}")
            status_str = "FAILED"

        log_res = supabase_admin.table("reminder_logs").insert({
            "interviewId": interview_id,
            "message": custom_message or f"Reminder for {job_title} interview.",
            "sentBy": hr_user_id,
            "status": status_str
        }).execute()

        AuditService.log(hr_user_id, "SEND_INTERVIEW_REMINDER", ip, f"Sent reminder for interview ID: {interview_id}")
        return log_res.data[0] if log_res.data else {}

    @staticmethod
    async def get_reminder_logs(interview_id: int) -> List[dict]:
        res = supabase_admin.table("reminder_logs").select("*, sender:users(fullName)").eq("interviewId", interview_id).order("sentAt", desc=True).execute()
        return res.data or []

    @staticmethod
    def _verify_application_owner(application_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = supabase_admin.table("applications").select(
            "id, candidate:candidates(userId)"
        ).eq("id", application_id).single().execute()
        app = res.data
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        owner_id = (app.get("candidate") or {}).get("userId")
        if owner_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

    @staticmethod
    async def get_interview_session(application_id: int, greeting: Optional[str] = None, start_session: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        await InterviewService.auto_update_past_interviews()

        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq(
            "applicationId", application_id
        ).in_("status", [
            InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED,
            InterviewStatus.IN_PROGRESS, InterviewStatus.COMPLETED, InterviewStatus.NOT_ATTENDED,
            InterviewStatus.CANCELLED,
        ]).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No scheduled interview found for this application")

        # Time window check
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
            if now > end_dt:
                raise HTTPException(status_code=403, detail="The scheduled time slot for this interview has passed.")
        except HTTPException:
            raise
        except Exception as err:
            logger.warning(f"Time validation check error: {err}")

        st = interview.get("status")
        if st in (InterviewStatus.COMPLETED, "NOT_ATTENDED", InterviewStatus.CANCELLED):
            return {"interviewId": interview["id"], "status": st}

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

        if st in scheduled_statuses and start_session == "true":
            supabase_admin.table("interviews").update({"status": InterviewStatus.IN_PROGRESS}).eq("id", interview["id"]).execute()
            interview["status"] = InterviewStatus.IN_PROGRESS

        session_data = {}
        venue = interview.get("venue")
        if venue:
            try:
                session_data = json.loads(venue)
            except Exception:
                session_data = {}

        if not session_data.get("questions"):
            cand = application.get("candidate", {})
            resumes = cand.get("resumes", [])
            cv_text = ""
            if resumes:
                pd = resumes[0].get("parsedData")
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
                round1_score=application.get("score", 0),
                history=[],
                time_greeting=greeting or "Hello"
            )

            session_data = {
                "questions": [next_q_obj["nextQuestion"]],
                "answers": []
            }
            supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]).execute()

        return {
            "interviewId": interview["id"],
            "status": interview["status"],
            "technicalQuestions": session_data.get("questions", []),
            "answers": session_data.get("answers", [])
        }

    @staticmethod
    async def generate_next_question(application_id: int, answers: List[Any], time_greeting: Optional[str] = "Hello", user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_(
            "status", [InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED, InterviewStatus.IN_PROGRESS]
        ).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active scheduled interview found")

        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = resumes[0].get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        skills_with_ratings = [
            {"skill": sr.get("skill", {}).get("name", "Skill"), "rating": sr.get("rating", 4)}
            for sr in (cand.get("skillRatings") or [])
            if sr.get("applicationId") == application_id
        ]

        history = []
        questions_list = session_data.get("questions", [])
        for idx, ans in enumerate(answers):
            q_text = questions_list[idx] if idx < len(questions_list) else ans.get("questionText", "")
            history.append({
                "questionText": q_text,
                "answerText": ans.get("answerText", "") if isinstance(ans, dict) else ""
            })

        result = await AIService.generate_video_interview_next_question(
            job_title=application.get("job", {}).get("title", "Position"),
            job_description=application.get("job", {}).get("description", ""),
            cv_text=cv_text,
            skills_with_ratings=skills_with_ratings,
            round1_score=application.get("score", 0),
            history=history,
            time_greeting=time_greeting or "Hello"
        )

        session_data["answers"] = answers
        if not result["isFinished"] and result.get("nextQuestion"):
            if result["nextQuestion"] not in session_data.setdefault("questions", []):
                session_data["questions"].append(result["nextQuestion"])

        supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]).execute()

        return {
            "acknowledgement": result.get("acknowledgement", ""),
            "nextQuestion": result.get("nextQuestion", ""),
            "isFinished": result.get("isFinished", False)
        }

    @staticmethod
    async def submit_interview_answers(application_id: int, answers: List[Any], user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_(
            "status", [InterviewStatus.SCHEDULED, InterviewStatus.CONFIRMED, InterviewStatus.RESCHEDULED, InterviewStatus.IN_PROGRESS]
        ).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active interview found")

        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        session_data["answers"] = answers
        supabase_admin.table("interviews").update({
            "venue": json.dumps(session_data),
            "status": InterviewStatus.COMPLETED
        }).eq("id", interview["id"]).execute()

        return {"message": "Answers submitted successfully"}

    @staticmethod
    async def evaluate_interview(application_id: int, ip: Optional[str], hr_user_id: int, user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).eq("status", InterviewStatus.COMPLETED).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="Completed interview record not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("applications").update({"status": ApplicationStatus.HR_REVIEW}).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": ApplicationStatus.HR_REVIEW,
            "changedById": hr_user_id,
            "notes": "Round 2 Video Interview completed. Status set to HR Review. Background AI evaluation started."
        }).execute()

        AuditService.log(hr_user_id, "EVALUATE_INTERVIEW", ip, f"Submitted video interview for application ID: {application_id}")

        asyncio.create_task(InterviewService._process_video_interview_evaluation_async(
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
    async def _process_video_interview_evaluation_async(interview_id: int, application: dict, interview: dict):
        logger.info(f"[BACKGROUND] Starting video interview evaluation for Interview ID {interview_id}...")
        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = resumes[0].get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        round1_score = application.get("score", 0)
        responses = session_data.get("answers", [])

        try:
            report = await AIService.evaluate_video_interview(
                job_title=application.get("job", {}).get("title", "Position"),
                job_description=application.get("job", {}).get("description", ""),
                cv_text=cv_text,
                round1_score=round1_score,
                responses=responses
            )
            supabase_admin.table("interviews").update({
                "additionalInstructions": json.dumps(report)
            }).eq("id", interview_id).execute()
            logger.info(f"[BACKGROUND] Video interview {interview_id} evaluated successfully.")
        except Exception as err:
            logger.error(f"[BACKGROUND] Video evaluation failed: {err}")

    @staticmethod
    async def submit_final_decision(application_id: int, status: str, hr_user_id: int, ip: Optional[str] = None) -> dict:
        if status not in (ApplicationStatus.SELECTED, ApplicationStatus.REJECTED):
            raise HTTPException(status_code=400, detail="Invalid decision status. Must be SELECTED or REJECTED.")

        app_res = supabase_admin.table("applications").select("*, candidate:candidates(user:users(*)), job:jobs(*)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("applications").update({"status": status}).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": status,
            "changedById": hr_user_id,
            "notes": f"Final HR Decision: Candidate has been {status.lower()}."
        }).execute()

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position")

        if cand_email:
            try:
                if status == ApplicationStatus.SELECTED:
                    EmailService.send_selection_email(cand_name, cand_email, job_title)
                else:
                    EmailService.send_rejection_email(cand_name, cand_email, job_title)
            except Exception as e:
                logger.error(f"Failed to send final decision email: {e}")

        AuditService.log(hr_user_id, "FINAL_DECISION", ip, f"Updated decision status to {status} for application ID: {application_id}")
        return {"message": f"Candidate {status.lower()} successfully."}
