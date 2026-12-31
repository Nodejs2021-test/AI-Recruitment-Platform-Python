import asyncio
import json
import logging
import os
from typing import Optional
from fastapi import HTTPException
from app.core.concurrency import run_query
from app.core.config import settings
from app.core.database import supabase_admin
from app.core.security import forget_user
from app.models.enums import ApplicationStatus, Roles
from app.repositories.application_repository import application_repository, status_log_repository
from app.repositories.assessment_repository import answer_repository, assessment_repository, question_repository, result_repository
from app.repositories.audit_repository import audit_log_repository
from app.repositories.candidate_repository import candidate_repository, resume_repository
from app.repositories.interview_repository import interview_repository, interview_slot_repository, reminder_log_repository
from app.repositories.skill_repository import candidate_skill_repository, skill_rating_repository
from app.repositories.user_repository import user_repository
from app.services.ai import AIService
from app.services.audit_service import AuditService
from app.services.cv_analysis_service import analysis_summary, analyse_cv, is_current, stored_analysis, try_analyse_cv
from app.services.skill_service import save_candidate_skills, unique_skill_ratings
from app.utils.resume_files import (
    candidate_metrics,
    read_stored_resume,
    remove_stored_resume,
    remove_temp_file,
    resume_access,
    resume_storage_key,
    store_resume,
    validate_resume_upload,
    write_temp_file,
)
from app.utils.skill_names import skill_key

logger = logging.getLogger("candidate_service")

# Skills can only be rated before the assessment is generated from them.
RATEABLE_STATUSES = (
    ApplicationStatus.APPLIED, ApplicationStatus.CV_ANALYZED, ApplicationStatus.SKILL_RATED,
)


class CandidateService:
    @staticmethod
    def _annotate_resume_availability(resumes: list[dict]) -> bool:
        available_resume_found = False
        for resume in resumes:
            if available_resume_found:
                resume["available"] = False
                resume["downloadUrl"] = None
                continue
            resume["available"], resume["downloadUrl"] = resume_access(resume)
            available_resume_found = resume["available"]
        return available_resume_found

    @staticmethod
    async def _store_analysis(candidate_id: int, resume_id: int, analysis: dict) -> None:
        await resume_repository.update({
            "parsedData": json.dumps(analysis)
        }, id=resume_id)
        metrics = candidate_metrics(analysis)
        if metrics:
            await candidate_repository.update(metrics, id=candidate_id)
        await save_candidate_skills(candidate_id, analysis.get("skills"))

    @staticmethod
    async def _newest_available_resume(candidate_id: int) -> tuple[Optional[dict], bytes]:
        res = await run_query(resume_repository.table().select("*").eq("candidateId", candidate_id).order("id", desc=True))
        for resume in res.data or []:
            try:
                return resume, await asyncio.to_thread(read_stored_resume, resume)
            except HTTPException as err:
                if err.status_code != 409:
                    raise
                logger.warning("Stored resume %s is unavailable for candidate %s", resume.get("id"), candidate_id)
        return None, b""

    @staticmethod
    async def reanalyse_cv(user_id: int, application_id: Optional[int] = None, ip: Optional[str] = None) -> dict:
        """Run a failed CV analysis again. An AI failure is reported to the caller and changes nothing."""
        candidate = await candidate_repository.find_one("id", userId=user_id)
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")
        application = None
        if application_id is not None:
            application = await application_repository.find_one("id, candidateId, status", id=application_id)
            if not application or application.get("candidateId") != candidate["id"]:
                raise HTTPException(status_code=404, detail="Application not found")
            if application.get("status") not in RATEABLE_STATUSES:
                raise HTTPException(status_code=409, detail="Skills can no longer be changed for this application")

        resume, file_bytes = await CandidateService._newest_available_resume(candidate["id"])
        if not resume:
            raise HTTPException(status_code=409, detail="No available CV was found. Please upload a new CV.")
        analysis = stored_analysis(resume)
        if not is_current(analysis):
            analysis = await analyse_cv(file_bytes, resume.get("fileName") or "")
            await CandidateService._store_analysis(candidate["id"], resume["id"], analysis)
        if application:
            await save_candidate_skills(candidate["id"], analysis.get("skills"), application["id"])
        AuditService.log(user_id, "ANALYZE_CV", ip, f"Analysed CV: {resume.get('fileName')}")
        return {"message": "Your CV was analysed.", "skills": analysis.get("skills") or []}

    @staticmethod
    async def update_candidate_cv(file_bytes: bytes, file_name: str, content_type: str, user_id: int, ip: Optional[str] = None) -> dict:
        file_name, content_type = validate_resume_upload(file_bytes, file_name)
        candidate = await candidate_repository.find_one(userId=user_id)
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        file_path, file_name, content_type = await asyncio.to_thread(
            store_resume, file_bytes, file_name, candidate["id"]
        )
        ai_result = await try_analyse_cv(file_bytes, file_name)

        try:
            resume_res = await resume_repository.insert({
                "candidateId": candidate["id"],
                "filePath": file_path,
                "fileName": file_name,
                "fileType": content_type,
                "parsedData": json.dumps(ai_result)
            })
            if not resume_res:
                raise HTTPException(status_code=500, detail="Could not save resume details.")
        except Exception:
            await asyncio.to_thread(remove_stored_resume, file_path)
            raise

        metrics = candidate_metrics(ai_result)
        if metrics:
            await candidate_repository.update(metrics, id=candidate["id"])
        try:
            await save_candidate_skills(candidate["id"], ai_result.get("skills"))
        except Exception:
            logger.exception("CV was saved, but its skills could not be stored")

        AuditService.log(user_id, "UPDATE_CV", ip, f"Updated candidate resume: {file_name}")
        return {
            "message": (
                "CV updated and parsed successfully" if ai_result.get("analysisStatus") != "FAILED"
                else f"Your CV was saved, but it could not be analysed. {ai_result['errorMessage']}"
            ),
            "parsedData": ai_result
        }

    @staticmethod
    async def _cv_skills(candidate_id: int) -> dict:
        analysis = stored_analysis(await resume_repository.latest(candidate_id, "id, parsedData"))
        if not is_current(analysis):
            return {}
        return {skill_key(skill["name"]): skill for skill in analysis.get("skills") or []}

    @staticmethod
    async def get_candidate_profile(user_id: int) -> dict:
        profile_query = """
            *,
            user:users(id, email, fullName, phoneNumber),
            resumes:resumes(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            interviewSlots:interview_slots(*)
        """
        profile = await candidate_repository.find_one(profile_query, userId=user_id)
        if not profile:
            try:
                await candidate_repository.insert({"userId": user_id})
            except Exception:
                logger.exception("Could not create missing candidate profile for user %s", user_id)
            profile = await candidate_repository.find_one(profile_query, userId=user_id)
        if not profile:
            raise HTTPException(status_code=404, detail="Candidate profile is not available. Please contact support.")
        resumes = profile.get("resumes") or []
        resumes.sort(key=lambda resume: resume.get("id", 0), reverse=True)
        profile["resumes"] = resumes
        profile["cvAnalysis"] = analysis_summary(resumes[0] if resumes else None)
        # Ratings that belong to one application are shown with that application, not on the profile.
        ratings = profile.get("skillRatings") or []
        profile["skillRatings"] = unique_skill_ratings([r for r in ratings if r.get("applicationId") is None] or ratings)
        profile["resumeAvailable"] = await asyncio.to_thread(CandidateService._annotate_resume_availability, resumes)
        return profile

    @staticmethod
    async def update_candidate_profile(user_id: int, supabase_uid: str, full_name: str, phone_number: str, ip: Optional[str] = None) -> dict:
        name_clean = full_name.strip()
        if not name_clean:
            raise HTTPException(status_code=400, detail="Enter your full name")
        phone_check = await run_query(user_repository.table().select("id").eq("phoneNumber", phone_number).neq("id", user_id).limit(1))
        if phone_check.data:
            raise HTTPException(status_code=400, detail="Phone number is already in use by another account")

        user_update = await user_repository.update({
            "fullName": name_clean,
            "phoneNumber": phone_number
        }, id=user_id)

        try:
            await asyncio.to_thread(supabase_admin.auth.admin.update_user_by_id, supabase_uid, {
                "user_metadata": {
                    "fullName": name_clean,
                    "phoneNumber": phone_number
                }
            })
        except Exception as e:
            logger.warning(f"Could not update Auth user metadata: {e}")

        forget_user(user_id)
        AuditService.log(user_id, "UPDATE_PROFILE", ip, "Candidate updated profile")
        updated = user_update[0] if user_update else {}
        return {key: updated.get(key) for key in ("id", "email", "fullName", "phoneNumber")}

    @staticmethod
    async def upgrade_candidate(user_id: int, ip: Optional[str] = None) -> dict:
        if not settings.PREMIUM_SELF_UPGRADE_ENABLED:
            raise HTTPException(status_code=403, detail="Premium membership is not available yet")
        candidate = await candidate_repository.find_one(userId=user_id)
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        res = await candidate_repository.update({
            "membershipType": "Premium"
        }, id=candidate["id"])

        AuditService.log(user_id, "UPGRADE_PREMIUM", ip, "Upgraded candidate membership to Premium")
        return res[0] if res else {}

    @staticmethod
    async def delete_candidate_account(user_id: int, supabase_uid: str, ip: Optional[str] = None) -> dict:
        candidate = await candidate_repository.find_one(userId=user_id)
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        candidate_id = candidate["id"]

        # 1. Clean up storage files
        resumes_res = await run_query(resume_repository.table().select("*").eq("candidateId", candidate_id))
        resumes = resumes_res.data or []
        for r in resumes:
            fp = r.get("filePath", "")
            if resume_storage_key(fp):
                await asyncio.to_thread(remove_stored_resume, fp)
            else:
                lp = os.path.join(os.getcwd(), "uploads", os.path.basename(fp))
                if os.path.exists(lp):
                    try:
                        os.remove(lp)
                    except OSError:
                        logger.exception("Could not remove local resume file %s", lp)

        # 2. Cascade delete database records
        apps_res = await run_query(application_repository.table().select("id").eq("candidateId", candidate_id))
        app_ids = [a["id"] for a in (apps_res.data or [])]

        if app_ids:
            assessments_res = await run_query(assessment_repository.table().select("id").in_("applicationId", app_ids))
            ass_ids = [ass["id"] for ass in (assessments_res.data or [])]
            if ass_ids:
                await run_query(answer_repository.table().delete().in_("assessmentId", ass_ids))
                await run_query(question_repository.table().delete().in_("assessmentId", ass_ids))
                await run_query(assessment_repository.table().delete().in_("id", ass_ids))

            await run_query(result_repository.table().delete().in_("applicationId", app_ids))
            await run_query(status_log_repository.table().delete().in_("applicationId", app_ids))

            interviews_res = await run_query(interview_repository.table().select("id").in_("applicationId", app_ids))
            interview_ids = [i["id"] for i in (interviews_res.data or [])]
            if interview_ids:
                await run_query(reminder_log_repository.table().delete().in_("interviewId", interview_ids))
                await run_query(interview_repository.table().delete().in_("id", interview_ids))

            await run_query(application_repository.table().delete().in_("id", app_ids))

        await interview_slot_repository.delete(candidateId=candidate_id)
        await skill_rating_repository.delete(candidateId=candidate_id)
        await candidate_skill_repository.delete(candidateId=candidate_id)
        await resume_repository.delete(candidateId=candidate_id)
        await candidate_repository.delete(id=candidate_id)
        await audit_log_repository.update({"userId": None}, userId=user_id)
        await user_repository.delete(id=user_id)

        # 3. Delete from Supabase Auth
        try:
            await asyncio.to_thread(supabase_admin.auth.admin.delete_user, supabase_uid)
        except Exception as err:
            logger.warning(f"Could not delete auth user: {err}")

        forget_user(user_id)
        AuditService.log(None, "DELETE_ACCOUNT", ip, f"Candidate userId: {user_id} deleted account permanently")
        return {"message": "Account permanently deleted successfully"}

    @staticmethod
    async def match_resume(file_bytes: Optional[bytes], file_name: Optional[str], job_description: str, user_id: int) -> dict:
        if file_bytes and file_name:
            file_name, _ = validate_resume_upload(file_bytes, file_name)
        else:
            candidate = await candidate_repository.find_one("id", userId=user_id)
            if not candidate:
                raise HTTPException(status_code=404, detail="Candidate profile not found")

            resume, file_bytes = await CandidateService._newest_available_resume(candidate["id"])
            file_name = (resume or {}).get("fileName") or ""
            if not file_bytes:
                raise HTTPException(
                    status_code=409,
                    detail="No available CV was found. Upload a new CV before analyzing.",
                )

        temp_path = await asyncio.to_thread(write_temp_file, file_bytes, file_name)
        try:
            return await AIService.analyze_and_match_resume(temp_path, job_description)
        finally:
            await asyncio.to_thread(remove_temp_file, temp_path)

    @staticmethod
    async def optimize_resume(job_description: str, original_resume_text: str) -> dict:
        return await AIService.generate_optimized_resume(job_description, original_resume_text)

    @staticmethod
    async def get_local_resume(resume_id: int, user: dict) -> tuple[bytes, dict]:
        """Read a resume kept on the server's disk (older uploads) for its owner or for HR."""
        resume = await resume_repository.find_one("*, candidate:candidates(userId)", id=resume_id)
        is_staff = user["role"] in (Roles.HR, Roles.ADMIN)
        if not resume or not (is_staff or (resume.get("candidate") or {}).get("userId") == user["id"]):
            raise HTTPException(status_code=404, detail="Resume not found")
        return await asyncio.to_thread(read_stored_resume, resume), resume
