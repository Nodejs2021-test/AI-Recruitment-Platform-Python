from pydantic import BaseModel, Field
from typing import Optional, List, Dict, Any, Literal

class ApplyJobInput(BaseModel):
    jobId: int = Field(..., gt=0)

class SkillRatingItem(BaseModel):
    skillName: str
    rating: int

class RateSkillsInput(BaseModel):
    applicationId: int = Field(..., gt=0)
    ratings: List[SkillRatingItem]

class UpdateProfileInput(BaseModel):
    fullName: str = Field(..., min_length=1)
    phoneNumber: str = Field(..., pattern=r'^\d{10}$')

class UpdateStatusInput(BaseModel):
    status: Literal[
        "APPLIED", "ASSESSMENT_PENDING", "ASSESSMENT_QUALIFIED",
        "SHORTLISTED", "INTERVIEW_SCHEDULED", "INTERVIEW_COMPLETED",
        "SELECTED", "REJECTED", "HR_REVIEW"
    ]
    notes: Optional[str] = None

class AddNoteInput(BaseModel):
    note: str = Field(..., min_length=1)

class MatchResumeInput(BaseModel):
    jobDescription: str = Field(..., min_length=1)

class OptimizeResumeInput(BaseModel):
    jobDescription: str = Field(..., min_length=1)
    originalResumeText: str = Field(..., min_length=1)
