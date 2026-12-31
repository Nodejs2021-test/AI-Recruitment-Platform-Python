"""Helpers for reading values the way they are stored in the database."""
import json
from datetime import datetime, timezone
from typing import Any


def parse_utc(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def load_json(value: Any) -> dict:
    """The JSON object stored in a text column, or an empty dict when it holds plain text or nothing."""
    try:
        parsed = json.loads(value) if value else {}
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def load_list(value: Any) -> list:
    """The JSON list stored in a text column, or an empty list when there is none."""
    try:
        parsed = json.loads(value) if isinstance(value, str) else value
    except ValueError:
        return []
    return parsed if isinstance(parsed, list) else []
