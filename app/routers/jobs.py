from fastapi import APIRouter, Depends, Request, UploadFile, File, Query, status
from typing import Optional
from app.core.security import require_role, get_optional_user, get_client_ip
from app.models.enums import Roles
from app.schemas.jobs import CreateJobInput, UpdateJobInput
from app.services.job_service import JobService
from app.utils.resume_files import MAX_RESUME_SIZE_BYTES

router = APIRouter(prefix="/api/jobs", tags=["jobs"])

@router.post("/parse-jd", status_code=status.HTTP_200_OK)
async def parse_jd(
    jdFile: UploadFile = File(...),
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    file_bytes = await jdFile.read(MAX_RESUME_SIZE_BYTES + 1)
    return await JobService.parse_job_description(
        file_bytes=file_bytes,
        file_name=jdFile.filename or "jd.pdf"
    )

@router.post("", status_code=status.HTTP_201_CREATED)
async def create_job(
    request: Request,
    payload: CreateJobInput,
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    ip = get_client_ip(request)
    return await JobService.create_job(
        payload=payload.model_dump(),
        hr_user_id=current_user["id"],
        ip=ip
    )

@router.put("/{id}", status_code=status.HTTP_200_OK)
async def update_job(
    id: int,
    request: Request,
    payload: UpdateJobInput,
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    ip = get_client_ip(request)
    return await JobService.update_job(
        job_id=id,
        payload=payload.model_dump(exclude_unset=True),
        hr_user_id=current_user["id"],
        ip=ip
    )

@router.delete("/{id}", status_code=status.HTTP_200_OK)
async def delete_job(
    id: int,
    request: Request,
    current_user: dict = Depends(require_role([Roles.HR, Roles.ADMIN]))
):
    ip = get_client_ip(request)
    await JobService.delete_job(
        job_id=id,
        hr_user_id=current_user["id"],
        ip=ip
    )
    return {"message": "Job deleted successfully"}

@router.get("", status_code=status.HTTP_200_OK)
async def list_jobs(
    keyword: Optional[str] = Query(None),
    department: Optional[str] = Query(None),
    location: Optional[str] = Query(None),
    experience: Optional[str] = Query(None),
    status: Optional[str] = Query(None),
    user: Optional[dict] = Depends(get_optional_user)
):
    return await JobService.list_jobs(
        keyword=keyword,
        department=department,
        location=location,
        experience=experience,
        status=status,
        user=user
    )

@router.get("/{id}", status_code=status.HTTP_200_OK)
async def get_job(
    id: int,
    user: Optional[dict] = Depends(get_optional_user)
):
    return await JobService.get_job_by_id(job_id=id, user=user)
