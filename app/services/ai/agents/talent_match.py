import logging
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text_from_file
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.talent_match")

async def analyze_resume(file_path: str, job: dict) -> dict:
    raw_text = extract_text_from_file(file_path)
    client = get_ai_client()
    
    logger.info(f"[AGENT: TalentMatch] Scoring candidate against Job requirements using {MODEL_NAME}...")

    job_title = job.get("title", "Position")
    required_skills = job.get("requiredSkills", "")

    prompt = f"""You are an expert AI recruiter. Analyze the candidate's resume against the job requirements and return a JSON object exactly matching this schema:
{{
  "experience": 4,
  "roleMatch": 75,
  "confidence": 85,
  "skills": [
    {{ "name": "React", "rating": 8 }}
  ]
}}

Job Title: {job_title}
Job Required Skills: {required_skills}

Candidate Resume:
{raw_text}"""

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.2,
            messages=[
                {"role": "system", "content": "You are an AI that evaluates resumes against jobs into JSON. Pure JSON only."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        return clean_and_parse_json(content)
    except Exception as err:
        logger.error(f"[AGENT: TalentMatch] Resume match analysis failed: {err}")
        return {
            "experience": 3,
            "roleMatch": 60,
            "confidence": 50,
            "skills": [{"name": "Problem Solving", "rating": 6}]
        }
