"""One vocabulary for everything that can go wrong with the AI provider."""
import re
from typing import Optional

import openai

from app.core.config import settings
from app.core.constants import Roles


class AIErrorCode:
    KEY_INVALID = "AI_KEY_INVALID"
    QUOTA_EXCEEDED = "AI_QUOTA_EXCEEDED"
    TIMEOUT = "AI_TIMEOUT"
    UNAVAILABLE = "AI_UNAVAILABLE"
    INCOMPLETE = "AI_INCOMPLETE_RESPONSE"


_MESSAGES = {
    AIErrorCode.KEY_INVALID: "AI features are temporarily unavailable. Please try again later.",
    AIErrorCode.QUOTA_EXCEEDED: "The AI usage limit has been reached. Please try again later.",
    AIErrorCode.TIMEOUT: "The AI service took too long to respond. Please try again.",
    AIErrorCode.UNAVAILABLE: "The AI service is currently unavailable. Please try again shortly.",
    AIErrorCode.INCOMPLETE: "The AI returned an incomplete result. Please try again.",
}
_STAFF_KEY_MESSAGE = "The Gemini API key is invalid or expired. Please ask your administrator to update it."

# Never 401 or 403: the browser would treat those as a problem with the user's own session.
_HTTP_STATUS = {AIErrorCode.TIMEOUT: 504, AIErrorCode.INCOMPLETE: 502}


class AIServiceError(Exception):
    """An AI call that produced no usable result. `reason` is for the log only."""

    def __init__(self, code: str, reason: str = ""):
        super().__init__(f"{code}: {reason}" if reason else code)
        self.code = code
        self.reason = reason

    @property
    def http_status(self) -> int:
        return _HTTP_STATUS.get(self.code, 503)

    def message_for(self, role: Optional[str] = None) -> str:
        if self.code == AIErrorCode.KEY_INVALID and role in (Roles.HR, Roles.ADMIN):
            return _STAFF_KEY_MESSAGE
        return _MESSAGES[self.code]


def redact(text: str) -> str:
    """Remove credentials from a provider message before it is logged."""
    if settings.GEMINI_API_KEY:
        text = text.replace(settings.GEMINI_API_KEY, "[redacted]")
    text = re.sub(r"AIza[\w-]{10,}|AQ\.[\w-]{10,}|(?i:bearer)\s+\S+", "[redacted]", text)
    return " ".join(text.split())[:300]


def classify(error: Exception) -> AIServiceError:
    """Translate a provider or client exception into an AIServiceError."""
    if isinstance(error, AIServiceError):
        return error
    reason = redact(str(error)) or type(error).__name__
    status = getattr(error, "status_code", None)
    if isinstance(error, (openai.APITimeoutError, TimeoutError)) or status in (408, 504):
        code = AIErrorCode.TIMEOUT
    # Gemini reports a bad or expired key as 400, 401 or 403 depending on the endpoint.
    elif status in (401, 403) or (status == 400 and re.search(r"api[ _]key", str(error), re.I)):
        code = AIErrorCode.KEY_INVALID
    elif status == 429:
        code = AIErrorCode.QUOTA_EXCEEDED
    else:
        code = AIErrorCode.UNAVAILABLE
    return AIServiceError(code, f"HTTP {status} {reason}" if status else f"{type(error).__name__} {reason}")
