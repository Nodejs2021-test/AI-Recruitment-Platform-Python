from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException

from app.services.interview_service import _resolve_slot


def test_resolve_slot_stores_timezone_as_utc_instants():
    start_at, end_at = _resolve_slot("2099-07-15", "09:00 - 10:00", "Europe/Paris")

    assert start_at == datetime(2099, 7, 15, 7, 0, tzinfo=timezone.utc)
    assert end_at == datetime(2099, 7, 15, 8, 0, tzinfo=timezone.utc)


def test_resolve_slot_rejects_past_interview_time():
    yesterday = (datetime.now(timezone.utc) - timedelta(days=1)).date().isoformat()

    with pytest.raises(HTTPException) as exc_info:
        _resolve_slot(yesterday, "09:00 - 10:00", "UTC")
    assert exc_info.value.status_code == 400
    assert "Past interview" in exc_info.value.detail


def test_resolve_slot_rejects_unknown_timezone():
    with pytest.raises(HTTPException) as exc_info:
        _resolve_slot("2099-07-15", "09:00 - 10:00", "Not/A-Timezone")
    assert exc_info.value.status_code == 400
    assert "Invalid date" in exc_info.value.detail


def test_resolve_slot_rejects_overlapping_nonstandard_times():
    with pytest.raises(HTTPException) as exc_info:
        _resolve_slot("2099-07-15", "09:30 - 10:30", "UTC")
    assert exc_info.value.status_code == 400
