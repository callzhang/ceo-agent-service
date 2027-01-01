from dataclasses import replace
from datetime import datetime, timedelta, timezone

from app.calendar_followup import Clarification, followup_text
from app.dws_client import DwsClient


def test_followup_timing_and_series_identity():
    now = datetime.now(timezone.utc)
    question = Clarification("calendar:a_1", 7, now, "Which topic?", False)
    later = now + timedelta(days=2)
    assert followup_text(question.key, "a", [question], now, later) is None
    for when, start, msg in (
        (now + timedelta(hours=1), later, question),
        (now, now + timedelta(minutes=90), question),
        (now, later, replace(question, replied=True)),
    ):
        assert "Which topic?" in followup_text(question.key, "a", [msg], when, start)
    assert "Which topic?" in followup_text("calendar:a_2", "a", [question], now, later)
    assert "Which topic?" not in followup_text("calendar:ab_2", "ab", [question], now, later)


def test_calendar_list_preserves_series():
    event = DwsClient._parse_calendar_event({
        "id": "series_1", "seriesMasterId": "series",
        "startTime": "2027-01-01T00:00:00Z", "endTime": "2027-01-01T01:00:00Z",
    })
    assert event.series_master_id == "series"
