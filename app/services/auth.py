import os
import json
import time
import asyncio
import logging
from typing import Optional
from fastapi import HTTPException, status
from app.core.config import settings
from app.core.constants import Roles
from app.core.supabase import create_supabase_auth_client, supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.resume_files import remove_stored_resume, store_resume, validate_resume_upload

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

        # 1. Check if email already in use
        existing_email = supabase_admin.table("users").select("id").eq("email", email).maybe_single().execute()
        if existing_email and existing_email.data:
            raise HTTPException(status_code=400, detail="Email is already in use")

        # 2. Check if phone number already in use
        existing_phone = supabase_admin.table("users").select("id").eq("phoneNumber", phone_number).maybe_single().execute()
        if existing_phone and existing_phone.data:
            raise HTTPException(status_code=400, detail="Phone number is already in use")

        role_res = supabase_admin.table("roles").select("id").eq("name", Roles.CANDIDATE).maybe_single().execute()
        role_data = role_res.data if role_res else None
        if not role_data:
            try:
                supabase_admin.table("roles").insert({
                    "name": Roles.CANDIDATE,
                    "description": "Job Applicant",
                }).execute()
            except Exception:
                logger.exception("Could not initialize the candidate role")
            role_res = supabase_admin.table("roles").select("id").eq("name", Roles.CANDIDATE).maybe_single().execute()
            role_data = role_res.data if role_res else None
        if not role_data:
            raise HTTPException(
                status_code=500,
                detail="Candidate role is not initialized. Verify the roles table and retry registration.",
            )

        # 3. Create user in Supabase Auth
        try:
            auth_res = supabase_admin.auth.admin.create_user({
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
                raise HTTPException(status_code=400, detail="Failed to create auth user")
        except Exception as err:
            logger.error(f"Supabase auth creation failed: {err}")
            raise HTTPException(status_code=400, detail=str(err))

        # 4. Sign in to get session tokens
        session_data = None
        try:
            session_data = create_supabase_auth_client().auth.sign_in_with_password({
                "email": email,
                "password": password
            })
        except Exception as err:
            logger.warning(f"Could not immediately sign in new user: {err}")

        # 6. Insert profile into users table
        user_res = supabase_admin.table("users").insert({
            "email": email,
            "fullName": full_name,
            "phoneNumber": phone_number,
            "roleId": role_data["id"]
        }).execute()

        new_user = user_res.data[0] if user_res.data else None
        if not new_user:
            raise HTTPException(status_code=500, detail="Failed to save user profile")

        # 7. Create candidate record
        cand_res = supabase_admin.table("candidates").insert({
            "userId": new_user["id"],
            "membershipType": membership_type or "Non-Premium"
        }).execute()

        candidate = cand_res.data[0] if cand_res.data else None
        if not candidate:
            raise HTTPException(status_code=500, detail="Failed to create candidate profile")

        file_path = ""
        local_file_path = ""
        try:
            file_path, file_name, content_type = store_resume(file_bytes, file_name, candidate["id"])
            uploads_dir = os.path.join(os.getcwd(), "uploads")
            os.makedirs(uploads_dir, exist_ok=True)
            local_file_path = os.path.join(
                uploads_dir,
                f"{candidate['id']}_{time.time_ns()}_resume{os.path.splitext(file_name)[1].lower()}",
            )
            with open(local_file_path, "wb") as resume_file:
                resume_file.write(file_bytes)

            resume_res = supabase_admin.table("resumes").insert({
                "candidateId": candidate["id"],
                "filePath": file_path,
                "fileName": file_name,
                "fileType": content_type,
                "parsedData": json.dumps({"experience": 3, "roleMatch": 50, "confidence": 50, "skills": []})
            }).execute()
            if not resume_res.data:
                raise HTTPException(status_code=500, detail="Could not save resume details.")
        except Exception:
            remove_stored_resume(file_path)
            if local_file_path and os.path.exists(local_file_path):
                try:
                    os.remove(local_file_path)
                except OSError:
                    logger.exception("Could not remove temporary resume after registration failure")
            try:
                supabase_admin.table("candidates").delete().eq("id", candidate["id"]).execute()
            except Exception:
                logger.exception("Could not remove candidate profile after resume upload failure")
            try:
                supabase_admin.table("users").delete().eq("id", new_user["id"]).execute()
            except Exception:
                logger.exception("Could not remove user profile after resume upload failure")
            try:
                supabase_admin.auth.admin.delete_user(auth_user.id)
            except Exception:
                logger.exception("Could not remove auth user after resume upload failure")
            raise

        # 11. Async background AI parsing
        asyncio.create_task(AuthService._process_register_resume_parsing_async(
            candidate_id=candidate["id"],
            local_file_path=local_file_path,
            file_name=file_name,
            file_path=file_path
        ))

        # 12. Send registration email
        try:
            EmailService.send_registration_email(full_name, email)
        except Exception as email_err:
            logger.error(f"Failed to send registration email: {email_err}")

        # 13. Audit log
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
    async def _process_register_resume_parsing_async(candidate_id: int, local_file_path: str, file_name: str, file_path: str):
        logger.info(f"[BACKGROUND] Starting resume parsing for new candidate ID {candidate_id}...")
        try:
            ai_result = await AIService.parse_resume(local_file_path, file_name)
        except Exception as e:
            logger.error(f"[BACKGROUND] AI parsing error, using fallback: {e}")
            ai_result = {
                "experience": 3,
                "roleMatch": 50,
                "confidence": 50,
                "skills": [{"name": "Problem Solving", "rating": 5}]
            }
        finally:
            if file_path.startswith("http") and os.path.exists(local_file_path):
                try:
                    os.remove(local_file_path)
                except Exception:
                    pass

        # Update candidate metrics
        supabase_admin.table("candidates").update({
            "experienceYears": ai_result.get("experience", 3),
            "roleMatch": ai_result.get("roleMatch", 50),
            "confidence": ai_result.get("confidence", 50)
        }).eq("id", candidate_id).execute()

        # Update resume parsedData
        supabase_admin.table("resumes").update({
            "parsedData": json.dumps(ai_result)
        }).eq("candidateId", candidate_id).execute()

        # Link extracted skills
        extracted_skills = ai_result.get("skills", [])
        for skill_obj in extracted_skills:
            skill_name = skill_obj.get("name") if isinstance(skill_obj, dict) else str(skill_obj)
            rating_val = skill_obj.get("rating", 5) if isinstance(skill_obj, dict) else 5
            if not skill_name:
                continue

            skill_res = supabase_admin.table("skills").select("*").eq("name", skill_name).maybe_single().execute()
            skill_data = skill_res.data if skill_res else None
            if not skill_data:
                ins = supabase_admin.table("skills").insert({"name": skill_name}).execute()
                skill_data = ins.data[0] if ins.data else None

            if skill_data:
                skill_id = skill_data["id"]
                try:
                    supabase_admin.table("candidate_skills").insert({
                        "candidateId": candidate_id,
                        "skillId": skill_id
                    }).execute()
                    supabase_admin.table("skill_ratings").insert({
                        "candidateId": candidate_id,
                        "skillId": skill_id,
                        "rating": rating_val
                    }).execute()
                except Exception:
                    pass

    @staticmethod
    async def login_user(email: str, password: str, ip: Optional[str] = None) -> dict:
        try:
            session_data = create_supabase_auth_client().auth.sign_in_with_password({
                "email": email,
                "password": password
            })
            if not session_data or not session_data.user:
                raise HTTPException(status_code=401, detail="Invalid email or password")
        except HTTPException:
            raise
        except Exception as err:
            logger.warning(f"Login failed: {err}")
            raise HTTPException(status_code=401, detail="Invalid email or password")

        user_profile_res = supabase_admin.table("users").select("id, fullName, email, phoneNumber, roles(name)").eq("email", email).maybe_single().execute()
        user_profile = user_profile_res.data if user_profile_res else None
        if not user_profile:
            raise HTTPException(status_code=401, detail="User profile not found")

        role_name = user_profile.get("roles", {}).get("name") if isinstance(user_profile.get("roles"), dict) else "CANDIDATE"

        cand_res = supabase_admin.table("candidates").select("id, membershipType").eq("userId", user_profile["id"]).maybe_single().execute()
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
        if not refresh_token:
            raise HTTPException(status_code=400, detail="Refresh token is required")

        try:
            res = create_supabase_auth_client().auth.refresh_session(refresh_token)
            if not res or not res.session:
                raise HTTPException(status_code=403, detail="Invalid or expired refresh token")
            return {"accessToken": res.session.access_token}
        except HTTPException:
            raise
        except Exception:
            raise HTTPException(status_code=403, detail="Invalid or expired refresh token")

    @staticmethod
    async def process_forgot_password(email: str, ip: Optional[str] = None) -> bool:
        user_res = supabase_admin.table("users").select("id").eq("email", email).maybe_single().execute()
        user = user_res.data if user_res else None
        if not user:
            return True

        try:
            link_res = supabase_admin.auth.admin.generate_link({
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
                EmailService.send_password_reset_email(email, action_link)
                AuditService.log(user["id"], "FORGOT_PASSWORD_REQUEST", ip, f"Password reset requested for {email}")
        except Exception as err:
            logger.error(f"Forgot password failed: {err}")
            raise HTTPException(status_code=500, detail="Failed to process password reset")

        return True

    @staticmethod
    async def change_user_password(supabase_uid: str, user_id: int, new_password: str, ip: Optional[str] = None) -> bool:
        try:
            supabase_admin.auth.admin.update_user_by_id(supabase_uid, {
                "password": new_password
            })
            AuditService.log(user_id, "CHANGE_PASSWORD", ip, "User changed password")
            return True
        except Exception as err:
            logger.error(f"Change password failed: {err}")
            raise HTTPException(status_code=500, detail="Failed to update password")
