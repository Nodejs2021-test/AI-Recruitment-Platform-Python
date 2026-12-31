import asyncio
import json
import logging
from typing import Optional, List, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query, spawn
from app.core.config import settings
from app.models.enums import ApplicationStatus, InterviewStatus, JobStatus
from app.repositories.application_repository import application_repository, status_log_repository
from app.repositories.candidate_repository import candidate_repository
from app.repositories.job_repository import job_repository
from app.repositories.user_repository import user_repository
from app.services.ai import AIService
from app.services.audit_service import AuditService
from app.services.candidate_service import CandidateService
from app.services.cv_analysis_service import is_current, stored_analysis, try_analyse_cv
from app.services.skill_service import save_candidate_skills, unique_skill_ratings
from app.utils.email import EmailService
from app.utils.skill_names import display_name, skill_key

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


class ApplicationService:
    @staticmethod
    async def apply_for_job(job_id: int, user_id: int, ip: Optional[str] = None) -> dict:
        candidate = await candidate_repository.get_or_create(user_id)
        if not candidate:
            raise HTTPException(status_code=500, detail="Candidate profile error")

        existing_app_res = await application_repository.find_one("id", candidateId=candidate["id"], jobId=job_id)
        if existing_app_res:
            raise HTTPException(status_code=400, detail="You have already applied for this job")

        job = await job_repository.find_one(id=job_id)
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
            app_res = await application_repository.insert({
                "candidateId": candidate["id"],
                "jobId": job_id,
                "status": ApplicationStatus.APPLIED
            })
        except Exception as err:
            if "duplicate key" in str(err).lower():
                raise HTTPException(status_code=400, detail="You have already applied for this job") from err
            raise
        application = app_res[0] if app_res else None
        if not application:
            raise HTTPException(status_code=500, detail="Failed to create application")

        await status_log_repository.add(
            application["id"], ApplicationStatus.APPLIED, ApplicationStatus.APPLIED, user_id,
            "Initial job application submitted.",
        )

        # Fetch candidate user details for test invitation email
        cand_user = await user_repository.find_one("fullName, email", id=user_id)

        # Background analysis
        spawn(ApplicationService._process_resume_analysis_async(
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
        advanced = await application_repository.update({
            "status": ApplicationStatus.CV_ANALYZED
        }, id=application_id, status=ApplicationStatus.APPLIED)
        if not advanced:
            logger.info(f"[BACKGROUND] Application {application_id} moved on before analysis finished.")
            return

        await status_log_repository.add(
            application_id, ApplicationStatus.APPLIED, ApplicationStatus.CV_ANALYZED, user_id,
            (
                f"Skills found in the CV: {', '.join(skill_names)}" if skill_names
                else "The CV could not be analysed automatically. The candidate can retry or add skills manually."
                if ai_result.get("analysisStatus") == "FAILED"
                else "No skills were found in the CV. The candidate can add them manually."
            ),
        )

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
    async def rate_candidate_skills(application_id: int, ratings: List[Any], user_id: int, ip: Optional[str] = None) -> dict:
        application = await application_repository.find_one("*, candidate:candidates(userId)", id=application_id)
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
        await application_repository.update({
            "status": ApplicationStatus.SKILL_RATED
        }, id=application_id)

        await status_log_repository.add(
            application_id, previous_status, ApplicationStatus.SKILL_RATED, user_id,
            review_note,
        )

        AuditService.log(user_id, "RATE_SKILLS", ip, f"Rated skills for application ID: {application_id}")
        return {
            "message": "Skills rated successfully",
            "status": ApplicationStatus.SKILL_RATED
        }

    @staticmethod
    async def get_candidate_applications(user_id: int) -> List[dict]:
        candidate = await candidate_repository.find_one("id", userId=user_id)
        if not candidate:
            return []

        # Never return questions (they carry the correct answers) or interview evaluations here.
        # Interview fields are picked below, so a database without the scheduling columns still works.
        apps_res = await run_query(application_repository.table().select("""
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
        application = await application_repository.find_one("""
            *,
            job:jobs(*),
            candidate:candidates(*),
            skillRatings:skill_ratings(*, skill:skills(*)),
            results:results(*),
            assessments:assessments(*, questions:questions(*), answers:answers(*))
        """, id=application_id)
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

        await application_repository.update({
            "rejectedFeedback": feedback
        }, id=application_id)

        return feedback

    @staticmethod
    async def get_applicants_list() -> List[dict]:
        apps = await fetch_all(lambda: application_repository.table().select("""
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
        res = await application_repository.find_one("""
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
        """, id=application_id)
        if not res:
            raise HTTPException(status_code=404, detail="Application not found")
        application = res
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
        application["notes"] = await ApplicationService._extract_notes(logs)
        return application

    @staticmethod
    async def _extract_notes(status_logs: List[dict]) -> List[dict]:
        """HR notes are stored as status log entries; return them in the shape the profile page shows."""
        entries = [log for log in status_logs if (log.get("notes") or "").startswith(NOTE_PREFIX)]
        if not entries:
            return []
        author_ids = list({log["changedById"] for log in entries})
        authors = (await run_query(
            user_repository.table().select("id, fullName").in_("id", author_ids)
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
    async def update_application_status(application_id: int, status: str, notes: Optional[str], hr_user_id: int, ip: Optional[str] = None) -> dict:
        application = await application_repository.find_one("*, candidate:candidates(user:users(id, email, fullName, phoneNumber)), job:jobs(*)", id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        up_res = await application_repository.update({"status": status}, id=application_id)
        updated_app = up_res[0] if up_res else application

        await status_log_repository.add(
            application_id, prev_status, status, hr_user_id,
            notes or "Status updated by HR.",
        )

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
        application = await application_repository.find_one("status", id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        curr_status = application.get("status", ApplicationStatus.APPLIED)
        await status_log_repository.add(
            application_id, curr_status, curr_status, hr_user_id,
            f"{NOTE_PREFIX}{note}",
        )
        return True
