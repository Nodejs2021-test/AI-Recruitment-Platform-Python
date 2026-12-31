import asyncio
import json
from typing import Any, Optional, List
from fastapi import HTTPException
from app.core.concurrency import run_query
from app.models.enums import JobStatus, Roles
from app.repositories.candidate_repository import candidate_repository, resume_repository
from app.repositories.job_repository import job_repository
from app.services.ai import AIService
from app.services.audit_service import AuditService
from app.utils.parsing import load_json, load_list
from app.utils.resume_files import remove_temp_file, validate_resume_upload, write_temp_file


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

        res = await job_repository.insert({
            "title": payload["title"],
            "department": payload["department"],
            "experienceRequired": payload["experienceRequired"],
            "employmentType": payload["employmentType"],
            "location": payload["location"],
            "salaryRange": payload["salaryRange"],
            "description": payload["description"],
            "requiredSkills": skills_str,
            "status": payload.get("status") or JobStatus.OPEN
        })

        job = res[0] if res else None
        if not job:
            raise HTTPException(status_code=500, detail="Failed to create job")

        AuditService.log(hr_user_id, "CREATE_JOB", ip, f"Created job ID: {job['id']}, Title: {job['title']}")
        return job

    @staticmethod
    async def update_job(job_id: int, payload: dict, hr_user_id: int, ip: Optional[str] = None) -> dict:
        existing = await job_repository.find_one(id=job_id)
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

        res = await job_repository.update(update_data, id=job_id)
        updated_job = res[0] if res else None
        if not updated_job:
            raise HTTPException(status_code=500, detail="Failed to update job")

        AuditService.log(hr_user_id, "UPDATE_JOB", ip, f"Updated job ID: {job_id}")
        return updated_job

    @staticmethod
    async def delete_job(job_id: int, hr_user_id: int, ip: Optional[str] = None) -> bool:
        existing = await job_repository.find_one(id=job_id)
        if not existing:
            raise HTTPException(status_code=404, detail="Job not found")

        await job_repository.delete(id=job_id)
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
        query = job_repository.table().select("*, applications(count)").order("createdAt", desc=True)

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
            apps = job.get("applications")
            app_count = apps[0].get("count", 0) if apps and isinstance(apps, list) and isinstance(apps[0], dict) else 0
            jobs_list.append({**job, "requiredSkills": load_list(job.get("requiredSkills")), "applicationCount": app_count})

        candidate_skills = await JobService._premium_candidate_skills(user)
        if candidate_skills is not None:
            for job in jobs_list:
                job["matchPercentage"] = JobService._match(candidate_skills, job["requiredSkills"])
            jobs_list.sort(key=lambda j: j.get("matchPercentage", 0), reverse=True)

        return jobs_list

    @staticmethod
    async def get_job_by_id(job_id: int, user: Optional[dict] = None) -> dict:
        job = await job_repository.find_one(id=job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")

        required_skills = load_list(job.get("requiredSkills"))
        candidate_skills = await JobService._premium_candidate_skills(user)
        return {
            **job,
            "requiredSkills": required_skills,
            "matchPercentage": None if candidate_skills is None else JobService._match(candidate_skills, required_skills),
        }

    @staticmethod
    async def _premium_candidate_skills(user: Optional[dict]) -> Optional[List[str]]:
        """Skills to match jobs against, or None when the user does not get match percentages."""
        if not user or user.get("role") != Roles.CANDIDATE:
            return None
        candidate = await candidate_repository.find_one(userId=user["id"])
        if not candidate or candidate.get("membershipType") != "Premium":
            return None
        resume = await resume_repository.latest(candidate["id"])
        if not resume:
            return None
        skills = load_json(resume.get("parsedData")).get("skills") or []
        return [(s.get("name", "") if isinstance(s, dict) else str(s)).lower().strip() for s in skills]

    @staticmethod
    def _match(candidate_skills: List[str], required_skills: List[Any]) -> int:
        return JobService.calculate_skill_match_percentage(
            candidate_skills, [str(skill).lower().strip() for skill in required_skills]
        )
