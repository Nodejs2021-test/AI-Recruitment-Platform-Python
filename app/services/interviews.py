import json
import time
import asyncio
import logging
from datetime import datetime
from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from app.core.config import settings
from app.core.constants import InterviewStatus, InterviewMode, ApplicationStatus, JobStatus
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.email import EmailService
from app.services.ai import AIService

logger = logging.getLogger("interviews_service")

class InterviewService:
    @staticmethod
    async def submit_candidate_slots(slots: List[Any], user_id: int, ip: Optional[str] = None) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            c_ins = supabase_admin.table("candidates").insert({"userId": user_id}).execute()
            candidate = c_ins.data[0] if c_ins.data else None

        if not candidate:
            raise HTTPException(status_code=500, detail="Candidate not found")

        candidate_id = candidate["id"]
        supabase_admin.table("interview_slots").delete().eq("candidateId", candidate_id).eq("status", "AVAILABLE").execute()

        slots_to_insert = []
        for s in slots:
            date_val = getattr(s, "date", None) or (s.get("date") if isinstance(s, dict) else "")
            time_val = getattr(s, "timeSlot", None) or (s.get("timeSlot") if isinstance(s, dict) else "")
            if date_val and time_val:
                slots_to_insert.append({
                    "candidateId": candidate_id,
                    "date": date_val,
                    "timeSlot": time_val,
                    "status": "AVAILABLE"
                })

        created_slots = []
        if slots_to_insert:
            ins = supabase_admin.table("interview_slots").insert(slots_to_insert).execute()
            created_slots = ins.data or []

        AuditService.log(user_id, "SUBMIT_AVAILABILITY_SLOTS", ip, f"Candidate submitted {len(created_slots)} available slots")
        return created_slots

    @staticmethod
    async def get_candidate_slots(user_id: int) -> List[dict]:
        cand_res = supabase_admin.table("candidates").select("id").eq("userId", user_id).maybe_single().execute()
        candidate = cand_res.data if cand_res else None
        if not candidate:
            return []
        res = supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate["id"]).execute()
        return res.data or []

    @staticmethod
    async def get_applicant_slots(candidate_id: int) -> List[dict]:
        res = supabase_admin.table("interview_slots").select("*").eq("candidateId", candidate_id).eq("status", "AVAILABLE").execute()
        return res.data or []

    @staticmethod
    async def schedule_interview(
        application_id: int,
        slot_id: int,
        interviewer_name: str,
        meeting_link: str,
        hr_user_id: int,
        hr_user_email: str,
        ip: Optional[str] = None
    ) -> dict:
        slot_res = supabase_admin.table("interview_slots").select("*").eq("id", slot_id).single().execute()
        slot = slot_res.data
        if not slot:
            raise HTTPException(status_code=404, detail="Interview slot not found")
        if slot.get("status") != "AVAILABLE":
            raise HTTPException(status_code=400, detail="Slot is not available")

        app_res = supabase_admin.table("applications").select("*, candidate:candidates(user:users(*)), job:jobs(*)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        supabase_admin.table("interview_slots").update({"status": "BOOKED"}).eq("id", slot_id).execute()

        int_res = supabase_admin.table("interviews").insert({
            "applicationId": application_id,
            "date": slot["date"],
            "timeSlot": slot["timeSlot"],
            "interviewerName": interviewer_name,
            "meetingLink": meeting_link,
            "status": InterviewStatus.SCHEDULED
        }).execute()
        interview = int_res.data[0] if int_res.data else None

        supabase_admin.table("applications").update({
            "status": ApplicationStatus.INTERVIEW_SCHEDULED
        }).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": application.get("status", ApplicationStatus.APPLIED),
            "newStatus": ApplicationStatus.INTERVIEW_SCHEDULED,
            "changedById": hr_user_id,
            "notes": f"Interview scheduled on {slot['date']} at {slot['timeSlot']} with {interviewer_name}."
        }).execute()

        AuditService.log(hr_user_id, "BOOK_INTERVIEW", ip, f"Scheduled interview for application ID: {application_id}")

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position") if isinstance(application.get("job"), dict) else "Position"

        if cand_email:
            try:
                EmailService.send_interview_scheduled_email(
                    cand_name, cand_email, job_title, slot["date"], slot["timeSlot"], interviewer_name, meeting_link
                )
            except Exception as e:
                logger.error(f"Failed to send candidate interview email: {e}")

        if hr_user_email:
            try:
                EmailService.send_hr_interview_notification_email(
                    hr_user_email, cand_name, job_title, slot["date"], slot["timeSlot"], interviewer_name, meeting_link
                )
            except Exception as e:
                logger.error(f"Failed to send HR interview confirmation email: {e}")

        return interview

    @staticmethod
    async def get_audit_logs() -> List[dict]:
        res = supabase_admin.table("audit_logs").select("*, user:users(email, fullName)").order("timestamp", desc=True).execute()
        return res.data or []

    @staticmethod
    async def get_dashboard_metrics() -> dict:
        jobs_res = supabase_admin.table("jobs").select("id, status").execute()
        jobs = jobs_res.data or []
        total_jobs = len(jobs)
        active_jobs = sum(1 for j in jobs if j.get("status") == JobStatus.OPEN)

        cand_res = supabase_admin.table("candidates").select("id").execute()
        total_candidates = len(cand_res.data or [])

        apps_res = supabase_admin.table("applications").select("status").execute()
        apps = apps_res.data or []
        new_apps = sum(1 for a in apps if a.get("status") == ApplicationStatus.APPLIED)
        shortlisted = sum(1 for a in apps if a.get("status") == ApplicationStatus.SHORTLISTED)
        rejected = sum(1 for a in apps if a.get("status") == ApplicationStatus.REJECTED)

        int_res = supabase_admin.table("interviews").select("id").eq("status", InterviewStatus.SCHEDULED).execute()
        scheduled_interviews = len(int_res.data or [])

        status_counts = {}
        for a in apps:
            st = a.get("status", "UNKNOWN")
            status_counts[st] = status_counts.get(st, 0) + 1

        status_distribution = [{"status": k, "count": v} for k, v in status_counts.items()]

        return {
            "metrics": {
                "totalJobs": total_jobs,
                "activeJobs": active_jobs,
                "totalCandidates": total_candidates,
                "newApplications": new_apps,
                "shortlisted": shortlisted,
                "rejected": rejected,
                "scheduledInterviews": scheduled_interviews
            },
            "statusDistribution": status_distribution
        }

    @staticmethod
    async def auto_update_past_interviews():
        try:
            res = supabase_admin.table("interviews").select("id, date, timeSlot, status").eq("status", InterviewStatus.SCHEDULED).execute()
            interviews = res.data or []
            now = datetime.now()
            to_update = []

            for i in interviews:
                try:
                    date_str = i.get("date", "")
                    ts = i.get("timeSlot", "00:00 - 23:59")
                    parts = ts.split(" - ")
                    end_str = parts[1] if len(parts) > 1 else parts[0]
                    h, m = end_str.split(":")
                    dt = datetime.strptime(date_str, "%Y-%m-%d")
                    end_dt = dt.replace(hour=int(h), minute=int(m))
                    if now > end_dt:
                        to_update.append(i["id"])
                except Exception:
                    pass

            if to_update:
                supabase_admin.table("interviews").update({"status": "NOT_ATTENDED"}).in_("id", to_update).execute()
        except Exception as err:
            logger.warning(f"Auto update past interviews error: {err}")

    @staticmethod
    async def get_scheduled_interviews() -> List[dict]:
        await InterviewService.auto_update_past_interviews()
        res = supabase_admin.table("interviews").select("""
            *,
            application:applications(
              status,
              candidate:candidates(
                user:users(*)
              ),
              job:jobs(*)
            )
        """).order("date").execute()
        return res.data or []

    @staticmethod
    async def send_interview_reminder(
        interview_id: int,
        date: Optional[str],
        time_slot: Optional[str],
        interview_round: Optional[str],
        interview_mode: Optional[str],
        meeting_link: Optional[str],
        venue: Optional[str],
        additional_instructions: Optional[str],
        custom_message: Optional[str],
        hr_user_id: int,
        ip: Optional[str] = None
    ) -> dict:
        int_res = supabase_admin.table("interviews").select("""
            *,
            application:applications(
              candidate:candidates(
                user:users(*)
              ),
              job:jobs(*)
            )
        """).eq("id", interview_id).single().execute()
        interview = int_res.data
        if not interview:
            raise HTTPException(status_code=404, detail="Interview not found")

        update_data = {"updatedAt": datetime.utcnow().isoformat()}
        if date: update_data["date"] = date
        if time_slot: update_data["timeSlot"] = time_slot
        if interview_round: update_data["interviewRound"] = interview_round
        if interview_mode: update_data["interviewMode"] = interview_mode
        if interview_mode == InterviewMode.ONLINE and meeting_link is not None:
            update_data["meetingLink"] = meeting_link
        if interview_mode == InterviewMode.OFFLINE and venue is not None:
            update_data["meetingLink"] = venue
            update_data["venue"] = venue
        elif venue is not None:
            update_data["venue"] = venue
        if additional_instructions is not None:
            update_data["additionalInstructions"] = additional_instructions

        supabase_admin.table("interviews").update(update_data).eq("id", interview_id).execute()

        cand_user = interview.get("application", {}).get("candidate", {}).get("user", {})
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = interview.get("application", {}).get("job", {}).get("title", "Position")

        final_date = date or interview.get("date", "")
        final_time = time_slot or interview.get("timeSlot", "")
        final_mode = interview_mode or interview.get("interviewMode", InterviewMode.ONLINE)
        final_loc = (final_mode == InterviewMode.ONLINE and (meeting_link or interview.get("meetingLink"))) or (venue or interview.get("venue", "")) or ""

        status_str = "SENT"
        try:
            EmailService.send_interview_reminder_email(
                candidate_name=cand_name,
                recipient_email=cand_email,
                job_title=job_title,
                date=final_date,
                time_slot=final_time,
                interview_mode=final_mode,
                meeting_link_or_venue=final_loc,
                additional_instructions=additional_instructions or interview.get("additionalInstructions", ""),
                custom_message=custom_message or ""
            )
        except Exception as e:
            logger.error(f"Failed to dispatch reminder email: {e}")
            status_str = "FAILED"

        log_res = supabase_admin.table("reminder_logs").insert({
            "interviewId": interview_id,
            "message": custom_message or f"Reminder for {job_title} interview.",
            "sentBy": hr_user_id,
            "status": status_str
        }).execute()

        AuditService.log(hr_user_id, "RESCHEDULE_INTERVIEW", ip, f"Sent reminder for interview ID: {interview_id}")
        return log_res.data[0] if log_res.data else {}

    @staticmethod
    async def get_reminder_logs(interview_id: int) -> List[dict]:
        res = supabase_admin.table("reminder_logs").select("*, sender:users(fullName)").eq("interviewId", interview_id).order("sentAt", desc=True).execute()
        return res.data or []

    @staticmethod
    def _verify_application_owner(application_id: int, user_id: Optional[int]):
        if user_id is None:
            return
        res = supabase_admin.table("applications").select(
            "id, candidate:candidates(userId)"
        ).eq("id", application_id).single().execute()
        app = res.data
        if not app:
            raise HTTPException(status_code=404, detail="Application not found")
        owner_id = (app.get("candidate") or {}).get("userId")
        if owner_id != user_id:
            raise HTTPException(status_code=403, detail="Access denied: Not your application")

    @staticmethod
    async def get_interview_session(application_id: int, greeting: Optional[str] = None, start_session: Optional[str] = None, user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        await InterviewService.auto_update_past_interviews()

        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No scheduled interview found for this application")

        # Time window check
        try:
            ts = interview.get("timeSlot", "00:00 - 23:59")
            parts = ts.split(" - ")
            start_parts = parts[0].split(":")
            end_parts = parts[1].split(":") if len(parts) > 1 else parts[0].split(":")

            dt = datetime.strptime(interview["date"], "%Y-%m-%d")
            start_dt = dt.replace(hour=int(start_parts[0]), minute=int(start_parts[1]))
            end_dt = dt.replace(hour=int(end_parts[0]), minute=int(end_parts[1]))
            now = datetime.now()

            if now < start_dt:
                raise HTTPException(status_code=403, detail=f"This interview is scheduled for {interview['date']} at {interview['timeSlot']}. Not accessible yet.")
            if now > end_dt:
                raise HTTPException(status_code=403, detail="The scheduled time slot for this interview has passed.")
        except HTTPException:
            raise
        except Exception as err:
            logger.warning(f"Time validation check error: {err}")

        st = interview.get("status")
        if st in (InterviewStatus.COMPLETED, "NOT_ATTENDED", InterviewStatus.CANCELLED):
            return {"interviewId": interview["id"], "status": st}

        if st == InterviewStatus.SCHEDULED and start_session != "true":
            return {
                "interviewId": interview["id"],
                "status": InterviewStatus.SCHEDULED,
                "date": interview.get("date"),
                "timeSlot": interview.get("timeSlot")
            }

        if st == InterviewStatus.SCHEDULED and start_session == "true":
            supabase_admin.table("interviews").update({"status": InterviewStatus.IN_PROGRESS}).eq("id", interview["id"]).execute()
            interview["status"] = InterviewStatus.IN_PROGRESS

        session_data = {}
        venue = interview.get("venue")
        if venue:
            try:
                session_data = json.loads(venue)
            except Exception:
                session_data = {}

        if not session_data.get("questions"):
            cand = application.get("candidate", {})
            resumes = cand.get("resumes", [])
            cv_text = ""
            if resumes:
                pd = resumes[0].get("parsedData")
                cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

            skills_with_ratings = [
                {"skill": sr.get("skill", {}).get("name", "Skill"), "rating": sr.get("rating", 4)}
                for sr in (cand.get("skillRatings") or [])
                if sr.get("applicationId") == application_id
            ]

            next_q_obj = await AIService.generate_video_interview_next_question(
                job_title=application.get("job", {}).get("title", "Position"),
                job_description=application.get("job", {}).get("description", ""),
                cv_text=cv_text,
                skills_with_ratings=skills_with_ratings,
                round1_score=application.get("score", 0),
                history=[],
                time_greeting=greeting or "Hello"
            )

            session_data = {
                "questions": [next_q_obj["nextQuestion"]],
                "answers": []
            }
            supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]).execute()

        return {
            "interviewId": interview["id"],
            "status": interview["status"],
            "technicalQuestions": session_data.get("questions", []),
            "answers": session_data.get("answers", [])
        }

    @staticmethod
    async def generate_next_question(application_id: int, answers: List[Any], time_greeting: Optional[str] = "Hello", user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_("status", [InterviewStatus.SCHEDULED, InterviewStatus.IN_PROGRESS]).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active scheduled interview found")

        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = resumes[0].get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        skills_with_ratings = [
            {"skill": sr.get("skill", {}).get("name", "Skill"), "rating": sr.get("rating", 4)}
            for sr in (cand.get("skillRatings") or [])
            if sr.get("applicationId") == application_id
        ]

        history = []
        questions_list = session_data.get("questions", [])
        for idx, ans in enumerate(answers):
            q_text = questions_list[idx] if idx < len(questions_list) else ans.get("questionText", "")
            history.append({
                "questionText": q_text,
                "answerText": ans.get("answerText", "") if isinstance(ans, dict) else ""
            })

        result = await AIService.generate_video_interview_next_question(
            job_title=application.get("job", {}).get("title", "Position"),
            job_description=application.get("job", {}).get("description", ""),
            cv_text=cv_text,
            skills_with_ratings=skills_with_ratings,
            round1_score=application.get("score", 0),
            history=history,
            time_greeting=time_greeting or "Hello"
        )

        session_data["answers"] = answers
        if not result["isFinished"] and result.get("nextQuestion"):
            if result["nextQuestion"] not in session_data.setdefault("questions", []):
                session_data["questions"].append(result["nextQuestion"])

        supabase_admin.table("interviews").update({"venue": json.dumps(session_data)}).eq("id", interview["id"]).execute()

        return {
            "acknowledgement": result.get("acknowledgement", ""),
            "nextQuestion": result.get("nextQuestion", ""),
            "isFinished": result.get("isFinished", False)
        }

    @staticmethod
    async def submit_interview_answers(application_id: int, answers: List[Any], user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).in_("status", [InterviewStatus.SCHEDULED, InterviewStatus.IN_PROGRESS]).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="No active interview found")

        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        session_data["answers"] = answers
        supabase_admin.table("interviews").update({
            "venue": json.dumps(session_data),
            "status": InterviewStatus.COMPLETED
        }).eq("id", interview["id"]).execute()

        return {"message": "Answers submitted successfully"}

    @staticmethod
    async def evaluate_interview(application_id: int, ip: Optional[str], hr_user_id: int, user_id: Optional[int] = None) -> dict:
        InterviewService._verify_application_owner(application_id, user_id)
        app_res = supabase_admin.table("applications").select("""
            *,
            candidate:candidates(*, resumes(*), skillRatings:skill_ratings(*, skill:skills(*))),
            job:jobs(*)
        """).eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        int_res = supabase_admin.table("interviews").select("*").eq("applicationId", application_id).eq("status", InterviewStatus.COMPLETED).order("id", desc=True).limit(1).maybe_single().execute()
        interview = int_res.data if int_res else None
        if not interview:
            raise HTTPException(status_code=404, detail="Completed interview record not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("applications").update({"status": ApplicationStatus.HR_REVIEW}).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": ApplicationStatus.HR_REVIEW,
            "changedById": hr_user_id,
            "notes": "Round 2 Video Interview completed. Status set to HR Review. Background AI evaluation started."
        }).execute()

        AuditService.log(hr_user_id, "EVALUATE_INTERVIEW", ip, f"Submitted video interview for application ID: {application_id}")

        asyncio.create_task(InterviewService._process_video_interview_evaluation_async(
            interview_id=interview["id"],
            application=application,
            interview=interview
        ))

        return {
            "message": "Video interview submitted successfully. Evaluation processing.",
            "status": ApplicationStatus.HR_REVIEW,
            "recommendation": "REVIEW"
        }

    @staticmethod
    async def _process_video_interview_evaluation_async(interview_id: int, application: dict, interview: dict):
        logger.info(f"[BACKGROUND] Starting video interview evaluation for Interview ID {interview_id}...")
        session_data = {}
        if interview.get("venue"):
            try:
                session_data = json.loads(interview["venue"])
            except Exception:
                session_data = {}

        cand = application.get("candidate", {})
        resumes = cand.get("resumes", [])
        cv_text = ""
        if resumes:
            pd = resumes[0].get("parsedData")
            cv_text = json.dumps(pd) if isinstance(pd, dict) else str(pd or "")

        round1_score = application.get("score", 0)
        responses = session_data.get("answers", [])

        try:
            report = await AIService.evaluate_video_interview(
                job_title=application.get("job", {}).get("title", "Position"),
                job_description=application.get("job", {}).get("description", ""),
                cv_text=cv_text,
                round1_score=round1_score,
                responses=responses
            )
            supabase_admin.table("interviews").update({
                "additionalInstructions": json.dumps(report)
            }).eq("id", interview_id).execute()
            logger.info(f"[BACKGROUND] Video interview {interview_id} evaluated successfully.")
        except Exception as err:
            logger.error(f"[BACKGROUND] Video evaluation failed: {err}")

    @staticmethod
    async def submit_final_decision(application_id: int, status: str, hr_user_id: int, ip: Optional[str] = None) -> dict:
        if status not in (ApplicationStatus.SELECTED, ApplicationStatus.REJECTED):
            raise HTTPException(status_code=400, detail="Invalid decision status. Must be SELECTED or REJECTED.")

        app_res = supabase_admin.table("applications").select("*, candidate:candidates(user:users(*)), job:jobs(*)").eq("id", application_id).single().execute()
        application = app_res.data
        if not application:
            raise HTTPException(status_code=404, detail="Application not found")

        prev_status = application.get("status", ApplicationStatus.APPLIED)
        supabase_admin.table("applications").update({"status": status}).eq("id", application_id).execute()

        supabase_admin.table("candidate_status_logs").insert({
            "applicationId": application_id,
            "previousStatus": prev_status,
            "newStatus": status,
            "changedById": hr_user_id,
            "notes": f"Final HR Decision: Candidate has been {status.lower()}."
        }).execute()

        cand_user = application.get("candidate", {}).get("user", {}) if isinstance(application.get("candidate"), dict) else {}
        cand_name = cand_user.get("fullName", "Candidate")
        cand_email = cand_user.get("email", "")
        job_title = application.get("job", {}).get("title", "Position")

        if cand_email:
            try:
                if status == ApplicationStatus.SELECTED:
                    EmailService.send_selection_email(cand_name, cand_email, job_title)
                else:
                    EmailService.send_rejection_email(cand_name, cand_email, job_title)
            except Exception as e:
                logger.error(f"Failed to send final decision email: {e}")

        AuditService.log(hr_user_id, "FINAL_DECISION", ip, f"Updated decision status to {status} for application ID: {application_id}")
        return {"message": f"Candidate {status.lower()} successfully."}
