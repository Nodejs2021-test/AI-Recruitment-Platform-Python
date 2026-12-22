import os
import json
import time
import asyncio
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from app.core.config import settings
from app.core.constants import AssessmentStatus, ApplicationStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService
from app.services.ai.agents.assessment_evaluator import is_answer_correct

logger = logging.getLogger("assessments_service")

class AssessmentService:
    @staticmethod
    async def initialize_assessment(application_id: int, user_id: int, ip: Optional[str] = None) -> dict:
        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(userId, experienceYears),
            job:jobs(*),
            skill_ratings:skill_ratings(*, skill:skills(*))
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        cand = application.get("candidate", {})
        if cand.get("userId") != user_id:
            raise HTTPException(status_code=403, detail="Unauthorized")

        duration_minutes = settings.ASSESSMENT_DURATION_MINUTES

        # Check existing assessment
        existing_res = supabase_admin.table("assessments").select("*, questions:questions(*)").eq("applicationId", application_id).limit(1).execute()
        existing = existing_res.data[0] if existing_res.data else None

        if existing:
            if existing.get("status") == AssessmentStatus.COMPLETED:
                raise HTTPException(status_code=400, detail="Assessment already completed")

            q_list = []
            for q in existing.get("questions", []):
                opts = q.get("options")
                if isinstance(opts, str):
                    try:
                        opts = json.loads(opts)
                    except Exception:
                        opts = []
                q_list.append({
                    "id": q["id"],
                    "questionText": q["questionText"],
                    "options": opts,
                    "skill": q.get("skill"),
                    "difficulty": q.get("difficulty")
                })

            answers_res = supabase_admin.table("answers").select("*").eq("assessmentId", existing["id"]).execute()
            saved_answers = [
                {"questionId": a["questionId"], "selectedOption": a["selectedOption"]}
                for a in (answers_res.data or [])
            ]

            return {
                "assessmentId": existing["id"],
                "status": ApplicationStatus.ASSESSMENT_PENDING,
                "questions": q_list,
                "savedAnswers": saved_answers,
                "startTime": existing.get("startTime") or datetime.utcnow().isoformat(),
                "durationMinutes": duration_minutes
            }

        # Build skills with ratings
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

        # Fetch previous questions
        prev_apps_res = supabase_admin.table("applications").select("id, assessments(questions(questionText))").eq("candidateId", application["candidateId"]).execute()
        previous_questions = []
        for a in (prev_apps_res.data or []):
            for ass in (a.get("assessments") or []):
                for q in (ass.get("questions") or []):
                    qt = q.get("questionText")
                    if qt:
                        previous_questions.append(qt)

        exp_years = cand.get("experienceYears", 0)
        job_ctx = application.get("job")
        first_skill = skills_with_ratings[0]["skill"] if skills_with_ratings else "General Technical"

        # Generate Q1 rapidly
        try:
            first_q = await AIService.generate_single_question(
                skills_with_ratings=skills_with_ratings,
                target_skill=first_skill,
                question_index=1,
                previous_questions=previous_questions,
                experience_years=exp_years,
                job=job_ctx
            )
        except Exception as err:
            logger.error(f"Error generating Q1: {err}")
            first_q = {
                "questionText": f"What is a primary principle in {first_skill}?",
                "options": [
                    f"Following standard modular design and clear architecture in {first_skill}",
                    "Hardcoding production credentials",
                    "Bypassing automated testing",
                    "Ignoring exception handling"
                ],
                "correctAnswer": f"Following standard modular design and clear architecture in {first_skill}",
                "explanation": "Modular design ensures maintainable software engineering practices.",
                "skill": first_skill,
                "difficulty": "Medium",
                "isLogical": False,
                "timeLimitSeconds": 0,
                "requiresWhiteboard": False
            }

        ass_res = supabase_admin.table("assessments").insert({
            "applicationId": application_id,
            "totalQuestions": 10,
            "status": AssessmentStatus.PENDING,
            "startTime": datetime.utcnow().isoformat()
        }).execute()
        assessment = ass_res.data[0] if ass_res.data else None
        if not assessment:
            raise HTTPException(status_code=500, detail="Failed to initialize assessment")

        q1_ins = supabase_admin.table("questions").insert({
            "assessmentId": assessment["id"],
            "questionText": first_q["questionText"],
            "options": json.dumps(first_q["options"]),
            "correctAnswer": first_q["correctAnswer"],
            "skill": first_q["skill"],
            "difficulty": first_q["difficulty"]
        }).execute()

        supabase_admin.table("applications").update({
            "status": ApplicationStatus.ASSESSMENT_PENDING
        }).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": application.get("status", ApplicationStatus.APPLIED),
            "newStatus": ApplicationStatus.ASSESSMENT_PENDING,
            "changedById": user_id,
            "notes": "Adaptive assessment initialized with immediate Q1. Background generator started."
        }).execute()

        AuditService.log(user_id, "START_ASSESSMENT", ip, f"Started assessment ID: {assessment['id']}")

        q1_db = q1_ins.data[0] if q1_ins.data else {}
        questions_to_send = [{
            "id": q1_db.get("id"),
            "questionText": first_q["questionText"],
            "options": first_q["options"],
            "skill": first_q["skill"],
            "difficulty": first_q["difficulty"]
        }]

        # Background generation for Q2..10
        accumulated_previous = previous_questions + [first_q["questionText"]]
        asyncio.create_task(AssessmentService._generate_remaining_questions_async(
            assessment_id=assessment["id"],
            skills_with_ratings=skills_with_ratings,
            previous_questions=accumulated_previous,
            experience_years=exp_years,
            job_context=job_ctx
        ))

        return {
            "assessmentId": assessment["id"],
            "status": ApplicationStatus.ASSESSMENT_PENDING,
            "questions": questions_to_send,
            "savedAnswers": [],
            "startTime": assessment["startTime"],
            "durationMinutes": duration_minutes
        }

    @staticmethod
    async def _generate_remaining_questions_async(
        assessment_id: int,
        skills_with_ratings: List[Dict[str, Any]],
        previous_questions: List[str],
        experience_years: int,
        job_context: Any
    ):
        logger.info(f"[BACKGROUND] Generating questions 2..10 for Assessment ID {assessment_id}...")
        accumulated = list(previous_questions)
        num_skills = len(skills_with_ratings) or 1

        for index in range(2, 11):
            try:
                skill_idx = (index - 1) % num_skills
                target_skill = skills_with_ratings[skill_idx].get("skill", "General") if skills_with_ratings else "General"

                q = await AIService.generate_single_question(
                    skills_with_ratings=skills_with_ratings,
                    target_skill=target_skill,
                    question_index=index,
                    previous_questions=accumulated,
                    experience_years=experience_years,
                    job=job_context
                )
                accumulated.append(q["questionText"])

                supabase_admin.table("questions").insert({
                    "assessmentId": assessment_id,
                    "questionText": q["questionText"],
                    "options": json.dumps(q["options"]),
                    "correctAnswer": q["correctAnswer"],
                    "skill": q["skill"],
                    "difficulty": q["difficulty"]
                }).execute()
            except Exception as err:
                logger.error(f"[BACKGROUND] Error generating question {index}: {err}")

        logger.info(f"[BACKGROUND] Assessment {assessment_id}: All questions generated.")

    @staticmethod
    def _verify_assessment_owner(assessment_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = supabase_admin.table("assessments").select(
            "id, application:applications(candidate:candidates(userId))"
        ).eq("id", assessment_id).single().execute()
        ass = res.data
        if not ass:
            raise HTTPException(status_code=404, detail="Assessment not found")
        owner_id = (ass.get("application") or {}).get("candidate", {}).get("userId")
        if owner_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your assessment")

    @staticmethod
    async def get_assessment_questions(assessment_id: int, user_id: Optional[int] = None) -> List[dict]:
        AssessmentService._verify_assessment_owner(assessment_id, user_id)
        res = supabase_admin.table("questions").select("*").eq("assessmentId", assessment_id).order("id").execute()
        questions = res.data or []
        output = []
        for q in questions:
            opts = q.get("options")
            if isinstance(opts, str):
                try:
                    opts = json.loads(opts)
                except Exception:
                    opts = []
            output.append({
                "id": q["id"],
                "questionText": q["questionText"],
                "options": opts,
                "skill": q.get("skill"),
                "difficulty": q.get("difficulty")
            })
        return output

    @staticmethod
    async def save_assessment_answer(assessment_id: int, question_id: int, selected_option: str, user_id: Optional[int] = None) -> bool:
        AssessmentService._verify_assessment_owner(assessment_id, user_id)
        ass_res = supabase_admin.table("assessments").select("*").eq("id", assessment_id).single().execute()
        assessment = ass_res.data
        if not assessment:
            raise HTTPException(status_code=404, detail="Assessment not found")
        if assessment.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment is already submitted")

        q_res = supabase_admin.table("questions").select("*").eq("id", question_id).single().execute()
        question = q_res.data
        if not question or question.get("assessmentId") != assessment_id:
            raise HTTPException(status_code=404, detail="Question not found in this assessment")

        correct_flag = is_answer_correct(selected_option, question.get("correctAnswer", ""))

        existing_res = supabase_admin.table("answers").select("id").eq("assessmentId", assessment_id).eq("questionId", question_id).maybe_single().execute()
        existing = existing_res.data if existing_res else None

        if existing:
            supabase_admin.table("answers").update({
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            }).eq("id", existing["id"]).execute()
        else:
            supabase_admin.table("answers").insert({
                "assessmentId": assessment_id,
                "questionId": question_id,
                "selectedOption": selected_option,
                "isCorrect": correct_flag
            }).execute()

        return True

    @staticmethod
    async def submit_and_grade_assessment(assessment_id: int, hr_user_id: int, ip: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        AssessmentService._verify_assessment_owner(assessment_id, user_id)
        ass_res = supabase_admin.table("assessments").select("""
            *,
            application:applications(
                *,
                job:jobs(*),
                candidate:candidates(user:users(*), skillRatings:skill_ratings(*, skill:skills(*)))
            ),
            questions:questions(*),
            answers:answers(*)
        """).eq("id", assessment_id).single().execute()
        assessment = ass_res.data
        if not assessment:
            raise HTTPException(status_code=404, detail="Assessment not found")
        if assessment.get("status") == AssessmentStatus.COMPLETED:
            raise HTTPException(status_code=400, detail="Assessment already submitted")

        app_data = assessment.get("application", {})
        job_data = app_data.get("job", {})
        total_questions = len(assessment.get("questions") or []) or 10
        answers = assessment.get("answers") or []
        correct_count = sum(1 for a in answers if a.get("isCorrect"))
        final_score = round((correct_count / max(1, total_questions)) * 100)

        recommendation = "SHORTLIST" if final_score >= 70 else ("REVIEW" if final_score >= 50 else "REJECT")
        new_status = (
            ApplicationStatus.ASSESSMENT_QUALIFIED
            if final_score >= 70
            else (ApplicationStatus.HR_REVIEW if final_score >= 50 else ApplicationStatus.REJECTED)
        )

        # Update assessment
        supabase_admin.table("assessments").update({
            "status": AssessmentStatus.COMPLETED,
            "score": final_score,
            "endTime": datetime.utcnow().isoformat()
        }).eq("id", assessment_id).execute()

        # Insert results record
        supabase_admin.table("results").insert({
            "applicationId": assessment["applicationId"],
            "finalScore": final_score,
            "skillScores": json.dumps({"Overall": final_score}),
            "recommendation": recommendation,
            "reportJson": json.dumps({"summary": f"Assessment scored {final_score}%. Correct answers: {correct_count}/{total_questions}"})
        }).execute()

        # Update application
        supabase_admin.table("applications").update({
            "status": new_status,
            "score": final_score,
            "recommendation": recommendation
        }).eq("id", assessment["applicationId"]).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": assessment["applicationId"],
            "previousStatus": ApplicationStatus.ASSESSMENT_PENDING,
            "newStatus": new_status,
            "changedById": hr_user_id,
            "notes": f"Assessment completed. Deterministic Score: {final_score}%. Recommendation: {recommendation}."
        }).execute()

        AuditService.log(hr_user_id, "SUBMIT_ASSESSMENT", ip, f"Submitted assessment ID: {assessment_id}, Score: {final_score}%")

        # Background detailed evaluation & email dispatch
        asyncio.create_task(AssessmentService._process_assessment_evaluation_and_report_async(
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
            skill_ratings_res = supabase_admin.table("skill_ratings").select("*, skill:skills(name)").eq("applicationId", assessment["applicationId"]).execute()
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
                required_skills=[job_data.get("title", "")],
                cv_skills=[s["skill"] for s in skills_with_ratings],
                skill_ratings=skills_with_ratings,
                test_results=assessment.get("questions", []),
                final_score=final_score,
                skill_scores=evaluation.get("skillScores", {})
            )

            # Update results record with deep analysis
            res_update = supabase_admin.table("results").select("id").eq("applicationId", assessment["applicationId"]).order("id", desc=True).limit(1).execute()
            if res_update.data:
                supabase_admin.table("results").update({
                    "skillScores": json.dumps(evaluation.get("skillScores", {})),
                    "reportJson": json.dumps(report_analysis)
                }).eq("id", res_update.data[0]["id"]).execute()

            cand_user = app_data.get("candidate", {}).get("user", {}) if isinstance(app_data.get("candidate"), dict) else {}
            cand_name = cand_user.get("fullName", "Candidate")
            cand_email = cand_user.get("email", "")

            if new_status == ApplicationStatus.REJECTED and cand_email:
                try:
                    EmailService.send_rejection_email(cand_name, cand_email, job_data.get("title", "Position"))
                except Exception as e:
                    logger.error(f"Failed to send rejection email: {e}")

            hr_email = settings.HR_EMAIL
            try:
                EmailService.send_assessment_completed_email(hr_email, cand_name, job_data.get("title", "Position"), final_score, recommendation)
            except Exception as e:
                logger.error(f"Failed to send HR assessment notification: {e}")

        except Exception as err:
            logger.error(f"[BACKGROUND] Error in evaluation & report processing: {err}")

    @staticmethod
    async def get_candidate_tests(user_id: int) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []

        apps_res = supabase_admin.table("applications").select("""
            id,
            status,
            score,
            recommendation,
            createdAt,
            job:jobs(id, title, department, requiredSkills),
            assessments:assessments(id, status, score, startTime, endTime, totalQuestions)
        """).eq("candidateId", candidate["id"]).order("createdAt", desc=True).execute()

        apps = apps_res.data or []
        output = []
        for app in apps:
            assessments = app.get("assessments") or []
            assessment = assessments[0] if assessments else None
            time_taken = "N/A"
            if assessment and assessment.get("startTime") and assessment.get("endTime"):
                try:
                    s = datetime.fromisoformat(assessment["startTime"].replace("Z", "+00:00"))
                    e = datetime.fromisoformat(assessment["endTime"].replace("Z", "+00:00"))
                    diff = int((e - s).total_seconds())
                    mins = diff // 60
                    secs = diff % 60
                    time_taken = f"{mins}m {secs}s"
                except Exception:
                    time_taken = "Completed"
            elif assessment and assessment.get("startTime"):
                time_taken = "In progress"

            score = app.get("score") if app.get("score") is not None else (assessment.get("score") if assessment else None)
            if score is not None:
                pass_fail = "QUALIFIED" if score >= 70 else ("REVIEW" if score >= 50 else "FAILED")
            elif app.get("status") == ApplicationStatus.ASSESSMENT_QUALIFIED:
                pass_fail = "QUALIFIED"
            elif app.get("status") == ApplicationStatus.HR_REVIEW:
                pass_fail = "REVIEW"
            elif app.get("status") in ("ASSESSMENT_FAILED", ApplicationStatus.REJECTED):
                pass_fail = "FAILED"
            else:
                pass_fail = "PENDING"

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
                "timeTaken": time_taken,
                "totalQuestions": assessment.get("totalQuestions", 10) if assessment else 10
            })
        return output

    @staticmethod
    async def get_test_report(application_id: int, requesting_user_id: Optional[int] = None, requesting_user_role: Optional[str] = None) -> dict:
        app_res = supabase_admin.table("applications").select("""
            *,
            job:jobs(*),
            candidate:candidates(
              id,
              userId,
              experienceYears,
              user:users(*)
            ),
            skillRatings:skill_ratings(*, skill:skills(*))
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Test report not found for this application")

        role_upper = (requesting_user_role or "").upper()
        owner_id = (application.get("candidate") or {}).get("userId")
        if requesting_user_id is not None and role_upper not in (Roles.HR, Roles.ADMIN) and owner_id != requesting_user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not authorized to view this test report")

        ass_res = supabase_admin.table("assessments").select("*, questions:questions(*), answers:answers(*)").eq("applicationId", application_id).order("id", desc=True).limit(1).execute()
        assessment = ass_res.data[0] if ass_res.data else None

        res_res = supabase_admin.table("results").select("*").eq("applicationId", application_id).order("id", desc=True).limit(1).execute()
        result = res_res.data[0] if res_res.data else None

        questions = assessment.get("questions", []) if assessment else []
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

        total_q = len(questions) or 10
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
        pass_fail_status = "QUALIFIED" if score_val >= 70 else ("REVIEW" if score_val >= 50 else "DISQUALIFIED")
        test_date = (assessment.get("startTime") or assessment.get("createdAt") or application.get("createdAt") or datetime.now().isoformat()) if assessment else (application.get("createdAt") or datetime.now().isoformat())

        time_taken_str = "15 mins"
        if assessment and assessment.get("startTime") and assessment.get("endTime"):
            try:
                st = datetime.fromisoformat(assessment["startTime"].replace("Z", "+00:00"))
                et = datetime.fromisoformat(assessment["endTime"].replace("Z", "+00:00"))
                mins = max(1, round((et - st).total_seconds() / 60))
                time_taken_str = f"{mins} mins"
            except Exception:
                time_taken_str = "15 mins"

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
    async def get_admin_tests_list(filters: Dict[str, Any]) -> List[dict]:
        query = supabase_admin.table("applications").select("""
            id,
            status,
            score,
            recommendation,
            createdAt,
            candidate:candidates(
              id,
              userId,
              user:users(fullName, email, phoneNumber)
            ),
            job:jobs(id, title, department),
            assessments:assessments(id, status, score, startTime, endTime, totalQuestions),
            results:results(*)
        """).not_.is_("score", "null").order("createdAt", desc=True)

        res = query.execute()
        apps = res.data or []

        filtered = []
        for app in apps:
            cand_user = app.get("candidate", {}).get("user", {}) if isinstance(app.get("candidate"), dict) else {}
            name = cand_user.get("fullName", "").lower()
            job_title = app.get("job", {}).get("title", "").lower()
            score = app.get("score") or 0

            cand_filter = (filters.get("candidateName") or "").lower()
            job_filter = (filters.get("jobTitle") or "").lower()
            status_filter = filters.get("testStatus")
            pass_fail_filter = filters.get("passFail")
            min_score = filters.get("minScore")

            if cand_filter and cand_filter not in name:
                continue
            if job_filter and job_filter not in job_title:
                continue
            if status_filter and app.get("status") != status_filter:
                continue
            if min_score and score < float(min_score):
                continue
            if pass_fail_filter:
                if pass_fail_filter == "PASS" and score < 70:
                    continue
                if pass_fail_filter == "REVIEW" and not (50 <= score < 70):
                    continue
                if pass_fail_filter == "FAIL" and score >= 50:
                    continue

            filtered.append(app)
        return filtered
