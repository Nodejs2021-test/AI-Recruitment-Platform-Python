from fastapi import APIRouter, Depends, Request, Query, status
from typing import Optional
from app.core.security import require_role, get_client_ip
from app.models.enums import Roles
from app.schemas.interviews import (
    SubmitSlotsInput, BookInterviewInput, SendReminderInput,
    NextQuestionInput, SubmitSessionInput, FinalDecisionInput,
    InterviewDecisionInput, AlternativeInterviewSlotInput
)
from app.services.interview_service import InterviewService
from app.services.interview_session_service import InterviewSessionService

router = APIRouter(prefix="/api/interviews", tags=["interviews"])

# --- CANDIDATE ENDPOINTS ---

@router.post("/slots", status_code=status.HTTP_201_CREATED)
async def submit_slots(
    request: Request,
    payload: SubmitSlotsInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    created = await InterviewService.submit_candidate_slots(
        slots=payload.slots,
        user_id=current_user["id"],
        ip=ip
    )
    return {
        "message": "Availability slots updated successfully",
        "slots": created
    }

@router.get("/slots", status_code=status.HTTP_200_OK)
async def get_slots(current_user: dict = Depends(require_role([Roles.CANDIDATE]))):
    return await InterviewService.get_candidate_slots(user_id=current_user["id"])

@router.get("/session/{applicationId}", status_code=status.HTTP_200_OK)
async def get_session(
    applicationId: int,
    greeting: Optional[str] = Query(None),
    start: Optional[str] = Query(None),
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    return await InterviewSessionService.get_interview_session(
        application_id=applicationId,
        greeting=greeting,
        start_session=start,
        user_id=current_user["id"]
    )

@router.post("/next-question", status_code=status.HTTP_200_OK)
async def next_question(
    payload: NextQuestionInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    return await InterviewSessionService.generate_next_question(
        application_id=payload.applicationId,
        answers=payload.answers,
        time_greeting=payload.timeGreeting,
        user_id=current_user["id"]
    )

@router.post("/submit-session", status_code=status.HTTP_200_OK)
async def submit_session(
    payload: SubmitSessionInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    return await InterviewSessionService.submit_interview_answers(
        application_id=payload.applicationId,
        answers=payload.answers,
        user_id=current_user["id"]
    )

@router.post("/evaluate/{applicationId}", status_code=status.HTTP_200_OK)
async def evaluate_interview(
    applicationId: int,
    request: Request,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await InterviewSessionService.evaluate_interview(
        application_id=applicationId,
        ip=ip,
        hr_user_id=current_user["id"],
        user_id=current_user["id"]
    )

# --- HR / ADMIN ENDPOINTS ---

@router.get("/slots/{candidateId}", status_code=status.HTTP_200_OK)
@router.get("/applicant/{candidateId}/slots", status_code=status.HTTP_200_OK)
async def get_applicant_slots(
    candidateId: int,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    return await InterviewService.get_applicant_slots(candidate_id=candidateId)

@router.post("/book", status_code=status.HTTP_201_CREATED)
@router.post("/schedule", status_code=status.HTTP_201_CREATED)
async def book_interview(
    request: Request,
    payload: BookInterviewInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    ip = get_client_ip(request)
    interview = await InterviewService.schedule_interview(
        application_id=payload.applicationId,
        slot_id=payload.slotId,
        interviewer_name=payload.interviewerName,
        interviewer_email=payload.interviewerEmail,
        meeting_link=payload.meetingLink,
        hr_user_id=current_user["id"],
        hr_user_email=current_user["email"],
        ip=ip
    )
    return {
        "message": "Interview request submitted for approval",
        "interview": interview
    }

@router.get("/scheduled", status_code=status.HTTP_200_OK)
async def get_scheduled(current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))):
    return await InterviewService.get_scheduled_interviews()

@router.post("/{id}/approval")
async def respond_to_interview_request(
    id: int,
    request: Request,
    payload: InterviewDecisionInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR])),
):
    return await InterviewService.respond_to_interview_request(
        interview_id=id,
        decision=payload.decision,
        notes=payload.notes,
        user=current_user,
        ip=get_client_ip(request),
    )

@router.post("/{id}/alternative")
async def suggest_alternative_slot(
    id: int,
    request: Request,
    payload: AlternativeInterviewSlotInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR])),
):
    return await InterviewService.suggest_alternative_slot(
        interview_id=id,
        date=payload.date,
        time_slot=payload.timeSlot,
        time_zone=payload.timeZone,
        notes=payload.notes,
        user=current_user,
        ip=get_client_ip(request),
    )

@router.post("/{id}/accept-alternative")
async def accept_alternative_slot(
    id: int,
    request: Request,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR])),
):
    return await InterviewService.accept_alternative_slot(
        interview_id=id,
        user=current_user,
        ip=get_client_ip(request),
    )

@router.post("/{id}/confirm")
async def confirm_interview(
    id: int,
    request: Request,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR])),
):
    return await InterviewService.confirm_accepted_interview(
        interview_id=id,
        user=current_user,
        ip=get_client_ip(request),
    )

@router.post("/{id}/cancel")
async def cancel_interview(
    id: int,
    request: Request,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR])),
):
    return await InterviewService.cancel_interview(
        interview_id=id,
        user=current_user,
        ip=get_client_ip(request),
    )

@router.post("/{id}/reminder", status_code=status.HTTP_200_OK)
async def send_reminder(
    id: int,
    request: Request,
    payload: SendReminderInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    ip = get_client_ip(request)
    log = await InterviewService.send_interview_reminder(
        interview_id=id,
        date=payload.date,
        time_slot=payload.timeSlot,
        interview_round=payload.interviewRound,
        interview_mode=payload.interviewMode,
        meeting_link=payload.meetingLink,
        venue=payload.venue,
        additional_instructions=payload.additionalInstructions,
        custom_message=payload.customMessage,
        hr_user_id=current_user["id"],
        ip=ip
    )
    return {
        "message": "Reminder processed successfully",
        "log": log
    }

@router.post("/{id}/evaluation", status_code=status.HTTP_200_OK)
async def retry_evaluation(
    id: int,
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    return await InterviewSessionService.retry_interview_evaluation(interview_id=id)

@router.get("/{id}/reminders", status_code=status.HTTP_200_OK)
async def get_reminder_logs(
    id: int,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    return await InterviewService.get_reminder_logs(interview_id=id)

@router.get("/audit", status_code=status.HTTP_200_OK)
@router.get("/audit-logs", status_code=status.HTTP_200_OK)
async def get_audit_logs(current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))):
    return await InterviewService.get_audit_logs()

@router.get("/metrics", status_code=status.HTTP_200_OK)
@router.get("/dashboard-metrics", status_code=status.HTTP_200_OK)
async def get_metrics(current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))):
    return await InterviewService.get_dashboard_metrics()

@router.post("/final-decision/{applicationId}", status_code=status.HTTP_200_OK)
async def final_decision(
    applicationId: int,
    request: Request,
    payload: FinalDecisionInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    ip = get_client_ip(request)
    return await InterviewService.submit_final_decision(
        application_id=applicationId,
        status=payload.status,
        hr_user_id=current_user["id"],
        ip=ip
    )
