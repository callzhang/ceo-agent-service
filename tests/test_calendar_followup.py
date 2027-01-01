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
        (now, later, replace(question, latest_message=12)),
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


def test_followup_reopens_on_new_message_and_deadlines_without_per_tick_churn():
    now = datetime.now(timezone.utc)
    question = Clarification("calendar:a_1", 7, now - timedelta(hours=2), "Which topic?", 41)
    start = now + timedelta(days=3)

    def render(at, message):
        return followup_text("calendar:a_2", "a", [message], at, start, ["earlier accepted"])

    initial = render(now, question)
    assert "earlier accepted" in initial
    assert render(now + timedelta(minutes=5), question) == initial
    assert render(now, replace(question, latest_message=42)) != initial
    assert len({initial, render(start - timedelta(hours=20), question),
                render(start - timedelta(hours=1), question)}) == 3


def test_unanswered_invite_gets_distinct_stable_deadline_and_reply_revisions():
    now = datetime.now(timezone.utc)
    q = Clarification("calendar:a", 9, now - timedelta(hours=3), "Format?", True)
    start = now + timedelta(hours=4)
    def render(at, message=q):
        return followup_text(q.key, "", [message], at, start)
    assert render(now) == render(now + timedelta(minutes=1))
    assert render(now) != render(start - timedelta(hours=1))
    assert render(now) != render(now, replace(q, latest_message=99))
    assert "暂定" in render(now)
