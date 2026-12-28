from pydantic import BaseModel, Field

class StartAssessmentInput(BaseModel):
    applicationId: int = Field(..., gt=0)

class SaveAnswerInput(BaseModel):
    assessmentId: int = Field(..., gt=0)
    questionId: int = Field(..., gt=0)
    selectedOption: str = Field(..., min_length=1, max_length=10000)

class SubmitAssessmentInput(BaseModel):
    assessmentId: int = Field(..., gt=0)
