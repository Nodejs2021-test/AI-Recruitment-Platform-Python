import json
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from app.core.concurrency import fetch_all, run_in_background, run_query
from app.core.config import settings
from app.models.enums import AssessmentStatus, ApplicationStatus, Roles
from app.repositories.application_repository import application_repository
from app.repositories.assessment_repository import assessment_repository, result_repository
from app.repositories.candidate_repository import candidate_repository
from app.repositories.skill_repository import skill_rating_repository
from app.services.ai import AIService
from app.services.ai.agents.assessment_evaluator import grade_answers, is_answer_correct, rate_skills
from app.services.ai.errors import AIServiceError
from app.services.skill_service import unique_skill_ratings
from app.utils.email import EmailService
from app.utils.parsing import parse_utc
from app.utils.skill_names import skill_key

logger = logging.getLogger("assessments_service")

QUALIFYING_SCORE = 70
REVIEW_SCORE = 50

# Text an earlier version stored as the report when the AI was unavailable.
PLACEHOLDER_STRENGTH = "Demonstrated proficiency in core technical concepts."


def _outcome(score: Optional[float]) -> str:
    if score is None:
        return "PENDING"
    if score >= QUALIFYING_SCORE:
        return "QUALIFIED"
    return "REVIEW" if score >= REVIEW_SCORE else "FAILED"


def _format_duration(assessment: Optional[dict]) -> str:
    if not assessment or not assessment.get("startTime"):
        return "N/A"
    if not assessment.get("endTime"):
        return "In progress"
    try:
        seconds = int((parse_utc(assessment["endTime"]) - parse_utc(assessment["startTime"])).total_seconds())
    except ValueError:
        return "Completed"
    return f"{seconds // 60}m {seconds % 60}s"


class AssessmentReportService:
    @staticmethod
    async def _skill_results(application_id: int, tested: List[dict]) -> List[dict]:
        ratings = await run_query(skill_rating_repository.table().select("id, rating, skill:skills(name)").eq("applicationId", application_id))
        return AssessmentReportService._combine_skill_results(tested, ratings.data or [])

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
            await AssessmentReportService._write_ai_report(assessment["applicationId"], job_data, final_score, graded, skill_scores)
        except AIServiceError as err:
            await AssessmentReportService._save_ai_report(assessment["applicationId"], {"analysisStatus": "FAILED", "errorCode": err.code})
        except Exception:
            logger.exception(f"[BACKGROUND] Could not write the report for Assessment {assessment_id}")

    @staticmethod
    async def _write_ai_report(application_id: int, job: dict, final_score: float, graded: List[dict], skill_scores: Dict[str, float]) -> None:
        ratings = await run_query(skill_rating_repository.table().select("id, rating, skill:skills(name)").eq("applicationId", application_id))
        rated = [
            {"skill": row["skill"]["name"], "rating": row.get("rating")}
            for row in unique_skill_ratings(ratings.data or []) if isinstance(row.get("skill"), dict)
        ]
        report = await AIService.generate_test_report_analysis(
            job_title=job.get("title", "Position"),
            job_description=job.get("description", ""),
            required_skills=AssessmentReportService._required_skills(job),
            cv_skills=[entry["skill"] for entry in rated],
            skill_ratings=rated,
            test_results=graded,
            final_score=final_score,
            skill_scores=skill_scores
        )
        await AssessmentReportService._save_ai_report(application_id, {**report, "analysisStatus": "COMPLETED"})

    @staticmethod
    async def _save_ai_report(application_id: int, report: dict) -> None:
        latest = await run_query(result_repository.table().select("id").eq("applicationId", application_id).order("id", desc=True).limit(1))
        if latest.data:
            await result_repository.update({"reportJson": json.dumps(report)}, id=latest.data[0]["id"])

    @staticmethod
    async def retry_ai_report(application_id: int) -> dict:
        """Write a missing AI report on request. An AI failure is reported to the caller and changes nothing."""
        res = await run_query(assessment_repository.table().select(
            "id, status, score, application:applications(id, job:jobs(*)), questions:questions(*), answers:answers(*)"
        ).eq("applicationId", application_id).eq("status", AssessmentStatus.COMPLETED).order("id", desc=True).limit(1))
        assessment = res.data[0] if res.data else None
        if not assessment:
            raise HTTPException(status_code=404, detail="Completed assessment not found")
        graded = grade_answers(assessment.get("questions") or [], assessment.get("answers") or [])
        scores = {r["skill"]: round(r["correct"] / r["total"] * 100) for r in rate_skills(graded)}
        await AssessmentReportService._write_ai_report(
            application_id, (assessment.get("application") or {}).get("job") or {}, assessment.get("score") or 0, graded, scores
        )
        return {"message": "The AI analysis is ready."}

    @staticmethod
    async def get_candidate_tests(user_id: int) -> List[dict]:
        candidate = await candidate_repository.find_one("id", userId=user_id)
        if not candidate:
            return []

        apps_res = await run_query(application_repository.table().select("""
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
        application = await application_repository.find_one("""
            *,
            job:jobs(*),
            candidate:candidates(
              id,
              userId,
              experienceYears,
              user:users(fullName, email, phoneNumber)
            ),
            skillRatings:skill_ratings(*, skill:skills(*))
        """, id=application_id)
        if not application:
            raise HTTPException(status_code=404, detail="Test report not found for this application")

        role_upper = (requesting_user_role or "").upper()
        owner_id = (application.get("candidate") or {}).get("userId")
        if requesting_user_id is not None and role_upper not in (Roles.HR, Roles.ADMIN) and owner_id != requesting_user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not authorized to view this test report")

        ass_res = await run_query(assessment_repository.table().select("*, questions:questions(*), answers:answers(*)").eq("applicationId", application_id).order("id", desc=True).limit(1))
        assessment = ass_res.data[0] if ass_res.data else None

        res_res = await run_query(result_repository.table().select("*").eq("applicationId", application_id).order("id", desc=True).limit(1))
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
        skill_results = AssessmentReportService._combine_skill_results(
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
        apps = await fetch_all(lambda: application_repository.table().select("""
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
