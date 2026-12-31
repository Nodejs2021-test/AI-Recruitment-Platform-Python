import io
import logging
import os
import re
import tempfile
import uuid
import zipfile
from typing import Optional
from urllib.parse import unquote, urlsplit

from fastapi import HTTPException

from app.core.config import settings
from app.core.database import ensure_resumes_bucket_exists, supabase_admin

logger = logging.getLogger("resume_files")

MAX_RESUME_SIZE_BYTES = 10 * 1024 * 1024
_RESUME_TYPES = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".doc": ("application/msword", bytes.fromhex("D0CF11E0A1B11AE1")),
    ".docx": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        b"PK\x03\x04",
    ),
}


def validate_resume_upload(file_bytes: bytes, file_name: Optional[str], label: str = "Resume") -> tuple[str, str]:
    if not file_bytes:
        raise HTTPException(status_code=400, detail=f"{label} must be a non-empty PDF, DOC, or DOCX file.")
    if len(file_bytes) > MAX_RESUME_SIZE_BYTES:
        raise HTTPException(status_code=413, detail=f"{label} exceeds the 10 MB upload limit.")

    safe_name = re.split(r"[\\/]", file_name or "")[-1].strip()
    safe_name = re.sub(r"[\x00-\x1f\x7f]", "", safe_name)
    extension = os.path.splitext(safe_name)[1].lower()
    if not safe_name or len(safe_name) > 255 or extension not in _RESUME_TYPES:
        raise HTTPException(status_code=400, detail=f"{label} must be a PDF, DOC, or DOCX file.")

    content_type, signature = _RESUME_TYPES[extension]
    if not file_bytes.startswith(signature):
        raise HTTPException(status_code=400, detail=f"{label} content does not match its file type.")

    if extension == ".docx":
        try:
            with zipfile.ZipFile(io.BytesIO(file_bytes)) as document:
                required_parts = {"[Content_Types].xml", "word/document.xml"}
                if not required_parts.issubset(document.namelist()):
                    raise HTTPException(status_code=400, detail=f"{label} is not a valid DOCX file.")
        except zipfile.BadZipFile as err:
            raise HTTPException(status_code=400, detail=f"{label} is not a valid DOCX file.") from err

    return safe_name, content_type


def write_temp_file(file_bytes: bytes, file_name: str) -> str:
    """Save bytes for text extraction under a generated name; only the extension comes from the user."""
    extension = os.path.splitext(file_name)[1].lower()
    suffix = extension if extension in _RESUME_TYPES else ""
    with tempfile.NamedTemporaryFile(prefix="recruitment_", suffix=suffix, delete=False) as temp_file:
        temp_file.write(file_bytes)
        return temp_file.name


def remove_temp_file(path: str) -> None:
    try:
        os.remove(path)
    except FileNotFoundError:
        pass
    except OSError:
        logger.exception("Could not remove temporary file")


def candidate_metrics(ai_result: dict) -> dict:
    """Candidate columns from an AI result, leaving out anything the AI could not determine."""
    metrics = {}
    for column, key in (("experienceYears", "experience"), ("confidence", "confidence")):
        try:
            metrics[column] = round(float(ai_result.get(key)))
        except (TypeError, ValueError, OverflowError):
            continue
    if ai_result.get("roleMatch"):
        metrics["roleMatch"] = str(ai_result["roleMatch"])[:255]
    return metrics


def resume_storage_key(file_path: str) -> Optional[str]:
    if not file_path.startswith(("http://", "https://")):
        return None

    path = unquote(urlsplit(file_path).path)
    for marker in ("/object/public/resumes/", "/object/sign/resumes/", "/resumes/"):
        if marker in path:
            key = path.split(marker, 1)[1].lstrip("/")
            return key or None
    return None


def _local_resume_path(file_path: str) -> str:
    uploads_dir = os.path.abspath(os.path.join(os.getcwd(), "uploads"))
    local_path = os.path.abspath(os.path.join(uploads_dir, file_path))
    try:
        if os.path.commonpath((uploads_dir, local_path)) != uploads_dir:
            raise HTTPException(status_code=409, detail="The stored resume is unavailable. Please upload a new CV.")
    except ValueError as err:
        raise HTTPException(status_code=409, detail="The stored resume is unavailable. Please upload a new CV.") from err
    return local_path


def read_stored_resume(resume: dict) -> bytes:
    file_path = str(resume.get("filePath") or "")
    try:
        if file_path.startswith(("http://", "https://")):
            key = resume_storage_key(file_path)
            if not key:
                raise HTTPException(status_code=409, detail="The stored resume is unavailable. Please upload a new CV.")
            file_bytes = supabase_admin.storage.from_("resumes").download(key)
            if not file_bytes:
                raise HTTPException(status_code=409, detail="The stored resume is unavailable. Please upload a new CV.")
            return file_bytes

        with open(_local_resume_path(file_path), "rb") as resume_file:
            return resume_file.read()
    except HTTPException:
        raise
    except Exception as err:
        logger.warning("Could not retrieve stored resume: %s", err)
        raise HTTPException(
            status_code=409,
            detail="The stored resume is unavailable. Please upload a new CV.",
        ) from err


def resume_access(resume: dict) -> tuple[bool, Optional[str]]:
    file_path = str(resume.get("filePath") or "")
    if file_path.startswith(("http://", "https://")):
        key = resume_storage_key(file_path)
        if not key:
            return False, None
        try:
            result = supabase_admin.storage.from_("resumes").create_signed_url(key, 900)
            signed_url = None
            if isinstance(result, dict):
                signed_url = result.get("signedURL") or result.get("signedUrl")
            return bool(signed_url), signed_url
        except Exception as err:
            logger.warning("Could not create resume download URL: %s", err)
            return False, None

    try:
        return os.path.isfile(_local_resume_path(file_path)), None
    except HTTPException:
        return False, None


def store_resume(file_bytes: bytes, file_name: str, candidate_id: int) -> tuple[str, str, str]:
    safe_name, content_type = validate_resume_upload(file_bytes, file_name)
    extension = os.path.splitext(safe_name)[1].lower()
    storage_key = f"{candidate_id}/{uuid.uuid4().hex}{extension}"
    bucket = supabase_admin.storage.from_("resumes")
    try:
        try:
            bucket.upload(storage_key, file_bytes, {"content-type": content_type})
        except Exception as upload_err:
            err_text = str(upload_err).lower()
            if "bucket" in err_text and "not found" in err_text:
                logger.warning("Resumes bucket missing during upload; attempting to create and retry.")
                ensure_resumes_bucket_exists()
                bucket.upload(storage_key, file_bytes, {"content-type": content_type})
            else:
                raise

        file_path = bucket.get_public_url(storage_key)
        if isinstance(file_path, dict):
            file_path = file_path.get("publicUrl") or file_path.get("publicURL")
        if isinstance(file_path, str):
            file_path = file_path.rstrip("?")
        if not isinstance(file_path, str) or not file_path:
            bucket.remove([storage_key])
            raise RuntimeError("Storage did not return a resume path.")
        return file_path, safe_name, content_type
    except Exception as err:
        logger.exception(
            "Could not save resume to object storage (candidate_id=%s, key=%s, content_type=%s, size=%s): %s",
            candidate_id,
            storage_key,
            content_type,
            len(file_bytes),
            err,
        )
        detail = (
            "Resume storage is temporarily unavailable. Please try again."
            if settings.ENVIRONMENT.lower() == "production"
            else f"Resume storage error: {type(err).__name__}: {err}"
        )
        raise HTTPException(
            status_code=503,
            detail=detail,
        ) from err


def remove_stored_resume(file_path: str) -> None:
    key = resume_storage_key(file_path)
    if key:
        try:
            supabase_admin.storage.from_("resumes").remove([key])
        except Exception:
            logger.exception("Could not remove resume object %s", key)
