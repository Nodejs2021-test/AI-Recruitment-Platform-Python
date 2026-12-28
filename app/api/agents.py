from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from typing import Any, Dict

from app.core.security import get_current_user
from app.services.ai.multi_agent import run_recruitment_workflow
from app.services.ai.multi_agent import approve_recruitment_workflow


router = APIRouter(prefix="/api/agents", tags=["agents"])


class RecruitmentWorkflowInput(BaseModel):
    workflow: str = Field(..., min_length=1, max_length=100)
    applicationId: int | None = Field(default=None, gt=0)
    jobId: int | None = Field(default=None, gt=0)
    candidateId: int | None = Field(default=None, gt=0)
    context: Dict[str, Any] = Field(default_factory=dict)


class HumanApprovalInput(BaseModel):
    workflowId: str
    approved: bool
    notes: str = Field(default="", max_length=2000)


@router.post("/workflow", status_code=status.HTTP_202_ACCEPTED)
async def start_workflow(payload: RecruitmentWorkflowInput, current_user: dict = Depends(get_current_user)):
    return await run_recruitment_workflow(
        workflow=payload.workflow,
        application_id=payload.applicationId,
        job_id=payload.jobId,
        candidate_id=payload.candidateId,
        context=payload.context,
        user=current_user,
    )


@router.post("/approval")
async def submit_human_approval(payload: HumanApprovalInput, current_user: dict = Depends(get_current_user)):
    return await approve_recruitment_workflow(
        workflow_id=payload.workflowId,
        approved=payload.approved,
        notes=payload.notes,
        user=current_user,
    )
