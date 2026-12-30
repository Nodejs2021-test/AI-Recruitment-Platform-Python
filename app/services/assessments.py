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
from app.services.ai.agents.assessment_evaluator import is_answer_correct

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
_assessments_generating: set = set()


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
    def _assessment_skills(application: dict) -> List[Dict[str, Any]]:
        skills_with_ratings = []
        for sr in (application.get("skill_ratings") or []):
            if sr.get("rating") and sr.get("rating", 0) > 0:
                skill_name = sr.get("skill", {}).get("name", "Skill") if isinstance(sr.get("skill"), dict) else "Skill"
                skills_with_ratings.append({"skill": skill_name, "rating": sr["rating"]})

        if not skills_with_ratings:
            job_data = application.get("job", {})
            req_skills = job_data.get("requiredSkills")
            if isinstance(req_skills, str):
                try:
                    job_skills = json.loads(req_skills)
                except Exception:
                    job_skills = [s.strip() for s in req_skills.split(",") if s.strip()]
            elif isinstance(req_skills, list):
                job_skills = req_skills
            else:
                job_skills = ["React", "Python", "SQL"]

            skills_with_ratings = [{"skill": s, "rating": 5} for s in (job_skills or ["React"])]
        return skills_with_ratings

    @staticmethod
    async def _start_or_resume(application_id: int, user_id: int, ip: Optional[str]) -> dict:
        app_res = await run_query(supabase_admin.table("applications").select("""
            *,
            candidate:candidates(userId, experienceYears),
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

        skills_with_ratings = AssessmentService._assessment_skills(application)
        exp_years = cand.get("experienceYears") or 0
        job_ctx = application.get("job")

        if existing:
            existing_questions = sorted(existing.get("questions") or [], key=lambda q: q["id"])
            # Generation stops if the server restarts, so pick it up again when the candidate returns.
            AssessmentService._ensure_questions(
                existing, [q["questionText"] for q in existing_questions], [],
                skills_with_ratings, exp_years, job_ctx,
            )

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

        # Fetch previous questions
        prev_apps_res = await run_query(supabase_admin.table("applications").select("id, assessments(questions(questionText))").eq("candidateId", application["candidateId"]))
        previous_questions = []
        for a in (prev_apps_res.data or []):
            for ass in (a.get("assessments") or []):
                for q in (ass.get("questions") or []):
                    qt = q.get("questionText")
                    if qt:
                        previous_questions.append(qt)

        first_skill = skills_with_ratings[0]["skill"] if skills_with_ratings else "General Technical"

        # Generate Q1 first so the candidate can begin; it falls back to a standard question if the AI is down.
        first_q = await AIService.generate_single_question(
            skills_with_ratings=skills_with_ratings,
            target_skill=first_skill,
            question_index=1,
            previous_questions=previous_questions,
            experience_years=exp_years,
            job=job_ctx
        )

        ass_res = await run_query(supabase_admin.table("assessments").insert({
            "applicationId": application_id,
            "totalQuestions": settings.ASSESSMENT_TOTAL_QUESTIONS,
            "status": AssessmentStatus.PENDING,
            "startTime": datetime.now(timezone.utc).isoformat()
        }))
        assessment = ass_res.data[0] if ass_res.data else None
        if not assessment:
            raise HTTPException(status_code=500, detail="Failed to initialize assessment")

        q1_ins = await run_query(supabase_admin.table("questions").insert({
            "assessmentId": assessment["id"],
            "questionText": first_q["questionText"],
            "options": json.dumps(first_q["options"]),
            "correctAnswer": first_q["correctAnswer"],
            "skill": first_q["skill"],
            "difficulty": first_q["difficulty"]
        }))

        await run_query(supabase_admin.table("applications").update({
            "status": ApplicationStatus.ASSESSMENT_PENDING
        }).eq("id", application_id))

        await run_query(supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": application.get("status", ApplicationStatus.APPLIED),
            "newStatus": ApplicationStatus.ASSESSMENT_PENDING,
            "changedById": user_id,
            "notes": "Adaptive assessment initialized with immediate Q1. Background generator started."
        }))

        AuditService.log(user_id, "START_ASSESSMENT", ip, f"Started assessment ID: {assessment['id']}")

        if not q1_ins.data:
            raise HTTPException(status_code=500, detail="Failed to initialize assessment")

        AssessmentService._ensure_questions(
            assessment, [first_q["questionText"]], previous_questions,
            skills_with_ratings, exp_years, job_ctx,
        )

        return {
            "assessmentId": assessment["id"],
            "status": ApplicationStatus.ASSESSMENT_PENDING,
            "questions": [_public_question(q1_ins.data[0])],
            "savedAnswers": [],
            "startTime": assessment["startTime"],
            "durationMinutes": duration_minutes,
            "totalQuestions": assessment.get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS
        }

    @staticmethod
    def _ensure_questions(
        assessment: dict,
        asked: List[str],
        previous_questions: List[str],
        skills_with_ratings: List[Dict[str, Any]],
        experience_years: int,
        job_context: Any
    ) -> None:
        """Generate the questions that are still missing, unless that is already happening."""
        assessment_id = assessment["id"]
        total = assessment.get("totalQuestions") or settings.ASSESSMENT_TOTAL_QUESTIONS
        if len(asked) >= total or assessment_id in _assessments_generating:
            return
        _assessments_generating.add(assessment_id)
        spawn(AssessmentService._generate_remaining_questions_async(
            assessment_id=assessment_id,
            total=total,
            skills_with_ratings=skills_with_ratings,
            previous_questions=previous_questions + asked,
            experience_years=experience_years,
            job_context=job_context
        ))

    @staticmethod
    async def _generate_remaining_questions_async(
        assessment_id: int,
        total: int,
        skills_with_ratings: List[Dict[str, Any]],
        previous_questions: List[str],
        experience_years: int,
        job_context: Any
    ):
        accumulated = list(previous_questions)
        try:
            # Count again: another run may have finished between the page load and now.
            stored = await run_query(supabase_admin.table("questions").select("id").eq("assessmentId", assessment_id))
            first_index = len(stored.data or []) + 1
            logger.info(f"[BACKGROUND] Generating questions {first_index}..{total} for Assessment ID {assessment_id}...")
            for index in range(first_index, total + 1):
                target_skill = skills_with_ratings[(index - 1) % len(skills_with_ratings)].get("skill", "General")
                q = await AIService.generate_single_question(
                    skills_with_ratings=skills_with_ratings,
                    target_skill=target_skill,
                    question_index=index,
                    previous_questions=accumulated,
                    experience_years=experience_years,
                    job=job_context
                )
                accumulated.append(q["questionText"])
                await run_query(supabase_admin.table("questions").insert({
                    "assessmentId": assessment_id,
                    "questionText": q["questionText"],
                    "options": json.dumps(q["options"]),
                    "correctAnswer": q["correctAnswer"],
                    "skill": q["skill"],
                    "difficulty": q["difficulty"]
                }))
            logger.info(f"[BACKGROUND] Assessment {assessment_id}: All questions generated.")
        finally:
            _assessments_generating.discard(assessment_id)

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

        # Insert results record
        await run_query(supabase_admin.table("results").insert({
            "applicationId": assessment["applicationId"],
            "finalScore": final_score,
            "skillScores": json.dumps({"Overall": final_score}),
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
            new_status=new_status
        ))

        return {
            "message": "Assessment submitted successfully",
            "finalScore": final_score,
            "recommendation": recommendation,
            "status": new_status
        }

    @staticmethod
    async def _process_assessment_evaluation_and_report_async(
        assessment_id: int,
        assessment: dict,
        app_data: dict,
        job_data: dict,
        final_score: float,
        recommendation: str,
        new_status: str
    ):
        logger.info(f"[BACKGROUND] Running detailed evaluation for Assessment {assessment_id}...")
        try:
            skill_ratings_res = await run_query(supabase_admin.table("skill_ratings").select("*, skill:skills(name)").eq("applicationId", assessment["applicationId"]))
            app_ratings = skill_ratings_res.data or []
            skills_with_ratings = [
                {"skill": r.get("skill", {}).get("name", "Skill"), "rating": r.get("rating", 5)}
                for r in app_ratings
            ] or [{"skill": "General", "rating": 5}]

            evaluation = await AIService.evaluate_assessment(
                skills_with_ratings=skills_with_ratings,
                questions=assessment.get("questions", []),
                answers=assessment.get("answers", [])
            )

            report_analysis = await AIService.generate_test_report_analysis(
                job_title=job_data.get("title", "Position"),
                job_description=job_data.get("description", ""),
                required_skills=AssessmentService._required_skills(job_data),
                cv_skills=[s["skill"] for s in skills_with_ratings],
                skill_ratings=skills_with_ratings,
                test_results=evaluation.get("detailedResults", {}).get("answers", []),
                final_score=final_score,
                skill_scores=evaluation.get("skillScores", {})
            )

            # Update results record with deep analysis
            res_update = await run_query(supabase_admin.table("results").select("id").eq("applicationId", assessment["applicationId"]).order("id", desc=True).limit(1))
            if res_update.data:
                await run_query(supabase_admin.table("results").update({
                    "skillScores": json.dumps(evaluation.get("skillScores", {})),
                    "reportJson": json.dumps(report_analysis)
                }).eq("id", res_update.data[0]["id"]))

            cand_user = app_data.get("candidate", {}).get("user", {}) if isinstance(app_data.get("candidate"), dict) else {}
            cand_name = cand_user.get("fullName", "Candidate")
            cand_email = cand_user.get("email", "")

            if new_status == ApplicationStatus.REJECTED and cand_email:
                run_in_background(EmailService.send_rejection_email, cand_name, cand_email, job_data.get("title", "Position"))

            hr_email = settings.HR_EMAIL
            run_in_background(EmailService.send_assessment_completed_email, hr_email, cand_name, job_data.get("title", "Position"), final_score, recommendation)

        except Exception as err:
            logger.error(f"[BACKGROUND] Error in evaluation & report processing: {err}")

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
        marks_obtained = correct_count * 10
        accuracy = round((correct_count / answered_count) * 100) if answered_count > 0 else 0

        skill_scores = {}
        report_analysis = None
        if result:
            try:
                skill_scores = json.loads(result.get("skillScores", "{}")) if isinstance(result.get("skillScores"), str) else result.get("skillScores", {})
                report_analysis = json.loads(result.get("reportJson", "{}")) if isinstance(result.get("reportJson"), str) else result.get("reportJson", {})
            except Exception:
                pass

        if not report_analysis or not report_analysis.get("strengths"):
            report_analysis = {
                "strengths": ["Demonstrated competency in key skill areas."],
                "areasForImprovement": ["Review missed test concepts for full coverage."],
                "detailedFeedback": f"Candidate achieved {application.get('score', 0)}% in the assessment."
            }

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
        job_filter = (filters.get("jobTitle") or "").strip().lower()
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
