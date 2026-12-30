import logging
from fastapi import HTTPException
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.resume_optimizer")

async def analyze_and_match_resume(file_path: str, job_description: str) -> dict:
    raw_text = await extract_text(file_path)
    if not raw_text:
        raise HTTPException(status_code=422, detail="No text could be read from this CV. Try a text-based PDF or DOCX file.")
    client = get_ai_client()

    logger.info(f"[AGENT: ResumeOptimizer] Matching CV against JD using {MODEL_NAME}...")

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

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.2,
            messages=[
                {"role": "system", "content": "You evaluate resumes against job descriptions. Pure JSON only."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        match_result = clean_and_parse_json(content)
        return {
            **match_result,
            "originalResumeText": raw_text
        }
    except Exception as err:
        logger.error(f"[AGENT: ResumeOptimizer] Match analysis failed: {err}")
        raise HTTPException(status_code=503, detail="Resume analysis is currently unavailable. Please try again.") from err


async def generate_optimized_resume(job_description: str, original_resume_text: str) -> dict:
    client = get_ai_client()
    logger.info(f"[AGENT: ResumeOptimizer] Generating ATS-optimized resume using {MODEL_NAME}...")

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

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.3,
            messages=[
                {"role": "system", "content": "You are an AI resume optimizer that outputs clean, structured resume JSON only."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        return clean_and_parse_json(content)
    except Exception as err:
        logger.error(f"[AGENT: ResumeOptimizer] Resume optimization failed: {err}")
        raise HTTPException(status_code=503, detail="Resume optimization is currently unavailable. Please try again.") from err
