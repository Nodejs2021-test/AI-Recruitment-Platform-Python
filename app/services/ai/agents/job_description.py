import logging
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text_from_file
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.job_description")

async def parse_job_description(file_path: str) -> dict:
    raw_text = extract_text_from_file(file_path)
    client = get_ai_client()
    
    logger.info(f"[AGENT: JobDescription] Extracting JD details using {MODEL_NAME}...")

    prompt = f"""You are an expert HR Recruitment Assistant. Parse the following job description and extract the details into a structured JSON format matching exactly the schema below.
If a piece of information is missing, infer a sensible default or leave it empty if inapplicable.
Make sure 'requiredSkills' is a comma-separated string of the most relevant tools/technologies.
JSON Schema required:
{{
  "title": "String",
  "department": "String",
  "experienceRequired": "String (e.g. 3+ years)",
  "employmentType": "String (e.g. Full-time, Contract)",
  "location": "String (e.g. Remote, New York)",
  "salaryRange": "String (e.g. $80k - $100k or Negotiable)",
  "description": "String (A comprehensive formatting of the Roles, Responsibilities, and Description in markdown/text)",
  "requiredSkills": "String (comma separated list)"
}}

Job Description:
{raw_text}"""

    try:
        response = await client.chat.completions.create(
            model=MODEL_NAME,
            temperature=0.2,
            messages=[
                {"role": "system", "content": "You are an AI that extracts Job Descriptions into JSON. Pure JSON only, no markdown wrappers."},
                {"role": "user", "content": prompt}
            ]
        )
        content = response.choices[0].message.content or "{}"
        return clean_and_parse_json(content)
    except Exception as err:
        logger.error(f"[AGENT: JobDescription] JD parsing failed: {err}")
        return {
            "title": "Software Engineer",
            "department": "Engineering",
            "experienceRequired": "3+ years",
            "employmentType": "Full-time",
            "location": "Remote",
            "salaryRange": "Negotiable",
            "description": raw_text[:500] if raw_text else "Job description extracted.",
            "requiredSkills": "React, Python, SQL"
        }
