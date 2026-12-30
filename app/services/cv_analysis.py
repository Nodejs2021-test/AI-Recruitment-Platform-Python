"""Turns an uploaded CV into one stored analysis that the profile, applications and assessments share."""
import asyncio
import json
from typing import Optional

from fastapi import HTTPException

from app.services.ai import AIService
from app.services.ai.errors import AIServiceError
from app.services.ai.extractor import extract_text
from app.services.resume_files import remove_temp_file, write_temp_file

# Raised when extraction changes, so CVs analysed by an older version are read again.
ANALYSIS_VERSION = 2

UNREADABLE_CODE = "CV_UNREADABLE"
UNREADABLE_MESSAGE = (
    "No text could be read from this CV. Scanned PDFs and older .doc files are not supported. "
    "Please upload a text-based PDF or a DOCX file."
)


async def analyse_cv(file_bytes: bytes, file_name: str) -> dict:
    """Analyse a CV. Raises AIServiceError, or 422 when the file contains no readable text."""
    temp_path = await asyncio.to_thread(write_temp_file, file_bytes, file_name)
    try:
        text = await extract_text(temp_path)
    finally:
        await asyncio.to_thread(remove_temp_file, temp_path)
    if not text:
        raise HTTPException(status_code=422, detail={"error": UNREADABLE_MESSAGE, "code": UNREADABLE_CODE})
    return {**await AIService.parse_resume(text), "analysisStatus": "COMPLETED", "analysisVersion": ANALYSIS_VERSION}


async def try_analyse_cv(file_bytes: bytes, file_name: str) -> dict:
    """Like analyse_cv, for uploads that must succeed anyway: a failure is part of the result."""
    try:
        return await analyse_cv(file_bytes, file_name)
    except AIServiceError as err:
        code, message = err.code, err.message_for()
    except HTTPException as err:
        code, message = err.detail["code"], err.detail["error"]
    return {
        "analysisStatus": "FAILED", "analysisVersion": ANALYSIS_VERSION, "errorCode": code, "errorMessage": message,
        "experience": None, "roleMatch": None, "confidence": None, "skills": [],
    }


def stored_analysis(resume: Optional[dict]) -> dict:
    parsed = (resume or {}).get("parsedData")
    if isinstance(parsed, str):
        try:
            parsed = json.loads(parsed)
        except ValueError:
            parsed = None
    return parsed if isinstance(parsed, dict) else {}


def analysis_summary(resume: Optional[dict]) -> Optional[dict]:
    """What the candidate needs to know about the analysis of their CV, or None without a CV."""
    if not resume:
        return None
    analysis = stored_analysis(resume)
    if is_current(analysis):
        skills = [{"name": s["name"], "rating": s["rating"]} for s in analysis.get("skills") or []]
        return {"status": "COMPLETED", "message": None, "skills": skills}
    return {
        "status": "FAILED",
        "message": analysis.get("errorMessage") or "This CV has to be analysed again to find your skills.",
        "skills": [],
    }


def is_current(analysis: dict) -> bool:
    return analysis.get("analysisStatus") == "COMPLETED" and analysis.get("analysisVersion") == ANALYSIS_VERSION
