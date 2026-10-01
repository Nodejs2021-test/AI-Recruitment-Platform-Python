import logging
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text_from_file
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.resume_parser")

async def parse_resume(file_path: str, file_name: str) -> dict:
    raw_text = extract_text_from_file(file_path)
    client = get_ai_client()
    
    logger.info(f"[AGENT: ResumeParser] Parsing CV ({file_name}) using {MODEL_NAME}...")

    prompt = f"""You are an expert ATS (Applicant Tracking System) parser. Extract information from the CV text.
Return ONLY a valid JSON object matching the following structure (no markdown blocks, no other text):
{{
  "name": "Candidate Name",
  "skills": [{{"name": "React", "rating": 8}}, {{"name": "Node.js", "rating": 7}}],
  "experience": 5,
  "roleMatch": "Full Stack Developer",
  "confidence": 95,
  "education": "BS Computer Science, XYZ University",
  "certifications": ["AWS Certified Architect"],
  "projects": ["Built SaaS scheduling application"]
}}

Resume text:
{raw_text or 'Filename: ' + file_name}"""

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.1,
            messages=[
                {"role": "system", "content": "You are an expert ATS parser. Return pure JSON only."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        return clean_and_parse_json(content)
    except Exception as err:
        logger.error(f"[AGENT: ResumeParser] CV parsing failed: {err}")
        return {
            "name": "Candidate",
            "experience": 3,
            "roleMatch": "Software Engineer",
            "confidence": 50,
            "skills": [{"name": "Problem Solving", "rating": 5}],
            "education": "University Degree",
            "certifications": [],
            "projects": []
        }
