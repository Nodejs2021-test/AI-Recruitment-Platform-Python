from pydantic import AfterValidator, BaseModel, EmailStr, Field, StringConstraints
from typing import Annotated, Literal

# Supabase Auth stores addresses in lowercase, so profiles must use the same form.
NormalizedEmail = Annotated[EmailStr, AfterValidator(lambda value: value.strip().lower())]

class RegisterInput(BaseModel):
    fullName: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]
    email: NormalizedEmail
    phoneNumber: str = Field(..., pattern=r'^\d{10}$')
    password: str = Field(..., min_length=8)
    membershipType: Literal['Premium', 'Non-Premium'] = 'Non-Premium'

class LoginInput(BaseModel):
    email: NormalizedEmail
    password: str = Field(..., min_length=1)

class RefreshTokenInput(BaseModel):
    refreshToken: str = Field(..., min_length=1)

class ForgotPasswordInput(BaseModel):
    email: NormalizedEmail

class ChangePasswordInput(BaseModel):
    newPassword: str = Field(..., min_length=8)
