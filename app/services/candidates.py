import os
import json
import time
import asyncio
import logging
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.config import settings
from app.core.constants import ApplicationStatus
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.resume_files import (
    read_stored_resume,
    remove_stored_resume,
    resume_access,
    resume_storage_key,
    store_resume,
    validate_resume_upload,
)

logger = logging.getLogger("candidate_service")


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
    async def apply_for_job(job_id: int, user_id: int, ip: Optional[str] = None) -> dict:
        cand_res = supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            c_ins = supabase_admin.table("candidates").insert({"userId": user_id}).execute()
            candidate = c_ins.data[0] if c_ins.data else None

        if not candidate:
            raise HTTPException(status_code=500, detail="Candidate profile error")

        existing_app_res = supabase_admin.table("applications").select("id").eq("candidateId", candidate["id"]).eq("jobId", job_id).maybe_single().execute()
        if existing_app_res and existing_app_res.data:
            raise HTTPException(status_code=400, detail="You have already applied for this job")

        job_res = supabase_admin.table("jobs").select("*").eq("id", job_id).maybe_single().execute()
        job = job_res.data if job_res else None
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        resume_res = supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).execute()
        resumes = resume_res.data or []
        resume = None
        temp_path = ""
        uploads_dir = os.path.join(os.getcwd(), "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        for stored_resume in resumes:
            try:
                file_bytes = read_stored_resume(stored_resume)
                extension = os.path.splitext(stored_resume.get("fileName") or "")[1].lower()
                temp_path = os.path.join(
                    uploads_dir,
                    f"{candidate['id']}_{time.time_ns()}_apply{extension}",
                )
                with open(temp_path, "wb") as resume_file:
                    resume_file.write(file_bytes)
                resume = stored_resume
                break
            except HTTPException as err:
                if err.status_code != 409:
                    raise
                logger.warning(
                    "Stored resume %s is unavailable for candidate %s",
                    stored_resume.get("id"),
                    candidate["id"],
                )

        if not resume:
            raise HTTPException(
                status_code=409,
                detail="No available CV was found. Upload a new CV before applying.",
            )

        try:
            app_res = supabase_admin.table("applications").insert({
                "candidateId": candidate["id"],
                "jobId": job_id,
                "status": ApplicationStatus.APPLIED
            }).execute()
        except Exception:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    logger.exception("Could not remove temporary resume after failed application insert")
            raise
        application = app_res.data[0] if app_res.data else None
        if not application:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    logger.exception("Could not remove temporary resume after empty application insert")
            raise HTTPException(status_code=500, detail="Failed to create application")

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application["id"],
            "previousStatus": ApplicationStatus.APPLIED,
            "newStatus": ApplicationStatus.APPLIED,
            "changedById": user_id,
            "notes": "Initial job application submitted."
        }).execute()

        # Fetch candidate user details for test invitation email
        user_res = supabase_admin.table("users").select("*").eq("id", user_id).single().execute()
        cand_user = user_res.data

        # Background analysis
        asyncio.create_task(CandidateService._process_resume_analysis_async(
            application_id=application["id"],
            candidate=candidate,
            job=job,
            job_id=job_id,
            temp_path=temp_path,
            user_id=user_id,
            ip=ip,
            cand_user=cand_user
        ))

        return {
            "message": "Application submitted successfully. Resume analysis processing in background.",
            "applicationId": application["id"],
            "status": ApplicationStatus.APPLIED
        }

    @staticmethod
    async def _process_resume_analysis_async(
        application_id: int,
        candidate: dict,
        job: dict,
        job_id: int,
        temp_path: str,
        user_id: int,
        ip: Optional[str],
        cand_user: Optional[dict]
    ):
        logger.info(f"[BACKGROUND] Starting resume analysis for Application {application_id}...")
        try:
            if temp_path and os.path.exists(temp_path):
                ai_result = await AIService.analyze_resume(temp_path, job)
            else:
                ai_result = {
                    "experience": candidate.get("experienceYears", 3),
                    "roleMatch": candidate.get("roleMatch", 60),
                    "confidence": candidate.get("confidence", 50),
                    "skills": [{"name": "Problem Solving", "rating": 6}]
                }
        except Exception as e:
            logger.error(f"[BACKGROUND] AI matching error: {e}")
            ai_result = {
                "experience": candidate.get("experienceYears", 3),
                "roleMatch": candidate.get("roleMatch", 60),
                "confidence": candidate.get("confidence", 50),
                "skills": [{"name": "Problem Solving", "rating": 6}]
            }
        finally:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

        extracted_skills = ai_result.get("skills", [])
        skill_names = []
        for s in extracted_skills:
            name = s.get("name", "") if isinstance(s, dict) else str(s)
            rating = s.get("rating", 5) if isinstance(s, dict) else 5
            if not name:
                continue
            skill_names.append(name)

            sk_res = supabase_admin.table("skills").select("*").eq("name", name).maybe_single().execute()
            sk = sk_res.data if sk_res else None
            if not sk:
                ins = supabase_admin.table("skills").insert({"name": name}).execute()
                sk = ins.data[0] if ins.data else None

            if sk:
                try:
                    supabase_admin.table("candidate_skills").upsert({
                        "candidateId": candidate["id"],
                        "applicationId": application_id,
                        "skillId": sk["id"]
                    }, on_conflict="applicationId,skillId").execute()
                    supabase_admin.table("skill_ratings").upsert({
                        "candidateId": candidate["id"],
                        "applicationId": application_id,
                        "skillId": sk["id"],
                        "rating": rating
                    }, on_conflict="applicationId,skillId").execute()
                except Exception:
                    pass

        supabase_admin.table("applications").update({
            "status": ApplicationStatus.CV_ANALYZED
        }).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": ApplicationStatus.APPLIED,
            "newStatus": ApplicationStatus.CV_ANALYZED,
            "changedById": user_id,
            "notes": f"Resume parsed against job requirements. Extracted: {', '.join(skill_names)}"
        }).execute()

        AuditService.log(user_id, "APPLY_JOB", ip, f"Applied to job {job.get('title')} (ID: {job_id}). CV Analyzed.")

        if cand_user and cand_user.get("email"):
            test_link = f"{settings.FRONTEND_URL}/assessment/{application_id}"
            try:
                EmailService.send_test_invitation_email(
                    cand_user.get("fullName", "Candidate"),
                    cand_user["email"],
                    job.get("title", "Position"),
                    test_link
                )
            except Exception as email_err:
                logger.error(f"Failed to send test invitation email: {email_err}")

        logger.info(f"[BACKGROUND] Application {application_id} analysis complete.")

    @staticmethod
    async def update_candidate_cv(file_bytes: bytes, file_name: str, content_type: str, user_id: int, ip: Optional[str] = None) -> dict:
        file_name, content_type = validate_resume_upload(file_bytes, file_name)
        cand_res = supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        file_path, file_name, content_type = store_resume(file_bytes, file_name, candidate["id"])
        uploads_dir = os.path.join(os.getcwd(), "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        local_file_path = os.path.join(
            uploads_dir,
            f"{candidate['id']}_{time.time_ns()}_resume{os.path.splitext(file_name)[1].lower()}",
        )
        try:
            with open(local_file_path, "wb") as resume_file:
                resume_file.write(file_bytes)
        except OSError as err:
            remove_stored_resume(file_path)
            logger.exception("Could not create temporary resume for parsing")
            raise HTTPException(status_code=500, detail="Could not process the uploaded CV.") from err

        try:
            ai_result = await AIService.parse_resume(local_file_path, file_name)
        except Exception as err:
            logger.error(f"AI parsing error: {err}")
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

        try:
            resume_res = supabase_admin.table("resumes").insert({
                "candidateId": candidate["id"],
                "filePath": file_path,
                "fileName": file_name,
                "fileType": content_type,
                "parsedData": json.dumps(ai_result)
            }).execute()
            if not resume_res.data:
                raise HTTPException(status_code=500, detail="Could not save resume details.")
        except Exception:
            remove_stored_resume(file_path)
            if os.path.exists(local_file_path):
                try:
                    os.remove(local_file_path)
                except OSError:
                    logger.exception("Could not remove temporary resume after database insert failure")
            raise

        supabase_admin.table("candidates").update({
            "experienceYears": ai_result.get("experience", 3),
            "roleMatch": ai_result.get("roleMatch", 50),
            "confidence": ai_result.get("confidence", 50)
        }).eq("id", candidate["id"]).execute()

        extracted_skills = ai_result.get("skills", [])
        for skill_obj in extracted_skills:
            skill_name = skill_obj.get("name") if isinstance(skill_obj, dict) else str(skill_obj)
            rating_val = skill_obj.get("rating", 5) if isinstance(skill_obj, dict) else 5
            if not skill_name:
                continue

            sk_res = supabase_admin.table("skills").select("*").eq("name", skill_name).maybe_single().execute()
            sk = sk_res.data if sk_res else None
            if not sk:
                ins = supabase_admin.table("skills").insert({"name": skill_name}).execute()
                sk = ins.data[0] if ins.data else None

            if sk:
                try:
                    supabase_admin.table("candidate_skills").insert({
                        "candidateId": candidate["id"],
                        "skillId": sk["id"]
                    }).execute()
                    supabase_admin.table("skill_ratings").insert({
                        "candidateId": candidate["id"],
                        "skillId": sk["id"],
                        "rating": rating_val
                    }).execute()
                except Exception:
                    pass

        AuditService.log(user_id, "UPDATE_CV", ip, f"Updated candidate resume: {file_name}")
        return {
            "message": "CV updated and parsed successfully",
            "parsedData": ai_result
        }

    @staticmethod
    async def rate_candidate_skills(application_id: int, ratings: List[Any], user_id: int, ip: Optional[str] = None) -> dict:
        app_res = supabase_admin.table("applications").select("*, candidate:candidates(userId)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        cand = application.get("candidate", {})
        cand_user_id = cand.get("userId") if isinstance(cand, dict) else None
        if cand_user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

        supabase_admin.table("skill_ratings").delete().eq("applicationId", application_id).execute()
        supabase_admin.table("candidate_skills").delete().eq("applicationId", application_id).execute()

        for item in ratings:
            skill_name = getattr(item, "skillName", None) or (item.get("skillName") if isinstance(item, dict) else "")
            rating_raw = getattr(item, "rating", None) or (item.get("rating") if isinstance(item, dict) else 5)
            try:
                score_val = int(rating_raw)
            except Exception:
                continue

            if score_val <= 5:
                score_val = score_val * 2

            sk_res = supabase_admin.table("skills").select("*").eq("name", skill_name).maybe_single().execute()
            sk = sk_res.data if sk_res else None
            if not sk:
                ins = supabase_admin.table("skills").insert({"name": skill_name}).execute()
                sk = ins.data[0] if ins.data else None

            if sk:
                try:
                    supabase_admin.table("candidate_skills").upsert({
                        "candidateId": application["candidateId"],
                        "applicationId": application_id,
                        "skillId": sk["id"]
                    }, on_conflict="applicationId,skillId").execute()
                    supabase_admin.table("skill_ratings").upsert({
                        "candidateId": application["candidateId"],
                        "applicationId": application_id,
                        "skillId": sk["id"],
                        "rating": score_val
                    }, on_conflict="applicationId,skillId").execute()
                except Exception:
                    pass

        previous_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("applications").update({
            "status": ApplicationStatus.SKILL_RATED
        }).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": previous_status,
            "newStatus": ApplicationStatus.SKILL_RATED,
            "changedById": user_id,
            "notes": "Candidate completed skill self-ratings."
        }).execute()

        AuditService.log(user_id, "RATE_SKILLS", ip, f"Rated skills for application ID: {application_id}")
        return {
            "message": "Skills rated successfully",
            "status": ApplicationStatus.SKILL_RATED
        }

    @staticmethod
    async def get_candidate_profile(user_id: int) -> dict:
        profile_query = """
            *,
            user:users(*),
            resumes:resumes(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            interviewSlots:interview_slots(*)
        """
        cand_res = supabase_admin.table("candidates").select(profile_query).eq("userId", user_id).maybe_single().execute()
        profile = cand_res.data if cand_res else None
        if not profile:
            try:
                supabase_admin.table("candidates").insert({"userId": user_id}).execute()
            except Exception:
                logger.exception("Could not create missing candidate profile for user %s", user_id)
            cand_res = supabase_admin.table("candidates").select(profile_query).eq("userId", user_id).maybe_single().execute()
            profile = cand_res.data if cand_res else None
        if not profile:
            raise HTTPException(status_code=404, detail="Candidate profile is not available. Please contact support.")
        resumes = profile.get("resumes") or []
        resumes.sort(key=lambda resume: resume.get("id", 0), reverse=True)
        profile["resumes"] = resumes
        profile["resumeAvailable"] = CandidateService._annotate_resume_availability(resumes)
        return profile

    @staticmethod
    async def update_candidate_profile(user_id: int, supabase_uid: str, full_name: str, phone_number: str, ip: Optional[str] = None) -> dict:
        name_clean = full_name.strip()
        phone_check = supabase_admin.table("users").select("id").eq("phoneNumber", phone_number).neq("id", user_id).maybe_single().execute()
        if phone_check and phone_check.data:
            raise HTTPException(status_code=400, detail="Phone number is already in use by another account")

        user_update = supabase_admin.table("users").update({
            "fullName": name_clean,
            "phoneNumber": phone_number
        }).eq("id", user_id).execute()

        try:
            supabase_admin.auth.admin.update_user_by_id(supabase_uid, {
                "user_metadata": {
                    "fullName": name_clean,
                    "phoneNumber": phone_number
                }
            })
        except Exception as e:
            logger.warning(f"Could not update Auth user metadata: {e}")

        AuditService.log(user_id, "UPDATE_PROFILE", ip, "Candidate updated profile")
        return user_update.data[0] if user_update.data else {}

    @staticmethod
    async def upgrade_candidate(user_id: int, ip: Optional[str] = None) -> dict:
        cand_res = supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        res = supabase_admin.table("candidates").update({
            "membershipType": "Premium"
        }).eq("id", candidate["id"]).execute()

        AuditService.log(user_id, "UPGRADE_PREMIUM", ip, "Upgraded candidate membership to Premium")
        return res.data[0] if res.data else {}

    @staticmethod
    async def delete_candidate_account(user_id: int, supabase_uid: str, ip: Optional[str] = None) -> dict:
        cand_res = supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        candidate_id = candidate["id"]

        # 1. Clean up storage files
        resumes_res = supabase_admin.table("resumes").select("*").eq("candidateId", candidate_id).execute()
        resumes = resumes_res.data or []
        for r in resumes:
            fp = r.get("filePath", "")
            if resume_storage_key(fp):
                remove_stored_resume(fp)
            else:
                lp = os.path.join(os.getcwd(), "uploads", os.path.basename(fp))
                if os.path.exists(lp):
                    try:
                        os.remove(lp)
                    except OSError:
                        logger.exception("Could not remove local resume file %s", lp)

        # 2. Cascade delete database records
        apps_res = supabase_admin.table("applications").select("id").eq("candidateId", candidate_id).execute()
        app_ids = [a["id"] for a in (apps_res.data or [])]

        if app_ids:
            assessments_res = supabase_admin.table("assessments").select("id").in_("applicationId", app_ids).execute()
            ass_ids = [ass["id"] for ass in (assessments_res.data or [])]
            if ass_ids:
                supabase_admin.table("answers").delete().in_("assessmentId", ass_ids).execute()
                supabase_admin.table("questions").delete().in_("assessmentId", ass_ids).execute()
                supabase_admin.table("assessments").delete().in_("id", ass_ids).execute()

            supabase_admin.table("results").delete().in_("applicationId", app_ids).execute()
            supabase_admin.table("candidate_status_logs").delete().in_("applicationId", app_ids).execute()

            interviews_res = supabase_admin.table("interviews").select("id").in_("applicationId", app_ids).execute()
            interview_ids = [i["id"] for i in (interviews_res.data or [])]
            if interview_ids:
                supabase_admin.table("reminder_logs").delete().in_("interviewId", interview_ids).execute()
                supabase_admin.table("interviews").delete().in_("id", interview_ids).execute()

            supabase_admin.table("applications").delete().in_("id", app_ids).execute()

        supabase_admin.table("interview_slots").delete().eq("candidateId", candidate_id).execute()
        supabase_admin.table("skill_ratings").delete().eq("candidateId", candidate_id).execute()
        supabase_admin.table("candidate_skills").delete().eq("candidateId", candidate_id).execute()
        supabase_admin.table("resumes").delete().eq("candidateId", candidate_id).execute()
        supabase_admin.table("candidates").delete().eq("id", candidate_id).execute()
        supabase_admin.table("audit_logs").update({"userId": None}).eq("userId", user_id).execute()
        supabase_admin.table("users").delete().eq("id", user_id).execute()

        # 3. Delete from Supabase Auth
        try:
            supabase_admin.auth.admin.delete_user(supabase_uid)
        except Exception as err:
            logger.warning(f"Could not delete auth user: {err}")

        AuditService.log(None, "DELETE_ACCOUNT", ip, f"Candidate userId: {user_id} deleted account permanently")
        return {"message": "Account permanently deleted successfully"}

    @staticmethod
    async def get_candidate_applications(user_id: int) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []

        apps_res = supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            skill_ratings:skill_ratings(*, skill:skills(*)),
            assessments:assessments(*, questions:questions(*), answers:answers(*)),
            results:results(*),
            interviews:interviews(*)
        """).eq("candidateId", candidate["id"]).order("createdAt", desc=True).execute()

        apps = apps_res.data or []
        for app in apps:
            job = app.get("job")
            if job and isinstance(job.get("requiredSkills"), str):
                try:
                    job["requiredSkills"] = json.loads(job["requiredSkills"])
                except Exception:
                    job["requiredSkills"] = []
        return apps

    @staticmethod
    async def generate_rejection_feedback(application_id: int, user_id: int) -> str:
        app_res = supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            candidate:candidates(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            results:results(*),
            assessments:assessments(*, questions:questions(*), answers:answers(*))
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        if application.get("candidate", {}).get("userId") != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

        is_rejected = application.get("status") in (ApplicationStatus.REJECTED, "ASSESSMENT_FAILED")
        if not is_rejected:
            raise HTTPException(status_code=400, detail="Feedback is only available for rejected or failed applications")

        if application.get("rejectedFeedback"):
            return application["rejectedFeedback"]

        job = application.get("job", {})
        job_title = job.get("title", "Position")
        job_description = job.get("description", "")
        required_skills = str(job.get("requiredSkills", ""))

        skill_ratings = ", ".join([
            f"{sr.get('skill', {}).get('name', 'Skill')}: {sr.get('rating', 0)}/10"
            for sr in (application.get("skillRatings") or [])
        ]) or "N/A"

        results = application.get("results", [])
        first_result = results[0] if results else None
        assessment_context = "Candidate did not complete technical assessment."
        if first_result:
            assessment_context = f"Score: {first_result.get('finalScore')}%. Breakdown: {first_result.get('skillScores')}. Report: {first_result.get('reportJson')}"

        feedback = await AIService.generate_rejection_feedback(
            job_title=job_title,
            job_description=job_description,
            required_skills=required_skills,
            skill_ratings=skill_ratings,
            assessment_context=assessment_context
        )

        supabase_admin.table("applications").update({
            "rejectedFeedback": feedback
        }).eq("id", application_id).execute()

        return feedback

    @staticmethod
    async def match_resume(file_bytes: Optional[bytes], file_name: Optional[str], job_description: str, user_id: int) -> dict:
        uploads_dir = os.path.join(os.getcwd(), "uploads")
        os.makedirs(uploads_dir, exist_ok=True)
        local_file_path = ""
        should_cleanup = False

        if file_bytes and file_name:
            file_name, _ = validate_resume_upload(file_bytes, file_name)
            extension = os.path.splitext(file_name)[1].lower()
            local_file_path = os.path.join(uploads_dir, f"{user_id}_{time.time_ns()}_match{extension}")
            with open(local_file_path, "wb") as f:
                f.write(file_bytes)
            should_cleanup = True
        else:
            cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).single().execute()
            candidate = cand_res.data
            if not candidate:
                raise HTTPException(status_code=404, detail="Candidate profile not found")

            resume_res = supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).execute()
            resumes = resume_res.data or []
            resume = next(
                (item for item in resumes if resume_access(item)[0]),
                None,
            )
            if not resume:
                raise HTTPException(
                    status_code=409,
                    detail="No available CV was found. Upload a new CV before analyzing.",
                )

            data_bytes = read_stored_resume(resume)
            extension = os.path.splitext(resume.get("fileName") or "")[1].lower()
            local_file_path = os.path.join(
                uploads_dir,
                f"{user_id}_{time.time_ns()}_temp_match{extension}",
            )
            with open(local_file_path, "wb") as resume_file:
                resume_file.write(data_bytes)
            should_cleanup = True

        try:
            return await AIService.analyze_and_match_resume(local_file_path, job_description)
        finally:
            if should_cleanup and local_file_path and os.path.exists(local_file_path):
                try:
                    os.remove(local_file_path)
                except Exception:
                    pass

    @staticmethod
    async def optimize_resume(job_description: str, original_resume_text: str) -> dict:
        return await AIService.generate_optimized_resume(job_description, original_resume_text)

    @staticmethod
    async def get_applicants_list() -> List[dict]:
        res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(user:users(*)),
            job:jobs(*),
            results:results(*)
        """).order("createdAt", desc=True).execute()

        apps = res.data or []
        output = []
        for app in apps:
            cand_user = app.get("candidate", {}).get("user", {}) if isinstance(app.get("candidate"), dict) else {}
            job = app.get("job", {}) if isinstance(app.get("job"), dict) else {}
            output.append({
                "id": app["id"],
                "candidateId": app["candidateId"],
                "name": cand_user.get("fullName", ""),
                "email": cand_user.get("email", ""),
                "phone": cand_user.get("phoneNumber", ""),
                "appliedJob": job.get("title", ""),
                "jobId": app.get("jobId"),
                "score": app.get("score"),
                "recommendation": app.get("recommendation"),
                "status": app.get("status"),
                "createdAt": app.get("createdAt"),
            })
        return output

    @staticmethod
    async def get_applicant_details(application_id: int) -> dict:
        res = supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            candidate:candidates(
              *,
              user:users(*),
              resumes:resumes(*),
              interviewSlots:interview_slots(*)
            ),
            assessments:assessments(*, questions:questions(*), answers:answers(*)),
            results:results(*),
            statusLogs:candidate_status_logs(*),
            interviews:interviews(*)
        """).eq("id", application_id).single().execute()
        if not res.data:
            raise HTTPException(status_code=404, detail="Application not found")
        candidate = res.data.get("candidate")
        if isinstance(candidate, dict):
            resumes = candidate.get("resumes") or []
            resumes.sort(key=lambda resume: resume.get("id", 0), reverse=True)
        CandidateService._annotate_resume_availability(resumes)
        return res.data

    @staticmethod
    async def update_application_status(application_id: int, status: str, notes: Optional[str], hr_user_id: int, ip: Optional[str] = None) -> dict:
        app_res = supabase_admin.table("applications").select("*, candidate:candidates(user:users(*)), job:jobs(*)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        up_res = supabase_admin.table("applications").update({"status": status}).eq("id", application_id).execute()
        updated_app = up_res.data[0] if up_res.data else application

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": status,
            "changedById": hr_user_id,
            "notes": notes or "Status updated by HR."
        }).execute()

        AuditService.log(hr_user_id, "UPDATE_STATUS", ip, f"Updated application {application_id} status from {prev_status} to {status}")

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position") if isinstance(application.get("job"), dict) else "Position"

        if status == ApplicationStatus.SHORTLISTED and cand_email:
            availability_link = f"{settings.FRONTEND_URL}/candidate-dashboard?tab=availability&applicationId={application_id}"
            try:
                EmailService.send_shortlist_email(cand_name, cand_email, availability_link)
            except Exception as e:
                logger.error(f"Failed to send shortlist email: {e}")
        elif status == ApplicationStatus.REJECTED and cand_email:
            try:
                EmailService.send_rejection_email(cand_name, cand_email, job_title)
            except Exception as e:
                logger.error(f"Failed to send rejection email: {e}")
        elif status == ApplicationStatus.SELECTED and cand_email:
            try:
                EmailService.send_selection_email(cand_name, cand_email, job_title)
            except Exception as e:
                logger.error(f"Failed to send selection email: {e}")

        return updated_app

    @staticmethod
    async def add_application_note(application_id: int, note: str, hr_user_id: int) -> bool:
        app_res = supabase_admin.table("applications").select("status").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        curr_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": curr_status,
            "newStatus": curr_status,
            "changedById": hr_user_id,
            "notes": f"Note added: {note}"
        }).execute()
        return True
