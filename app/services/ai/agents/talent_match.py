import logging
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text
from app.services.ai.agents.resume_parser import failed_analysis
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.talent_match")

async def analyze_resume(file_path: str, job: dict) -> dict:
    raw_text = await extract_text(file_path)
    if not raw_text:
        logger.warning("[AGENT: TalentMatch] No readable text in the stored CV")
        return failed_analysis()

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
        client = get_ai_client()
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.2,
            messages=[
                {"role": "system", "content": "You are an AI that evaluates resumes against jobs into JSON. Pure JSON only."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        parsed = clean_and_parse_json(content)
        return parsed if isinstance(parsed, dict) else failed_analysis()
    except Exception as err:
        logger.error(f"[AGENT: TalentMatch] Resume match analysis failed: {err}")
        return failed_analysis()
