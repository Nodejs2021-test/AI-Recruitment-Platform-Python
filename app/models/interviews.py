from pydantic import BaseModel, Field
from typing import List, Optional, Literal, Dict, Any

class SlotItem(BaseModel):
    date: str = Field(..., min_length=1)
    timeSlot: str = Field(..., min_length=1)

class SubmitSlotsInput(BaseModel):
    slots: List[SlotItem]

class BookInterviewInput(BaseModel):
    applicationId: int = Field(..., gt=0)
    slotId: int = Field(..., gt=0)
    interviewerName: str = Field(..., min_length=1)
    meetingLink: str = Field(..., min_length=1)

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
