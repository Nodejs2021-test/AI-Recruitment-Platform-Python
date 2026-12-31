import json
import re
import logging

logger = logging.getLogger("parser")

def clean_and_parse_json(content: str):
    cleaned = content.strip()
    if cleaned.startswith("```"):
        first_newline = cleaned.find("\n")
        if first_newline != -1:
            cleaned = cleaned[first_newline + 1:]
        else:
            cleaned = re.sub(r"^```[a-zA-Z]*", "", cleaned)
        cleaned = re.sub(r"```$", "", cleaned).strip()

    # Sanitize invalid escape sequences
    sanitized = re.sub(r'\\(?!["\\/bfnrt]|u[0-9a-fA-F]{4})', r'\\\\', cleaned)

    try:
        return json.loads(sanitized)
    except Exception as err:
        # The content itself can hold CV details, so only its size is logged.
        logger.warning("JSON parse failed at position %s of %s characters", getattr(err, "pos", "?"), len(content))
        # Secondary fallback: find first [ or { to last ] or }
        match = re.search(r'(\{.*\}|\[.*\])', sanitized, re.DOTALL)
        if match:
            try:
                return json.loads(match.group(0))
            except Exception:
                pass
        raise
