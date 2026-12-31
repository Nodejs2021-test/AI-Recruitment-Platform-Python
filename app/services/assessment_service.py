import asyncio
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Optional, List, Dict
from fastapi import HTTPException
from app.core.concurrency import run_query, spawn
from app.core.config import settings
from app.models.enums import AssessmentStatus, ApplicationStatus
from app.repositories.application_repository import application_repository, status_log_repository
from app.repositories.assessment_repository import answer_repository, assessment_repository, question_repository, result_repository
from app.services.ai.agents.assessment_evaluator import grade_answers, is_answer_correct, rate_skills
from app.services.ai.errors import AIServiceError
from app.services.assessment_report_service import AssessmentReportService
from app.services.audit_service import AuditService
from app.services.cv_analysis_service import is_current, stored_analysis
from app.services.question_service import plan_skills, prepare_questions
from app.services.skill_service import unique_skill_ratings
from app.utils.parsing import parse_utc
from app.utils.skill_names import skill_key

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

def _deadline(assessment: dict) -> Optional[datetime]:
    if not assessment.get("startTime"):
        return None
    return parse_utc(assessment["startTime"]) + timedelta(minutes=settings.ASSESSMENT_DURATION_MINUTES)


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
        required = AssessmentReportService._required_skills(application.get("job") or {})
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
        application = await application_repository.find_one("""
            *,
            candidate:candidates(userId, experienceYears, resumes(id, parsedData)),
            job:jobs(*),
            skill_ratings:skill_ratings(*, skill:skills(*))
        """, id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        cand = application.get("candidate", {})
        if cand.get("userId") != user_id:
            raise HTTPException(status_code=403, detail="Unauthorized")

        duration_minutes = settings.ASSESSMENT_DURATION_MINUTES

        # Check existing assessment
        existing_res = await run_query(assessment_repository.table().select("*, questions:questions(*)").eq("applicationId", application_id).order("id", desc=True).limit(1))
        existing = existing_res.data[0] if existing_res.data else None
        if existing and existing.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment already completed")
        if application.get("status") not in STARTABLE_STATUSES:
            raise HTTPException(status_code=409, detail="The assessment is not available for this application")

        if existing:
            existing_questions = await AssessmentService._complete_older_test(existing, application)
            answers_res = await run_query(answer_repository.table().select("*").eq("assessmentId", existing["id"]))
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

        ass_res = await assessment_repository.insert({
            "applicationId": application_id,
            "totalQuestions": len(questions),
            "status": AssessmentStatus.PENDING,
            "startTime": datetime.now(timezone.utc).isoformat()
        })
        assessment = ass_res[0] if ass_res else None
        if not assessment:
            raise HTTPException(status_code=500, detail="Failed to initialize assessment")

        try:
            stored = await question_repository.insert(AssessmentService._question_rows(assessment["id"], questions))
            if len(stored or []) != len(questions):
                raise HTTPException(status_code=500, detail="Failed to initialize assessment")
        except Exception:
            await question_repository.delete(assessmentId=assessment["id"])
            await assessment_repository.delete(id=assessment["id"])
            raise

        await application_repository.update({
            "status": ApplicationStatus.ASSESSMENT_PENDING
        }, id=application_id)

        await status_log_repository.add(
            application_id, application.get("status", ApplicationStatus.APPLIED), ApplicationStatus.ASSESSMENT_PENDING, user_id,
            "Assessment started. Skills tested: " + ", ".join(f"{e['skill']} ({e['count']})" for e in plan) + ".",
        )

        AuditService.log(user_id, "START_ASSESSMENT", ip, f"Started assessment ID: {assessment['id']}")

        return {
            "assessmentId": assessment["id"],
            "status": ApplicationStatus.ASSESSMENT_PENDING,
            "questions": [_public_question(q) for q in sorted(stored, key=lambda q: q["id"])],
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
        stored = await question_repository.insert(AssessmentService._question_rows(assessment["id"], added))
        return questions + sorted(stored or [], key=lambda q: q["id"])

    @staticmethod
    def _verify_assessment_owner(assessment_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = assessment_repository.table().select(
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
        res = await run_query(question_repository.table().select("*").eq("assessmentId", assessment_id).order("id"))
        return [_public_question(q) for q in (res.data or [])]

    @staticmethod
    async def save_assessment_answer(assessment_id: int, question_id: int, selected_option: str, user_id: Optional[int] = None) -> bool:
        await asyncio.to_thread(AssessmentService._verify_assessment_owner, assessment_id, user_id)
        assessment = await assessment_repository.find_one(id=assessment_id)
        if not assessment:
            raise HTTPException(status_code=404, detail="Assessment not found")
        if assessment.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment is already submitted")
        deadline = _deadline(assessment)
        if deadline and datetime.now(timezone.utc) > deadline + SUBMISSION_GRACE:
            raise HTTPException(status_code=409, detail="The time limit for this assessment has passed")

        question = await question_repository.find_one(id=question_id)
        if not question or question.get("assessmentId") != assessment_id:
            raise HTTPException(status_code=404, detail="Question not found in this assessment")

        correct_flag = is_answer_correct(selected_option, question.get("correctAnswer", ""))

        existing_res = await run_query(answer_repository.table().select("id").eq("assessmentId", assessment_id).eq("questionId", question_id).limit(1))
        existing = existing_res.data[0] if existing_res.data else None

        if existing:
            await answer_repository.update({
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            }, id=existing["id"])
        else:
            await answer_repository.insert({
                "assessmentId": assessment_id,
                "questionId": question_id,
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            })

        return True

    @staticmethod
    async def submit_and_grade_assessment(assessment_id: int, hr_user_id: int, ip: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        await asyncio.to_thread(AssessmentService._verify_assessment_owner, assessment_id, user_id)
        assessment = await assessment_repository.find_one("""
            *,
            application:applications(
                *,
                job:jobs(*),
                candidate:candidates(user:users(fullName, email))
            ),
            questions:questions(*),
            answers:answers(*)
        """, id=assessment_id)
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
        completed = await run_query(assessment_repository.table().update({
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
        await result_repository.insert({
            "applicationId": assessment["applicationId"],
            "finalScore": final_score,
            "skillScores": json.dumps(skill_scores),
            "recommendation": recommendation,
            "reportJson": json.dumps({"summary": f"Assessment scored {final_score}%. Correct answers: {correct_count}/{total_questions}"})
        })

        # Update application
        await application_repository.update({
            "status": new_status,
            "score": final_score,
            "recommendation": recommendation
        }, id=assessment["applicationId"])

        await status_log_repository.add(
            assessment["applicationId"], ApplicationStatus.ASSESSMENT_PENDING, new_status, hr_user_id,
            f"Assessment completed. Deterministic Score: {final_score}%. Recommendation: {recommendation}."
            + ("" if all_questions_ready else f" Only {len(questions)} of {total_questions} questions could be generated."),
        )

        AuditService.log(hr_user_id, "SUBMIT_ASSESSMENT", ip, f"Submitted assessment ID: {assessment_id}, Score: {final_score}%")

        # Background detailed evaluation & email dispatch
        spawn(AssessmentReportService._process_assessment_evaluation_and_report_async(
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
            "skillResults": await AssessmentReportService._skill_results(assessment["applicationId"], skill_results)
        }
