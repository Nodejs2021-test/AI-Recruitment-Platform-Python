import os
import json
import time
import logging
from typing import Optional, List, Dict, Any
from fastapi import HTTPException
from app.core.constants import JobStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.ai import AIService

logger = logging.getLogger("jobs_service")

class JobService:
    @staticmethod
    def calculate_skill_match_percentage(candidate_skills: List[str], job_skills: List[str]) -> int:
        if not job_skills or not candidate_skills:
            return 45
        matches = 0
        for js in job_skills:
            if any(cs in js or js in cs for cs in candidate_skills):
                matches += 1
        match_ratio = matches / len(job_skills)
        score = round(45 + match_ratio * 55)
        return min(100, score)

    @staticmethod
    async def parse_job_description(file_bytes: bytes, file_name: str) -> dict:
        temp_path = os.path.join(os.getcwd(), f"{int(time.time() * 1000)}_{file_name}")
        with open(temp_path, "wb") as f:
            f.write(file_bytes)

        try:
            job_details = await AIService.generate_job_from_jd(temp_path)
            return job_details
        except Exception as err:
            logger.error(f"Error parsing JD with AI: {err}")
            raise HTTPException(status_code=500, detail=f"AI Parsing failed: {err}")
        finally:
            if os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except Exception:
                    pass

    @staticmethod
    async def create_job(payload: dict, hr_user_id: int, ip: Optional[str] = None) -> dict:
        req_skills = payload.get("requiredSkills", [])
        if isinstance(req_skills, list):
            skills_str = json.dumps(req_skills)
        else:
            skills_str = json.dumps([s.strip() for s in str(req_skills).split(",") if s.strip()])

        res = supabase_admin.table("jobs").insert({
            "title": payload["title"],
            "department": payload["department"],
            "experienceRequired": payload["experienceRequired"],
            "employmentType": payload["employmentType"],
            "location": payload["location"],
            "salaryRange": payload["salaryRange"],
            "description": payload["description"],
            "requiredSkills": skills_str,
            "status": JobStatus.OPEN
        }).execute()

        job = res.data[0] if res.data else None
        if not job:
            raise HTTPException(status_code=500, detail="Failed to create job")

        AuditService.log(hr_user_id, "CREATE_JOB", ip, f"Created job ID: {job['id']}, Title: {job['title']}")
        return job

    @staticmethod
    async def update_job(job_id: int, payload: dict, hr_user_id: int, ip: Optional[str] = None) -> dict:
        existing_res = supabase_admin.table("jobs").select("*").eq("id", job_id).single().execute()
        existing = existing_res.data
        if not existing:
            raise HTTPException(status_code=404, detail="Job not found")

        req_skills = payload.get("requiredSkills")
        if req_skills is not None:
            if isinstance(req_skills, list):
                skills_str = json.dumps(req_skills)
            else:
                skills_str = json.dumps([s.strip() for s in str(req_skills).split(",") if s.strip()])
        else:
            skills_str = existing["requiredSkills"]

        update_data = {
            "title": payload.get("title") or existing["title"],
            "department": payload.get("department") or existing["department"],
            "experienceRequired": payload.get("experienceRequired") or existing["experienceRequired"],
            "employmentType": payload.get("employmentType") or existing["employmentType"],
            "location": payload.get("location") or existing["location"],
            "salaryRange": payload.get("salaryRange") or existing["salaryRange"],
            "description": payload.get("description") or existing["description"],
            "requiredSkills": skills_str,
            "status": payload.get("status") or existing["status"],
            "updatedAt": "now()"
        }

        res = supabase_admin.table("jobs").update(update_data).eq("id", job_id).execute()
        updated_job = res.data[0] if res.data else None
        if not updated_job:
            raise HTTPException(status_code=500, detail="Failed to update job")

        AuditService.log(hr_user_id, "UPDATE_JOB", ip, f"Updated job ID: {job_id}")
        return updated_job

    @staticmethod
    async def delete_job(job_id: int, hr_user_id: int, ip: Optional[str] = None) -> bool:
        existing_res = supabase_admin.table("jobs").select("*").eq("id", job_id).single().execute()
        existing = existing_res.data
        if not existing:
            raise HTTPException(status_code=404, detail="Job not found")

        supabase_admin.table("jobs").delete().eq("id", job_id).execute()
        AuditService.log(hr_user_id, "DELETE_JOB", ip, f"Deleted job ID: {job_id}, Title: {existing['title']}")
        return True

    @staticmethod
    async def list_jobs(
        keyword: Optional[str] = None,
        department: Optional[str] = None,
        location: Optional[str] = None,
        experience: Optional[str] = None,
        status: Optional[str] = None,
        user: Optional[dict] = None
    ) -> List[dict]:
        query = supabase_admin.table("jobs").select("*, applications(count)").order("createdAt", desc=True)

        if keyword:
            query = query.or_(f"title.ilike.%{keyword}%,description.ilike.%{keyword}%")
        if department and department != "all":
            query = query.eq("department", department)
        if location:
            query = query.ilike("location", f"%{location}%")
        if experience:
            query = query.ilike("experienceRequired", f"%{experience}%")
        if status:
            query = query.eq("status", status)

        res = query.execute()
        jobs = res.data or []

        jobs_list = []
        for job in jobs:
            req_skills = []
            try:
                req_skills = json.loads(job.get("requiredSkills", "[]"))
            except Exception:
                pass

            apps = job.get("applications", [])
            app_count = apps[0].get("count", 0) if apps and isinstance(apps, list) and isinstance(apps[0], dict) else 0

            jobs_list.append({
                **job,
                "requiredSkills": req_skills,
                "applicationCount": app_count
            })

        # Check candidate Premium membership for personalized skill matching
        if user and user.get("role") == Roles.CANDIDATE:
            cand_res = supabase_admin.table("candidates").select("*").eq("userId", user["id"]).maybe_single().execute()
            candidate = cand_res.data if cand_res else None
            if candidate and candidate.get("membershipType") == "Premium":
                resume_res = supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).limit(1).maybe_single().execute()
                resume = resume_res.data if resume_res else None
                if resume:
                    resume_obj = {}
                    try:
                        resume_obj = json.loads(resume.get("parsedData", "{}"))
                    except Exception:
                        pass

                    cand_skills = [
                        (s.get("name", "") if isinstance(s, dict) else str(s)).lower().strip()
                        for s in resume_obj.get("skills", [])
                    ]

                    for job in jobs_list:
                        job_skills = [str(s).lower().strip() for s in job.get("requiredSkills", [])]
                        job["matchPercentage"] = JobService.calculate_skill_match_percentage(cand_skills, job_skills)

                    jobs_list.sort(key=lambda j: j.get("matchPercentage", 0), reverse=True)

        return jobs_list

    @staticmethod
    async def get_job_by_id(job_id: int, user: Optional[dict] = None) -> dict:
        res = supabase_admin.table("jobs").select("*").eq("id", job_id).single().execute()
        job = res.data
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        req_skills = []
        try:
            req_skills = json.loads(job.get("requiredSkills", "[]"))
        except Exception:
            pass

        match_percentage = None
        if user and user.get("role") == Roles.CANDIDATE:
            cand_res = supabase_admin.table("candidates").select("*").eq("userId", user["id"]).maybe_single().execute()
            candidate = cand_res.data if cand_res else None
            if candidate and candidate.get("membershipType") == "Premium":
                resume_res = supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).limit(1).maybe_single().execute()
                resume = resume_res.data if resume_res else None
                if resume:
                    resume_obj = {}
                    try:
                        resume_obj = json.loads(resume.get("parsedData", "{}"))
                    except Exception:
                        pass

                    cand_skills = [
                        (s.get("name", "") if isinstance(s, dict) else str(s)).lower().strip()
                        for s in resume_obj.get("skills", [])
                    ]
                    job_skills = [str(s).lower().strip() for s in req_skills]
                    match_percentage = JobService.calculate_skill_match_percentage(cand_skills, job_skills)

        return {
            **job,
            "requiredSkills": req_skills,
            "matchPercentage": match_percentage
        }
