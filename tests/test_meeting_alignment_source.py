from datetime import datetime, timedelta

import pytest

import app.meeting_alignment_source as meeting_alignment_source
from app.dws_client import (
    DwsCalendarAttendee,
    DwsCalendarEvent,
    DwsClient,
    DwsError,
    DwsUserProfile,
)
from app.meeting_alignment_models import MeetingSource
from app.meeting_alignment_source import (
    CalendarMeetingEvidence,
    MeetingAsrTranscript,
    MeetingSourceIncomplete,
    build_calendar_meeting_evidence,
    build_transcript_roster_evidence,
    asr_transcript_paragraphs,
    minutes_creator_from_list_item,
    minutes_meeting_id,
    normalize_minutes_discovery_metadata,
    normalize_meeting_source,
    read_meeting_source,
)


def discovery_list_item(**overrides) -> dict:
    item = {
        "uuid": "minutes-1",
        "title": "上线评审",
        "startTime": "2026-07-14T09:00:00+08:00",
        "endTime": "2026-07-14T10:00:00+08:00",
        "status": "ended",
    }
    item.update(overrides)
    return item


def discovery_info(**overrides) -> dict:
    info = {
        "taskUuid": "minutes-1",
        "title": "上线评审",
        "startTimeISO": "2026-07-14T09:00:00+08:00",
        "endTimeISO": "2026-07-14T10:00:00+08:00",
        "status": "ended",
    }
    info.update(overrides)
    return {"result": info}


def test_minutes_creator_uses_explicit_flash_user_identity_only():
    creator = minutes_creator_from_list_item(
        discovery_list_item(
            flashUserInfo={
                "displayName": "A",
                "userId": "u-a",
                "openDingTalkId": "open-a",
            }
        )
    )

    assert creator is not None
    assert creator.name == "A"
    assert creator.user_id == "u-a"
    assert creator.open_dingtalk_id == "open-a"
    assert minutes_creator_from_list_item(discovery_list_item()) is None


def test_transcript_roster_evidence_accepts_current_user_and_external_speaker():
    evidence = build_transcript_roster_evidence(
        discovery_info(),
        {
            "paragraphs": [
                {"nickName": "Derek", "paragraph": "确认范围。"},
                {"nickName": "外部专家", "paragraph": "补充案例。"},
            ]
        },
        current_user=meeting_alignment_source.MeetingParticipant(
            name="Derek", user_id="u-derek"
        ),
        speakers=[
            meeting_alignment_source.MeetingParticipant(
                name="外部专家", user_id=""
            )
        ],
    )

    assert evidence.source == "transcript"
    assert [participant.name for participant in evidence.participants] == [
        "Derek",
        "外部专家",
    ]


def test_transcript_roster_evidence_accepts_current_user_who_did_not_speak():
    evidence = build_transcript_roster_evidence(
        discovery_info(),
        {
            "paragraphs": [
                {"nickName": "Casey", "paragraph": "我补齐调研。"},
                {"nickName": "外部专家", "paragraph": "我补充案例。"},
            ]
        },
        current_user=meeting_alignment_source.MeetingParticipant(
            name="Derek", user_id="u-derek"
        ),
        speakers=[
            meeting_alignment_source.MeetingParticipant(
                name="Casey", user_id="u-claire"
            ),
            meeting_alignment_source.MeetingParticipant(
                name="外部专家", user_id=""
            ),
        ],
    )

    assert [participant.name for participant in evidence.participants] == [
        "Derek",
        "Casey",
        "外部专家",
    ]


@pytest.mark.parametrize(
    "info_override",
    [
        {"taskUuid": "minutes-other"},
        {"title": "另一个会议"},
        {"status": "running"},
    ],
)
def test_discovery_metadata_rejects_cross_source_conflicts(info_override):
    with pytest.raises(MeetingSourceIncomplete, match="conflicting"):
        normalize_minutes_discovery_metadata(
            discovery_list_item(),
            discovery_info(**info_override),
        )


@pytest.mark.parametrize("drift_seconds", [2, 41 * 60])
def test_discovery_metadata_takes_the_detail_time_when_the_list_disagrees(drift_seconds):
    """The two endpoints describe the same recording, so their times are not a check.

    DingTalk removed the list endpoint's endTime on 2026-09-18; the remaining
    values now drift from seconds to tens of minutes, and requiring agreement
    dropped every meeting that day.
    """
    drifted = datetime.fromisoformat("2026-07-14T10:00:00+08:00") + timedelta(
        seconds=drift_seconds
    )

    metadata = normalize_minutes_discovery_metadata(
        discovery_list_item(endTime=drifted.isoformat()),
        discovery_info(),
    )

    assert metadata.ended_at == "2026-07-14T10:00:00+08:00"


@pytest.mark.parametrize(
    "invalid_time",
    [float("nan"), float("inf"), 10**400, "nan", "inf", "1e100000"],
)
def test_discovery_metadata_rejects_unsafe_numeric_times(invalid_time):
    item = discovery_list_item(endTime=invalid_time)

    with pytest.raises(MeetingSourceIncomplete, match="invalid meeting time"):
        normalize_minutes_discovery_metadata(item, discovery_info())


def test_minutes_meeting_id_rejects_conflicting_aliases():
    with pytest.raises(MeetingSourceIncomplete, match="conflicting meeting id"):
        minutes_meeting_id(
            discovery_list_item(taskUuid="minutes-1", uuid="minutes-other")
        )


def test_discovery_metadata_converts_platform_timestamp_error_to_typed_error(
    monkeypatch,
):
    class PlatformDatetime:
        @classmethod
        def fromtimestamp(cls, value, tz=None):
            raise OSError("platform timestamp range")

        @classmethod
        def fromisoformat(cls, value):
            return datetime.fromisoformat(value)

    monkeypatch.setattr(meeting_alignment_source, "datetime", PlatformDatetime)

    with pytest.raises(MeetingSourceIncomplete, match="invalid meeting time"):
        normalize_minutes_discovery_metadata(
            discovery_list_item(endTime=1784035644000),
            discovery_info(),
        )


def live_minutes_info(*, status: str | None = None) -> dict:
    result = {
        "taskUuid": "minutes-1",
        "title": "上线评审",
        "startTime": 1784029760000,
        "endTime": 1784035644000,
        "url": "https://shanji.dingtalk.com/app/transcribes/minutes-1",
    }
    if status is not None:
        result["status"] = status
    return {"result": result}


def calendar_evidence(**overrides) -> CalendarMeetingEvidence:
    payload = {
        "event_id": "event-1",
        "title": "上线评审",
        "started_at": "2026-07-14T11:48:00+00:00",
        "ended_at": "2026-07-14T13:28:00+00:00",
        "participants": [
            {
                "name": "Derek",
                "user_id": "u-derek",
                "open_dingtalk_id": "open-derek",
            },
            {"name": "A", "user_id": "u-a", "open_dingtalk_id": "open-a"},
        ],
        "creator": {
            "name": "A",
            "user_id": "u-a",
            "open_dingtalk_id": "open-a",
        },
    }
    payload.update(overrides)
    return CalendarMeetingEvidence.model_validate(payload)


def calendar_event(**overrides) -> DwsCalendarEvent:
    payload = {
        "event_id": "event-1",
        "title": "上线评审",
        "start_time": "2026-07-14T19:48:00+08:00",
        "end_time": "2026-07-14T21:28:00+08:00",
        "status": "confirmed",
        "organizer": "A",
        "attendee_details": [
            DwsCalendarAttendee(
                display_name="Derek",
                is_self=True,
                response_status="accepted",
                user_id="u-derek",
                open_dingtalk_id="open-derek",
            ),
            DwsCalendarAttendee(
                display_name="A",
                response_status="accepted",
            ),
        ],
    }
    payload.update(overrides)
    return DwsCalendarEvent(**payload)


def normalized_info(*, status: str | None = None) -> dict:
    info = live_minutes_info(status=status)
    info["result"]["participantList"] = [
        {
            "displayName": "Derek",
            "userId": "u-derek",
            "openDingTalkId": "open-derek",
        },
        {"displayName": "A", "userId": "u-a", "openDingTalkId": "open-a"},
    ]
    return info


class FakeDws:
    def __init__(self, *, transcript_error: Exception | None = None):
        self.calls: list[tuple[str, str]] = []
        self.transcript_error = transcript_error

    def get_minutes_info(self, meeting_id: str) -> dict:
        self.calls.append(("info", meeting_id))
        return live_minutes_info()

    def get_minutes_summary(self, meeting_id: str) -> dict:
        self.calls.append(("summary", meeting_id))
        return {"result": {"fullSummary": "存在上线范围分歧。"}}

    def get_all_minutes_transcription(self, meeting_id: str) -> dict:
        self.calls.append(("transcript", meeting_id))
        if self.transcript_error is not None:
            raise self.transcript_error
        return {
            "paragraphs": [
                {
                    "nickName": "A",
                    "unionId": "union-a",
                    "startTime": 1200,
                    "paragraph": "先全量",
                },
                {
                    "speakerName": "B",
                    "speakerUserId": "u-b",
                    "timestamp": "00:02",
                    "text": "先灰度",
                },
            ]
        }

    def get_current_user_id(self) -> str:
        self.calls.append(("current_user", ""))
        return "u-derek"

    def get_current_user_profile(self) -> DwsUserProfile:
        return DwsUserProfile(user_id=self.get_current_user_id())

    def resolve_minutes_speaker_ids(self, union_ids):
        return {}

    def get_user_profiles(self, user_ids):
        return []


@pytest.mark.parametrize(
    ("open_id", "expected"),
    [("open-derek", "open-derek"), ("open-a", ""), (None, "")],
)
@pytest.mark.parametrize("roster_source", ["calendar", "transcript"])
def test_meeting_source_preserves_authenticated_self_open_id(open_id, expected, roster_source):
    class AuthenticatedDws(FakeDws):
        def get_current_user_profile(self) -> DwsUserProfile:
            return DwsUserProfile(
                user_id=self.get_current_user_id(), open_dingtalk_id=open_id,
            )

    dws = AuthenticatedDws()
    evidence = calendar_evidence()
    evidence.participants[0].open_dingtalk_id = ""
    if roster_source == "transcript":
        evidence = build_transcript_roster_evidence(
            live_minutes_info(),
            FakeDws().get_all_minutes_transcription("minutes-1"),
            current_user=evidence.participants[0],
            speakers=[
                evidence.participants[1],
                meeting_alignment_source.MeetingParticipant(name="B", user_id="u-b"),
            ],
        )

    source = read_meeting_source(dws, "minutes-1", calendar_evidence=evidence)

    resolved_ids = {p.user_id: p.open_dingtalk_id for p in source.participants}
    assert resolved_ids["u-derek"] == expected
    assert resolved_ids["u-a"] == "open-a"
    assert source.attendee_roster_complete is (roster_source == "calendar")
    assert evidence.participants[0].open_dingtalk_id == ""
    assert dws.calls.count(("current_user", "")) == 1


def test_read_meeting_source_combines_metadata_summary_transcript_and_current_user():
    dws = FakeDws()

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=calendar_evidence(),
    )

    assert isinstance(source, MeetingSource)
    assert source.model_dump() == {
        "meeting_id": "minutes-1",
        "title": "上线评审",
        "status": "ended",
        "started_at": "2026-07-14T11:49:20+00:00",
        "ended_at": "2026-07-14T13:27:24+00:00",
        "participants": [
            {
                "name": "Derek",
                "user_id": "u-derek",
                "open_dingtalk_id": "open-derek",
            },
            {"name": "A", "user_id": "u-a", "open_dingtalk_id": "open-a"},
        ],
        "attendee_evidence": "calendar",
        "attendee_roster_complete": True,
        "creator": {
            "name": "A",
            "user_id": "u-a",
            "open_dingtalk_id": "open-a",
        },
        "current_user_id": "u-derek",
        "summary": "存在上线范围分歧。",
        "transcript": [
            {
                "speaker_name": "A",
                "speaker_user_id": "",
                "speaker_union_id": "union-a",
                "timestamp": "1200",
                "text": "先全量",
            },
            {
                "speaker_name": "B",
                "speaker_user_id": "u-b",
                "speaker_union_id": "",
                "timestamp": "00:02",
                "text": "先灰度",
            },
        ],
        "source_url": "https://shanji.dingtalk.com/app/transcribes/minutes-1",
        "segment_ids": ["minutes-1"],
        "resummary": False,
        "follow_up_calendar": None,
        "follow_up_calendar_window": [],
    }
    assert dws.calls == [
        ("info", "minutes-1"),
        ("summary", "minutes-1"),
        ("transcript", "minutes-1"),
        ("current_user", ""),
    ]


def test_read_meeting_source_keeps_calendar_creator_over_weak_minutes_creator():
    source = read_meeting_source(
        FakeDws(),
        "minutes-1",
        calendar_evidence=calendar_evidence(),
        creator=meeting_alignment_source.MeetingParticipant(
            name="A",
            user_id="",
            open_dingtalk_id="",
        ),
    )

    assert source.creator is not None
    assert source.creator.name == "A"
    assert source.creator.user_id == "u-a"
    assert source.creator.open_dingtalk_id == "open-a"


def test_read_meeting_source_uses_persisted_asr_transcript_when_dws_transcript_fails():
    dws = FakeDws(transcript_error=DwsError("paragraph API unavailable"))
    transcript = [
        {"text": "MCP transcription segment", "timestamp": "2026-07-14T12:00:00+00:00"}
    ]

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=calendar_evidence(),
        transcription_override=transcript,
    )

    assert [line.text for line in source.transcript] == [
        "MCP transcription segment"
    ]
    assert source.transcript[0].speaker_name == ""
    assert source.transcript[0].speaker_user_id == ""
    assert dws.calls == [
        ("info", "minutes-1"),
        ("summary", "minutes-1"),
        ("current_user", ""),
    ]


def test_asr_transcript_offsets_segments_without_inventing_speaker_identity():
    paragraphs = asr_transcript_paragraphs(
        {
            "provider": "ai_services",
            "model": "qwen3-asr",
            "audio_sha256": "a" * 64,
            "audio_duration_seconds": 120,
            "completed_chunks": 1,
            "total_chunks": 1,
            "segments": [
                {"start_seconds": 22.3, "end_seconds": 26.6, "text": "开场讨论。"}
            ],
        },
        meeting_started_at="2026-10-15T03:32:58+00:00",
    )

    assert paragraphs == [
        {"text": "开场讨论。", "timestamp": "2026-10-15T03:33:20.300000+00:00"}
    ]
    parsed = MeetingAsrTranscript.model_validate(
        {
            "provider": "ai_services",
            "model": "qwen3-asr",
            "audio_sha256": "a" * 64,
            "audio_duration_seconds": 120,
            "completed_chunks": 1,
            "total_chunks": 1,
            "segments": [
                {"start_seconds": 22.3, "end_seconds": 26.6, "text": "开场讨论。"}
            ],
        }
    )
    assert parsed.segments[0].text == "开场讨论。"


def test_asr_transcript_rejects_incomplete_chunk_ledger():
    with pytest.raises(ValueError, match="incomplete chunks"):
        asr_transcript_paragraphs(
            {
                "provider": "ai_services",
                "model": "qwen3-asr",
                "audio_sha256": "a" * 64,
                "audio_duration_seconds": 120,
                "completed_chunks": 1,
                "total_chunks": 2,
                "segments": [
                    {"start_seconds": 22.3, "end_seconds": 26.6, "text": "开场讨论。"}
                ],
            },
            meeting_started_at="2026-10-15T03:32:58+00:00",
        )
def test_read_meeting_source_marks_calendar_roster_complete():
    source = read_meeting_source(
        FakeDws(),
        "minutes-1",
        calendar_evidence=calendar_evidence(),
    )

    assert source.attendee_evidence == "calendar"
    assert source.attendee_roster_complete is True


def test_read_meeting_source_marks_transcript_roster_incomplete():
    transcript_evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        FakeDws().get_all_minutes_transcription("minutes-1"),
        current_user=meeting_alignment_source.MeetingParticipant(
            name="Derek", user_id="u-derek"
        ),
        speakers=[
            meeting_alignment_source.MeetingParticipant(
                name="A", user_id="union-a"
            ),
            meeting_alignment_source.MeetingParticipant(name="B", user_id="u-b"),
        ],
    )

    source = read_meeting_source(
        FakeDws(),
        "minutes-1",
        calendar_evidence=transcript_evidence,
    )

    assert source.attendee_evidence == "transcript"
    assert source.attendee_roster_complete is False


def test_transcript_creator_uses_unique_recording_identity_without_directory_id():
    dws = FakeDws()
    participant = meeting_alignment_source.MeetingParticipant
    evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        dws.get_all_minutes_transcription("minutes-1"),
        current_user=participant(name="Derek", user_id="u-derek"),
        speakers=[participant(name="A", user_id=""), participant(name="B", user_id="u-b")],
    )

    source = read_meeting_source(
        dws, "minutes-1", calendar_evidence=evidence,
        creator=participant(name="A", user_id=""),
    )

    assert source.creator.user_id == ""
    assert source.creator.open_dingtalk_id == ""
    assert source.transcript[0].speaker_union_id == "union-a"
    assert source.transcript[0].speaker_user_id == ""
    assert source.transcript[1].speaker_user_id == "u-b"
    assert source.transcript[1].speaker_union_id == ""


def test_transcript_creator_rejects_multiple_recording_identities_for_same_name():
    class AmbiguousDws(FakeDws):
        def get_all_minutes_transcription(self, meeting_id: str) -> dict:
            data = super().get_all_minutes_transcription(meeting_id)
            data["paragraphs"].append(
                {"nickName": "A", "unionId": "union-other", "paragraph": "另一位。"}
            )
            return data

    dws = AmbiguousDws()
    participant = meeting_alignment_source.MeetingParticipant
    evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        dws.get_all_minutes_transcription("minutes-1"),
        current_user=participant(name="Derek", user_id="u-derek"),
        speakers=[participant(name="A", user_id=""), participant(name="B", user_id="u-b")],
    )

    with pytest.raises(MeetingSourceIncomplete):
        read_meeting_source(
            dws, "minutes-1", calendar_evidence=evidence,
            creator=participant(name="A", user_id=""),
        )


def test_read_meeting_source_validates_minutes_creator_as_attendee_not_speaker():
    dws = FakeDws()
    resolved_creator = meeting_alignment_source.MeetingParticipant(
        name="胡明", user_id="u-hu", open_dingtalk_id="open-hu"
    )
    creator = meeting_alignment_source.MeetingParticipant(name="胡明", user_id="")
    evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        dws.get_all_minutes_transcription("minutes-1"),
        current_user=meeting_alignment_source.MeetingParticipant(
            name="Derek", user_id="u-derek", open_dingtalk_id="open-derek"
        ),
        speakers=[
            meeting_alignment_source.MeetingParticipant(
                name="A", user_id="union-a"
            ),
            meeting_alignment_source.MeetingParticipant(
                name="B", user_id="u-b"
            ),
        ],
        minutes_creator=resolved_creator,
    )

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=evidence,
        creator=creator,
    )

    assert source.attendee_evidence == "transcript"
    assert [participant.name for participant in source.participants] == [
        "Derek",
        "A",
        "B",
        "胡明",
    ]


@pytest.mark.parametrize("creator_id", ["", "u-derek"])
def test_read_meeting_source_accepts_current_user_as_minutes_creator(creator_id):
    dws = FakeDws()
    participant = meeting_alignment_source.MeetingParticipant
    evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        dws.get_all_minutes_transcription("minutes-1"),
        current_user=participant(name="Derek", user_id="u-derek"),
        speakers=[
            participant(name="A", user_id="union-a"),
            participant(name="B", user_id="u-b"),
        ],
    )

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=evidence,
        creator=participant(name="Derek", user_id=creator_id),
    )

    assert source.attendee_evidence == "transcript"
    assert [(p.name, p.user_id) for p in source.participants] == [
        ("Derek", "u-derek"), ("A", "union-a"), ("B", "u-b")
    ]


@pytest.mark.parametrize(
    ("creator_name", "creator_id", "duplicate_name"),
    [
        ("Derek", "u-other", False),
        ("Unknown", "", False),
        ("Derek", "", True),
        ("Wrong name", "union-a", False),
        ("Wrong name", "u-derek", False),
    ],
)
def test_read_meeting_source_rejects_unmatched_or_ambiguous_minutes_creator(
    creator_name, creator_id, duplicate_name
):
    dws = FakeDws()
    participant = meeting_alignment_source.MeetingParticipant
    evidence = build_transcript_roster_evidence(
        live_minutes_info(),
        dws.get_all_minutes_transcription("minutes-1"),
        current_user=participant(name="Derek", user_id="u-derek"),
        speakers=[
            participant(name="A", user_id="union-a"),
            participant(name="B", user_id="u-b"),
        ],
    )
    if duplicate_name:
        evidence = evidence.model_copy(update={
            "participants": [*evidence.participants,
                             participant(name="Derek", user_id="u-other")]
        })

    with pytest.raises(MeetingSourceIncomplete, match="stable Minutes creator"):
        read_meeting_source(
            dws,
            "minutes-1",
            calendar_evidence=evidence,
            creator=participant(name=creator_name, user_id=creator_id),
        )


def test_read_meeting_source_merges_producer_discovery_metadata():
    dws = FakeDws()

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=calendar_evidence(),
    )

    assert source.title == "上线评审"
    assert source.status == "ended"
    assert source.ended_at == "2026-07-14T13:27:24+00:00"
    assert [participant.user_id for participant in source.participants] == [
        "u-derek",
        "u-a",
    ]


def test_discovery_metadata_does_not_override_conflicting_live_status():
    class RunningMeetingDws(FakeDws):
        def get_minutes_info(self, meeting_id: str) -> dict:
            return live_minutes_info(status="running")

    with pytest.raises(MeetingSourceIncomplete, match="explicitly ended"):
        read_meeting_source(
            RunningMeetingDws(),
            "minutes-1",
            calendar_evidence=calendar_evidence(),
        )


@pytest.mark.parametrize("status", ["running", "cancelled"])
def test_explicit_non_ended_live_status_is_rejected(status):
    class NonEndedDws(FakeDws):
        def get_minutes_info(self, meeting_id: str) -> dict:
            return live_minutes_info(status=status)

    with pytest.raises(MeetingSourceIncomplete, match="explicitly ended"):
        read_meeting_source(
            NonEndedDws(),
            "minutes-1",
            calendar_evidence=calendar_evidence(),
        )


@pytest.mark.parametrize(
    "overrides",
    [
        {"event_id": ""},
        {"title": "另一个会议"},
        {"started_at": "2026-07-14T07:49:19+00:00"},
        {"ended_at": "2026-07-14T17:27:25+00:00"},
    ],
)
def test_read_meeting_source_rejects_stale_calendar_evidence(overrides):
    with pytest.raises(MeetingSourceIncomplete, match="calendar evidence"):
        read_meeting_source(
            FakeDws(),
            "minutes-1",
            calendar_evidence=calendar_evidence(**overrides),
        )


def test_build_calendar_evidence_requires_exactly_one_match():
    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(live_minutes_info(), [], "u-derek")
    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            live_minutes_info(),
            [calendar_event(), calendar_event(event_id="event-2")],
            "u-derek",
        )
    untitled_info = live_minutes_info()
    untitled_info["result"]["title"] = ""
    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            untitled_info, [calendar_event(title="")], "u-derek"
        )


def test_build_calendar_evidence_rejects_same_title_all_day_event():
    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            live_minutes_info(),
            [
                calendar_event(
                    start_time="2026-07-14T00:00:00+08:00",
                    end_time="2026-07-14T23:59:59+08:00",
                )
            ],
            "u-derek",
        )


def test_build_calendar_evidence_accepts_real_delayed_meeting_shape():
    evidence = build_calendar_meeting_evidence(
        live_minutes_info(),
        [
            calendar_event(
                start_time="2026-07-14T18:00:00+08:00",
                end_time="2026-07-14T20:00:00+08:00",
            )
        ],
        "u-derek",
    )

    assert evidence.event_id == "event-1"
    assert evidence.creator is not None
    assert evidence.creator.name == "A"


def test_calendar_title_mismatch_matches_unique_overlapping_minutes_creator_attendee():
    info = live_minutes_info()
    info["result"]["title"] = "HSW主观任务评估范式与成本优化"
    list_item = discovery_list_item(
        flashUserInfo={"name": "A", "userId": "u-a"}
    )
    event = calendar_event(
        title="HSW孙老师交流",
        attendee_details=[
            DwsCalendarAttendee(
                display_name="Derek",
                is_self=True,
                response_status="accepted",
                user_id="u-derek",
                open_dingtalk_id="open-derek",
            ),
            DwsCalendarAttendee(
                display_name="A",
                response_status="accepted",
                user_id="u-a",
                open_dingtalk_id="open-a",
            ),
        ],
    )

    evidence = build_calendar_meeting_evidence(
        info,
        [event],
        "u-derek",
        creator=minutes_creator_from_list_item(list_item),
    )

    assert evidence.event_id == "event-1"
    assert {participant.user_id for participant in evidence.participants} == {
        "u-derek",
        "u-a",
    }
    creator = minutes_creator_from_list_item(list_item)

    class MismatchedTitleDws(FakeDws):
        def get_minutes_info(self, meeting_id: str) -> dict:
            assert meeting_id == "minutes-1"
            return info

    source = read_meeting_source(
        MismatchedTitleDws(),
        "minutes-1",
        calendar_evidence=evidence,
        creator=creator,
    )
    assert {participant.user_id for participant in source.participants} == {
        "u-derek",
        "u-a",
    }


def test_calendar_title_mismatch_without_exact_creator_attendee_stays_unresolved():
    info = live_minutes_info()
    info["result"]["title"] = "HSW主观任务评估范式与成本优化"

    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            info,
            [calendar_event(title="HSW孙老师交流")],
            "u-derek",
        )


def test_calendar_title_mismatch_rejects_conflicting_creator_and_attendee_ids():
    info = live_minutes_info()
    info["result"]["title"] = "HSW主观任务评估范式与成本优化"
    list_item = discovery_list_item(
        flashUserInfo={"name": "A", "userId": "u-from-minutes"}
    )
    event = calendar_event(
        title="HSW孙老师交流",
        attendee_details=[
            DwsCalendarAttendee(
                display_name="Derek", is_self=True, user_id="u-derek"
            ),
            DwsCalendarAttendee(display_name="A", user_id="u-calendar"),
        ],
    )

    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            info,
            [event],
            "u-derek",
            creator=minutes_creator_from_list_item(list_item),
        )


def test_build_calendar_evidence_leaves_ambiguous_creator_unresolved():
    event = calendar_event(
        organizer="A",
        attendee_details=[
            DwsCalendarAttendee(
                display_name="Derek",
                is_self=True,
                user_id="u-derek",
            ),
            DwsCalendarAttendee(display_name="A", user_id="u-a-1"),
            DwsCalendarAttendee(display_name="A", user_id="u-a-2"),
        ],
    )

    evidence = build_calendar_meeting_evidence(
        live_minutes_info(), [event], "u-derek"
    )

    assert evidence.creator is None


def test_build_calendar_evidence_rejects_non_overlapping_event_within_four_hours():
    with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
        build_calendar_meeting_evidence(
            live_minutes_info(),
            [
                calendar_event(
                    start_time="2026-07-14T16:00:00+08:00",
                    end_time="2026-07-14T19:00:00+08:00",
                )
            ],
            "u-derek",
        )


@pytest.mark.parametrize(
    ("start_time", "matches"),
    [
        ("2026-07-14T15:49:20+08:00", True),
        ("2026-07-14T15:49:19+08:00", False),
    ],
)
def test_calendar_meeting_start_delta_four_hour_boundary(start_time, matches):
    event = calendar_event(
        start_time=start_time,
        end_time="2026-07-14T21:27:24+08:00",
    )
    if matches:
        assert build_calendar_meeting_evidence(
            live_minutes_info(), [event], "u-derek"
        ).event_id == "event-1"
    else:
        with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
            build_calendar_meeting_evidence(
                live_minutes_info(), [event], "u-derek"
            )


@pytest.mark.parametrize(
    ("end_time", "matches"),
    [
        ("2026-07-15T01:27:24+08:00", True),
        ("2026-07-15T01:27:25+08:00", False),
    ],
)
def test_calendar_meeting_end_delta_four_hour_boundary(end_time, matches):
    event = calendar_event(
        start_time="2026-07-14T19:49:20+08:00",
        end_time=end_time,
    )
    if matches:
        assert build_calendar_meeting_evidence(
            live_minutes_info(), [event], "u-derek"
        ).event_id == "event-1"
    else:
        with pytest.raises(MeetingSourceIncomplete, match="exactly one"):
            build_calendar_meeting_evidence(
                live_minutes_info(), [event], "u-derek"
            )


def test_build_calendar_evidence_requires_self_attendee():
    event = calendar_event(
        attendee_details=[
            DwsCalendarAttendee(display_name="Derek", user_id="u-derek")
        ]
    )
    with pytest.raises(MeetingSourceIncomplete, match="self attendee"):
        build_calendar_meeting_evidence(live_minutes_info(), [event], "u-derek")


def test_raw_calendar_parse_to_unique_match_to_source():
    events = DwsClient.parse_calendar_events(
        {
            "result": {
                "events": [
                    {
                        "id": "event-1",
                        "title": "  上线评审  ",
                        "status": "confirmed",
                        "startTime": "2026-07-14T19:48:00+08:00",
                        "endTime": "2026-07-14T21:28:00+08:00",
                        "attendees": [
                            {"displayName": "Derek", "self": True},
                            {"displayName": "A", "responseStatus": "accepted"},
                        ],
                    }
                ]
            }
        }
    )
    evidence = build_calendar_meeting_evidence(
        live_minutes_info(), events, "u-derek"
    )

    source = read_meeting_source(
        FakeDws(), "minutes-1", calendar_evidence=evidence
    )

    assert source.participants[0].user_id == "u-derek"
    assert source.participants[1].user_id == ""


def test_live_info_rejects_conflicting_participant_aliases():
    info = normalized_info()
    info["result"]["participants"] = [
        {"name": "Derek", "user_id": "u-derek"},
        {"name": "B", "user_id": "u-b"},
    ]

    with pytest.raises(MeetingSourceIncomplete, match="conflicting participants"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


@pytest.mark.parametrize(
    ("alias", "conflicting_value", "message"),
    [
        ("name", "另一个标题", "conflicting meeting title"),
        ("meeting_id", "minutes-2", "conflicting meeting id"),
        ("ended_at", "2026-07-14T03:00:00+08:00", "conflicting meeting end time"),
    ],
)
def test_live_info_rejects_conflicting_critical_aliases(
    alias,
    conflicting_value,
    message,
):
    info = normalized_info()
    info["result"][alias] = conflicting_value

    with pytest.raises(MeetingSourceIncomplete, match=message):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_same_normalized_alias_values_are_allowed():
    info = normalized_info()
    info["result"].update(
        status="ended",
        participants=[
            {
                "name": "Derek",
                "user_id": "u-derek",
                "open_dingtalk_id": "open-derek",
            },
            {
                "name": "A",
                "user_id": "u-a",
                "open_dingtalk_id": "open-a",
            },
        ],
        ended_at=1784035644000,
    )

    source = normalize_meeting_source(
        info,
        [],
        current_user_id="u-derek",
        attendee_evidence="transcript",
        attendee_roster_complete=False,
    )

    assert source.status == "ended"
    assert [participant.user_id for participant in source.participants] == [
        "u-derek",
        "u-a",
    ]


def test_normalization_requires_explicit_attendee_provenance():
    with pytest.raises(TypeError, match="attendee_evidence"):
        normalize_meeting_source(
            normalized_info(),
            [],
            current_user_id="u-derek",
        )


def test_normalization_requires_explicit_end_time():
    info = normalized_info()
    del info["result"]["endTime"]

    with pytest.raises(MeetingSourceIncomplete, match="end time"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_requires_explicit_start_time():
    info = normalized_info()
    del info["result"]["startTime"]

    with pytest.raises(MeetingSourceIncomplete, match="start time"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("startTime", "not-a-time"),
        ("endTime", "not-a-time"),
        ("startTime", "2026-07-14T01:00:00"),
        ("endTime", "2026-07-14T02:00:00"),
    ],
)
def test_normalization_rejects_invalid_or_naive_times(field, value):
    info = normalized_info()
    info["result"][field] = value

    with pytest.raises(MeetingSourceIncomplete, match="time"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_accepts_missing_status_with_complete_transcript():
    source = normalize_meeting_source(
        normalized_info(),
        [{"speakerName": "A", "text": "完成"}],
        current_user_id="u-derek",
        attendee_evidence="transcript",
        attendee_roster_complete=False,
    )

    assert source.status == "ended"


def test_normalization_rejects_transcript_page_with_more_results():
    with pytest.raises(MeetingSourceIncomplete, match="complete transcript"):
        normalize_meeting_source(
            normalized_info(),
            {
                "result": {
                    "hasNext": True,
                    "nextToken": "page-2",
                    "paragraphList": [{"speakerName": "A", "text": "未完成"}],
                }
            },
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_accepts_explicit_ended_status():
    source = normalize_meeting_source(
        normalized_info(status="ENDED"),
        [],
        current_user_id="u-derek",
        attendee_evidence="transcript",
        attendee_roster_complete=False,
    )

    assert source.status == "ended"


def test_normalization_rejects_explicit_running_status():
    info = normalized_info(status="running")
    with pytest.raises(MeetingSourceIncomplete, match="explicitly ended"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_requires_participant_data():
    info = normalized_info()
    info["result"]["participantList"] = []

    with pytest.raises(MeetingSourceIncomplete, match="participant data"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-derek",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_requires_current_user_to_be_a_participant():
    info = normalized_info()

    with pytest.raises(MeetingSourceIncomplete, match="current user.*participant"):
        normalize_meeting_source(
            info,
            [],
            current_user_id="u-someone-else",
            attendee_evidence="transcript",
            attendee_roster_complete=False,
        )


def test_normalization_allows_non_current_participant_without_stable_user_id():
    info = normalized_info()
    del info["result"]["participantList"][1]["userId"]

    source = normalize_meeting_source(
        info,
        [],
        current_user_id="u-derek",
        attendee_evidence="transcript",
        attendee_roster_complete=False,
    )

    assert source.participants[1].user_id == ""


def test_read_meeting_source_converts_pagination_integrity_error_to_typed_error():
    dws = FakeDws(
        transcript_error=DwsError(
            "minutes transcription pagination repeated next token"
        )
    )

    with pytest.raises(MeetingSourceIncomplete, match="complete transcript"):
        read_meeting_source(
            dws,
            "minutes-1",
            calendar_evidence=calendar_evidence(),
        )


def test_read_meeting_source_joins_a_later_recording_of_the_same_meeting():
    """A recorder stopped and restarted leaves parts; the summary covers the meeting.

    Derek 2026-09-18: the second pass re-summarises the whole meeting rather than
    appending a delta, so every part's transcript has to reach the agent.
    """
    dws = FakeDws()
    single = read_meeting_source(
        dws, "minutes-1", calendar_evidence=calendar_evidence()
    )

    joined = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=calendar_evidence(),
        extra_segment_ids=["minutes-2"],
        resummary=True,
    )

    assert single.segment_ids == ["minutes-1"]
    assert single.resummary is False
    assert joined.segment_ids == ["minutes-1", "minutes-2"]
    assert joined.resummary is True
    assert "第 2 段录制" in joined.summary
    assert len(joined.transcript) == 2 * len(single.transcript)
    assert ("transcript", "minutes-2") in dws.calls


def test_read_meeting_source_ignores_a_segment_that_repeats_the_first_recording():
    dws = FakeDws()

    source = read_meeting_source(
        dws,
        "minutes-1",
        calendar_evidence=calendar_evidence(),
        extra_segment_ids=["minutes-1"],
    )

    assert source.segment_ids == ["minutes-1"]



def test_duration_only_detail_has_same_end_at_discovery_and_readback():
    detail = live_minutes_info()
    data = detail["result"]
    data.pop("endTime")
    data["duration"] = 1998027
    metadata = normalize_minutes_discovery_metadata(discovery_list_item(), detail)
    assert metadata.ended_at == "2026-07-14T12:22:38.027000+00:00"

    class DurationDws(FakeDws):
        def get_minutes_info(self, meeting_id):
            return detail

    dws = DurationDws()
    participant = meeting_alignment_source.MeetingParticipant
    evidence = build_transcript_roster_evidence(
        detail, dws.get_all_minutes_transcription("minutes-1"),
        current_user=participant(name="Derek", user_id="u-derek"),
        speakers=[participant(name="A", user_id="union-a"), participant(name="B", user_id="u-b")],
    )
    source = read_meeting_source(dws, "minutes-1", calendar_evidence=evidence)
    assert source.ended_at == metadata.ended_at
    data["endTime"] = 1784035644000
    with pytest.raises(MeetingSourceIncomplete, match="stale or mismatched"):
        read_meeting_source(dws, "minutes-1", calendar_evidence=evidence)
