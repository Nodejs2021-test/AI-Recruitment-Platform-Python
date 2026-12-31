import asyncio
import json
import logging
import os
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query, spawn
from app.core.config import settings
from app.core.constants import ApplicationStatus, InterviewStatus, JobStatus, Roles
from app.core.security import forget_user
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.cv_analysis import analysis_summary, analyse_cv, is_current, stored_analysis, try_analyse_cv
from app.services.resume_files import (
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
from app.services.skill_names import display_name, skill_key
from app.services.skills import save_candidate_skills, unique_skill_ratings

logger = logging.getLogger("candidate_service")

NOTE_PREFIX = "Note added: "
SKILL_REVIEW_PREFIX = "Candidate reviewed the CV skills."

# Generic advice an earlier version stored when the AI was unavailable. It is replaced on the next request.
PLACEHOLDER_FEEDBACK_START = "- Technical depth in core requirements -> Recommended to build"

CANDIDATE_INTERVIEW_FIELDS = (
    "id", "status", "date", "timeSlot", "timeZone", "startAt", "endAt", "interviewerName",
    "meetingLink", "interviewRound", "interviewMode",
)
CLOSED_INTERVIEW_STATUSES = (
    InterviewStatus.CANCELLED, InterviewStatus.NOT_ATTENDED, InterviewStatus.REJECTED, InterviewStatus.UNAVAILABLE,
)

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
    async def apply_for_job(job_id: int, user_id: int, ip: Optional[str] = None) -> dict:
        cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            c_ins = await run_query(supabase_admin.table("candidates").insert({"userId": user_id}))
            candidate = c_ins.data[0] if c_ins.data else None

        if not candidate:
            raise HTTPException(status_code=500, detail="Candidate profile error")

        existing_app_res = await run_query(supabase_admin.table("applications").select("id").eq("candidateId", candidate["id"]).eq("jobId", job_id).maybe_single())
        if existing_app_res and existing_app_res.data:
            raise HTTPException(status_code=400, detail="You have already applied for this job")

        job_res = await run_query(supabase_admin.table("jobs").select("*").eq("id", job_id).maybe_single())
        job = job_res.data if job_res else None
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        if (job.get("status") or JobStatus.OPEN) != JobStatus.OPEN:
            raise HTTPException(status_code=409, detail="This position is no longer accepting applications")

        resume, file_bytes = await CandidateService._newest_available_resume(candidate["id"])
        if not resume:
            raise HTTPException(
                status_code=409,
                detail="No available CV was found. Upload a new CV before applying.",
            )

        try:
            app_res = await run_query(supabase_admin.table("applications").insert({
                "candidateId": candidate["id"],
                "jobId": job_id,
                "status": ApplicationStatus.APPLIED
            }))
        except Exception as err:
            if "duplicate key" in str(err).lower():
                raise HTTPException(status_code=400, detail="You have already applied for this job") from err
            raise
        application = app_res.data[0] if app_res.data else None
        if not application:
            raise HTTPException(status_code=500, detail="Failed to create application")

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application["id"],
            "previousStatus": ApplicationStatus.APPLIED,
            "newStatus": ApplicationStatus.APPLIED,
            "changedById": user_id,
            "notes": "Initial job application submitted."
        }))

        # Fetch candidate user details for test invitation email
        user_res = await run_query(supabase_admin.table("users").select("fullName, email").eq("id", user_id).maybe_single())
        cand_user = user_res.data

        # Background analysis
        spawn(CandidateService._process_resume_analysis_async(
            application_id=application["id"],
            candidate_id=candidate["id"],
            job=job,
            file_bytes=file_bytes,
            resume=resume,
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
        candidate_id: int,
        job: dict,
        file_bytes: bytes,
        resume: dict,
        user_id: int,
        ip: Optional[str],
        cand_user: Optional[dict]
    ):
        logger.info(f"[BACKGROUND] Starting resume analysis for Application {application_id}...")
        # The CV was normally analysed when it was uploaded; every application uses that same skill list.
        ai_result = stored_analysis(resume)
        if not is_current(ai_result):
            ai_result = await try_analyse_cv(file_bytes, resume.get("fileName") or "")
            try:
                await CandidateService._store_analysis(candidate_id, resume["id"], ai_result)
            except Exception:
                logger.exception("Could not store the CV analysis of candidate %s", candidate_id)

        try:
            skill_names = await save_candidate_skills(candidate_id, ai_result.get("skills"), application_id)
        except Exception:
            # The candidate can still add skills by hand, so the application must keep moving.
            logger.exception("Could not save extracted skills for application %s", application_id)
            skill_names = []

        # HR may already have moved the application on while the CV was being analysed.
        advanced = await run_query(supabase_admin.table("applications").update({
            "status": ApplicationStatus.CV_ANALYZED
        }).eq("id", application_id).eq("status", ApplicationStatus.APPLIED))
        if not advanced.data:
            logger.info(f"[BACKGROUND] Application {application_id} moved on before analysis finished.")
            return

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": ApplicationStatus.APPLIED,
            "newStatus": ApplicationStatus.CV_ANALYZED,
            "changedById": user_id,
            "notes": (
                f"Skills found in the CV: {', '.join(skill_names)}" if skill_names
                else "The CV could not be analysed automatically. The candidate can retry or add skills manually."
                if ai_result.get("analysisStatus") == "FAILED"
                else "No skills were found in the CV. The candidate can add them manually."
            )
        }))

        AuditService.log(user_id, "APPLY_JOB", ip, f"Applied to job {job.get('title')} (ID: {job.get('id')}). CV Analyzed.")

        if cand_user and cand_user.get("email"):
            test_link = f"{settings.FRONTEND_URL}/assessment/{application_id}"
            run_in_background(EmailService.send_test_invitation_email, cand_user.get("fullName", "Candidate"),
                cand_user["email"],
                job.get("title", "Position"),
                test_link
            )

        logger.info(f"[BACKGROUND] Application {application_id} analysis complete.")

    @staticmethod
    async def _store_analysis(candidate_id: int, resume_id: int, analysis: dict) -> None:
        await run_query(supabase_admin.table("resumes").update({
            "parsedData": json.dumps(analysis)
        }).eq("id", resume_id))
        metrics = candidate_metrics(analysis)
        if metrics:
            await run_query(supabase_admin.table("candidates").update(metrics).eq("id", candidate_id))
        await save_candidate_skills(candidate_id, analysis.get("skills"))

    @staticmethod
    async def _newest_available_resume(candidate_id: int) -> tuple[Optional[dict], bytes]:
        res = await run_query(supabase_admin.table("resumes").select("*").eq("candidateId", candidate_id).order("id", desc=True))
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
        cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
        candidate = cand_res.data
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")
        application = None
        if application_id is not None:
            app_res = await run_query(supabase_admin.table("applications").select("id, candidateId, status").eq("id", application_id).maybe_single())
            application = app_res.data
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
        cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        file_path, file_name, content_type = await asyncio.to_thread(
            store_resume, file_bytes, file_name, candidate["id"]
        )
        ai_result = await try_analyse_cv(file_bytes, file_name)

        try:
            resume_res = await run_query(supabase_admin.table("resumes").insert({
                "candidateId": candidate["id"],
                "filePath": file_path,
                "fileName": file_name,
                "fileType": content_type,
                "parsedData": json.dumps(ai_result)
            }))
            if not resume_res.data:
                raise HTTPException(status_code=500, detail="Could not save resume details.")
        except Exception:
            await asyncio.to_thread(remove_stored_resume, file_path)
            raise

        metrics = candidate_metrics(ai_result)
        if metrics:
            await run_query(supabase_admin.table("candidates").update(metrics).eq("id", candidate["id"]))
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
    async def rate_candidate_skills(application_id: int, ratings: List[Any], user_id: int, ip: Optional[str] = None) -> dict:
        app_res = await run_query(supabase_admin.table("applications").select("*, candidate:candidates(userId)").eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        cand = application.get("candidate", {})
        cand_user_id = cand.get("userId") if isinstance(cand, dict) else None
        if cand_user_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

        if application.get("status") not in RATEABLE_STATUSES:
            raise HTTPException(status_code=409, detail="Skills can no longer be changed for this application")

        cv_skills = await CandidateService._cv_skills(application["candidateId"])
        reviewed = {skill_key(item.skillName): item for item in reversed(ratings)}
        rated_skills = [{"name": item.skillName, "rating": item.rating} for item in reviewed.values()]
        await save_candidate_skills(application["candidateId"], rated_skills, application_id)
        # The profile shows the candidate's own ratings too; skills left unrated keep the estimate from the CV.
        unrated = [skill for key, skill in cv_skills.items() if key not in reviewed]
        await save_candidate_skills(application["candidateId"], rated_skills + unrated)
        added = [display_name(item.skillName) for key, item in reviewed.items() if key not in cv_skills]
        removed = [skill["name"] for key, skill in cv_skills.items() if key not in reviewed]
        review_note = SKILL_REVIEW_PREFIX
        if added:
            review_note += f" Added: {', '.join(added)}."
        if removed:
            review_note += f" Not rated: {', '.join(removed)}."

        previous_status = application.get("status", ApplicationStatus.APPLIED)
        await run_query(supabase_admin.table("applications").update({
            "status": ApplicationStatus.SKILL_RATED
        }).eq("id", application_id))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": previous_status,
            "newStatus": ApplicationStatus.SKILL_RATED,
            "changedById": user_id,
            "notes": review_note
        }))

        AuditService.log(user_id, "RATE_SKILLS", ip, f"Rated skills for application ID: {application_id}")
        return {
            "message": "Skills rated successfully",
            "status": ApplicationStatus.SKILL_RATED
        }

    @staticmethod
    async def _cv_skills(candidate_id: int) -> dict:
        res = await run_query(supabase_admin.table("resumes").select("id, parsedData").eq("candidateId", candidate_id).order("id", desc=True).limit(1))
        analysis = stored_analysis(res.data[0] if res.data else None)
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
        cand_res = await run_query(supabase_admin.table("candidates").select(profile_query).eq("userId", user_id).maybe_single())
        profile = cand_res.data if cand_res else None
        if not profile:
            try:
                await run_query(supabase_admin.table("candidates").insert({"userId": user_id}))
            except Exception:
                logger.exception("Could not create missing candidate profile for user %s", user_id)
            cand_res = await run_query(supabase_admin.table("candidates").select(profile_query).eq("userId", user_id).maybe_single())
            profile = cand_res.data if cand_res else None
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
        phone_check = await run_query(supabase_admin.table("users").select("id").eq("phoneNumber", phone_number).neq("id", user_id).limit(1))
        if phone_check.data:
            raise HTTPException(status_code=400, detail="Phone number is already in use by another account")

        user_update = await run_query(supabase_admin.table("users").update({
            "fullName": name_clean,
            "phoneNumber": phone_number
        }).eq("id", user_id))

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
        updated = user_update.data[0] if user_update.data else {}
        return {key: updated.get(key) for key in ("id", "email", "fullName", "phoneNumber")}

    @staticmethod
    async def upgrade_candidate(user_id: int, ip: Optional[str] = None) -> dict:
        if not settings.PREMIUM_SELF_UPGRADE_ENABLED:
            raise HTTPException(status_code=403, detail="Premium membership is not available yet")
        cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        res = await run_query(supabase_admin.table("candidates").update({
            "membershipType": "Premium"
        }).eq("id", candidate["id"]))

        AuditService.log(user_id, "UPGRADE_PREMIUM", ip, "Upgraded candidate membership to Premium")
        return res.data[0] if res.data else {}

    @staticmethod
    async def delete_candidate_account(user_id: int, supabase_uid: str, ip: Optional[str] = None) -> dict:
        cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            raise HTTPException(status_code=404, detail="Candidate profile not found")

        candidate_id = candidate["id"]

        # 1. Clean up storage files
        resumes_res = await run_query(supabase_admin.table("resumes").select("*").eq("candidateId", candidate_id))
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
        apps_res = await run_query(supabase_admin.table("applications").select("id").eq("candidateId", candidate_id))
        app_ids = [a["id"] for a in (apps_res.data or [])]

        if app_ids:
            assessments_res = await run_query(supabase_admin.table("assessments").select("id").in_("applicationId", app_ids))
            ass_ids = [ass["id"] for ass in (assessments_res.data or [])]
            if ass_ids:
                await run_query(supabase_admin.table("answers").delete().in_("assessmentId", ass_ids))
                await run_query(supabase_admin.table("questions").delete().in_("assessmentId", ass_ids))
                await run_query(supabase_admin.table("assessments").delete().in_("id", ass_ids))

            await run_query(supabase_admin.table("results").delete().in_("applicationId", app_ids))
            await run_query(supabase_admin.table("candidate_status_logs").delete().in_("applicationId", app_ids))

            interviews_res = await run_query(supabase_admin.table("interviews").select("id").in_("applicationId", app_ids))
            interview_ids = [i["id"] for i in (interviews_res.data or [])]
            if interview_ids:
                await run_query(supabase_admin.table("reminder_logs").delete().in_("interviewId", interview_ids))
                await run_query(supabase_admin.table("interviews").delete().in_("id", interview_ids))

            await run_query(supabase_admin.table("applications").delete().in_("id", app_ids))

        await run_query(supabase_admin.table("interview_slots").delete().eq("candidateId", candidate_id))
        await run_query(supabase_admin.table("skill_ratings").delete().eq("candidateId", candidate_id))
        await run_query(supabase_admin.table("candidate_skills").delete().eq("candidateId", candidate_id))
        await run_query(supabase_admin.table("resumes").delete().eq("candidateId", candidate_id))
        await run_query(supabase_admin.table("candidates").delete().eq("id", candidate_id))
        await run_query(supabase_admin.table("audit_logs").update({"userId": None}).eq("userId", user_id))
        await run_query(supabase_admin.table("users").delete().eq("id", user_id))

        # 3. Delete from Supabase Auth
        try:
            await asyncio.to_thread(supabase_admin.auth.admin.delete_user, supabase_uid)
        except Exception as err:
            logger.warning(f"Could not delete auth user: {err}")

        forget_user(user_id)
        AuditService.log(None, "DELETE_ACCOUNT", ip, f"Candidate userId: {user_id} deleted account permanently")
        return {"message": "Account permanently deleted successfully"}

    @staticmethod
    async def get_candidate_applications(user_id: int) -> List[dict]:
        cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []

        # Never return questions (they carry the correct answers) or interview evaluations here.
        # Interview fields are picked below, so a database without the scheduling columns still works.
        apps_res = await run_query(supabase_admin.table("applications").select("""
            id, candidateId, jobId, status, score, recommendation, rejectedFeedback, createdAt, updatedAt,
            job:jobs(*),
            skill_ratings:skill_ratings(id, rating, skill:skills(id, name)),
            assessments:assessments(id, status, score, startTime, endTime, totalQuestions),
            results:results(id, finalScore, recommendation, createdAt),
            interviews:interviews(*)
        """).eq("candidateId", candidate["id"]).order("createdAt", desc=True))

        apps = apps_res.data or []
        for app in apps:
            app["skill_ratings"] = unique_skill_ratings(app.get("skill_ratings") or [])
            for row in app["skill_ratings"]:
                if row.get("skill"):
                    row["skill"]["name"] = display_name(row["skill"]["name"])
            job = app.get("job")
            if job and isinstance(job.get("requiredSkills"), str):
                try:
                    job["requiredSkills"] = json.loads(job["requiredSkills"])
                except Exception:
                    job["requiredSkills"] = []
            # Newest first, with live interviews ahead of cancelled or missed ones.
            interviews = app.get("interviews") or []
            interviews.sort(
                key=lambda item: (item.get("status") not in CLOSED_INTERVIEW_STATUSES, item["id"]), reverse=True
            )
            app["interviews"] = [
                {field: item.get(field) for field in CANDIDATE_INTERVIEW_FIELDS} for item in interviews
            ]
        return apps

    @staticmethod
    async def generate_rejection_feedback(application_id: int, user_id: int) -> str:
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            candidate:candidates(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            results:results(*),
            assessments:assessments(*, questions:questions(*), answers:answers(*))
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        if application.get("candidate", {}).get("userId") != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

        is_rejected = application.get("status") in (ApplicationStatus.REJECTED, "ASSESSMENT_FAILED")
        if not is_rejected:
            raise HTTPException(status_code=400, detail="Feedback is only available for rejected or failed applications")

        saved_feedback = application.get("rejectedFeedback")
        if saved_feedback and not saved_feedback.startswith(PLACEHOLDER_FEEDBACK_START):
            return saved_feedback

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

        await run_query(supabase_admin.table("applications").update({
            "rejectedFeedback": feedback
        }).eq("id", application_id))

        return feedback

    @staticmethod
    async def match_resume(file_bytes: Optional[bytes], file_name: Optional[str], job_description: str, user_id: int) -> dict:
        if file_bytes and file_name:
            file_name, _ = validate_resume_upload(file_bytes, file_name)
        else:
            cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
            candidate = cand_res.data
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
    async def get_applicants_list() -> List[dict]:
        apps = await fetch_all(lambda: supabase_admin.table("applications").select("""
            id, candidateId, jobId, status, score, recommendation, createdAt,
            candidate:candidates(user:users(fullName, email, phoneNumber)),
            job:jobs(title)
        """).order("createdAt", desc=True).order("id", desc=True))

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
        res = await run_query(supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            candidate:candidates(
              *,
              user:users(id, email, fullName, phoneNumber),
              resumes:resumes(*),
              interviewSlots:interview_slots(*)
            ),
            assessments:assessments(*, questions:questions(*), answers:answers(*)),
            results:results(*),
            statusLogs:candidate_status_logs(*),
            interviews:interviews(*)
        """).eq("id", application_id).maybe_single())
        if not res.data:
            raise HTTPException(status_code=404, detail="Application not found")
        application = res.data
        candidate = application.get("candidate")
        if isinstance(candidate, dict):
            resumes = candidate.get("resumes") or []
            resumes.sort(key=lambda resume: resume.get("id", 0), reverse=True)
            await asyncio.to_thread(CandidateService._annotate_resume_availability, resumes)
        application["skillRatings"] = unique_skill_ratings(application.get("skillRatings") or [])
        resumes = (candidate or {}).get("resumes") or []
        analysis = stored_analysis(resumes[0] if resumes else None)
        estimates = {skill_key(s["name"]): s["rating"] for s in analysis.get("skills") or []} if is_current(analysis) else {}
        for row in application["skillRatings"]:
            row["cvRating"] = estimates.get(skill_key((row.get("skill") or {}).get("name") or ""))
        logs = sorted(application.get("statusLogs") or [], key=lambda log: log["id"], reverse=True)
        application["skillsRated"] = any(log.get("newStatus") == ApplicationStatus.SKILL_RATED for log in logs)
        review = next((log["notes"] for log in logs if (log.get("notes") or "").startswith(SKILL_REVIEW_PREFIX)), "")
        application["skillReviewNote"] = review[len(SKILL_REVIEW_PREFIX):].strip() or None
        application["notes"] = await CandidateService._extract_notes(logs)
        return application

    @staticmethod
    async def _extract_notes(status_logs: List[dict]) -> List[dict]:
        """HR notes are stored as status log entries; return them in the shape the profile page shows."""
        entries = [log for log in status_logs if (log.get("notes") or "").startswith(NOTE_PREFIX)]
        if not entries:
            return []
        author_ids = list({log["changedById"] for log in entries})
        authors = (await run_query(
            supabase_admin.table("users").select("id, fullName").in_("id", author_ids)
        )).data or []
        names = {author["id"]: author["fullName"] for author in authors}
        entries.sort(key=lambda log: log["id"], reverse=True)
        return [
            {
                "id": log["id"],
                "note": log["notes"][len(NOTE_PREFIX):],
                "createdAt": log.get("timestamp"),
                "author": {"fullName": names.get(log["changedById"], "HR Member")},
            }
            for log in entries
        ]

    @staticmethod
    async def get_local_resume(resume_id: int, user: dict) -> tuple[bytes, dict]:
        """Read a resume kept on the server's disk (older uploads) for its owner or for HR."""
        res = await run_query(
            supabase_admin.table("resumes").select("*, candidate:candidates(userId)").eq("id", resume_id).maybe_single()
        )
        resume = res.data
        is_staff = user["role"] in (Roles.HR, Roles.ADMIN)
        if not resume or not (is_staff or (resume.get("candidate") or {}).get("userId") == user["id"]):
            raise HTTPException(status_code=404, detail="Resume not found")
        return await asyncio.to_thread(read_stored_resume, resume), resume

    @staticmethod
    async def update_application_status(application_id: int, status: str, notes: Optional[str], hr_user_id: int, ip: Optional[str] = None) -> dict:
        app_res = await run_query(supabase_admin.table("applications").select("*, candidate:candidates(user:users(id, email, fullName, phoneNumber)), job:jobs(*)").eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        up_res = await run_query(supabase_admin.table("applications").update({"status": status}).eq("id", application_id))
        updated_app = up_res.data[0] if up_res.data else application

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": status,
            "changedById": hr_user_id,
            "notes": notes or "Status updated by HR."
        }))

        AuditService.log(hr_user_id, "UPDATE_STATUS", ip, f"Updated application {application_id} status from {prev_status} to {status}")

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position") if isinstance(application.get("job"), dict) else "Position"

        if status == ApplicationStatus.SHORTLISTED and cand_email:
            availability_link = f"{settings.FRONTEND_URL}/candidate-dashboard?tab=availability&applicationId={application_id}"
            run_in_background(EmailService.send_shortlist_email, cand_name, cand_email, availability_link)
        elif status == ApplicationStatus.REJECTED and cand_email:
            run_in_background(EmailService.send_rejection_email, cand_name, cand_email, job_title)
        elif status == ApplicationStatus.SELECTED and cand_email:
            run_in_background(EmailService.send_selection_email, cand_name, cand_email, job_title)

        return updated_app

    @staticmethod
    async def add_application_note(application_id: int, note: str, hr_user_id: int) -> bool:
        app_res = await run_query(supabase_admin.table("applications").select("status").eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        curr_status = application.get("status", ApplicationStatus.APPLIED)
        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": curr_status,
            "newStatus": curr_status,
            "changedById": hr_user_id,
            "notes": f"{NOTE_PREFIX}{note}"
        }))
        return True
