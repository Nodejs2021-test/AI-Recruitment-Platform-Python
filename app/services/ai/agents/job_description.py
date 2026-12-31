from fastapi import HTTPException
from app.services.ai.client import generate_json
from app.services.ai.extractor import extract_text

_REQUIRED_FIELDS = ("title", "description")


def _validate(job):
    return job if isinstance(job, dict) and all(job.get(field) for field in _REQUIRED_FIELDS) else None


async def parse_job_description(file_path: str) -> dict:
    raw_text = await extract_text(file_path)
    if not raw_text:
        raise HTTPException(status_code=422, detail="No text could be read from this document. Try a text-based PDF or DOCX file.")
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

    return await generate_json(
        "job_description",
        "You are an AI that extracts Job Descriptions into JSON. Pure JSON only, no markdown wrappers.",
        prompt, _validate,
    )
