from fastapi import APIRouter, Depends, Request, UploadFile, File, Form, HTTPException, status
from pydantic import ValidationError
from typing import Optional
from app.core.security import get_bearer_token, get_current_user, get_client_ip
from app.schemas.auth import RegisterInput, LoginInput, RefreshTokenInput, ForgotPasswordInput, ChangePasswordInput
from app.services.auth_service import AuthService
from app.utils.resume_files import MAX_RESUME_SIZE_BYTES, validate_resume_upload

router = APIRouter(prefix="/api/auth", tags=["auth"])

REGISTRATION_FIELD_ERRORS = {
    "fullName": "Enter your full name.",
    "email": "Enter a valid email address.",
    "phoneNumber": "Phone number must be exactly 10 digits.",
    "password": "Password must be at least 8 characters.",
    "membershipType": "Choose a valid membership plan.",
}

@router.post("/register", status_code=status.HTTP_201_CREATED)
async def register(
    request: Request,
    fullName: str = Form(...),
    email: str = Form(...),
    phoneNumber: str = Form(...),
    password: str = Form(...),
    membershipType: str = Form("Non-Premium"),
    resume: UploadFile = File(...)
):
    try:
        form = RegisterInput(
            fullName=fullName, email=email, phoneNumber=phoneNumber,
            password=password, membershipType=membershipType,
        )
    except ValidationError as err:
        field = str(err.errors()[0]["loc"][0])
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={"error": REGISTRATION_FIELD_ERRORS[field], "field": field},
        ) from err

    file_bytes = await resume.read(MAX_RESUME_SIZE_BYTES + 1)
    validate_resume_upload(file_bytes, resume.filename)
    ip = get_client_ip(request)
    return await AuthService.register_user(
        full_name=form.fullName,
        email=form.email,
        phone_number=form.phoneNumber,
        password=form.password,
        membership_type=form.membershipType,
        file_bytes=file_bytes,
        file_name=resume.filename or "resume.pdf",
        content_type=resume.content_type or "application/pdf",
        ip=ip
    )

@router.post("/login", status_code=status.HTTP_200_OK)
async def login(request: Request, payload: LoginInput):
    ip = get_client_ip(request)
    return await AuthService.login_user(
        email=payload.email,
        password=payload.password,
        ip=ip
    )

@router.post("/refresh", status_code=status.HTTP_200_OK)
async def refresh_token(payload: RefreshTokenInput):
    return await AuthService.refresh_user_session(payload.refreshToken)

@router.post("/logout", status_code=status.HTTP_200_OK)
async def logout(request: Request, token: Optional[str] = Depends(get_bearer_token)):
    # Signing out must succeed even when the access token has already expired.
    if token:
        await AuthService.logout_user(token, get_client_ip(request))
    return {"message": "Logged out successfully"}

@router.post("/forgot-password", status_code=status.HTTP_200_OK)
async def forgot_password(request: Request, payload: ForgotPasswordInput):
    ip = get_client_ip(request)
    await AuthService.process_forgot_password(payload.email, ip)
    return {"message": "If the email exists, a password reset link has been sent"}

@router.put("/change-password", status_code=status.HTTP_200_OK)
async def change_password(request: Request, payload: ChangePasswordInput, current_user: dict = Depends(get_current_user)):
    ip = get_client_ip(request)
    await AuthService.change_user_password(
        supabase_uid=current_user["supabaseUid"],
        user_id=current_user["id"],
        new_password=payload.newPassword,
        ip=ip
    )
    return {"message": "Password updated successfully"}
