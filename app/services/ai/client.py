import logging
from typing import Any, Callable, Optional

from openai import AsyncOpenAI

from app.core.config import settings
from app.services.ai.errors import AIErrorCode, AIServiceError, classify
from app.services.ai.parser import clean_and_parse_json

logger = logging.getLogger("ai")

MODEL_NAME = "gemini-2.5-flash-lite"
DEFAULT_TIMEOUT_SECONDS = 30.0

_client: Optional[AsyncOpenAI] = None


def get_ai_client() -> AsyncOpenAI:
    global _client
    if not settings.GEMINI_API_KEY:
        raise AIServiceError(AIErrorCode.KEY_INVALID, "GEMINI_API_KEY is not configured")

    if _client is None:
        # The client itself repeats rate-limited, timed-out and 5xx calls, but not rejected keys.
        _client = AsyncOpenAI(
            api_key=settings.GEMINI_API_KEY,
            base_url="https://generativelanguage.googleapis.com/v1beta/openai/",
            timeout=DEFAULT_TIMEOUT_SECONDS,
            max_retries=2,
        )
    return _client


async def generate_text(
    feature: str, system: str, prompt: str, temperature: float = 0.2, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> str:
    """Return the model's complete answer or raise AIServiceError. Every AI feature goes through here."""
    try:
        response = await get_ai_client().chat.completions.create(
            model=MODEL_NAME,
            temperature=temperature,
            timeout=timeout,
            messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        )
        choice = response.choices[0] if response.choices else None
        content = ((choice.message.content if choice and choice.message else None) or "").strip()
        finish_reason = choice.finish_reason if choice else None
        if not content or finish_reason not in (None, "stop"):
            raise AIServiceError(AIErrorCode.INCOMPLETE, f"finish_reason={finish_reason}, length={len(content)}")
        return content
    except Exception as err:
        failure = classify(err)
        logger.error("[AI:%s] %s", feature, failure)
        raise failure from None


async def generate_json(
    feature: str, system: str, prompt: str, validate: Callable[[Any], Any],
    temperature: float = 0.2, timeout: float = DEFAULT_TIMEOUT_SECONDS
) -> Any:
    """Like generate_text, for JSON answers.

    `validate` returns the value to use, or None when the answer is unusable. An unusable
    answer is requested once more, because the model is usually right the second time.
    """
    for _attempt in range(2):
        try:
            result = validate(clean_and_parse_json(await generate_text(feature, system, prompt, temperature, timeout)))
        except AIServiceError as err:
            if err.code != AIErrorCode.INCOMPLETE:
                raise
            result = None
        except (ValueError, TypeError, KeyError, AttributeError) as err:
            logger.error("[AI:%s] Unreadable answer (%s)", feature, type(err).__name__)
            result = None
        if result is not None:
            return result
    failure = AIServiceError(AIErrorCode.INCOMPLETE, "no usable answer after two attempts")
    logger.error("[AI:%s] %s", feature, failure)
    raise failure
