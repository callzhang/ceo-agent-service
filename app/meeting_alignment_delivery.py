import subprocess
from collections.abc import Sequence
from datetime import datetime
from hashlib import sha256
from typing import Any, Literal, Protocol
from zoneinfo import ZoneInfo

from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.dingtalk_models import DingTalkConversation, DingTalkMessage
from app.dws_client import DwsError, DwsUserProfile
from app.feedback_spike import extract_feedback_link_context, prepare_outgoing_reply_text
from app.outbound_postfix import PreparedOutboundMessage
from app.meeting_alignment_models import (
    MEETING_MENTION_TOKEN,
    DeliveryTarget,
    MeetingAlignmentDecision,
    MeetingParticipant,
    MeetingSource,
    OrdinaryMeetingFollowUp,
    SensitivePrivateMessage,
    meeting_assignment_text,
    meeting_business_direct_recipient,
    meeting_ordinary_followup_recipient,
    meeting_source_direct_recipient,
)
from app.service_message_sender import MeetingSendAwaitingProof, ServiceMessageSender


class MeetingDeliveryError(RuntimeError):
    """The delivery target contradicts the authoritative meeting source."""


class MeetingPreDispatchTargetError(MeetingDeliveryError):
    """A recipient was rejected before this call prepared or dispatched any delivery."""


class MeetingDirectDeliveryResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    target_id: str
    target_title: str
    send_result: dict[str, Any]
    message_text: str


class MeetingDeliveryResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status: Literal["sent"] = "sent"
    target_kind: Literal["group", "direct"]
    target_id: str
    target_title: str
    resolved_mentions: list["ResolvedMention"]
    unresolved_mention_names: list[str]
    send_result: dict[str, Any]
    message_text: str = ""
    ordinary_follow_up_deliveries: list[MeetingDirectDeliveryResult] = Field(default_factory=list)
    sensitive_private_deliveries: list[MeetingDirectDeliveryResult] = Field(default_factory=list)
    sensitive_private_merged: bool = False


    @model_validator(mode="before")
    @classmethod
    def read_legacy_private_delivery(cls, value: Any) -> Any:
        if isinstance(value, dict) and "sensitive_private_delivery" in value:
            if "sensitive_private_deliveries" in value:
                raise ValueError("conflicting sensitive private delivery fields")
            payload = dict(value)
            receipt = payload.pop("sensitive_private_delivery")
            payload["sensitive_private_deliveries"] = [] if receipt is None else [receipt]
            return payload
        return value


class MeetingDeliveryRetry(RuntimeError):
    def __init__(
        self, message: str, *, result: MeetingDeliveryResult | None = None
    ) -> None:
        super().__init__(message)
        self.result = result


class ResolvedMention(BaseModel):
    model_config = ConfigDict(extra="forbid")

    mention_name: str
    display_name: str
    user_id: str
    open_dingtalk_id: str


def meeting_delivery_conversation_id(result: MeetingDeliveryResult) -> str:
    if result.target_kind == "group":
        return result.target_id.strip()
    return _find_nested_string(result.send_result, "openConversationId")


def meeting_followup_message(
    decision: MeetingAlignmentDecision,
    source: MeetingSource,
    *,
    final_message: str | None = None,
) -> str:
    content = final_message if final_message is not None else decision.final_message
    # A horizontal rule separates the title/time header from the body. The blank
    # line before "---" is required: without it Markdown reads the rule as a
    # setext underline and turns the time line into a heading.
    return f"{_meeting_followup_header(source, title=decision.message_title)}\n\n---\n\n{content.strip()}"


class MeetingDeliveryDws(Protocol):
    def get_conversation_info(self, conversation_id: str) -> dict[str, Any]: ...

    def get_user_profile(self, user_id: str) -> DwsUserProfile: ...

    def search_user_profiles(self, query: str) -> list[DwsUserProfile]: ...

    def list_group_member_open_dingtalk_ids(self, conversation_id: str) -> set[str]: ...

    def read_recent_messages(
        self, conversation: DingTalkConversation, limit: int = 50
    ) -> list[DingTalkMessage]: ...

    def send_message(
        self, conversation_id: str | None, text: str, **kwargs: Any
    ) -> dict[str, Any]: ...

    def verify_message_send_result(
        self, send_result: dict[str, Any]
    ) -> dict[str, Any]: ...

    def is_hr_user(self, user_id: str) -> bool: ...


def resolve_meeting_creator_identity(
    source: MeetingSource,
    dws: MeetingDeliveryDws,
) -> MeetingSource:
    """Resolve a calendar organizer only from stable identities in the source."""
    organizer = source.creator
    if organizer is None or source.attendee_evidence != "calendar":
        return source
    if organizer.user_id.strip() or not organizer.open_dingtalk_id.strip():
        return source
    matches = [
        participant for participant in source.participants
        if participant.open_dingtalk_id.strip() == organizer.open_dingtalk_id.strip()
    ]
    if len(matches) != 1 or not matches[0].user_id.strip():
        return source
    return source.model_copy(
        update={
            "creator": organizer.model_copy(
                update={"user_id": matches[0].user_id.strip()}
            ),
        }
    )


def deliver_meeting_alignment(
    decision: MeetingAlignmentDecision,
    source: MeetingSource,
    dws: MeetingDeliveryDws,
    *,
    message_sender: ServiceMessageSender,
    delivery_key: str,
) -> MeetingDeliveryResult:
    if decision.action != "send":
        raise MeetingDeliveryError("meeting delivery requires a send decision")
    participant_count = len(source.participants)
    if participant_count < 2:
        raise MeetingDeliveryError("meeting delivery requires at least two participants")

    target = decision.target
    recent_messages: list[DingTalkMessage] = []
    direct_user_id = ""
    direct_open_dingtalk_id = ""
    target_title = source.title
    business_recipient = None
    private_messages = decision.sensitive_private_messages
    ordinary_followups = decision.ordinary_follow_up_messages
    if target is None and not private_messages:
        raise MeetingDeliveryError("meeting delivery requires an explicit target")
    recipient_ids = {message.target.direct_user_id.strip() for message in private_messages}
    if len(recipient_ids) != len(private_messages):
        raise MeetingDeliveryError("sensitive private messages must have distinct recipients")
    try:
        private_recipients = {
            item.target.direct_user_id: meeting_source_direct_recipient(
                source, item.target, participant_only=True
            )
            for item in private_messages
        }
    except ValueError as exc:
        raise MeetingPreDispatchTargetError(f"sensitive_private_messages: {exc}") from exc
    for index, todo in enumerate(decision.follow_up_todos):
        if todo.executor_open_dingtalk_id:
            try:
                excerpt = meeting_assignment_text(source, todo.assignment_paragraphs)
            except ValueError as exc:
                raise MeetingPreDispatchTargetError(f"follow_up_todos[{index}]: {exc}") from exc
            if excerpt != todo.source_excerpt:
                raise MeetingPreDispatchTargetError(f"follow_up_todos[{index}]: original assignment changed")
    ordinary_recipients = {}
    for index, item in enumerate(ordinary_followups):
        try:
            ordinary_recipients[item.target.direct_user_id] = (
                meeting_ordinary_followup_recipient(source, item, target, dws)
            )
        except ValueError as exc:
            raise MeetingPreDispatchTargetError(
                f"ordinary_follow_up_messages[{index}].target: {exc}"
            ) from exc
    for private_message in private_messages:
        if not private_message.recipient_evidence or any(
            not evidence.strip() for evidence in private_message.recipient_evidence
        ):
            raise MeetingDeliveryError("sensitive private target requires recipient evidence")
    if decision.audience_scope == "business" and target is not None:
        if target.kind not in {"group", "direct"}:
            raise MeetingDeliveryError(
                "business delivery requires an explicit verified audience"
            )
        if target.kind == "direct" and not decision.audit_summary.strip():
            raise MeetingDeliveryError(
                "business direct target requires a recipient rationale"
            )
        if target.kind == "direct":
            try:
                business_recipient = meeting_business_direct_recipient(
                    source, target, participant_only=True, directory=dws,
                )
            except ValueError as exc:
                raise MeetingDeliveryError(str(exc)) from exc
    elif decision.audience_scope != "business":
        if target.kind != "direct":
            raise MeetingDeliveryError("personal delivery requires a direct target")
        if (
            source.attendee_evidence != "calendar"
            or not source.attendee_roster_complete
            or participant_count != 2
        ):
            raise MeetingDeliveryError(
                "personal direct delivery requires a complete calendar-backed "
                "two-person roster"
            )

    if not delivery_key.strip():
        raise ValueError("meeting delivery key is required")
    base_delivery_key = delivery_key
    if target is None:
        prepared_private = _prepare_direct_deliveries(
            [(message, _private_delivery_key(decision, message, legacy_key=delivery_key, base_key=base_delivery_key))
             for message in private_messages],
            private_recipients, decision, source, message_sender=message_sender,
        )
        private_deliveries = _deliver_direct_messages(prepared_private, decision, message_sender, kind="sensitive")
        first = private_deliveries[0]
        return MeetingDeliveryResult(
            target_kind="direct", target_id=first.target_id,
            target_title=first.target_title, resolved_mentions=[],
            unresolved_mention_names=[], send_result=first.send_result,
            message_text=first.message_text, sensitive_private_deliveries=private_deliveries,
        )
    if target.kind == "group":
        if all(item.conversation_id != target.conversation_id for item in target.candidates):
            raise MeetingDeliveryError("group delivery must match the selected candidate ID")
        info = dws.get_conversation_info(target.conversation_id)
        group_state = _group_delivery_state(info, target.conversation_id)
        if group_state != "sendable":
            raise MeetingDeliveryError(
                "planned group is unavailable; audience must be reviewed, not redirected"
            )
        else:
            conversation = DingTalkConversation(
                open_conversation_id=target.conversation_id,
                title=str(info.get("title") or target.title),
                single_chat=False,
                unread_point=0,
            )
            recent_messages = dws.read_recent_messages(conversation, limit=50)
            target_kind = "group"
            target_id = target.conversation_id
            target_title = conversation.title
    else:
        counterpart = business_recipient or _direct_target_participant(source, target)
        direct_open_dingtalk_id = counterpart.open_dingtalk_id.strip()
        if counterpart.user_id:
            if target.direct_user_id != counterpart.user_id:
                raise MeetingDeliveryError(
                    "direct target must use the participant user id"
                )
            direct_user_id = counterpart.user_id
        else:
            if target.direct_user_id:
                raise MeetingDeliveryError(
                    "unresolved 1:1 target cannot supply a guessed user id"
                )
            if counterpart.open_dingtalk_id.strip():
                direct_open_dingtalk_id = counterpart.open_dingtalk_id.strip()
            else:
                profile = _resolve_profile(counterpart.name, counterpart, dws, [])
                if profile is None or not profile.user_id.strip():
                    raise MeetingDeliveryRetry("1:1 target identity is unresolved")
                direct_user_id = profile.user_id.strip()
                direct_open_dingtalk_id = (profile.open_dingtalk_id or "").strip()
        target_kind = "direct"
        target_id = direct_user_id or direct_open_dingtalk_id
        target_title = counterpart.name

    if target_kind == "direct":
        principal_id = source.current_user_id.strip()
        principal_open_ids = {
            participant.open_dingtalk_id.strip()
            for participant in source.participants
            if participant.user_id.strip() == principal_id
            and participant.open_dingtalk_id.strip()
        }
        if (
            not principal_id
            or direct_user_id == principal_id
            or direct_open_dingtalk_id in principal_open_ids
        ):
            raise MeetingPreDispatchTargetError(
                "target: private target must not be the principal or a verified alias"
            )

    if MEETING_MENTION_TOKEN.search(decision.final_message):
        targets = {person.user_id: person for person in decision.mention_targets}
        resolved_mentions = []
        for user_id in dict.fromkeys(MEETING_MENTION_TOKEN.findall(decision.final_message)):
            person = targets.get(user_id)
            if person is None or not person.open_dingtalk_id:
                raise MeetingPreDispatchTargetError(f"Approved meeting mention has no bound account: {user_id}")
            resolved_mentions.append(ResolvedMention(
                mention_name=person.name, display_name=person.name, user_id=person.user_id,
                open_dingtalk_id=person.open_dingtalk_id,
            ))
        final_message = MEETING_MENTION_TOKEN.sub(
            lambda match: (f"<@{targets[match[1]].open_dingtalk_id}>" if target_kind == "group"
                           else targets[match[1]].name),
            decision.final_message,
        )
        mention_ids = list(dict.fromkeys(mention.open_dingtalk_id for mention in resolved_mentions))
        mention_display_names = []
        unresolved_names = []
    else:
        resolved_mentions, unresolved_names = _resolve_mentions(
            decision.mention_names,
            source,
            dws,
            recent_messages,
            [MeetingParticipant(name=todo.executor_name, user_id=todo.executor_user_id,
                                open_dingtalk_id=todo.executor_open_dingtalk_id)
             for todo in decision.follow_up_todos if todo.executor_open_dingtalk_id],
        )
        final_message = _normalize_leading_mention_roster(decision.final_message, resolved_mentions)
        mention_ids = [mention.open_dingtalk_id for mention in resolved_mentions]
        mention_display_names = [
            _embedded_mention_name(final_message, mention) or mention.display_name for mention in resolved_mentions
        ]
    merged_private = next(
        (
            message for message in private_messages
            if target_kind == "direct" and direct_user_id == message.target.direct_user_id.strip()
        ),
        None,
    )
    message_text = meeting_followup_message(
        decision,
        source,
        final_message=_primary_message_content(
            final_message,
            merged_private,
            same_private_audience=merged_private is not None,
        ),
    )
    prepared_target_kind = (
        "group" if target_kind == "group"
        else "user" if direct_user_id else "open_user"
    )
    try:
        delivery_key = message_sender.store.resolve_meeting_alignment_delivery_key(
            delivery_key,
            target_kind=prepared_target_kind,
            target_id=target_id,
        )
        prepared = message_sender.prepare_meeting_alignment(
            delivery_key=delivery_key, body=message_text, original_text=source.summary,
            target_kind=prepared_target_kind,
            target_id=target_id,
        )
    except ValueError as exc:
        raise MeetingDeliveryError(str(exc)) from exc
    if not _prepared_content_matches(prepared, message_text):
        # A confirmed same-target action is an immutable delivery fact, not a
        # request to send revised prose under its old idempotency key.
        receipt = message_sender.store.get_outbound_postfix_receipt("dingtalk", delivery_key)
        if (not private_messages and not ordinary_followups and receipt is not None
                and message_sender.store.get_outbound_postfix("dingtalk", f"{delivery_key}:sensitive") is None
                and dws.verify_message_send_result(receipt).get("state") == "sent"):
            return MeetingDeliveryResult(
                target_kind=target_kind, target_id=target_id, target_title=target_title,
                resolved_mentions=[], unresolved_mention_names=[], send_result=receipt,
                message_text=prepared.final_body,
            )
        # Old split deliveries retain their immutable primary body and action key.
        ordinary_body = meeting_followup_message(
            decision, source, final_message=final_message
        )
        if merged_private is None or not _prepared_content_matches(prepared, ordinary_body):
            raise MeetingDeliveryError("prepared meeting body does not match the original split or merged content")
        merged_private = None
    if merged_private is not None:
        split_key = _private_delivery_key(
            decision, merged_private, legacy_key=delivery_key, base_key=base_delivery_key,
        )
        if message_sender.store.get_outbound_postfix("dingtalk", split_key) is not None:
            raise MeetingDeliveryError("merged primary conflicts with a prepared sensitive action")
    ordinary_plan, private_plan = meeting_followup_delivery_plan(decision, base_delivery_key, delivery_key)
    prepared_private = _prepare_direct_deliveries(
        [(message, key) for message, key in private_plan if message is not merged_private],
        private_recipients, decision, source, message_sender=message_sender,
    )
    prepared_ordinary = _prepare_direct_deliveries(
        ordinary_plan, ordinary_recipients, decision, source, message_sender=message_sender,
    )
    message_text = prepared.final_body
    message_title = f"会议跟进｜{decision.message_title}"
    try:
        if target_kind == "group":
            send_result = message_sender.send_meeting_alignment_prepared(
                prepared,
                conversation_id=target_id,
                at_open_dingtalk_ids=mention_ids,
                at_open_dingtalk_names=mention_display_names,
                title=message_title,
            ).provider_result
        else:
            direct_target = (
                {"user_id": direct_user_id}
                if direct_user_id
                else {"open_dingtalk_id": direct_open_dingtalk_id}
            )
            send_result = message_sender.send_meeting_alignment_prepared(
                prepared,
                conversation_id=None,
                **direct_target,
                title=message_title,
            ).provider_result
    except (MeetingSendAwaitingProof, DwsError, subprocess.TimeoutExpired, TimeoutError) as exc:
        raise MeetingDeliveryRetry(f"meeting send failed: {exc}") from exc
    if send_result.get("success") is False:
        raise MeetingDeliveryError("provider rejected primary meeting message")
    ordinary_deliveries = _deliver_direct_messages(prepared_ordinary, decision, message_sender, kind="ordinary")
    private_deliveries = _deliver_direct_messages(prepared_private, decision, message_sender, kind="sensitive")
    return MeetingDeliveryResult(
        target_kind=target_kind,
        target_id=target_id,
        target_title=target_title,
        resolved_mentions=resolved_mentions,
        unresolved_mention_names=unresolved_names,
        send_result=send_result,
        message_text=message_text,
        ordinary_follow_up_deliveries=ordinary_deliveries,
        sensitive_private_deliveries=private_deliveries,
        sensitive_private_merged=merged_private is not None,
    )


def _prepared_content_matches(prepared: PreparedOutboundMessage, body: str) -> bool:
    context = extract_feedback_link_context(prepared.final_body)
    expected = prepare_outgoing_reply_text(
        reply_text=body,
        feedback_base_url=context.vercel_base_url if context is not None else "",
        feedback_token=prepared.feedback_token,
    )
    return prepared.final_body == expected.text


def prepared_meeting_matches_approved_summary(
    prepared: PreparedOutboundMessage, decision: MeetingAlignmentDecision, *, approved_body: str | None = None,
) -> bool:
    # The original preparation owns the service-rendered time and recording note.
    header, separator, _ = prepared.final_body.partition("\n\n---\n\n")
    title = " ".join(decision.message_title.split())
    approved_heading = (f"# {title}\n" if title else "") + "*时间："
    body = decision.final_message if approved_body is None else approved_body
    return bool(separator and header.startswith(approved_heading)
                and _prepared_content_matches(prepared, header + separator + body.strip()))


def _primary_message_content(
    final_message: str,
    private_message: SensitivePrivateMessage | None,
    *,
    same_private_audience: bool,
) -> str:
    if not same_private_audience or private_message is None:
        return final_message
    return f"{final_message.strip()}\n\n{private_message.message.strip()}"


def _private_delivery_key(
    decision: MeetingAlignmentDecision,
    message: SensitivePrivateMessage,
    *,
    legacy_key: str,
    base_key: str,
) -> str:
    if len(decision.sensitive_private_messages) == 1:
        return f"{legacy_key}:sensitive"
    recipient = sha256(message.target.direct_user_id.strip().encode()).hexdigest()
    # Use the meeting's existing target-key namespace so effect guards include
    # every prepared private action, even if the primary message never sent.
    return f"{base_key}:target:sensitive:{recipient}"


def _ordinary_followup_delivery_key(base_key: str, message: OrdinaryMeetingFollowUp) -> str:
    recipient = sha256(message.target.direct_user_id.strip().encode()).hexdigest()
    return f"{base_key}:target:ordinary-follow-up:{recipient}"


def meeting_followup_delivery_plan(
    decision: MeetingAlignmentDecision, base_key: str, primary_key: str,
) -> tuple[list[tuple[OrdinaryMeetingFollowUp, str]], list[tuple[SensitivePrivateMessage, str]]]:
    """Use the same delivery keys for dispatch and readback of separate messages."""
    ordinary = [
        (message, _ordinary_followup_delivery_key(base_key, message))
        for message in decision.ordinary_follow_up_messages
    ]
    private = [
        (message, _private_delivery_key(decision, message, legacy_key=primary_key, base_key=base_key))
        for message in decision.sensitive_private_messages
    ]
    return ordinary, private


def _prepare_direct_deliveries(
    messages: Sequence[tuple[SensitivePrivateMessage | OrdinaryMeetingFollowUp, str]],
    recipients: dict[str, MeetingParticipant],
    decision: MeetingAlignmentDecision,
    source: MeetingSource,
    *,
    message_sender: ServiceMessageSender,
) -> list[tuple[MeetingParticipant, PreparedOutboundMessage]]:
    prepared_messages = []
    for message, key in messages:
        recipient = recipients[message.target.direct_user_id]
        body = meeting_followup_message(decision, source, final_message=message.message)
        try:
            prepared = message_sender.prepare_meeting_alignment(
                delivery_key=key,
                body=body, original_text=source.summary,
                target_kind="user", target_id=recipient.user_id.strip(),
            )
        except ValueError as exc:
            raise MeetingDeliveryError(str(exc)) from exc
        if not _prepared_content_matches(prepared, body):
            raise MeetingDeliveryError("prepared direct meeting body does not match the original content")
        prepared_messages.append((recipient, prepared))
    return prepared_messages


def _deliver_direct_messages(
    messages: list[tuple[MeetingParticipant, PreparedOutboundMessage]],
    decision: MeetingAlignmentDecision,
    message_sender: ServiceMessageSender,
    *,
    kind: Literal["ordinary", "sensitive"],
) -> list[MeetingDirectDeliveryResult]:
    results = []
    for recipient, prepared in messages:
        try:
            send_result = message_sender.send_meeting_alignment_prepared(
                prepared,
                conversation_id=None,
                user_id=recipient.user_id.strip(),
                title=f"会议跟进｜{decision.message_title}",
            ).provider_result
        except (MeetingSendAwaitingProof, DwsError, subprocess.TimeoutExpired, TimeoutError) as exc:
            raise MeetingDeliveryRetry(f"{kind} meeting message send failed") from exc
        if send_result.get("success") is False:
            raise MeetingDeliveryError(f"provider rejected {kind} meeting message")
        results.append(MeetingDirectDeliveryResult(
            target_id=recipient.user_id,
            target_title=recipient.name,
            send_result=send_result,
            message_text=prepared.final_body,
        ))
    return results


def _group_delivery_state(
    info: dict[str, Any], conversation_id: str
) -> Literal["sendable", "unsendable", "incomplete"]:
    if info.get("openConversationId") != conversation_id:
        return "incomplete"
    single_chat = info.get("singleChat")
    member_count = info.get("memberCount")
    if single_chat is True:
        return "unsendable"
    if single_chat is not False:
        return "incomplete"
    if not isinstance(member_count, int) or isinstance(member_count, bool):
        return "incomplete"
    if member_count == 0:
        return "unsendable"
    if member_count > 0:
        return "sendable"
    return "incomplete"


def _direct_target_participant(
    source: MeetingSource,
    target: DeliveryTarget,
) -> MeetingParticipant:
    participants = [
        participant
        for participant in source.participants
        if participant.user_id != source.current_user_id
    ]
    if target.direct_user_id:
        matches = [
            participant
            for participant in participants
            if participant.user_id == target.direct_user_id
        ]
    else:
        matches = [
            participant
            for participant in participants
            if not participant.user_id
            and _canonical(participant.name) == _canonical(target.title)
        ]
    if len(matches) != 1:
        raise MeetingDeliveryError(
            "direct target must identify the eligible meeting recipient"
        )
    return matches[0]


def _resolve_mentions(
    mention_names: list[str],
    source: MeetingSource,
    dws: MeetingDeliveryDws,
    recent_messages: list[DingTalkMessage],
    assigned_participants: list[MeetingParticipant],
) -> tuple[list[ResolvedMention], list[str]]:
    resolved: list[ResolvedMention] = []
    unresolved: list[str] = []
    seen_open_ids: set[str] = set()
    for mention_name in mention_names:
        participants = [
            participant
            for participant in (*source.participants, *assigned_participants)
            if _canonical(participant.name) == _canonical(mention_name)
        ]
        if len(participants) > 1:
            unresolved.append(mention_name)
            continue
        participant = participants[0] if len(participants) == 1 else None
        if participant is None and not _transcript_assigns_non_participant_task(
            source,
            mention_name,
        ):
            unresolved.append(mention_name)
            continue
        if participant is not None and participant.open_dingtalk_id.strip():
            mention = ResolvedMention(
                mention_name=mention_name,
                display_name=participant.name,
                user_id=participant.user_id,
                open_dingtalk_id=participant.open_dingtalk_id.strip(),
            )
        else:
            profile = _resolve_profile(
                mention_name,
                participant,
                dws,
                recent_messages,
            )
            if profile is None or not (profile.open_dingtalk_id or "").strip():
                unresolved.append(mention_name)
                continue
            mention = ResolvedMention(
                mention_name=mention_name,
                display_name=profile.name or profile.nick or mention_name,
                user_id=profile.user_id,
                open_dingtalk_id=(profile.open_dingtalk_id or "").strip(),
            )
        if mention.open_dingtalk_id in seen_open_ids:
            continue
        seen_open_ids.add(mention.open_dingtalk_id)
        resolved.append(mention)
    return resolved, unresolved


def _embedded_mention_name(
    text: str,
    mention: ResolvedMention,
) -> str | None:
    candidates = dict.fromkeys((mention.mention_name, mention.display_name))
    for candidate in candidates:
        cleaned = candidate.removeprefix("@").strip()
        if cleaned and _contains_visible_mention(text, cleaned):
            return cleaned
    return None


def _contains_visible_mention(text: str, name: str) -> bool:
    needle = f"@{name}"
    start = 0
    while True:
        index = text.find(needle, start)
        if index < 0:
            return False
        end = index + len(needle)
        if end == len(text) or not (text[end].isalnum() or text[end] == "_"):
            return True
        start = end


def _starts_with_mention_roster(
    text: str,
    mentions: list[ResolvedMention],
) -> bool:
    return len(_leading_resolved_mentions(text, mentions)[0]) >= 2


def _normalize_leading_mention_roster(
    text: str,
    mentions: list[ResolvedMention],
) -> str:
    """Turn a bare leading mention roster into a sentence without dropping mentions."""
    leading_mentions, remainder = _leading_resolved_mentions(text, mentions)
    body = remainder.strip()
    if len(leading_mentions) < 2 or not body:
        return text
    roster = "、".join(f"@{name}" for name in leading_mentions)
    return f"请 {roster} 关注以下事项：\n\n{body}"


def _leading_resolved_mentions(
    text: str,
    mentions: list[ResolvedMention],
) -> tuple[list[str], str]:
    candidate_names = {
        candidate.removeprefix("@").strip()
        for mention in mentions
        for candidate in (mention.mention_name, mention.display_name)
        if candidate.removeprefix("@").strip()
    }
    remaining = text.lstrip()
    leading_mentions: list[str] = []
    while remaining.startswith("@"):
        matched_name = next(
            (
                name
                for name in sorted(candidate_names, key=len, reverse=True)
                if remaining.startswith(f"@{name}")
                and (
                    len(remaining) == len(name) + 1
                    or not (
                        remaining[len(name) + 1].isalnum()
                        or remaining[len(name) + 1] == "_"
                    )
                )
            ),
            None,
        )
        if matched_name is None:
            break
        leading_mentions.append(matched_name)
        remaining = remaining[len(matched_name) + 1 :].lstrip()
    return leading_mentions, remaining


def _resolve_profile(
    mention_name: str,
    participant: MeetingParticipant | None,
    dws: MeetingDeliveryDws,
    recent_messages: list[DingTalkMessage],
) -> DwsUserProfile | None:
    candidates = dws.search_user_profiles(mention_name)
    if participant is not None and participant.user_id:
        matching_user_id = [
            candidate
            for candidate in candidates
            if candidate.user_id == participant.user_id
        ]
        if len(matching_user_id) == 1:
            return matching_user_id[0]
        return None
    if participant is not None and participant.open_dingtalk_id:
        matching_open_id = [
            candidate
            for candidate in candidates
            if candidate.open_dingtalk_id == participant.open_dingtalk_id
        ]
        if len(matching_open_id) == 1:
            return matching_open_id[0]
        return None

    exact_candidates = [
        candidate
        for candidate in candidates
        if _profile_name_matches(candidate, mention_name)
    ]
    if len(exact_candidates) == 1:
        return exact_candidates[0]

    recent_user_ids = {
        message.sender_user_id
        for message in recent_messages
        if message.sender_user_id
    }
    recent_open_ids = {
        message.sender_open_dingtalk_id
        for message in recent_messages
        if message.sender_open_dingtalk_id
    }
    recent = [
        candidate
        for candidate in exact_candidates
        if candidate.user_id in recent_user_ids
        or candidate.open_dingtalk_id in recent_open_ids
    ]
    if len(recent) == 1:
        return recent[0]

    contextual = [
        candidate
        for candidate in candidates
        if _profile_name_appears_in_context(candidate, mention_name)
        and _profile_context_score(candidate, mention_name) > 0
    ]
    if len(contextual) == 1:
        return contextual[0]
    return None


def _profile_name_matches(profile: DwsUserProfile, value: str) -> bool:
    wanted = _canonical(value)
    return any(
        candidate and candidate == wanted
        for candidate in (_canonical(profile.name), _canonical(profile.nick))
    )


def _profile_name_appears_in_context(
    profile: DwsUserProfile, value: str
) -> bool:
    wanted = _canonical(value)
    return any(
        candidate and candidate in wanted
        for candidate in (_canonical(profile.name), _canonical(profile.nick))
    )


def _profile_context_score(profile: DwsUserProfile, value: str) -> int:
    wanted = _canonical(value)
    context = [
        profile.title,
        *sorted(profile.department_names),
        *profile.org_labels,
    ]
    return sum(
        1
        for item in context
        if _canonical(item) and _canonical(item) in wanted
    )


def _canonical(value: str) -> str:
    return " ".join(value.split()).casefold()


def _transcript_assigns_non_participant_task(
    source: MeetingSource,
    mention_name: str,
) -> bool:
    wanted = _canonical(mention_name)
    if not wanted:
        return False
    assignment_terms = (
        "任务",
        "负责",
        "owner",
        "Owner",
        "交给",
        "找",
        "确认",
        "跟进",
        "推进",
        "同步",
        "拉",
    )
    for line in source.transcript:
        text = line.text.strip()
        if wanted in _canonical(text) and any(term in text for term in assignment_terms):
            return True
    return False


# The people reading a follow-up are in Beijing, and the Minutes provider hands
# these timestamps over in UTC. Printing them unconverted put an 08:00 meeting
# in the message as 00:00.
_MEETING_DISPLAY_TIME_ZONE = ZoneInfo("Asia/Shanghai")


def _meeting_local(value: str) -> datetime:
    moment = datetime.fromisoformat(value)
    if moment.tzinfo is None:
        return moment.replace(tzinfo=_MEETING_DISPLAY_TIME_ZONE)
    return moment.astimezone(_MEETING_DISPLAY_TIME_ZONE)


def _meeting_followup_header(source: MeetingSource, *, title: str) -> str:
    started = _meeting_local(source.started_at)
    ended = _meeting_local(source.ended_at)
    if started.date() == ended.date():
        time_range = f"{started:%Y-%m-%d %H:%M}-{ended:%H:%M}"
    else:
        time_range = f"{started:%Y-%m-%d %H:%M}-{ended:%Y-%m-%d %H:%M}"
    # The decision owns the audience-approved title; raw source titles can
    # disclose a personnel plan even when the outgoing body is sanitized.
    lines = []
    title = " ".join(title.split())
    if title:
        # The meeting name is the message title: a Markdown heading, so DingTalk
        # renders it larger than the body and the follow-up says which meeting it
        # came from at a glance.
        lines.append(f"# {title}")
    # Time is the italic subtitle on the second line.
    lines.append(f"*时间：{time_range}*")
    if source.resummary:
        # The people in this meeting already received a follow-up covering part of
        # it. Say plainly that this one replaces it, rather than looking like a
        # duplicate of the message they have.
        lines.append("*说明：第二次总结，已合并后续录制内容*")
    return "\n".join(lines)


def _find_nested_string(payload: Any, key: str) -> str:
    if isinstance(payload, dict):
        value = payload.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
        for nested in payload.values():
            found = _find_nested_string(nested, key)
            if found:
                return found
    elif isinstance(payload, list):
        for nested in payload:
            found = _find_nested_string(nested, key)
            if found:
                return found
    return ""
