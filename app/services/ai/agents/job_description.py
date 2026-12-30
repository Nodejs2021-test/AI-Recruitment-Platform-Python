import logging
from fastapi import HTTPException
from app.services.ai.client import get_ai_client, MODEL_NAME
from app.services.ai.extractor import extract_text
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("agent.job_description")

async def parse_job_description(file_path: str) -> dict:
    raw_text = await extract_text(file_path)
    if not raw_text:
        raise HTTPException(status_code=422, detail="No text could be read from this document. Try a text-based PDF or DOCX file.")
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
        raise HTTPException(status_code=503, detail="The job description could not be analysed. Please try again or fill in the form manually.") from err
