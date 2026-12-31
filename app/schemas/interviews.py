from pydantic import BaseModel, EmailStr, Field, field_validator
from typing import List, Optional, Literal, Dict, Any

class SlotItem(BaseModel):
    date: str = Field(..., min_length=1)
    timeSlot: str = Field(..., min_length=1)
    timeZone: str = Field(default="UTC", min_length=1, max_length=100)

class SubmitSlotsInput(BaseModel):
    slots: List[SlotItem] = Field(..., min_length=1, max_length=20)

class BookInterviewInput(BaseModel):
    applicationId: int = Field(..., gt=0)
    slotId: int = Field(..., gt=0)
    interviewerName: str = Field(..., min_length=1)
    interviewerEmail: EmailStr
    meetingLink: str = Field(..., min_length=1, max_length=2000)

    @field_validator("interviewerEmail")
    @classmethod
    def normalize_interviewer_email(cls, value: str) -> str:
        return value.strip().lower()

    @field_validator("meetingLink")
    @classmethod
    def require_web_link(cls, value: str) -> str:
        value = value.strip()
        if not value.lower().startswith(("https://", "http://")):
            raise ValueError("Enter a meeting link that starts with https://")
        return value


class InterviewDecisionInput(BaseModel):
    decision: Literal["ACCEPT", "REJECT"]
    notes: Optional[str] = Field(default=None, max_length=2000)


class AlternativeInterviewSlotInput(BaseModel):
    date: str = Field(..., min_length=10, max_length=10)
    timeSlot: str = Field(..., min_length=13, max_length=13)
    timeZone: str = Field(..., min_length=1, max_length=100)
    notes: Optional[str] = Field(default=None, max_length=2000)


class SendReminderInput(BaseModel):
    date: Optional[str] = None
    timeSlot: Optional[str] = None
    interviewRound: Optional[str] = None
    interviewMode: Optional[Literal['Online', 'Offline']] = None
    meetingLink: Optional[str] = None
    venue: Optional[str] = None
    additionalInstructions: Optional[str] = None
    customMessage: Optional[str] = None

class NextQuestionInput(BaseModel):
    applicationId: int = Field(..., gt=0)
    answers: List[Dict[str, Any]] = []
    timeGreeting: Optional[str] = "Hello"

class SubmitSessionInput(BaseModel):
    applicationId: int = Field(..., gt=0)
    answers: List[Dict[str, Any]] = []

class FinalDecisionInput(BaseModel):
    status: Literal['SELECTED', 'REJECTED']
