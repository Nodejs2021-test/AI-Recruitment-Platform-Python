from fastapi import APIRouter, Depends, Request, UploadFile, File, Form, HTTPException, status
from typing import Optional
from app.models.auth import LoginInput, RefreshTokenInput, ForgotPasswordInput, ChangePasswordInput
from app.services.auth import AuthService
from app.services.audit import AuditService
from app.core.security import get_current_user, get_client_ip

router = APIRouter(prefix="/api/auth", tags=["auth"])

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
    if len(file_bytes := await resume.read()) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Resume exceeds the 10 MB upload limit")
    if resume.content_type not in (
        "application/pdf",
        "application/msword",
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ):
        raise HTTPException(status_code=400, detail="Resume must be a PDF, DOC, or DOCX file")
    ip = get_client_ip(request)
    return await AuthService.register_user(
        full_name=fullName,
        email=email,
        phone_number=phoneNumber,
        password=password,
        membership_type=membershipType,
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
async def logout(request: Request, current_user: dict = Depends(get_current_user)):
    ip = get_client_ip(request)
    AuditService.log(current_user["id"], "LOGOUT", ip, "User logged out")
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
