from fastapi import HTTPException
from app.services.ai.client import generate_json
from app.services.ai.extractor import extract_text


def _validate_match(result):
    if not isinstance(result, dict) or not isinstance(result.get("matchPercentage"), (int, float)):
        return None
    lists = {key: result.get(key) if isinstance(result.get(key), list) else [] for key in ("missingSkills", "keywords", "suggestions")}
    return {**result, **lists, "matchPercentage": min(100, max(0, round(result["matchPercentage"])))}


def _validate_resume(resume):
    complete = isinstance(resume, dict) and resume.get("summary") and isinstance(resume.get("skills"), list)
    return resume if complete else None


async def analyze_and_match_resume(file_path: str, job_description: str) -> dict:
    raw_text = await extract_text(file_path)
    if not raw_text:
        raise HTTPException(status_code=422, detail="No text could be read from this CV. Try a text-based PDF or DOCX file.")
    prompt = f"""You are an expert AI recruiter and ATS (Applicant Tracking System) specialist. Compare the candidate's resume text against the provided Job Description (JD) text.
Calculate the match percentage (0 to 100), identify missing key skills, find important keywords that are missing or required, and formulate bulleted improvement suggestions for the candidate's CV to pass ATS screens.

Return ONLY a valid JSON object matching the following structure (no markdown blocks, no other text):
{{
  "matchPercentage": 65,
  "missingSkills": ["React", "Kubernetes"],
  "keywords": ["REST API", "Microservices"],
  "suggestions": [
    "Mention your experience building REST APIs under your Software Engineer role.",
    "Add React to your skills list as it is highly emphasized in the job description."
  ]
}}

Job Description:
{job_description}

Candidate Resume:
{raw_text}"""

    result = await generate_json(
        "resume_match", "You evaluate resumes against job descriptions. Pure JSON only.", prompt, _validate_match,
    )
    return {**result, "originalResumeText": raw_text}


async def generate_optimized_resume(job_description: str, original_resume_text: str) -> dict:
    prompt = f"""You are an expert resume writer and ATS optimization specialist.
Tailor the candidate's original resume to match the requirements and keywords of the provided Job Description (JD).
Your task is to rewrite and restructure the resume to make it highly ATS-compliant and attractive to recruiters, incorporating relevant skills, experience descriptions, and action verbs from the JD, while keeping it honest to the candidate's background.

Return ONLY a valid JSON object matching this schema (do NOT wrap it in markdown, no other text, pure JSON):
{{
  "personalInfo": {{
    "fullName": "Candidate Full Name (from original resume)",
    "email": "Candidate Email (from original resume)",
    "phoneNumber": "Candidate Phone (from original resume)",
    "location": "Candidate Location (from original resume)"
  }},
  "summary": "An ATS-optimized professional summary tailored for this job...",
  "skills": ["Skill 1", "Skill 2", "Skill 3"],
  "experience": [
    {{
      "company": "Company Name",
      "role": "Role Name",
      "duration": "Duration (e.g. 2020 - 2022)",
      "responsibilities": [
        "Responsibility bullet point 1 (optimized with action verbs and keywords from the JD)",
        "Responsibility bullet point 2..."
      ]
    }}
  ],
  "projects": [
    {{
      "title": "Project Title",
      "description": "Tailored project description highlighting relevant tech stack..."
    }}
  ],
  "education": [
    {{
      "degree": "Degree (e.g. B.S. Computer Science)",
      "school": "School Name",
      "duration": "Duration"
    }}
  ]
}}

Job Description:
{job_description}

Original Resume Content:
{original_resume_text}"""

    return await generate_json(
        "resume_optimizer", "You are an AI resume optimizer that outputs clean, structured resume JSON only.",
        prompt, _validate_resume, temperature=0.3,
    )
