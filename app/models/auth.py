from pydantic import BaseModel, EmailStr, Field
from typing import Optional, Literal

class RegisterInput(BaseModel):
    fullName: str = Field(..., min_length=1)
    email: EmailStr
    phoneNumber: str = Field(..., pattern=r'^\d{10}$')
    password: str = Field(..., min_length=8)
    membershipType: Literal['Premium', 'Non-Premium'] = 'Non-Premium'

class LoginInput(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1)

class RefreshTokenInput(BaseModel):
    refreshToken: str

class ForgotPasswordInput(BaseModel):
    email: EmailStr

class ChangePasswordInput(BaseModel):
    newPassword: str = Field(..., min_length=8)
