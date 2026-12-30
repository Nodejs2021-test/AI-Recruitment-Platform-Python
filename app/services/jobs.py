import asyncio
import json
import logging
from typing import Optional, List
from fastapi import HTTPException
from app.core.concurrency import run_query
from app.core.constants import JobStatus, Roles
from app.core.supabase import supabase_admin
from app.services.audit import AuditService
from app.services.ai import AIService
from app.services.resume_files import remove_temp_file, validate_resume_upload, write_temp_file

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
        # Job descriptions accept the same document types and size as resumes.
        file_name, _ = validate_resume_upload(file_bytes, file_name, label="Job description")
        temp_path = await asyncio.to_thread(write_temp_file, file_bytes, file_name)
        try:
            return await AIService.generate_job_from_jd(temp_path)
        finally:
            await asyncio.to_thread(remove_temp_file, temp_path)

    @staticmethod
    async def create_job(payload: dict, hr_user_id: int, ip: Optional[str] = None) -> dict:
        req_skills = payload.get("requiredSkills", [])
        if isinstance(req_skills, list):
            skills_str = json.dumps(req_skills)
        else:
            skills_str = json.dumps([s.strip() for s in str(req_skills).split(",") if s.strip()])

        res = await run_query(supabase_admin.table("jobs").insert({
            "title": payload["title"],
            "department": payload["department"],
            "experienceRequired": payload["experienceRequired"],
            "employmentType": payload["employmentType"],
            "location": payload["location"],
            "salaryRange": payload["salaryRange"],
            "description": payload["description"],
            "requiredSkills": skills_str,
            "status": payload.get("status") or JobStatus.OPEN
        }))

        job = res.data[0] if res.data else None
        if not job:
            raise HTTPException(status_code=500, detail="Failed to create job")

        AuditService.log(hr_user_id, "CREATE_JOB", ip, f"Created job ID: {job['id']}, Title: {job['title']}")
        return job

    @staticmethod
    async def update_job(job_id: int, payload: dict, hr_user_id: int, ip: Optional[str] = None) -> dict:
        existing_res = await run_query(supabase_admin.table("jobs").select("*").eq("id", job_id).maybe_single())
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

        res = await run_query(supabase_admin.table("jobs").update(update_data).eq("id", job_id))
        updated_job = res.data[0] if res.data else None
        if not updated_job:
            raise HTTPException(status_code=500, detail="Failed to update job")

        AuditService.log(hr_user_id, "UPDATE_JOB", ip, f"Updated job ID: {job_id}")
        return updated_job

    @staticmethod
    async def delete_job(job_id: int, hr_user_id: int, ip: Optional[str] = None) -> bool:
        existing_res = await run_query(supabase_admin.table("jobs").select("*").eq("id", job_id).maybe_single())
        existing = existing_res.data
        if not existing:
            raise HTTPException(status_code=404, detail="Job not found")

        await run_query(supabase_admin.table("jobs").delete().eq("id", job_id))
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
            # Quoted so that commas, dots and brackets are searched for instead of being read as filter syntax.
            pattern = keyword.replace("\\", "\\\\").replace('"', '\\"')
            query = query.or_(f'title.ilike."%{pattern}%",description.ilike."%{pattern}%"')
        if department and department != "all":
            query = query.eq("department", department)
        if location:
            query = query.ilike("location", f"%{location}%")
        if experience:
            query = query.ilike("experienceRequired", f"%{experience}%")
        if status:
            query = query.eq("status", status)

        res = await run_query(query)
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
            cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user["id"]).maybe_single())
            candidate = cand_res.data if cand_res else None
            if candidate and candidate.get("membershipType") == "Premium":
                resume_res = await run_query(supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).limit(1).maybe_single())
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
        res = await run_query(supabase_admin.table("jobs").select("*").eq("id", job_id).maybe_single())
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
            cand_res = await run_query(supabase_admin.table("candidates").select("*").eq("userId", user["id"]).maybe_single())
            candidate = cand_res.data if cand_res else None
            if candidate and candidate.get("membershipType") == "Premium":
                resume_res = await run_query(supabase_admin.table("resumes").select("*").eq("candidateId", candidate["id"]).order("id", desc=True).limit(1).maybe_single())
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
