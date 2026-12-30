from pydantic import BaseModel, Field
from typing import Optional, Union, List, Literal

class CreateJobInput(BaseModel):
    title: str = Field(..., min_length=5, max_length=100)
    department: str = Field(..., min_length=1)
    experienceRequired: str = Field(..., min_length=1)
    employmentType: str = Field(..., min_length=1)
    location: str = Field(..., min_length=1)
    salaryRange: str = Field(..., min_length=2)
    description: str = Field(..., min_length=20)
    requiredSkills: Union[List[str], str]
    status: Literal['OPEN', 'CLOSED'] = 'OPEN'

class UpdateJobInput(BaseModel):
    title: Optional[str] = Field(None, min_length=5, max_length=100)
    department: Optional[str] = None
    experienceRequired: Optional[str] = None
    employmentType: Optional[str] = None
    location: Optional[str] = None
    salaryRange: Optional[str] = None
    description: Optional[str] = None
    requiredSkills: Optional[Union[List[str], str]] = None
    status: Optional[Literal['OPEN', 'CLOSED']] = None
