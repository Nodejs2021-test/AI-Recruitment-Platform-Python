import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query, spawn
from app.core.config import settings
from app.core.constants import AssessmentStatus, ApplicationStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.ai.agents.assessment_evaluator import grade_answers, is_answer_correct, rate_skills
from app.services.ai.errors import AIServiceError
from app.services.cv_analysis import is_current, stored_analysis
from app.services.question_bank import plan_skills, prepare_questions
from app.services.skill_names import skill_key
from app.services.skills import unique_skill_ratings

logger = logging.getLogger("assessments_service")

QUALIFYING_SCORE = 70
REVIEW_SCORE = 50

# Allows for the final autosave and submit to arrive just after the timer reaches zero.
SUBMISSION_GRACE = timedelta(seconds=60)

STARTABLE_STATUSES = (
    ApplicationStatus.APPLIED, ApplicationStatus.CV_ANALYZED,
    ApplicationStatus.SKILL_RATED, ApplicationStatus.ASSESSMENT_PENDING,
)

# Opening the page twice must not create two assessments, and submitting twice must not grade twice.
_start_locks: Dict[int, asyncio.Lock] = {}

# Text an earlier version stored as the report when the AI was unavailable.
PLACEHOLDER_STRENGTH = "Demonstrated proficiency in core technical concepts."


def _parse_time(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _deadline(assessment: dict) -> Optional[datetime]:
    if not assessment.get("startTime"):
        return None
    return _parse_time(assessment["startTime"]) + timedelta(minutes=settings.ASSESSMENT_DURATION_MINUTES)


def _outcome(score: Optional[float]) -> str:
    if score is None:
        return "PENDING"
    if score >= QUALIFYING_SCORE:
        return "QUALIFIED"
    return "REVIEW" if score >= REVIEW_SCORE else "FAILED"


def _public_question(question: dict) -> dict:
    """The part of a question a candidate may see. Never includes the correct answer."""
    options = question.get("options")
    if isinstance(options, str):
        try:
            options = json.loads(options)
        except ValueError:
            options = []
    return {
        "id": question["id"],
        "questionText": question["questionText"],
        "options": options,
        "skill": question.get("skill"),
        "difficulty": question.get("difficulty"),
    }


def _format_duration(assessment: Optional[dict]) -> str:
    if not assessment or not assessment.get("startTime"):
        return "N/A"
    if not assessment.get("endTime"):
        return "In progress"
    try:
        seconds = int((_parse_time(assessment["endTime"]) - _parse_time(assessment["startTime"])).total_seconds())
    except ValueError:
        return "Completed"
    return f"{seconds // 60}m {seconds % 60}s"

class AssessmentService:
    @staticmethod
    async def initialize_assessment(application_id: int, user_id: int, ip: Optional[str] = None) -> dict:
        lock = _start_locks.setdefault(application_id, asyncio.Lock())
        try:
            async with lock:
                return await AssessmentService._start_or_resume(application_id, user_id, ip)
        finally:
            if not lock.locked() and _start_locks.get(application_id) is lock:
                _start_locks.pop(application_id, None)

    @staticmethod
    def _question_plan(application: dict) -> List[dict]:
        """Which skills to test and with how many questions, strongest and most relevant first."""
        rated = [
            {"skill": row["skill"]["name"], "rating": row["rating"]}
            for row in unique_skill_ratings(application.get("skill_ratings") or [])
            if (row.get("rating") or 0) > 0 and isinstance(row.get("skill"), dict) and row["skill"].get("name")
        ]
        required = AssessmentService._required_skills(application.get("job") or {})
        plan = plan_skills(rated, required, settings.ASSESSMENT_TOTAL_QUESTIONS)
        if not plan:
            raise HTTPException(status_code=409, detail="Add at least one skill to your application before starting the assessment")

        resumes = sorted((application.get("candidate") or {}).get("resumes") or [], key=lambda r: r.get("id") or 0)
        analysis = stored_analysis(resumes[-1] if resumes else None)
        from_cv = {skill_key(s["name"]): s for s in analysis.get("skills") or []} if is_current(analysis) else {}
        for entry in plan:
            cv_skill = from_cv.get(skill_key(entry["skill"])) or {}
            entry["evidence"] = cv_skill.get("evidence") or ""
            # Sets the difficulty: rating oneself below the CV must not lead to easier questions.
            entry["rating"] = max(entry["rating"], cv_skill.get("rating") or 0)
        return plan

    @staticmethod
    async def _new_questions(application: dict, plan: List[dict]) -> List[dict]:
        candidate = application.get("candidate") or {}
        resumes = sorted(candidate.get("resumes") or [], key=lambda r: r.get("id") or 0)
        analysis = stored_analysis(resumes[-1] if resumes else None)
        return await prepare_questions(
            plan=plan,
            experience_years=candidate.get("experienceYears") or None,
            job_title=(application.get("job") or {}).get("title") or "the position",
            projects=[p for p in analysis.get("projects") or [] if isinstance(p, str)] if is_current(analysis) else [],
        )

    @staticmethod
    def _question_rows(assessment_id: int, questions: List[dict]) -> List[dict]:
        return [
            {
                "assessmentId": assessment_id,
                "questionText": q["questionText"],
                "options": json.dumps(q["options"]),
                "correctAnswer": q["correctAnswer"],
                "skill": q["skill"],
                "difficulty": q["difficulty"],
            }
            for q in questions
        ]

    @staticmethod
    async def _start_or_resume(application_id: int, user_id: int, ip: Optional[str]) -> dict:
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            candidate:candidates(userId, experienceYears, resumes(id, parsedData)),
            job:jobs(*),
            skill_ratings:skill_ratings(*, skill:skills(*))
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        cand = application.get("candidate", {})
        if cand.get("userId") != user_id:
            raise HTTPException(status_code=403, detail="Unauthorized")

        duration_minutes = settings.ASSESSMENT_DURATION_MINUTES

        # Check existing assessment
        existing_res = await run_query(supabase_admin.table("assessments").select("*, questions:questions(*)").eq("applicationId", application_id).order("id", desc=True).limit(1))
        existing = existing_res.data[0] if existing_res.data else None
        if existing and existing.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment already completed")
        if application.get("status") not in STARTABLE_STATUSES:
            raise HTTPException(status_code=409, detail="The assessment is not available for this application")

        if existing:
            existing_questions = await AssessmentService._complete_older_test(existing, application)
            answers_res = await run_query(supabase_admin.table("answers").select("*").eq("assessmentId", existing["id"]))
            saved_answers = [
                {"questionId": a["questionId"], "selectedOption": a["selectedOption"]}
                for a in (answers_res.data or [])
            ]

            return {
                "assessmentId": existing["id"],
                "status": ApplicationStatus.ASSESSMENT_PENDING,
                "questions": [_public_question(q) for q in existing_questions],
                "savedAnswers": saved_answers,
                "startTime": existing.get("startTime") or datetime.now(timezone.utc).isoformat(),
                "durationMinutes": duration_minutes,
                "totalQuestions": existing.get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS
            }

        # Nothing is stored and no time runs until every question exists. An AI failure ends here, and
        # the candidate can simply start again.
        plan = AssessmentService._question_plan(application)
        questions = await AssessmentService._new_questions(application, plan)

        ass_res = await run_query(supabase_admin.table("assessments").insert({
            "applicationId": application_id,
            "totalQuestions": len(questions),
            "status": AssessmentStatus.PENDING,
            "startTime": datetime.now(timezone.utc).isoformat()
        }))
        assessment = ass_res.data[0] if ass_res.data else None
        if not assessment:
            raise HTTPException(status_code=500, detail="Failed to initialize assessment")

        try:
            stored = await run_query(supabase_admin.table("questions").insert(
                AssessmentService._question_rows(assessment["id"], questions)
            ))
            if len(stored.data or []) != len(questions):
                raise HTTPException(status_code=500, detail="Failed to initialize assessment")
        except Exception:
            await run_query(supabase_admin.table("questions").delete().eq("assessmentId", assessment["id"]))
            await run_query(supabase_admin.table("assessments").delete().eq("id", assessment["id"]))
            raise

        await run_query(supabase_admin.table("applications").update({
            "status": ApplicationStatus.ASSESSMENT_PENDING
        }).eq("id", application_id))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": application.get("status", ApplicationStatus.APPLIED),
            "newStatus": ApplicationStatus.ASSESSMENT_PENDING,
            "changedById": user_id,
            "notes": "Assessment started. Skills tested: " + ", ".join(f"{e['skill']} ({e['count']})" for e in plan) + "."
        }))

        AuditService.log(user_id, "START_ASSESSMENT", ip, f"Started assessment ID: {assessment['id']}")

        return {
            "assessmentId": assessment["id"],
            "status": ApplicationStatus.ASSESSMENT_PENDING,
            "questions": [_public_question(q) for q in sorted(stored.data, key=lambda q: q["id"])],
            "savedAnswers": [],
            "startTime": assessment["startTime"],
            "durationMinutes": duration_minutes,
            "totalQuestions": len(questions)
        }

    @staticmethod
    async def _complete_older_test(assessment: dict, application: dict) -> List[dict]:
        """Questions of a running test. Tests started by an earlier version may still lack some."""
        questions = sorted(assessment.get("questions") or [], key=lambda q: q["id"])
        total = assessment.get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS
        if len(questions) >= total:
            return questions
        missing = total - len(questions)
        try:
            plan = AssessmentService._question_plan(application)[:missing]
            share, extra = divmod(missing, len(plan))
            plan = [{**entry, "count": share + (index < extra)} for index, entry in enumerate(plan)]
            added = await AssessmentService._new_questions(application, plan)
        except AIServiceError:
            if not questions:
                raise
            # The candidate keeps the questions that exist; HR reviews an incomplete test.
            return questions
        stored = await run_query(supabase_admin.table("questions").insert(
            AssessmentService._question_rows(assessment["id"], added)
        ))
        return questions + sorted(stored.data or [], key=lambda q: q["id"])

    @staticmethod
    def _verify_assessment_owner(assessment_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = supabase_admin.table("assessments").select(
            "id, application:applications(candidate:candidates(userId))"
        ).eq("id", assessment_id).maybe_single().execute()
        ass = res.data if res else None
        if not ass:
            raise HTTPException(status_code=404, detail="Assessment not found")
        owner_id = (ass.get("application") or {}).get("candidate", {}).get("userId")
        if owner_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your assessment")

    @staticmethod
    async def get_assessment_questions(assessment_id: int, user_id: Optional[int] = None) -> List[dict]:
        await asyncio.to_thread(AssessmentService._verify_assessment_owner, assessment_id, user_id)
        res = await run_query(supabase_admin.table("questions").select("*").eq("assessmentId", assessment_id).order("id"))
        return [_public_question(q) for q in (res.data or [])]

    @staticmethod
    async def save_assessment_answer(assessment_id: int, question_id: int, selected_option: str, user_id: Optional[int] = None) -> bool:
        await asyncio.to_thread(AssessmentService._verify_assessment_owner, assessment_id, user_id)
        ass_res = await run_query(supabase_admin.table("assessments").select("*").eq("id", assessment_id).maybe_single())
        assessment = ass_res.data
        if not assessment:
            raise HTTPException(status_code=404, detail="Assessment not found")
        if assessment.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment is already submitted")
        deadline = _deadline(assessment)
        if deadline and datetime.now(timezone.utc) > deadline + SUBMISSION_GRACE:
            raise HTTPException(status_code=409, detail="The time limit for this assessment has passed")

        q_res = await run_query(supabase_admin.table("questions").select("*").eq("id", question_id).maybe_single())
        question = q_res.data
        if not question or question.get("assessmentId") != assessment_id:
            raise HTTPException(status_code=404, detail="Question not found in this assessment")

        correct_flag = is_answer_correct(selected_option, question.get("correctAnswer", ""))

        existing_res = await run_query(supabase_admin.table("answers").select("id").eq("assessmentId", assessment_id).eq("questionId", question_id).limit(1))
        existing = existing_res.data[0] if existing_res.data else None

        if existing:
            await run_query(supabase_admin.table("answers").update({
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            }).eq("id", existing["id"]))
        else:
            await run_query(supabase_admin.table("answers").insert({
                "assessmentId": assessment_id,
                "questionId": question_id,
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            }))

        return True

    @staticmethod
    async def submit_and_grade_assessment(assessment_id: int, hr_user_id: int, ip: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(AssessmentService._verify_assessment_owner, assessment_id, user_id)
        ass_res = await run_query(supabase_admin.table("assessments").select("""
            *,
            application:applications(
                *,
                job:jobs(*),
                candidate:candidates(user:users(fullName, email))
            ),
            questions:questions(*),
            answers:answers(*)
        """).eq("id", assessment_id).maybe_single())
        assessment = ass_res.data
        if not assessment:
            raise HTTPException(status_code=404, detail="Assessment not found")
        if assessment.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment already submitted")

        app_data = assessment.get("application", {})
        job_data = app_data.get("job", {})
        questions = assessment.get("questions") or []
        question_ids = {q["id"] for q in questions}
        total_questions = assessment.get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS
        all_questions_ready = len(questions) >= total_questions
        deadline = _deadline(assessment)
        time_is_up = deadline is not None and datetime.now(timezone.utc) >= deadline

        if not all_questions_ready and not time_is_up:
            raise HTTPException(
                status_code=409,
                detail="Your remaining questions are still being prepared. Please answer all of them before submitting.",
            )

        # Count each question once and always score against the full set, answered or not.
        correct_count = len({
            a["questionId"] for a in (assessment.get("answers") or [])
            if a.get("isCorrect") and a.get("questionId") in question_ids
        })
        final_score = min(100, round((correct_count / max(1, total_questions)) * 100))

        if not all_questions_ready:
            # The server did not deliver the full test, so a person has to decide.
            recommendation = "REVIEW"
            new_status = ApplicationStatus.HR_REVIEW
        elif final_score >= QUALIFYING_SCORE:
            recommendation = "SHORTLIST"
            new_status = ApplicationStatus.ASSESSMENT_QUALIFIED
        elif final_score >= REVIEW_SCORE:
            recommendation = "REVIEW"
            new_status = ApplicationStatus.HR_REVIEW
        else:
            recommendation = "REJECT"
            new_status = ApplicationStatus.REJECTED

        # Update assessment. The status condition makes sure two simultaneous submits are graded once.
        completed = await run_query(supabase_admin.table("assessments").update({
            "status": AssessmentStatus.COMPLETED,
            "score": final_score,
            "endTime": datetime.now(timezone.utc).isoformat()
        }).eq("id", assessment_id).neq("status", AssessmentStatus.COMPLETED))
        if not completed.data:
            raise HTTPException(status_code=400, detail="Assessment already submitted")

        # Ratings per skill are simple arithmetic, so they are saved with the score and never depend on the AI.
        graded = grade_answers(questions, assessment.get("answers") or [])
        skill_results = rate_skills(graded)
        skill_scores = {result["skill"]: round(result["correct"] / result["total"] * 100) for result in skill_results}

        # Insert results record
        await run_query(supabase_admin.table("results").insert({
            "applicationId": assessment["applicationId"],
            "finalScore": final_score,
            "skillScores": json.dumps(skill_scores),
            "recommendation": recommendation,
            "reportJson": json.dumps({"summary": f"Assessment scored {final_score}%. Correct answers: {correct_count}/{total_questions}"})
        }))

        # Update application
        await run_query(supabase_admin.table("applications").update({
            "status": new_status,
            "score": final_score,
            "recommendation": recommendation
        }).eq("id", assessment["applicationId"]))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": assessment["applicationId"],
            "previousStatus": ApplicationStatus.ASSESSMENT_PENDING,
            "newStatus": new_status,
            "changedById": hr_user_id,
            "notes": f"Assessment completed. Deterministic Score: {final_score}%. Recommendation: {recommendation}."
            + ("" if all_questions_ready else f" Only {len(questions)} of {total_questions} questions could be generated.")
        }))

        AuditService.log(hr_user_id, "SUBMIT_ASSESSMENT", ip, f"Submitted assessment ID: {assessment_id}, Score: {final_score}%")

        # Background detailed evaluation & email dispatch
        spawn(AssessmentService._process_assessment_evaluation_and_report_async(
            assessment_id=assessment_id,
            assessment=assessment,
            app_data=app_data,
            job_data=job_data,
            final_score=final_score,
            recommendation=recommendation,
            new_status=new_status,
            graded=graded,
            skill_scores=skill_scores
        ))

        return {
            "message": "Assessment submitted successfully",
            "finalScore": final_score,
            "recommendation": recommendation,
            "status": new_status,
            "skillResults": await AssessmentService._skill_results(assessment["applicationId"], skill_results)
        }

    @staticmethod
    async def _skill_results(application_id: int, tested: List[dict]) -> List[dict]:
        ratings = await run_query(supabase_admin.table("skill_ratings").select("id, rating, skill:skills(name)").eq("applicationId", application_id))
        return AssessmentService._combine_skill_results(tested, ratings.data or [])

    @staticmethod
    def _combine_skill_results(tested: List[dict], rating_rows: List[dict]) -> List[dict]:
        """Test result beside the candidate's own rating, followed by the skills that were not tested."""
        own_ratings = {
            skill_key(row["skill"]["name"]): row for row in unique_skill_ratings(rating_rows) if isinstance(row.get("skill"), dict)
        }
        results = [
            {**result, "candidateRating": (own_ratings.pop(skill_key(result["skill"]), None) or {}).get("rating")} for result in tested
        ]
        return results + [
            {"skill": row["skill"]["name"], "correct": None, "total": 0, "rating": None, "candidateRating": row.get("rating")}
            for row in own_ratings.values()
        ]

    @staticmethod
    async def _process_assessment_evaluation_and_report_async(
        assessment_id: int,
        assessment: dict,
        app_data: dict,
        job_data: dict,
        final_score: float,
        recommendation: str,
        new_status: str,
        graded: List[dict],
        skill_scores: Dict[str, float]
    ):
        # Emails do not wait for the AI report and are sent even if it fails.
        cand_user = app_data.get("candidate", {}).get("user", {}) if isinstance(app_data.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = job_data.get("title", "Position")
        if new_status == ApplicationStatus.REJECTED and cand_email:
            run_in_background(EmailService.send_rejection_email, cand_name, cand_email, job_title)
        run_in_background(EmailService.send_assessment_completed_email, settings.HR_EMAIL, cand_name, job_title, final_score, recommendation)

        logger.info(f"[BACKGROUND] Writing the AI report for Assessment {assessment_id}...")
        try:
            await AssessmentService._write_ai_report(assessment["applicationId"], job_data, final_score, graded, skill_scores)
        except AIServiceError as err:
            await AssessmentService._save_ai_report(assessment["applicationId"], {"analysisStatus": "FAILED", "errorCode": err.code})
        except Exception:
            logger.exception(f"[BACKGROUND] Could not write the report for Assessment {assessment_id}")

    @staticmethod
    async def _write_ai_report(application_id: int, job: dict, final_score: float, graded: List[dict], skill_scores: Dict[str, float]) -> None:
        ratings = await run_query(supabase_admin.table("skill_ratings").select("id, rating, skill:skills(name)").eq("applicationId", application_id))
        rated = [
            {"skill": row["skill"]["name"], "rating": row.get("rating")}
            for row in unique_skill_ratings(ratings.data or []) if isinstance(row.get("skill"), dict)
        ]
        report = await AIService.generate_test_report_analysis(
            job_title=job.get("title", "Position"),
            job_description=job.get("description", ""),
            required_skills=AssessmentService._required_skills(job),
            cv_skills=[entry["skill"] for entry in rated],
            skill_ratings=rated,
            test_results=graded,
            final_score=final_score,
            skill_scores=skill_scores
        )
        await AssessmentService._save_ai_report(application_id, {**report, "analysisStatus": "COMPLETED"})

    @staticmethod
    async def _save_ai_report(application_id: int, report: dict) -> None:
        latest = await run_query(supabase_admin.table("results").select("id").eq("applicationId", application_id).order("id", desc=True).limit(1))
        if latest.data:
            await run_query(supabase_admin.table("results").update({"reportJson": json.dumps(report)}).eq("id", latest.data[0]["id"]))

    @staticmethod
    async def retry_ai_report(application_id: int) -> dict:
        """Write a missing AI report on request. An AI failure is reported to the caller and changes nothing."""
        res = await run_query(supabase_admin.table("assessments").select(
            "id, status, score, application:applications(id, job:jobs(*)), questions:questions(*), answers:answers(*)"
        ).eq("applicationId", application_id).eq("status", AssessmentStatus.COMPLETED).order("id", desc=True).limit(1))
        assessment = res.data[0] if res.data else None
        if not assessment:
            raise HTTPException(status_code=404, detail="Completed assessment not found")
        graded = grade_answers(assessment.get("questions") or [], assessment.get("answers") or [])
        scores = {r["skill"]: round(r["correct"] / r["total"] * 100) for r in rate_skills(graded)}
        await AssessmentService._write_ai_report(
            application_id, (assessment.get("application") or {}).get("job") or {}, assessment.get("score") or 0, graded, scores
        )
        return {"message": "The AI analysis is ready."}

    @staticmethod
    async def get_candidate_tests(user_id: int) -> List[dict]:
        cand_res = await run_query(supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single())
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []

        apps_res = await run_query(supabase_admin.table("applications").select("""
            id,
            status,
            score,
            recommendation,
            createdAt,
            job:jobs(id, title, department, requiredSkills),
            assessments:assessments(id, status, score, startTime, endTime, totalQuestions)
        """).eq("candidateId", candidate["id"]).order("createdAt", desc=True))

        apps = apps_res.data or []
        output = []
        for app in apps:
            assessments = app.get("assessments") or []
            assessment = assessments[0] if assessments else None
            score = app.get("score") if app.get("score") is not None else (assessment.get("score") if assessment else None)
            pass_fail = _outcome(score)
            if score is None and app.get("status") in (ApplicationStatus.ASSESSMENT_FAILED, ApplicationStatus.REJECTED):
                pass_fail = "FAILED"

            job = app.get("job") or {}
            output.append({
                "applicationId": app["id"],
                "jobTitle": job.get("title", "Unknown Position"),
                "department": job.get("department", "General"),
                "testStatus": app.get("status") or (assessment.get("status") if assessment else "PENDING"),
                "score": score,
                "percentage": f"{score}%" if score is not None else "N/A",
                "passFailStatus": pass_fail,
                "testDate": assessment.get("endTime") if assessment and assessment.get("endTime") else app.get("createdAt"),
                "timeTaken": _format_duration(assessment),
                "totalQuestions": assessment.get("totalQuestions", 10) if assessment else 10
            })
        return output

    @staticmethod
    async def get_test_report(application_id: int, requesting_user_id: Optional[int] = None, requesting_user_role: Optional[str] = None) -> dict:
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            candidate:candidates(
              id,
              userId,
              experienceYears,
              user:users(fullName, email, phoneNumber)
            ),
            skillRatings:skill_ratings(*, skill:skills(*))
        """).eq("id", application_id).maybe_single())
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Test report not found for this application")

        role_upper = (requesting_user_role or "").upper()
        owner_id = (application.get("candidate") or {}).get("userId")
        if requesting_user_id is not None and role_upper not in (Roles.HR, Roles.ADMIN) and owner_id != requesting_user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not authorized to view this test report")

        ass_res = await run_query(supabase_admin.table("assessments").select("*, questions:questions(*), answers:answers(*)").eq("applicationId", application_id).order("id", desc=True).limit(1))
        assessment = ass_res.data[0] if ass_res.data else None

        res_res = await run_query(supabase_admin.table("results").select("*").eq("applicationId", application_id).order("id", desc=True).limit(1))
        result = res_res.data[0] if res_res.data else None

        questions = sorted(assessment.get("questions") or [], key=lambda q: q["id"]) if assessment else []
        answers = assessment.get("answers", []) if assessment else []

        detailed_questions = []
        for q in questions:
            ans = next((a for a in answers if a.get("questionId") == q["id"]), None)
            selected = ans.get("selectedOption", "Unanswered") if ans else "Unanswered"
            correct = q.get("correctAnswer", "")
            is_corr = is_answer_correct(selected, correct) if (ans and ans.get("selectedOption")) else False

            opts = q.get("options")
            if isinstance(opts, str):
                try:
                    opts = json.loads(opts)
                except Exception:
                    opts = []

            explanation = is_corr and f'Correct! "{correct}" is the valid solution.' or f'The correct answer is "{correct}". Selected: "{selected}".'
            detailed_questions.append({
                "id": q["id"],
                "questionText": q.get("questionText", ""),
                "options": opts,
                "selectedAnswer": selected,
                "correctAnswer": correct,
                "isCorrect": is_corr,
                "isUnanswered": not bool(ans and ans.get("selectedOption")),
                "skill": q.get("skill", "General"),
                "difficulty": q.get("difficulty", "Medium"),
                "explanation": explanation
            })

        total_q = max(len(questions), (assessment or {}).get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS)
        answered_count = sum(1 for a in answers if a.get("selectedOption"))
        correct_count = sum(1 for q in detailed_questions if q["isCorrect"])
        incorrect_count = answered_count - correct_count
        unanswered_count = total_q - answered_count
        marks_obtained = round(correct_count / max(1, total_q) * 100)
        accuracy = round((correct_count / answered_count) * 100) if answered_count > 0 else 0

        skill_scores = {}
        report_analysis = None
        if result:
            try:
                skill_scores = json.loads(result.get("skillScores", "{}")) if isinstance(result.get("skillScores"), str) else result.get("skillScores", {})
                report_analysis = json.loads(result.get("reportJson", "{}")) if isinstance(result.get("reportJson"), str) else result.get("reportJson", {})
            except Exception:
                pass

        has_analysis = bool(report_analysis and report_analysis.get("strengths")) and PLACEHOLDER_STRENGTH not in report_analysis["strengths"]
        if not has_analysis:
            report_analysis = {}
        skill_results = AssessmentService._combine_skill_results(
            rate_skills(grade_answers(questions, answers)) if assessment and assessment.get("status") == AssessmentStatus.COMPLETED else [],
            application.get("skillRatings") or []
        )

        cand = application.get("candidate", {})
        cand_user = cand.get("user", {}) if isinstance(cand, dict) else {}
        job = application.get("job", {})

        score_val = application.get("score") if application.get("score") is not None else marks_obtained
        pass_fail_status = "QUALIFIED" if score_val >= QUALIFYING_SCORE else ("REVIEW" if score_val >= REVIEW_SCORE else "DISQUALIFIED")
        test_date = (assessment.get("startTime") or assessment.get("createdAt") or application.get("createdAt") or datetime.now().isoformat()) if assessment else (application.get("createdAt") or datetime.now().isoformat())

        time_taken_str = "N/A"
        if assessment and assessment.get("startTime") and assessment.get("endTime"):
            try:
                st = datetime.fromisoformat(assessment["startTime"].replace("Z", "+00:00"))
                et = datetime.fromisoformat(assessment["endTime"].replace("Z", "+00:00"))
                mins = max(1, round((et - st).total_seconds() / 60))
                time_taken_str = f"{mins} mins"
            except Exception:
                time_taken_str = "N/A"

        summary_obj = {
            "passFailStatus": pass_fail_status,
            "score": score_val,
            "testDate": test_date,
            "timeTaken": time_taken_str
        }

        stats_obj = {
            "totalQuestions": total_q,
            "correctAnswers": correct_count,
            "incorrectAnswers": incorrect_count,
            "unansweredQuestions": unanswered_count,
            "marksObtained": marks_obtained,
            "accuracyPercentage": accuracy
        }

        job_obj = {
            "id": job.get("id"),
            "title": job.get("title", ""),
            "department": job.get("department", "")
        }

        candidate_obj = {
            "name": cand_user.get("fullName", "Candidate"),
            "email": cand_user.get("email", ""),
            "phone": cand_user.get("phoneNumber", "")
        }

        ai_skill_analysis_obj = {
            "available": has_analysis,
            "strengths": report_analysis.get("strengths", []),
            "areasForImprovement": report_analysis.get("areasForImprovement", []),
            "detailedFeedback": report_analysis.get("detailedFeedback", "")
        }

        return {
            # Nested structures expected by frontend TestReportDetails
            "summary": summary_obj,
            "stats": stats_obj,
            "job": job_obj,
            "candidate": candidate_obj,
            "aiSkillAnalysis": ai_skill_analysis_obj,
            "questions": detailed_questions,
            "skillScores": skill_scores,
            "skillResults": skill_results,
            # Flat attributes for backwards-compatibility
            "applicationId": application["id"],
            "candidateName": cand_user.get("fullName", "Candidate"),
            "candidateEmail": cand_user.get("email", ""),
            "candidatePhone": cand_user.get("phoneNumber", ""),
            "jobTitle": job.get("title", ""),
            "department": job.get("department", ""),
            "status": application.get("status", ""),
            "finalScore": score_val,
            "recommendation": application.get("recommendation", "REVIEW"),
            "totalQuestions": total_q,
            "correctCount": correct_count,
            "incorrectCount": incorrect_count,
            "unansweredCount": unanswered_count,
            "marksObtained": marks_obtained,
            "accuracyPercentage": accuracy,
            "strengths": report_analysis.get("strengths", []),
            "areasForImprovement": report_analysis.get("areasForImprovement", []),
            "detailedFeedback": report_analysis.get("detailedFeedback", "")
        }

    @staticmethod
    def _required_skills(job: dict) -> List[str]:
        raw = job.get("requiredSkills")
        if isinstance(raw, str):
            try:
                raw = json.loads(raw)
            except ValueError:
                raw = raw.split(",")
        return [str(skill).strip() for skill in raw or [] if str(skill).strip()]

    @staticmethod
    async def get_admin_tests_list(filters: Dict[str, Any]) -> List[dict]:
        apps = await fetch_all(lambda: supabase_admin.table("applications").select("""
            id, status, score, recommendation, createdAt,
            candidate:candidates(user:users(fullName, email)),
            job:jobs(title, department),
            assessments:assessments(id, status, score, startTime, endTime, totalQuestions)
        """).not_.is_("score", "null").order("createdAt", desc=True).order("id", desc=True))

        def choice(name: str) -> Optional[str]:
            value = (filters.get(name) or "").strip().upper()
            return None if value in ("", "ALL") else value

        candidate_filter = (filters.get("candidateName") or "").strip().lower()
        job_filter = (choice("jobTitle") or "").lower()
        status_filter = choice("testStatus")
        # PASS and FAIL are the names used by earlier clients.
        outcome_filter = {"PASS": "QUALIFIED", "FAIL": "FAILED"}.get(choice("passFail"), choice("passFail"))
        try:
            min_score = float(filters.get("minScore") or 0)
        except ValueError as err:
            raise HTTPException(status_code=400, detail="Minimum score must be a number") from err

        output = []
        for app in apps:
            user = (app.get("candidate") or {}).get("user") or {}
            job = app.get("job") or {}
            assessments = sorted(app.get("assessments") or [], key=lambda a: a["id"], reverse=True)
            assessment = assessments[0] if assessments else None
            score = app["score"]
            row = {
                "applicationId": app["id"],
                "candidateName": user.get("fullName", "Candidate"),
                "candidateEmail": user.get("email", ""),
                "jobTitle": job.get("title", ""),
                "department": job.get("department", ""),
                "testStatus": app.get("status") or "PENDING",
                "passFail": _outcome(score),
                "score": score,
                "recommendation": app.get("recommendation"),
                "timeTaken": _format_duration(assessment),
                "testDate": (assessment or {}).get("endTime") or app.get("createdAt"),
            }
            if candidate_filter and not (
                candidate_filter in row["candidateName"].lower() or candidate_filter in row["candidateEmail"].lower()
            ):
                continue
            if job_filter and job_filter not in row["jobTitle"].lower():
                continue
            if status_filter and row["testStatus"] != status_filter:
                continue
            if outcome_filter and row["passFail"] != outcome_filter:
                continue
            if score < min_score:
                continue
            output.append(row)
        return output
