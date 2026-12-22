from typing import Optional
from openai import AsyncOpenAI
from app.core.config import settings

_client: Optional[AsyncOpenAI] = None

def get_ai_client() -> AsyncOpenAI:
    global _client
    if not settings.GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is not configured in the environment.")

    if _client is None:
        _client = AsyncOpenAI(
            api_key=settings.GEMINI_API_KEY,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            timeout=30.0,
            max_retries=2,
        )
    return _client

MODEL_NAME = "gemini-2.5-flash-lite"
