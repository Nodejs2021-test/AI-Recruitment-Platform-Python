from fastapi import APIRouter, Depends, Request, Response, UploadFile, File, Form, status
from typing import Optional
from urllib.parse import quote
from app.core.security import get_current_user, require_role, get_client_ip
from app.models.enums import Roles
from app.schemas.candidates import (
    ApplyJobInput, RateSkillsInput, UpdateProfileInput,
    UpdateStatusInput, AddNoteInput, OptimizeResumeInput, AnalyzeCvInput
)
from app.services.application_service import ApplicationService
from app.services.candidate_service import CandidateService
from app.utils.resume_files import MAX_RESUME_SIZE_BYTES

router = APIRouter(prefix="/api/candidates", tags=["candidates"])

# --- CANDIDATE ENDPOINTS ---

@router.post("/apply", status_code=status.HTTP_201_CREATED)
async def apply_job(
    request: Request,
    payload: ApplyJobInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await ApplicationService.apply_for_job(
        job_id=payload.jobId,
        user_id=current_user["id"],
        ip=ip
    )

@router.post("/update-cv", status_code=status.HTTP_200_OK)
async def update_cv(
    request: Request,
    resume: UploadFile = File(...),
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    file_bytes = await resume.read(MAX_RESUME_SIZE_BYTES + 1)
    return await CandidateService.update_candidate_cv(
        file_bytes=file_bytes,
        file_name=resume.filename or "resume.pdf",
        content_type=resume.content_type or "application/pdf",
        user_id=current_user["id"],
        ip=ip
    )

@router.post("/analyze-cv", status_code=status.HTTP_200_OK)
async def analyze_cv(
    request: Request,
    payload: AnalyzeCvInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    return await CandidateService.reanalyse_cv(
        user_id=current_user["id"], application_id=payload.applicationId, ip=get_client_ip(request)
    )

@router.post("/rate-skills", status_code=status.HTTP_200_OK)
async def rate_skills(
    request: Request,
    payload: RateSkillsInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await ApplicationService.rate_candidate_skills(
        application_id=payload.applicationId,
        ratings=payload.ratings,
        user_id=current_user["id"],
        ip=ip
    )

@router.get("/profile", status_code=status.HTTP_200_OK)
async def get_profile(current_user: dict = Depends(require_role([Roles.CANDIDATE]))):
    return await CandidateService.get_candidate_profile(user_id=current_user["id"])

@router.put("/profile", status_code=status.HTTP_200_OK)
async def update_profile(
    request: Request,
    payload: UpdateProfileInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    user = await CandidateService.update_candidate_profile(
        user_id=current_user["id"],
        supabase_uid=current_user["supabaseUid"],
        full_name=payload.fullName,
        phone_number=payload.phoneNumber,
        ip=ip
    )
    return {"message": "Profile updated successfully", "user": user}

@router.post("/upgrade", status_code=status.HTTP_200_OK)
async def upgrade(
    request: Request,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    res = await CandidateService.upgrade_candidate(user_id=current_user["id"], ip=ip)
    return {"message": "Upgraded to Premium successfully", "candidate": res}

@router.delete("/profile", status_code=status.HTTP_200_OK)
async def delete_account(
    request: Request,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    ip = get_client_ip(request)
    return await CandidateService.delete_candidate_account(
        user_id=current_user["id"],
        supabase_uid=current_user["supabaseUid"],
        ip=ip
    )

@router.get("/applications", status_code=status.HTTP_200_OK)
async def get_applications(current_user: dict = Depends(require_role([Roles.CANDIDATE]))):
    return await ApplicationService.get_candidate_applications(user_id=current_user["id"])

@router.get("/applications/{id}/rejection-feedback", status_code=status.HTTP_200_OK)
async def get_rejection_feedback(
    id: int,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    feedback = await ApplicationService.generate_rejection_feedback(
        application_id=id,
        user_id=current_user["id"]
    )
    return {"feedback": feedback}

@router.post("/match-resume", status_code=status.HTTP_200_OK)
async def match_resume(
    jobDescription: str = Form(...),
    resume: Optional[UploadFile] = File(None),
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    file_bytes = await resume.read(MAX_RESUME_SIZE_BYTES + 1) if resume else None
    file_name = resume.filename if resume else None
    return await CandidateService.match_resume(
        file_bytes=file_bytes,
        file_name=file_name,
        job_description=jobDescription,
        user_id=current_user["id"]
    )

@router.post("/optimize-resume", status_code=status.HTTP_200_OK)
async def optimize_resume(
    payload: OptimizeResumeInput,
    current_user: dict = Depends(require_role([Roles.CANDIDATE]))
):
    return await CandidateService.optimize_resume(
        job_description=payload.jobDescription,
        original_resume_text=payload.originalResumeText
    )

@router.get("/resumes/{id}/download", status_code=status.HTTP_200_OK)
async def download_resume(id: int, current_user: dict = Depends(get_current_user)):
    content, resume = await CandidateService.get_local_resume(resume_id=id, user=current_user)
    return Response(
        content=content,
        media_type=resume.get("fileType") or "application/octet-stream",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(resume.get('fileName') or 'resume')}"},
    )

# --- HR / ADMIN ENDPOINTS ---

@router.get("/applicants", status_code=status.HTTP_200_OK)
async def get_applicants(current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))):
    return await ApplicationService.get_applicants_list()

@router.get("/applicants/{id}", status_code=status.HTTP_200_OK)
async def get_applicant_details(
    id: int,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    return await ApplicationService.get_applicant_details(application_id=id)

@router.put("/applicants/{id}/status", status_code=status.HTTP_200_OK)
async def update_status(
    id: int,
    request: Request,
    payload: UpdateStatusInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    ip = get_client_ip(request)
    updated_app = await ApplicationService.update_application_status(
        application_id=id,
        status=payload.status,
        notes=payload.notes,
        hr_user_id=current_user["id"],
        ip=ip
    )
    return {"message": "Status updated successfully", "application": updated_app}

@router.post("/applicants/{id}/notes", status_code=status.HTTP_201_CREATED)
async def add_note(
    id: int,
    payload: AddNoteInput,
    current_user: dict = Depends(require_role([Roles.ADMIN, Roles.HR]))
):
    await ApplicationService.add_application_note(
        application_id=id,
        note=payload.note,
        hr_user_id=current_user["id"]
    )
    return {"message": "Note added successfully"}
