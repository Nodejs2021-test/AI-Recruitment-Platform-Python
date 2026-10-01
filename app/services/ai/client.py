from openai import AsyncOpenAI
from app.core.config import settings

def get_ai_client() -> AsyncOpenAI:
    if not settings.GEMINI_API_KEY:
        raise ValueError("GEMINI_API_KEY is not configured in the environment.")
    
    return AsyncOpenAI(
        api_key=settings.GEMINI_API_KEY,
        base_url="https://generativelanguage.googleapis.com/v1beta/openai/"
    )

MODEL_NAME = "gemini-2.5-flash-lite"
