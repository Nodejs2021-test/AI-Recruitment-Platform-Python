import asyncio
import json
import logging
from typing import Optional
from fastapi import HTTPException
from supabase_auth.errors import AuthApiError, AuthError, AuthRetryableError
from app.core.concurrency import run_in_background, run_query, spawn
from app.core.config import settings
from app.core.constants import Roles
from app.core.security import find_user_by_email, forget_token, get_cached_user
from app.core.supabase import create_supabase_auth_client, supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.resume_files import (
    candidate_metrics, remove_stored_resume, remove_temp_file, store_resume, validate_resume_upload, write_temp_file
)
from app.services.skills import save_candidate_skills

logger = logging.getLogger("auth_service")

class AuthService:
    @staticmethod
    async def register_user(
        full_name: str,
        email: str,
        phone_number: str,
        password: str,
        membership_type: str,
        file_bytes: bytes,
        file_name: str,
        content_type: str,
        ip: Optional[str] = None
    ) -> dict:
        if not file_bytes:
            raise HTTPException(status_code=400, detail="CV/Resume is required during registration")
        file_name, content_type = validate_resume_upload(file_bytes, file_name)
        if not settings.PREMIUM_SELF_UPGRADE_ENABLED:
            membership_type = "Non-Premium"

        # 1. Check if email already in use
        if await asyncio.to_thread(find_user_by_email, email, "id"):
            raise HTTPException(status_code=400, detail={"error": "Email is already in use", "field": "email"})

        # 2. Check if phone number already in use
        existing_phone = await run_query(supabase_admin.table("users").select("id").eq("phoneNumber", phone_number).maybe_single())
        if existing_phone and existing_phone.data:
            raise HTTPException(status_code=400, detail={"error": "Phone number is already in use", "field": "phoneNumber"})

        role_res = await run_query(supabase_admin.table("roles").select("id").eq("name", Roles.CANDIDATE).maybe_single())
        role_data = role_res.data if role_res else None
        if not role_data:
            try:
                await run_query(supabase_admin.table("roles").insert({
                    "name": Roles.CANDIDATE,
                    "description": "Job Applicant",
                }))
            except Exception:
                logger.exception("Could not initialize the candidate role")
            role_res = await run_query(supabase_admin.table("roles").select("id").eq("name", Roles.CANDIDATE).maybe_single())
            role_data = role_res.data if role_res else None
        if not role_data:
            raise HTTPException(
                status_code=500,
                detail="Candidate role is not initialized. Verify the roles table and retry registration.",
            )

        # 3. Create user in Supabase Auth
        try:
            auth_res = await asyncio.to_thread(supabase_admin.auth.admin.create_user, {
                "email": email,
                "password": password,
                "email_confirm": True,
                "user_metadata": {
                    "fullName": full_name,
                    "phoneNumber": phone_number,
                    "role": Roles.CANDIDATE
                }
            })
            auth_user = auth_res.user if auth_res else None
            if not auth_user:
                raise HTTPException(status_code=502, detail="Your account could not be created. Please try again.")
        except HTTPException:
            raise
        except Exception as err:
            logger.error(f"Supabase auth creation failed: {err}")
            code = str(getattr(err, "code", "") or "")
            if code in ("email_exists", "user_already_exists") or "already been registered" in str(err).lower():
                raise HTTPException(
                    status_code=400, detail={"error": "Email is already in use", "field": "email"}
                ) from err
            if code == "weak_password":
                raise HTTPException(
                    status_code=400,
                    detail={"error": "Choose a stronger password.", "field": "password"},
                ) from err
            raise HTTPException(
                status_code=502, detail="Your account could not be created. Please try again."
            ) from err

        # 4. Save the profile, candidate and resume. Any failure removes what was already created,
        # so the same email can be used to register again.
        new_user = None
        candidate = None
        file_path = ""
        try:
            user_res = await run_query(supabase_admin.table("users").insert({
                "email": email,
                "fullName": full_name,
                "phoneNumber": phone_number,
                "roleId": role_data["id"]
            }))
            new_user = user_res.data[0] if user_res.data else None
            if not new_user:
                raise HTTPException(status_code=500, detail="Failed to save user profile")

            cand_res = await run_query(supabase_admin.table("candidates").insert({
                "userId": new_user["id"],
                "membershipType": membership_type
            }))
            candidate = cand_res.data[0] if cand_res.data else None
            if not candidate:
                raise HTTPException(status_code=500, detail="Failed to create candidate profile")

            file_path, file_name, content_type = await asyncio.to_thread(
                store_resume, file_bytes, file_name, candidate["id"]
            )
            resume_res = await run_query(supabase_admin.table("resumes").insert({
                "candidateId": candidate["id"],
                "filePath": file_path,
                "fileName": file_name,
                "fileType": content_type,
                "parsedData": json.dumps({"analysisStatus": "PENDING", "skills": []})
            }))
            if not resume_res.data:
                raise HTTPException(status_code=500, detail="Could not save resume details.")
        except Exception:
            await AuthService._undo_registration(auth_user.id, new_user, candidate, file_path)
            raise

        # 5. Sign in to get session tokens
        session_data = None
        try:
            session_data = await asyncio.to_thread(
                create_supabase_auth_client().auth.sign_in_with_password, {"email": email, "password": password}
            )
        except Exception as err:
            logger.warning(f"Could not immediately sign in new user: {err}")

        # 6. Async background AI parsing
        spawn(AuthService._process_register_resume_parsing_async(
            candidate_id=candidate["id"],
            resume_id=resume_res.data[0]["id"],
            file_bytes=file_bytes,
            file_name=file_name
        ))

        # 7. Send registration email
        run_in_background(EmailService.send_registration_email, full_name, email)

        # 8. Audit log
        AuditService.log(new_user["id"], "REGISTER_CANDIDATE", ip, f"Registered candidate {email}")

        access_token = getattr(session_data.session, "access_token", "") if session_data and getattr(session_data, "session", None) else ""
        refresh_token = getattr(session_data.session, "refresh_token", "") if session_data and getattr(session_data, "session", None) else ""

        return {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "user": {
                "id": new_user["id"],
                "fullName": full_name,
                "email": email,
                "phoneNumber": phone_number,
                "role": Roles.CANDIDATE,
                "candidateId": candidate["id"],
                "membershipType": candidate.get("membershipType", "Non-Premium"),
            }
        }

    @staticmethod
    async def _undo_registration(auth_user_id: str, user: Optional[dict], candidate: Optional[dict], file_path: str):
        if file_path:
            await asyncio.to_thread(remove_stored_resume, file_path)
        for table, row in (("candidates", candidate), ("users", user)):
            if not row:
                continue
            try:
                await run_query(supabase_admin.table(table).delete().eq("id", row["id"]))
            except Exception:
                logger.exception("Could not remove %s row after registration failure", table)
        try:
            await asyncio.to_thread(supabase_admin.auth.admin.delete_user, auth_user_id)
        except Exception:
            logger.exception("Could not remove auth user after registration failure")

    @staticmethod
    async def _process_register_resume_parsing_async(candidate_id: int, resume_id: int, file_bytes: bytes, file_name: str):
        logger.info(f"[BACKGROUND] Starting resume parsing for new candidate ID {candidate_id}...")
        temp_path = await asyncio.to_thread(write_temp_file, file_bytes, file_name)
        try:
            ai_result = await AIService.parse_resume(temp_path, file_name)
        finally:
            await asyncio.to_thread(remove_temp_file, temp_path)

        await run_query(supabase_admin.table("resumes").update({
            "parsedData": json.dumps(ai_result)
        }).eq("id", resume_id))

        metrics = candidate_metrics(ai_result)
        if metrics:
            await run_query(supabase_admin.table("candidates").update(metrics).eq("id", candidate_id))
        await save_candidate_skills(candidate_id, ai_result.get("skills"))

    @staticmethod
    async def login_user(email: str, password: str, ip: Optional[str] = None) -> dict:
        try:
            session_data = await asyncio.to_thread(
                create_supabase_auth_client().auth.sign_in_with_password, {"email": email, "password": password}
            )
            if not session_data or not session_data.user:
                raise HTTPException(status_code=401, detail="Invalid email or password")
        except HTTPException:
            raise
        except AuthApiError as err:
            logger.warning(f"Login failed: {err}")
            if err.status == 429:
                raise HTTPException(status_code=429, detail="Too many sign-in attempts. Please wait and try again.") from err
            raise HTTPException(status_code=401, detail="Invalid email or password") from err
        except Exception as err:
            logger.error(f"Login service error: {err}")
            raise HTTPException(
                status_code=503, detail="The sign-in service is temporarily unavailable. Please try again."
            ) from err

        user_profile = await asyncio.to_thread(
            find_user_by_email, email, "id, fullName, email, phoneNumber, roles(name)"
        )
        if not user_profile:
            raise HTTPException(status_code=401, detail="User profile not found")

        role_name = user_profile.get("roles", {}).get("name") if isinstance(user_profile.get("roles"), dict) else "CANDIDATE"

        cand_res = await run_query(supabase_admin.table("candidates").select("id, membershipType").eq("userId", user_profile["id"]).maybe_single())
        candidate = cand_res.data if cand_res else None

        AuditService.log(user_profile["id"], "LOGIN", ip, f"User logged in with role {role_name}")

        access_token = getattr(session_data.session, "access_token", "") if session_data and getattr(session_data, "session", None) else ""
        refresh_token = getattr(session_data.session, "refresh_token", "") if session_data and getattr(session_data, "session", None) else ""

        return {
            "accessToken": access_token,
            "refreshToken": refresh_token,
            "user": {
                "id": user_profile["id"],
                "fullName": user_profile.get("fullName", ""),
                "email": user_profile["email"],
                "phoneNumber": user_profile.get("phoneNumber", ""),
                "role": role_name,
                "candidateId": candidate.get("id") if candidate else None,
                "membershipType": candidate.get("membershipType", "Non-Premium") if candidate else "Non-Premium",
            }
        }

    @staticmethod
    async def refresh_user_session(refresh_token: str) -> dict:
        try:
            res = await asyncio.to_thread(create_supabase_auth_client().auth.refresh_session, refresh_token)
        except AuthRetryableError as err:
            raise HTTPException(status_code=503, detail="The sign-in service is temporarily unavailable.") from err
        except AuthError as err:
            raise HTTPException(status_code=401, detail="Invalid or expired refresh token") from err
        except Exception as err:
            logger.error(f"Session refresh failed: {err}")
            raise HTTPException(status_code=503, detail="The sign-in service is temporarily unavailable.") from err
        if not res or not res.session:
            raise HTTPException(status_code=401, detail="Invalid or expired refresh token")
        # Supabase rotates refresh tokens, so the client must store the new one as well.
        return {"accessToken": res.session.access_token, "refreshToken": res.session.refresh_token}

    @staticmethod
    async def logout_user(access_token: str, ip: Optional[str] = None) -> None:
        user = get_cached_user(access_token)
        forget_token(access_token)
        try:
            await asyncio.to_thread(supabase_admin.auth.admin.sign_out, access_token, "local")
        except Exception as err:
            logger.info(f"Session was already closed or could not be revoked: {err}")
        AuditService.log(user["id"] if user else None, "LOGOUT", ip, "User logged out")

    @staticmethod
    async def process_forgot_password(email: str, ip: Optional[str] = None) -> bool:
        user = await asyncio.to_thread(find_user_by_email, email, "id")
        if not user:
            return True

        try:
            link_res = await asyncio.to_thread(supabase_admin.auth.admin.generate_link, {
                "type": "recovery",
                "email": email,
                "options": {"redirectTo": f"{settings.FRONTEND_URL}/reset-password"}
            })
            action_link = None
            if hasattr(link_res, "properties") and hasattr(link_res.properties, "action_link"):
                action_link = link_res.properties.action_link
            elif isinstance(link_res, dict):
                action_link = link_res.get("properties", {}).get("action_link")

            if action_link:
                run_in_background(EmailService.send_password_reset_email, email, action_link)
                AuditService.log(user["id"], "FORGOT_PASSWORD_REQUEST", ip, f"Password reset requested for {email}")
        except Exception as err:
            logger.error(f"Forgot password failed: {err}")
            raise HTTPException(status_code=500, detail="Failed to process password reset")

        return True

    @staticmethod
    async def change_user_password(supabase_uid: str, user_id: int, new_password: str, ip: Optional[str] = None) -> bool:
        try:
            await asyncio.to_thread(supabase_admin.auth.admin.update_user_by_id, supabase_uid, {
                "password": new_password
            })
            AuditService.log(user_id, "CHANGE_PASSWORD", ip, "User changed password")
            return True
        except Exception as err:
            logger.error(f"Change password failed: {err}")
            raise HTTPException(status_code=500, detail="Failed to update password")
