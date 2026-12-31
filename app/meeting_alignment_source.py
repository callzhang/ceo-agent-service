import math
from datetime import datetime, timedelta, timezone
from collections.abc import Sequence
from typing import Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.dws_client import (
    DwsCalendarAttendee,
    DwsCalendarEvent,
    DwsClient,
    DwsError,
    DwsUserProfile,
)
from app.meeting_alignment_models import (
    MeetingParticipant,
    MeetingSource,
    TranscriptLine,
)


class MeetingSourceIncomplete(RuntimeError):
    """The Minutes record cannot yet prove a complete, eligible meeting source."""


CALENDAR_BOUNDARY_DRIFT_SECONDS = 4 * 60 * 60


class CalendarMeetingEvidence(BaseModel):
    model_config = ConfigDict(extra="forbid")

    source: Literal["calendar", "transcript"] = "calendar"
    event_id: str
    title: str
    started_at: str
    ended_at: str
    participants: list[MeetingParticipant]
    creator: MeetingParticipant | None = None


class MinutesDiscoveryMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meeting_id: str
    title: str
    status: str
    started_at: str
    ended_at: str


class MeetingAsrSegment(BaseModel):
    model_config = ConfigDict(extra="forbid")

    start_seconds: float = Field(ge=0)
    end_seconds: float = Field(gt=0)
    text: str = Field(min_length=1)

    @model_validator(mode="after")
    def validate_bounds(self):
        if self.end_seconds <= self.start_seconds:
            raise ValueError("ASR segment end must follow its start")
        return self


class MeetingAsrTranscript(BaseModel):
    model_config = ConfigDict(extra="forbid")

    provider: str = Field(min_length=1)
    model: str = Field(min_length=1)
    audio_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    audio_duration_seconds: float = Field(gt=0)
    completed_chunks: int = Field(gt=0)
    total_chunks: int = Field(gt=0)
    segments: list[MeetingAsrSegment] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_complete_transcription(self):
        if self.completed_chunks != self.total_chunks:
            raise ValueError("ASR transcript has incomplete chunks")
        previous_start = -1.0
        for segment in self.segments:
            if segment.end_seconds > self.audio_duration_seconds:
                raise ValueError("ASR segment exceeds audio duration")
            if segment.start_seconds < previous_start:
                raise ValueError("ASR segments are not chronological")
            previous_start = segment.start_seconds
        return self


def asr_transcript_paragraphs(
    transcript: MeetingAsrTranscript | dict[str, Any],
    *,
    meeting_started_at: str,
) -> list[dict[str, str]]:
    evidence = MeetingAsrTranscript.model_validate(transcript)
    started_at = datetime.fromisoformat(meeting_started_at.replace("Z", "+00:00"))
    return [
        {
            "text": segment.text,
            "timestamp": (
                started_at + timedelta(seconds=segment.start_seconds)
            ).isoformat(),
        }
        for segment in evidence.segments
    ]


def minutes_meeting_id(payload: dict[str, Any]) -> str:
    return _metadata_text(
        _payload_data(payload),
        "meeting id",
        "taskUuid",
        "meetingId",
        "minutesId",
        "meeting_id",
        "uuid",
        "id",
    )


def _minutes_detail(info: dict[str, Any]) -> dict[str, Any]:
    """DingTalk may return only a start timestamp and duration in milliseconds."""
    data = _payload_data(info)
    duration = data.get("duration")
    if type(duration) is int and duration > 0:
        fields = _discovery_metadata_fields(data)
        if not fields["ended_at"] and fields["started_at"]:
            try:
                end = _parsed_time(fields["started_at"]) + timedelta(milliseconds=duration)
            except (ValueError, OverflowError) as exc:
                raise MeetingSourceIncomplete("invalid meeting duration") from exc
            return {**data, "endTimeISO": end.isoformat()}
    return data


def normalize_minutes_discovery_metadata(
    list_item: dict[str, Any],
    info: dict[str, Any],
) -> MinutesDiscoveryMetadata:
    listed = _discovery_metadata_fields(_payload_data(list_item))
    detailed = _discovery_metadata_fields(_minutes_detail(info))
    meeting_id = _same_metadata_value(
        "meeting id", listed["meeting_id"], detailed["meeting_id"]
    )
    title = _same_metadata_value(
        "meeting title",
        listed["title"],
        detailed["title"],
        signature=_normalized_title,
    )
    status = _same_metadata_value(
        "meeting status", listed["status"], detailed["status"]
    )
    # The two endpoints describe the same recording differently, so their times are
    # not a consistency signal. DingTalk removed the list endpoint's endTime on
    # 2026-09-18, leaving an ISO string on one side and a millisecond epoch derived
    # elsewhere on the other; they now drift from one second to forty-one minutes.
    # Nothing downstream needs second-level agreement: the times gate a five-minute
    # duration floor, a settle delay, a four-hour calendar window, and a title line.
    # The detail endpoint reports the processed recording, so it wins.
    started_at = detailed["started_at"] or listed["started_at"]
    ended_at = detailed["ended_at"] or listed["ended_at"]
    if not meeting_id:
        raise MeetingSourceIncomplete("meeting id is missing")
    if not title:
        raise MeetingSourceIncomplete("meeting title is missing")
    if not started_at:
        raise MeetingSourceIncomplete("meeting start time is missing")
    if not ended_at:
        raise MeetingSourceIncomplete("meeting end time is missing")
    return MinutesDiscoveryMetadata(
        meeting_id=meeting_id,
        title=title,
        status=status,
        started_at=started_at,
        ended_at=ended_at,
    )


class MeetingSourceDws(Protocol):
    def get_minutes_info(self, meeting_id: str) -> dict[str, Any]: ...

    def get_minutes_summary(self, meeting_id: str) -> dict[str, Any]: ...

    def get_all_minutes_transcription(self, meeting_id: str) -> dict[str, Any]: ...

    def get_current_user_profile(self) -> DwsUserProfile: ...

    def resolve_minutes_speaker_ids(self, union_ids: Sequence[str]) -> dict[str, str]: ...

    def get_user_profiles(self, user_ids: list[str]) -> list[DwsUserProfile]: ...


def read_meeting_source(
    dws: MeetingSourceDws,
    meeting_id: str,
    *,
    calendar_evidence: CalendarMeetingEvidence,
    creator: MeetingParticipant | None = None,
    extra_segment_ids: Sequence[str] = (),
    resummary: bool = False,
    transcription_override: list[dict[str, Any]] | None = None,
) -> MeetingSource:
    """The meeting as one source, however many recordings it was split across.

    A recorder stopped and restarted mid-meeting leaves several recordings. The
    summary has to cover the meeting, not one part of it, so the later parts'
    transcripts and summaries are appended to the first.
    """
    info = dws.get_minutes_info(meeting_id)
    summary = dws.get_minutes_summary(meeting_id)
    if transcription_override is None:
        try:
            transcription = dws.get_all_minutes_transcription(meeting_id)
        except DwsError as exc:
            raise MeetingSourceIncomplete(
                f"complete transcript is unavailable: {exc}"
            ) from exc
    else:
        if calendar_evidence.source != "calendar":
            raise MeetingSourceIncomplete(
                "ASR transcript cannot establish meeting participants"
            )
        transcription = transcription_override
    current_user = dws.get_current_user_profile()
    source = normalize_meeting_source(
        _merge_calendar_evidence(
            info,
            calendar_evidence,
            current_user,
            transcription,
            creator,
        ),
        transcription,
        current_user_id=current_user.user_id,
        summary=summary,
        meeting_id=meeting_id,
        creator=_select_meeting_creator(calendar_evidence, creator),
        attendee_evidence=calendar_evidence.source,
        attendee_roster_complete=(calendar_evidence.source == "calendar"),
    )
    assembled = _append_later_recordings(
        source,
        dws,
        extra_segment_ids=extra_segment_ids,
        resummary=resummary,
    )
    if transcription_override is not None:
        return assembled
    return _include_verified_minutes_speakers(assembled, dws)


def _include_verified_minutes_speakers(source: MeetingSource, dws: MeetingSourceDws) -> MeetingSource:
    known_user_ids = {person.user_id for person in source.participants if person.user_id}
    known_names = {person.name.strip().casefold() for person in source.participants if person.user_id}
    speaker_names = {}
    union_names = {}
    for line in source.transcript:
        name = line.speaker_name.strip()
        if not name:
            continue
        if line.speaker_user_id and line.speaker_user_id not in known_user_ids:
            speaker_names.setdefault(line.speaker_user_id, name)
        elif not line.speaker_user_id and line.speaker_union_id and name.casefold() not in known_names:
            union_names.setdefault(line.speaker_union_id, name)
    if union_names:
        for union_id, user_id in dws.resolve_minutes_speaker_ids(list(union_names)).items():
            if user_id not in known_user_ids:
                speaker_names.setdefault(user_id, union_names[union_id])
    if not speaker_names:
        return source
    profiles = dws.get_user_profiles(list(speaker_names))
    participants = list(source.participants)
    for profile in profiles:
        if profile.user_id in speaker_names and profile.user_id not in known_user_ids:
            participants.append(MeetingParticipant(
                name=speaker_names[profile.user_id], user_id=profile.user_id,
                open_dingtalk_id=(profile.open_dingtalk_id or "").strip(),
            ))
            known_user_ids.add(profile.user_id)
    return source.model_copy(update={"participants": participants})


def _append_later_recordings(
    source: MeetingSource,
    dws: MeetingSourceDws,
    *,
    extra_segment_ids: Sequence[str],
    resummary: bool,
) -> MeetingSource:
    segment_ids = [source.meeting_id]
    summary_parts = [source.summary] if source.summary else []
    transcript = list(source.transcript)
    ended_at = source.ended_at
    for index, segment_id in enumerate(extra_segment_ids, start=2):
        if segment_id == source.meeting_id:
            continue
        try:
            segment_transcript = dws.get_all_minutes_transcription(segment_id)
        except DwsError as exc:
            raise MeetingSourceIncomplete(
                f"complete transcript is unavailable for recording {segment_id}: {exc}"
            ) from exc
        segment_summary = _summary_text(dws.get_minutes_summary(segment_id))
        if segment_summary:
            summary_parts.append(f"（第 {index} 段录制）\n{segment_summary}")
        transcript.extend(_transcript_lines(segment_transcript))
        segment_end = _metadata_time(
            _payload_data(dws.get_minutes_info(segment_id)),
            "meeting end time",
            "endTimeISO",
            "ended_at",
            "endedAt",
            "endTime",
            "end_time",
        )
        if segment_end > ended_at:
            ended_at = segment_end
        segment_ids.append(segment_id)
    return source.model_copy(
        update={
            "summary": "\n\n".join(summary_parts),
            "transcript": transcript,
            "ended_at": ended_at,
            "segment_ids": segment_ids,
            "resummary": resummary,
        }
    )


def _select_meeting_creator(
    calendar_evidence: CalendarMeetingEvidence,
    minutes_creator: MeetingParticipant | None,
) -> MeetingParticipant | None:
    if calendar_evidence.source == "calendar" and calendar_evidence.creator is not None:
        return calendar_evidence.creator
    return minutes_creator or calendar_evidence.creator


def normalize_meeting_source(
    info: dict[str, Any],
    transcription: dict[str, Any] | list[dict[str, Any]],
    *,
    current_user_id: str,
    summary: dict[str, Any] | str | None = None,
    meeting_id: str = "",
    creator: MeetingParticipant | None = None,
    attendee_evidence: Literal["calendar", "transcript"],
    attendee_roster_complete: bool,
) -> MeetingSource:
    data = _payload_data(info)
    _validate_metadata_aliases(data)
    payload_meeting_id = _metadata_text(
        data,
        "meeting id",
        "taskUuid",
        "meetingId",
        "minutesId",
        "meeting_id",
        "uuid",
        "id",
    )

    normalized_meeting_id = meeting_id.strip() or payload_meeting_id
    if (
        meeting_id.strip()
        and payload_meeting_id
        and payload_meeting_id != meeting_id.strip()
    ):
        raise MeetingSourceIncomplete("conflicting meeting id")
    if not normalized_meeting_id:
        raise MeetingSourceIncomplete("meeting id is missing")

    status = _metadata_text(
        data,
        "meeting status",
        "status",
        "meetingStatus",
        "state",
        "taskStatus",
        normalizer=lambda value: str(value).strip().casefold(),
    )
    if status and status.casefold() != "ended":
        raise MeetingSourceIncomplete("meeting is not explicitly ended")

    started_at = _metadata_time(
        data,
        "meeting start time",
        "startTimeISO",
        "started_at",
        "startedAt",
        "startTime",
        "start_time",
    )
    if not started_at:
        raise MeetingSourceIncomplete("meeting start time is missing")

    ended_at = _metadata_time(
        data,
        "meeting end time",
        "endTimeISO",
        "ended_at",
        "endedAt",
        "endTime",
        "end_time",
    )
    if not ended_at:
        raise MeetingSourceIncomplete("meeting end time is missing")

    participants = _participants(data)
    if not participants:
        raise MeetingSourceIncomplete("meeting participant data is missing")

    normalized_current_user_id = current_user_id.strip()
    if not normalized_current_user_id:
        raise MeetingSourceIncomplete("current user id is missing")
    if not any(
        participant.user_id == normalized_current_user_id
        for participant in participants
    ):
        raise MeetingSourceIncomplete("current user is not a meeting participant")

    transcript = _transcript_lines(transcription)
    return MeetingSource(
        meeting_id=normalized_meeting_id,
        title=_metadata_text(data, "meeting title", "title", "name"),
        status="ended",
        started_at=started_at,
        ended_at=ended_at,
        participants=participants,
        attendee_evidence=attendee_evidence,
        attendee_roster_complete=attendee_roster_complete,
        creator=creator,
        current_user_id=normalized_current_user_id,
        summary=_summary_text(summary),
        transcript=transcript,
        source_url=_metadata_text(
            data,
            "meeting source url",
            "url",
            "shareUrl",
            "sourceUrl",
            "source_url",
        ),
    )


def minutes_creator_from_list_item(
    list_item: dict[str, Any],
) -> MeetingParticipant | None:
    """Extract the Minutes creator only from explicit stable list metadata."""
    raw_creator = _payload_data(list_item).get("flashUserInfo")
    if not isinstance(raw_creator, dict):
        return None
    name = _metadata_text(
        raw_creator,
        "meeting creator name",
        "name",
        "displayName",
        "nickName",
        "userName",
    )
    if not name:
        return None
    return MeetingParticipant(
        name=name,
        user_id=_metadata_text(
            raw_creator,
            "meeting creator user id",
            "userId",
            "user_id",
            "staffId",
            "employeeId",
            "uid",
        ),
        open_dingtalk_id=_metadata_text(
            raw_creator,
            "meeting creator open dingtalk id",
            "openDingTalkId",
            "openDingtalkId",
            "open_dingtalk_id",
        ),
    )


def _payload_data(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        return {}
    result = payload.get("result")
    data = payload.get("data")
    if isinstance(result, dict):
        nested_data = result.get("data")
        return nested_data if isinstance(nested_data, dict) else result
    return data if isinstance(data, dict) else payload


def _merge_calendar_evidence(
    info: dict[str, Any],
    evidence: CalendarMeetingEvidence,
    current_user: DwsUserProfile,
    transcription: dict[str, Any] | list[dict[str, Any]],
    creator: MeetingParticipant | None,
) -> dict[str, Any]:
    live = dict(_minutes_detail(info))
    _validate_metadata_aliases(live)
    _verify_calendar_evidence(
        live, evidence, current_user.user_id, transcription, creator=creator
    )
    participants = [participant.model_dump() for participant in evidence.participants]
    open_id = (current_user.open_dingtalk_id or "").strip()
    if open_id and not any(
        participant["open_dingtalk_id"] == open_id for participant in participants
    ):
        for participant in participants:
            if (
                participant["user_id"] == current_user.user_id
                and not participant["open_dingtalk_id"]
            ):
                participant["open_dingtalk_id"] = open_id
    live["participants"] = participants
    return {"result": live}


def build_calendar_meeting_evidence(
    info: dict[str, Any],
    events: list[DwsCalendarEvent],
    current_user_id: str,
    *,
    creator: MeetingParticipant | None = None,
) -> CalendarMeetingEvidence:
    data = _payload_data(info)
    _validate_metadata_aliases(data)
    matches = [
        event
        for event in events
        if _calendar_event_matches(data, event, creator=creator)
    ]
    if len(matches) != 1:
        raise MeetingSourceIncomplete("meeting requires exactly one calendar event")
    event = matches[0]
    self_attendees = [detail for detail in event.attendee_details if detail.is_self]
    if len(self_attendees) != 1:
        raise MeetingSourceIncomplete("calendar event requires one self attendee")
    self_attendee = self_attendees[0]
    if self_attendee.user_id and self_attendee.user_id != current_user_id:
        raise MeetingSourceIncomplete("calendar self attendee conflicts with current user")
    participants: list[MeetingParticipant] = []
    for detail in event.attendee_details:
        if not detail.display_name.strip():
            continue
        participants.append(
            MeetingParticipant(
                name=detail.display_name.strip(),
                user_id=current_user_id if detail.is_self else detail.user_id.strip(),
                open_dingtalk_id=detail.open_dingtalk_id.strip(),
            )
        )
    creator_matches = [
        participant
        for participant in participants
        if _normalized_title(participant.name) == _normalized_title(event.organizer)
    ]
    return CalendarMeetingEvidence(
        source="calendar",
        event_id=event.event_id,
        title=event.title,
        started_at=_normalized_time(event.start_time),
        ended_at=_normalized_time(event.end_time),
        participants=participants,
        creator=creator_matches[0] if len(creator_matches) == 1 else None,
    )


def build_transcript_roster_evidence(
    info: dict[str, Any],
    transcription: dict[str, Any] | list[dict[str, Any]],
    *,
    current_user: MeetingParticipant,
    speakers: list[MeetingParticipant],
    minutes_creator: MeetingParticipant | None = None,
) -> CalendarMeetingEvidence:
    """Build delivery evidence from the speaker roster of a Minutes record.

    Minutes is the authoritative source for ad-hoc recordings that do not map
    to a calendar event.  A recording available to the current user proves the
    current-user membership; the transcript supplies the remaining speakers.
    """
    data = _minutes_detail(info)
    metadata = _discovery_metadata_fields(data)
    if not metadata["meeting_id"]:
        raise MeetingSourceIncomplete("meeting id is missing")
    if not current_user.user_id.strip() or not current_user.name.strip():
        raise MeetingSourceIncomplete("current user identity is missing")
    speaker_names = transcript_speaker_names(transcription)
    if not speaker_names:
        raise MeetingSourceIncomplete("transcript has no identified speakers")
    expected = {_normalized_title(name) for name in speaker_names}
    supplied = {_normalized_title(participant.name) for participant in speakers}
    # The Minutes owner is an attendee even when they did not speak.  Every
    # non-owner speaker must still be represented, while an optional missing
    # speaker is allowed only for the current user's own transcript identity.
    omitted = expected - supplied
    if not supplied or not supplied <= expected or len(omitted) > 1:
        raise MeetingSourceIncomplete("transcript speaker roster is incomplete")
    participants = [current_user, *speakers]
    if (
        minutes_creator is not None
        and minutes_creator.name.strip()
        and minutes_creator.user_id.strip()
        and minutes_creator.user_id.strip() != current_user.user_id.strip()
        and not any(
            participant.user_id.strip() == minutes_creator.user_id.strip()
            for participant in participants
        )
    ):
        participants.append(minutes_creator)
    return CalendarMeetingEvidence(
        source="transcript",
        event_id=f"transcript:{metadata['meeting_id']}",
        title=metadata["title"],
        started_at=metadata["started_at"],
        ended_at=metadata["ended_at"],
        participants=participants,
    )


def _calendar_event_matches(
    data: dict[str, Any],
    event: DwsCalendarEvent,
    *,
    creator: MeetingParticipant | None = None,
) -> bool:
    if not event.event_id.strip() or event.status.strip().casefold() != "confirmed":
        return False
    metadata = _discovery_metadata_fields(data)
    title = metadata["title"]
    try:
        meeting_start = _parsed_time(metadata["started_at"])
        meeting_end = _parsed_time(metadata["ended_at"])
        event_start = _parsed_time(_normalized_time(event.start_time))
        event_end = _parsed_time(_normalized_time(event.end_time))
    except MeetingSourceIncomplete:
        return False
    time_matches = (
        meeting_start < event_end
        and event_start < meeting_end
        and abs(meeting_start.timestamp() - event_start.timestamp())
        <= CALENDAR_BOUNDARY_DRIFT_SECONDS
        and abs(meeting_end.timestamp() - event_end.timestamp())
        <= CALENDAR_BOUNDARY_DRIFT_SECONDS
    )
    if not time_matches:
        return False
    normalized_title = _normalized_title(title)
    if normalized_title and normalized_title == _normalized_title(event.title):
        return True
    if creator is None or not creator.name.strip():
        return False
    creator_attendees = [
        detail
        for detail in event.attendee_details
        if detail.display_name.strip()
        and _normalized_title(detail.display_name)
        == _normalized_title(creator.name)
        and not (
            creator.user_id.strip()
            and detail.user_id.strip()
            and creator.user_id.strip() != detail.user_id.strip()
        )
    ]
    return len(creator_attendees) == 1


def _verify_calendar_evidence(
    data: dict[str, Any],
    evidence: CalendarMeetingEvidence,
    current_user_id: str,
    transcription: dict[str, Any] | list[dict[str, Any]],
    *,
    creator: MeetingParticipant | None,
) -> None:
    if evidence.source == "transcript":
        current = [
            participant
            for participant in evidence.participants
            if participant.user_id == current_user_id
        ]
        counterparts = [
            participant
            for participant in evidence.participants
            if participant.user_id != current_user_id
        ]
        if len(current) != 1 or not counterparts:
            raise MeetingSourceIncomplete(
                "transcript evidence lacks a stable participant roster"
            )
        transcript_names = {
            _normalized_title(name) for name in transcript_speaker_names(transcription)
        }
        minutes_creator = None
        speakers = counterparts
        if creator is not None and creator.name.strip():
            creator_matches = [
                participant
                for participant in evidence.participants
                if (
                    participant.user_id.strip() == creator.user_id.strip()
                    if creator.user_id.strip()
                    else _normalized_title(participant.name)
                    == _normalized_title(creator.name)
                )
            ]
            creator_name = _normalized_title(creator.name)
            lines = _transcript_lines(transcription)
            creator_union_ids = {
                line.speaker_union_id.strip()
                for line in lines
                if _normalized_title(line.speaker_name) == creator_name
                and line.speaker_union_id.strip()
            }
            unique_recording_identity = (
                len(creator_union_ids) == 1
                and all(
                    _normalized_title(line.speaker_name) == creator_name
                    for line in lines
                    if line.speaker_union_id.strip() in creator_union_ids
                )
            )
            if (
                len(creator_matches) != 1
                or not (creator_matches[0].user_id.strip() or unique_recording_identity)
                or _normalized_title(creator_matches[0].name)
                != _normalized_title(creator.name)
            ):
                raise MeetingSourceIncomplete(
                    "transcript evidence does not match the stable Minutes creator"
                )
            minutes_creator = creator_matches[0]
            if _normalized_title(minutes_creator.name) not in transcript_names:
                speakers = [
                    participant
                    for participant in counterparts
                    if participant.user_id.strip() != minutes_creator.user_id.strip()
                ]
        rebuilt = build_transcript_roster_evidence(
            data,
            transcription,
            current_user=current[0],
            speakers=speakers,
            minutes_creator=minutes_creator,
        )
        if rebuilt != evidence:
            raise MeetingSourceIncomplete("transcript evidence is stale or mismatched")
        return
    event = DwsCalendarEvent(
        event_id=evidence.event_id,
        title=evidence.title,
        start_time=evidence.started_at,
        end_time=evidence.ended_at,
        status="confirmed",
        attendee_details=[
            DwsCalendarAttendee(
                display_name=participant.name,
                is_self=participant.user_id == current_user_id,
                user_id=participant.user_id,
                open_dingtalk_id=participant.open_dingtalk_id,
            )
            for participant in evidence.participants
        ],
    )
    if not _calendar_event_matches(data, event, creator=creator):
        raise MeetingSourceIncomplete("calendar evidence is stale or mismatched")
    if sum(p.user_id == current_user_id for p in evidence.participants) != 1:
        raise MeetingSourceIncomplete("calendar evidence lacks stable current user")
    if evidence.creator is not None:
        creator_matches = [
            participant
            for participant in evidence.participants
            if participant == evidence.creator
        ]
        if len(creator_matches) != 1:
            raise MeetingSourceIncomplete(
                "calendar creator evidence is stale or ambiguous"
            )


def transcript_speaker_names(
    transcription: dict[str, Any] | list[dict[str, Any]],
) -> list[str]:
    return list(transcript_speaker_ids(transcription))


def transcript_speaker_ids(
    transcription: dict[str, Any] | list[dict[str, Any]],
) -> dict[str, set[str]]:
    """Group explicit staff IDs by the transcript's displayed speaker names."""
    names: dict[str, str] = {}
    ids: dict[str, set[str]] = {}
    for line in _transcript_lines(transcription):
        name = line.speaker_name.strip()
        key = _normalized_title(name)
        if key:
            display_name = names.setdefault(key, name)
            user_ids = ids.setdefault(display_name, set())
            if user_id := line.speaker_user_id.strip():
                user_ids.add(user_id)
    return ids


def _normalized_title(value: str) -> str:
    return " ".join(value.split()).casefold()


def _parsed_time(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _value(payload: dict[str, Any], *aliases: str) -> Any:
    for alias in aliases:
        value = payload.get(alias)
        if value is not None:
            return value
    return None


def _explicit_value(payload: dict[str, Any], *aliases: str) -> Any:
    for alias in aliases:
        value = payload.get(alias)
        if value is None or value == "" or value == []:
            continue
        return value
    return None


def _metadata_text(
    payload: dict[str, Any],
    label: str,
    *aliases: str,
    normalizer=lambda value: str(value).strip(),
) -> str:
    values = [
        normalizer(payload[alias])
        for alias in aliases
        if _is_explicit(payload.get(alias))
    ]
    if not values:
        return ""
    if any(value != values[0] for value in values[1:]):
        raise MeetingSourceIncomplete(f"conflicting {label}")
    return values[0]


def _metadata_time(
    payload: dict[str, Any],
    label: str,
    *aliases: str,
) -> str:
    values = [
        _normalized_time(payload[alias])
        for alias in aliases
        if _is_explicit(payload.get(alias))
    ]
    if not values:
        return ""
    signatures = [_time_signature(value) for value in values]
    if any(signature != signatures[0] for signature in signatures[1:]):
        raise MeetingSourceIncomplete(f"conflicting {label}")
    return values[0]


def _discovery_metadata_fields(payload: dict[str, Any]) -> dict[str, str]:
    return {
        "meeting_id": _metadata_text(
            payload,
            "meeting id",
            "taskUuid",
            "meetingId",
            "minutesId",
            "meeting_id",
            "uuid",
            "id",
        ),
        "title": _metadata_text(payload, "meeting title", "title", "name"),
        "status": _metadata_text(
            payload,
            "meeting status",
            "status",
            "meetingStatus",
            "state",
            "taskStatus",
            normalizer=lambda value: str(value).strip().casefold(),
        ),
        "started_at": _metadata_time(
            payload,
            "meeting start time",
            "startTimeISO",
            "started_at",
            "startedAt",
            "startTime",
            "start_time",
        ),
        "ended_at": _metadata_time(
            payload,
            "meeting end time",
            "endTimeISO",
            "ended_at",
            "endedAt",
            "endTime",
            "end_time",
        ),
    }


def _same_metadata_value(
    label: str,
    listed: str,
    detailed: str,
    *,
    signature=lambda value: value,
) -> str:
    if listed and detailed and signature(listed) != signature(detailed):
        raise MeetingSourceIncomplete(f"conflicting {label} between list and info")
    return detailed or listed


def _is_explicit(value: Any) -> bool:
    return value is not None and value != "" and value != []


def _validate_metadata_aliases(data: dict[str, Any]) -> None:
    if not data:
        return
    _discovery_metadata_fields(data)
    _metadata_text(
        data,
        "meeting source url",
        "url",
        "shareUrl",
        "sourceUrl",
        "source_url",
    )
    _participants(data)


def _text(payload: dict[str, Any], *aliases: str) -> str:
    value = _value(payload, *aliases)
    return str(value).strip() if value is not None else ""


def _normalized_time(value: Any) -> str:
    if value is None or isinstance(value, bool):
        raise MeetingSourceIncomplete("invalid meeting time")
    if isinstance(value, (int, float)):
        try:
            seconds = float(value)
        except (OverflowError, TypeError, ValueError) as exc:
            raise MeetingSourceIncomplete("invalid meeting time") from exc
        if not math.isfinite(seconds):
            raise MeetingSourceIncomplete("invalid meeting time")
        if abs(seconds) >= 100_000_000_000:
            seconds /= 1000
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError) as exc:
            raise MeetingSourceIncomplete("invalid meeting time") from exc
    if not isinstance(value, str):
        raise MeetingSourceIncomplete("invalid meeting time")
    text = value.strip()
    if not text:
        raise MeetingSourceIncomplete("invalid meeting time")
    try:
        numeric = float(text)
    except ValueError:
        try:
            parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
        except ValueError as exc:
            raise MeetingSourceIncomplete("invalid meeting time") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise MeetingSourceIncomplete("invalid meeting time")
        return parsed.isoformat()
    return _normalized_time(numeric)


def _time_signature(value: str) -> str | float:
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return value
    if parsed.tzinfo is None:
        return value
    try:
        return parsed.timestamp()
    except (OverflowError, OSError, ValueError) as exc:
        raise MeetingSourceIncomplete("invalid meeting time") from exc


def _participants(data: dict[str, Any]) -> list[MeetingParticipant]:
    aliases = (
        "participants",
        "participantList",
        "attendees",
        "attendeeList",
        "members",
        "memberList",
    )
    normalized_lists = [
        _parse_participants(data[alias])
        for alias in aliases
        if _is_explicit(data.get(alias))
    ]
    if not normalized_lists:
        return []
    signatures = [
        sorted(
            (
                participant.name,
                participant.user_id,
                participant.open_dingtalk_id,
            )
            for participant in participants
        )
        for participants in normalized_lists
    ]
    if any(signature != signatures[0] for signature in signatures[1:]):
        raise MeetingSourceIncomplete("conflicting participants")
    return normalized_lists[0]


def _parse_participants(raw_participants: Any) -> list[MeetingParticipant]:
    if not isinstance(raw_participants, list) or not raw_participants:
        return []
    participants: list[MeetingParticipant] = []
    for raw in raw_participants:
        if not isinstance(raw, dict):
            raise MeetingSourceIncomplete("meeting participant data is incomplete")
        name = _metadata_text(
            raw,
            "participant name",
            "name",
            "displayName",
            "nickName",
            "userName",
        )
        user_id = _metadata_text(
            raw,
            "participant user id",
            "userId",
            "user_id",
            "staffId",
            "employeeId",
            "uid",
        )
        if not name:
            raise MeetingSourceIncomplete("meeting participant data is incomplete")
        participants.append(
            MeetingParticipant(
                name=name,
                user_id=user_id,
                open_dingtalk_id=_metadata_text(
                    raw,
                    "participant open dingtalk id",
                    "openDingTalkId",
                    "openDingtalkId",
                    "open_dingtalk_id",
                ),
            )
        )
    return participants


def _summary_text(summary: dict[str, Any] | str | None) -> str:
    if isinstance(summary, str):
        return summary.strip()
    data = _payload_data(summary)
    return _text(data, "fullSummary", "summary", "markdown", "content", "text")


def _transcript_lines(
    transcription: dict[str, Any] | list[dict[str, Any]],
) -> list[TranscriptLine]:
    if isinstance(transcription, list):
        paragraphs = transcription
    elif isinstance(transcription, dict):
        try:
            has_next = DwsClient.parse_minutes_transcription_has_next(transcription)
            next_token = DwsClient.parse_minutes_next_token(transcription)
        except DwsError as exc:
            raise MeetingSourceIncomplete(
                f"complete transcript is unavailable: {exc}"
            ) from exc
        if has_next is True or next_token:
            raise MeetingSourceIncomplete("complete transcript is unavailable")
        paragraphs = DwsClient.parse_minutes_transcription_paragraphs(transcription)
        if not any(
            isinstance(candidate, list)
            for candidate in (
                transcription.get("paragraphs"),
                transcription.get("paragraphList"),
                _payload_data(transcription).get("paragraphs"),
                _payload_data(transcription).get("paragraphList"),
            )
        ):
            raise MeetingSourceIncomplete("complete transcript is unavailable")
    else:
        raise MeetingSourceIncomplete("complete transcript is unavailable")

    lines: list[TranscriptLine] = []
    for paragraph in paragraphs:
        if not isinstance(paragraph, dict):
            raise MeetingSourceIncomplete("complete transcript contains invalid data")
        text = _text(paragraph, "text", "paragraph", "sentence", "content")
        if not text:
            continue
        speaker_display = paragraph.get("speakerDisplay")
        display = speaker_display if isinstance(speaker_display, dict) else {}
        lines.append(
            TranscriptLine(
                speaker_name=(
                    _text(paragraph, "speakerName", "nickName", "speaker", "name")
                    or _text(display, "nickName", "displayName", "name")
                ),
                speaker_user_id=_text(
                    paragraph,
                    "speakerUserId",
                    "userId",
                    "speaker_user_id",
                ),
                speaker_union_id=_text(paragraph, "unionId", "speaker_union_id"),
                timestamp=_text(
                    paragraph,
                    "timestamp",
                    "startTimeISO",
                    "startTime",
                    "beginTime",
                ),
                text=text,
            )
        )
    return lines
