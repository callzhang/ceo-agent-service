import json
import hashlib
import re
from datetime import datetime
from typing import Annotated, Any, Literal, NamedTuple, Protocol, Self

from pydantic import BaseModel, ConfigDict, Field, ValidationInfo, field_validator, model_serializer, model_validator

from app.decision_quality import (
    DecisionQualityResult,
    DecisionRisk,
    classify_decision_quality,
)
from app.dws_client import DwsUserProfile


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CrossFieldRule(NamedTuple):
    """One cross-field validator rule: what it raises and the shape that satisfies it."""

    message: str
    requirement: str


# Every cross-field rule below is raised by a validator in this module and is
# rendered into the derived JSON schema and both prompts. The validators raise
# `<rule>.message` rather than a literal, so the contract the model reads and
# the error it gets back can never drift apart.
ALIGNED_TOPIC_RESULT_RULE = CrossFieldRule(
    "aligned topic requires conclusion and alignment_reason",
    "topics[].state=aligned 时，同一条 topic 的 conclusion 与 alignment_reason 都必须非空；"
    "state=unresolved 时两者写空字符串",
)
PRIVATE_MESSAGE_DIRECT_TARGET_RULE = CrossFieldRule(
    "sensitive private message requires a direct target",
    "sensitive_private_messages[].target.kind 必须是 direct",
)
PRIVATE_MESSAGE_USER_ID_RULE = CrossFieldRule(
    "sensitive private message requires a stable direct user id",
    "sensitive_private_messages[].target.direct_user_id 必须是非空的稳定 user_id，"
    "写收件人本人在名册里的 user_id，不能留空",
)
PRIVATE_MESSAGE_EVIDENCE_RULE = CrossFieldRule(
    "sensitive private message requires non-empty recipient evidence",
    "sensitive_private_messages[].recipient_evidence 至少一项，且每一项都非空",
)
DISTINCT_PRIVATE_RECIPIENTS_RULE = CrossFieldRule(
    "sensitive private messages must have distinct recipients",
    "sensitive_private_messages 每条对应一位不同的收件人，同一人需收取的内容放在同一条中",
)
ORDINARY_FOLLOW_UP_TARGET_RULE = CrossFieldRule(
    "ordinary follow-up requires a direct target with a stable user ID",
    "ordinary_follow_up_messages[].target 必须是 direct，填写来源里的稳定 user_id，群字段留空",
)
ORDINARY_FOLLOW_UP_EVIDENCE_RULE = CrossFieldRule(
    "ordinary follow-up requires a message and explicit assignment evidence",
    "ordinary_follow_up_messages 每条填写 message 并选择明确分工的逐字稿段落编号",
)
ORDINARY_FOLLOW_UP_SUMMARY_RULE = CrossFieldRule(
    "ordinary follow-ups require a primary business summary",
    "ordinary_follow_up_messages 非空时，audience_scope 必须是 business，且普通总结正文和目标必填",
)
DISTINCT_ORDINARY_FOLLOW_UP_RECIPIENTS_RULE = CrossFieldRule(
    "ordinary follow-ups must have distinct recipients",
    "ordinary_follow_up_messages 每位负责人一条，本人的多项工作放在同一条中",
)
NO_SEND_EMPTY_RULE = CrossFieldRule(
    "skip actions carry nothing to send",
    "action=skip_interview 或 skip_no_content 时，final_message 必须为空串，target 必须是 null，"
    "ordinary_follow_up_messages 和 sensitive_private_messages 都必须是 []；原因写入 audit_summary",
)
SEND_FINAL_MESSAGE_RULE = CrossFieldRule(
    "send requires final_message",
    "有普通内容时 final_message 必须非空；仅敏感私聊时 final_message 为空、target=null，且 sensitive_private_messages 非空",
)
SEND_TARGET_RULE = CrossFieldRule(
    "send requires an explicit delivery target",
    "有普通内容时 target 必须是对象；仅敏感私聊时 target=null，使用 sensitive_private_messages[].target",
)
GROUP_TARGET_FIELDS_RULE = CrossFieldRule(
    "group target requires candidates and conversation_id",
    "target.kind=group 时，conversation_id 非空且 candidates 至少一条",
)
GROUP_TARGET_NO_DIRECT_USER_RULE = CrossFieldRule(
    "group target cannot contain direct_user_id",
    "target.kind=group 时，direct_user_id 这个键仍然必填，但值必须是空字符串 \"\"",
)
GROUP_TARGET_CANDIDATE_RULE = CrossFieldRule(
    "group target must match a candidate by conversation_id",
    "target.kind=group 时，用 conversation_id 选择 candidates 中一项，候选顺序任意",
)
DIRECT_TARGET_NO_GROUP_FIELDS_RULE = CrossFieldRule(
    "direct target cannot contain group delivery fields",
    "target.kind=direct 时，conversation_id 与 candidates 两个键仍然必填，"
    "但值必须分别是空字符串 \"\" 与空数组 []",
)
DIRECT_TARGET_TITLE_RULE = CrossFieldRule(
    "direct target without a stable user id requires title",
    "完整日历 1:1 或名册缺少另一方账号的一对一通话，可先填写对方姓名，服务从通讯录解析账号",
)
PRIVATE_MESSAGE_BUSINESS_SCOPE_RULE = CrossFieldRule(
    "sensitive private message requires business scope",
    "sensitive_private_messages 非空时，audience_scope 必须是 business",
)
MEETING_AUDIT_FEEDBACK_RULE = CrossFieldRule(
    "meeting Audit return requires actionable feedback",
    "Meeting Audit outcome=return 时必须返回 rule、observation、requested_revision；"
    "approve/reject 时 feedback 必须为 null",
)

MEETING_ALIGNMENT_CROSS_FIELD_RULES: tuple[CrossFieldRule, ...] = (
    ALIGNED_TOPIC_RESULT_RULE,
    NO_SEND_EMPTY_RULE,
    SEND_FINAL_MESSAGE_RULE,
    SEND_TARGET_RULE,
    GROUP_TARGET_FIELDS_RULE,
    GROUP_TARGET_CANDIDATE_RULE,
    GROUP_TARGET_NO_DIRECT_USER_RULE,
    DIRECT_TARGET_NO_GROUP_FIELDS_RULE,
    DIRECT_TARGET_TITLE_RULE,
    PRIVATE_MESSAGE_BUSINESS_SCOPE_RULE,
    PRIVATE_MESSAGE_DIRECT_TARGET_RULE,
    PRIVATE_MESSAGE_USER_ID_RULE,
    PRIVATE_MESSAGE_EVIDENCE_RULE,
    DISTINCT_PRIVATE_RECIPIENTS_RULE,
    ORDINARY_FOLLOW_UP_TARGET_RULE,
    ORDINARY_FOLLOW_UP_EVIDENCE_RULE,
    ORDINARY_FOLLOW_UP_SUMMARY_RULE,
    DISTINCT_ORDINARY_FOLLOW_UP_RECIPIENTS_RULE,
)


def render_meeting_alignment_cross_field_rules() -> str:
    """Render every cross-field rule the validators enforce, one line per rule."""
    lines = [
        "跨字段规则（由 MeetingAlignmentDecision 及其子模型的校验器生成，"
        "违反任意一条整轮判定失败）："
    ]
    lines.extend(
        f"- {rule.message}：{rule.requirement}"
        for rule in MEETING_ALIGNMENT_CROSS_FIELD_RULES
    )
    return "\n".join(lines)


def meeting_alignment_rule_for_message(problem: str) -> CrossFieldRule | None:
    """Find the rule a reported schema problem broke, matching the raised message.

    Pydantic renders a model validator failure as `Value error, <message>` and the
    caller may prefix a field path, so the raised message is a suffix of the report.
    """
    for rule in MEETING_ALIGNMENT_CROSS_FIELD_RULES:
        if problem.endswith(rule.message):
            return rule
    return None


MEETING_MENTION_TOKEN = re.compile(r"<@([^<>\s]+)>")


class MeetingParticipant(StrictModel):
    name: str
    user_id: str
    open_dingtalk_id: str = ""


class TranscriptLine(StrictModel):
    speaker_name: str
    speaker_user_id: str = ""
    speaker_union_id: str = ""
    timestamp: str = ""
    text: str


def _strict_planner_object(schema: dict[str, Any], *stored_fields: str) -> None:
    # The provider requires every declared property. Fields filled by the
    # service stay available when reading stored candidates.
    properties = schema["properties"]
    for field in stored_fields:
        properties.pop(field, None)
    schema["required"] = list(properties)
    for property_schema in properties.values():
        property_schema.pop("default", None)


class MeetingCalendarReference(StrictModel):
    model_config = ConfigDict(
        json_schema_extra=lambda schema: _strict_planner_object(schema, "title", "start_time")
    )

    event_id: str = Field(min_length=1)
    title: str = Field(default="", description="Filled from the current DingTalk event.")
    start_time: str = Field(default="", description="Filled from the current DingTalk event.")


def meeting_todo_due(value: str) -> str:
    """Return a supported optional DingTalk due timestamp."""
    if not value:
        return ""
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return ""
    return value if parsed.utcoffset() is not None else ""


MEETING_TODO_DEADLINE_RULE = (
    "原文给出明确钟点时，due 填有来源依据的带时区 ISO 8601 日期时间。"
    "只有日期、星期或‘上班时’等没有明确钟点的表达时，把有依据的期限写入待办标题，due 填空字符串，"
    "保留‘争取’等限定词，将期限对应到具体交付，不得编造钟点。没有期限时 due 留空。"
)


class MeetingFollowUpTodo(StrictModel):
    model_config = ConfigDict(
        json_schema_extra=lambda schema: _strict_planner_object(
            schema, "executor_name", "executor_open_dingtalk_id", "source_excerpt",
        )
    )

    kind: Literal["organize_meeting", "delivery", "decision"]
    title: str = Field(min_length=1, max_length=80)
    executor_user_id: str = Field(min_length=1)
    executor_name: str = ""
    executor_open_dingtalk_id: str = ""
    assignment_paragraphs: list[Annotated[int, Field(strict=True, ge=1)]] = Field(
        default_factory=list,
        description="未参会交付负责人的分工段落编号，从 1 开始。参会负责人填空数组。",
    )
    source_excerpt: str = Field(
        default="", description="Optional planner note. The auditor reads the original transcript."
    )
    due: str = Field(default="", description=MEETING_TODO_DEADLINE_RULE)

    @model_serializer(mode="wrap")
    def omit_unset_directory_evidence(self, handler):
        payload = handler(self)
        for key in ("executor_open_dingtalk_id", "assignment_paragraphs"):
            if not payload[key]:
                del payload[key]
        return payload

    @field_validator("due")
    @classmethod
    def validate_due(cls, value: str) -> str:
        if meeting_todo_due(value) != value:
            raise ValueError("todo due must be an ISO 8601 datetime with timezone or an empty string")
        return value


class MeetingSource(StrictModel):
    meeting_id: str
    title: str
    status: Literal["ended"]
    started_at: str
    ended_at: str
    participants: list[MeetingParticipant]
    attendee_evidence: Literal["calendar", "transcript"]
    attendee_roster_complete: bool
    creator: MeetingParticipant | None = None
    current_user_id: str
    summary: str
    transcript: list[TranscriptLine]
    source_url: str = ""
    follow_up_calendar: list[dict[str, Any]] | None = None
    follow_up_calendar_window: list[str] = Field(default_factory=list)
    # Every recording this meeting was assembled from, in order, the first being
    # `meeting_id`. More than one means the recorder was stopped and restarted
    # during the meeting, and the summary covers all of the parts.
    segment_ids: list[str] = Field(default_factory=list)
    # Set when this meeting was already followed up and a later recording arrived,
    # so the summary is being produced again over the whole meeting.
    resummary: bool = False


class AlignmentView(StrictModel):
    speaker: str
    view: str
    reason: str


class AlignmentTopic(StrictModel):
    title: str
    state: Literal["aligned", "unresolved"]
    views: list[AlignmentView]
    conclusion: str = Field(
        description="state=aligned 时必须非空；state=unresolved 时写空字符串。"
    )
    alignment_reason: str = Field(
        description="state=aligned 时必须非空；state=unresolved 时写空字符串。"
    )

    @model_validator(mode="after")
    def validate_aligned_result(self) -> Self:
        if self.state == "aligned" and (
            not self.conclusion.strip() or not self.alignment_reason.strip()
        ):
            raise ValueError(ALIGNED_TOPIC_RESULT_RULE.message)
        return self


class DerekViewpoint(StrictModel):
    expressed_view: str
    meeting_evidence: list[str]
    omitted_layer: str
    plain_explanation: str
    analogy: str
    example: str
    historical_sources: list[str]


class KeyQuestion(StrictModel):
    question: str
    answer_owner_names: list[str]


class TargetCandidate(StrictModel):
    conversation_id: str
    title: str
    evidence: list[str]


class DeliveryTarget(StrictModel):
    model_config = ConfigDict(json_schema_extra=_strict_planner_object)

    # This shape is used in two slots whose rules differ in what they allow, not
    # in what they mean: MeetingAlignmentDecision.target may be group or direct,
    # sensitive_private_messages[].target must be direct. Each field states the part
    # that always holds and points at the containing object for the rest.
    kind: Literal["group", "direct"] = Field(
        description=(
            "group 与 direct 各自的必填/必空字段由所在对象的 description 规定；"
            "sensitive_private_messages[].target 只允许 direct。"
        )
    )
    conversation_id: str = Field(
        description="群会话 id；direct 形态必须写空字符串。"
    )
    direct_user_id: str = Field(
        description=(
            "收件人的真实 user_id；group 形态写空字符串。个人完整日历 1:1 或普通一对一通话"
            "缺少账号时可先在 title 写对方姓名，由服务查通讯录。实际投递时业务私信必须非空；"
            "普通总结单聊不得是当前用户或其别名，敏感私聊使用来源里的稳定 ID。"
        )
    )
    title: str = Field(default="", description="服务按 ID 填显示名。没有稳定 ID 的一对一总结可提供对方姓名用于通讯录查询。")
    candidates: list[TargetCandidate] = Field(
        description="提供群候选的业务承接证据，通过 conversation_id 选择。direct 形态填空数组。"
    )


class SensitivePrivateMessage(StrictModel):
    # Deliberately carries no description. This field's type is a single model,
    # so pydantic renders a description beside the `$ref`, and OpenAI's
    # structured-output validator rejects the whole request for it: "$ref
    # cannot have keywords {'description'}". Every meeting alignment turn then
    # fails before the model reads a word of the prompt. What the description
    # said is already in MEETING_ALIGNMENT_CROSS_FIELD_RULES, which both
    # prompts print in full, and is enforced below by validate_private_target.
    target: DeliveryTarget
    message: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    recipient_evidence: list[str] = Field(
        description="至少一项且每一项非空，写清实时身份或职责依据。"
    )

    @model_validator(mode="after")
    def validate_private_target(self) -> Self:
        if self.target.kind != "direct":
            raise ValueError(PRIVATE_MESSAGE_DIRECT_TARGET_RULE.message)
        if not self.target.direct_user_id.strip():
            raise ValueError(PRIVATE_MESSAGE_USER_ID_RULE.message)
        if not self.recipient_evidence or any(
            not evidence.strip() for evidence in self.recipient_evidence
        ):
            raise ValueError(PRIVATE_MESSAGE_EVIDENCE_RULE.message)
        return self


class OrdinaryMeetingFollowUp(StrictModel):
    model_config = ConfigDict(
        json_schema_extra=lambda schema: _strict_planner_object(schema, "assignment_evidence")
    )

    target: DeliveryTarget
    message: str = Field(min_length=1)
    assignment_paragraphs: list[Annotated[int, Field(strict=True, ge=1)]] = Field(
        default_factory=list,
        description="明确分工的逐字稿段落编号，从 1 开始。服务会取回原文。",
    )
    assignment_evidence: str = ""

    @model_serializer(mode="wrap")
    def omit_absent_assignment_paragraphs(self, handler):
        payload = handler(self)
        if not self.assignment_paragraphs:
            payload.pop("assignment_paragraphs", None)
        return payload

    @model_validator(mode="after")
    def validate_assignment(self) -> Self:
        target = self.target
        if (
            target.kind != "direct" or not target.direct_user_id.strip()
            or target.conversation_id.strip() or target.candidates
        ):
            raise ValueError(ORDINARY_FOLLOW_UP_TARGET_RULE.message)
        if not self.message.strip() or not (self.assignment_paragraphs or self.assignment_evidence.strip()):
            raise ValueError(ORDINARY_FOLLOW_UP_EVIDENCE_RULE.message)
        return self


def meeting_source_direct_recipient(
    source: MeetingSource,
    target: DeliveryTarget,
    *,
    participant_only: bool = False,
) -> MeetingParticipant:
    """Resolve an explicit source identity without choosing an audience."""
    user_id = target.direct_user_id.strip()
    if not source.current_user_id.strip():
        raise ValueError("principal identity is required before private delivery")
    if target.kind != "direct" or not user_id:
        raise ValueError("business direct target requires an explicit stable user_id")
    matches = [
        person for person in source.participants if person.user_id.strip() == user_id
    ]
    if not participant_only and not matches and source.attendee_evidence == "calendar":
        organizer = source.creator
        if organizer is not None and organizer.user_id.strip() == user_id:
            matches = [organizer]
    if len(matches) != 1:
        raise ValueError(
            "private target must identify one meeting participant or verified calendar organizer"
        )
    return matches[0]


def meeting_business_direct_recipient(
    source: MeetingSource,
    target: DeliveryTarget,
    *,
    participant_only: bool = False,
    directory: "MeetingAssigneeDirectory | None" = None,
) -> MeetingParticipant:
    """Ordinary business fallback addresses another source-identified attendee."""
    if target.direct_user_id.strip() == source.current_user_id.strip():
        raise ValueError("private target must not be the principal")
    if directory is not None and meeting_has_unresolved_transcript_counterpart(source):
        user_id = target.direct_user_id.strip()
        if target.kind != "direct" or not user_id:
            raise ValueError("business direct target requires an explicit stable user_id")
        profile = directory.get_user_profile(user_id)
        if profile.user_id != user_id:
            raise ValueError("business direct target requires a valid directory user_id")
        recipient = MeetingParticipant(
            name=profile.name, user_id=user_id, open_dingtalk_id=profile.open_dingtalk_id or "",
        )
    else:
        recipient = meeting_source_direct_recipient(source, target, participant_only=participant_only)
    principal = [
        person for person in source.participants
        if person.user_id.strip() == source.current_user_id.strip()
    ]
    if recipient.open_dingtalk_id.strip() and any(
        person.open_dingtalk_id.strip() == recipient.open_dingtalk_id.strip()
        for person in principal
    ):
        raise ValueError("private target must not be a verified alias of the principal")
    return recipient


def meeting_has_unresolved_transcript_counterpart(source: MeetingSource) -> bool:
    return (
        source.attendee_evidence == "transcript"
        and len(source.participants) == 2
        and bool(source.current_user_id.strip())
        and {participant.user_id.strip() for participant in source.participants}
        == {"", source.current_user_id.strip()}
    )


class MeetingAssigneeDirectory(Protocol):
    def get_user_profile(self, user_id: str) -> DwsUserProfile: ...

    def search_user_profiles(self, query: str) -> list[DwsUserProfile]: ...

    def list_group_member_open_dingtalk_ids(self, conversation_id: str) -> set[str]: ...


def meeting_assignment_text(source: MeetingSource, paragraphs: list[int]) -> str:
    if any(number < 1 or number > len(source.transcript) for number in paragraphs):
        raise ValueError("assignment_paragraphs must refer to numbered transcript paragraphs")
    lines = [source.transcript[number - 1].text for number in sorted(set(paragraphs))]
    if not lines or any(not line.strip() for line in lines):
        raise ValueError("assignment_paragraphs must refer to non-empty transcript paragraphs")
    return "\n\n".join(lines)


def _verify_legacy_assignment_quote(source: MeetingSource, evidence: str) -> None:
    quote = " ".join(evidence.split())
    transcript = " ".join(" ".join(line.text.split()) for line in source.transcript)
    if quote not in transcript:
        for opening, closing in (("“", "”"), ("「", "」"), ('"', '"')):
            label, wrapper, body = quote.partition(opening)
            if wrapper and (not label.strip() or label.rstrip().endswith((":", "："))):
                excerpt, end, suffix = body.partition(closing)
                if end and not suffix.strip():
                    quote = excerpt.strip()
                    break
    if not quote or quote not in transcript:
        raise ValueError(
            "assignment_evidence must contain only one exact transcript excerpt assigning the work; "
            "put any explanation in audit_summary"
        )


def meeting_ordinary_followup_recipient(
    source: MeetingSource,
    followup: OrdinaryMeetingFollowUp,
    summary_target: DeliveryTarget | None,
    directory: MeetingAssigneeDirectory | None,
) -> MeetingParticipant:
    target = followup.target
    user_id = target.direct_user_id.strip()
    if followup.assignment_paragraphs and (
        meeting_assignment_text(source, followup.assignment_paragraphs) != followup.assignment_evidence
    ):
        raise ValueError("assignment evidence changed since the candidate was prepared")
    if any(person.user_id.strip() == user_id for person in source.participants):
        return meeting_business_direct_recipient(source, target, participant_only=True)
    if not source.current_user_id.strip() or user_id == source.current_user_id.strip():
        raise ValueError("ordinary follow-up requires a verified recipient other than the principal")
    if directory is None or summary_target is None:
        raise ValueError("non-attendee follow-up requires a verified summary target and directory")
    if not followup.assignment_paragraphs:
        _verify_legacy_assignment_quote(source, followup.assignment_evidence)
    recipient = meeting_non_attendee_assignee(source, user_id, directory)
    if summary_target.kind == "group":
        roster = directory.list_group_member_open_dingtalk_ids(summary_target.conversation_id)
        if not roster or recipient.open_dingtalk_id in roster:
            raise ValueError("non-attendee follow-up requires a complete group roster excluding the recipient")
    return recipient


def meeting_non_attendee_assignee(
    source: MeetingSource, user_id: str, directory: MeetingAssigneeDirectory,
) -> MeetingParticipant:
    profile = directory.get_user_profile(user_id)
    if profile.user_id.strip() != user_id:
        raise ValueError("ordinary follow-up requires a verified directory user ID")
    open_id = (profile.open_dingtalk_id or "").strip()
    if not open_id or any(
        person.open_dingtalk_id.strip() == open_id for person in source.participants
    ):
        raise ValueError("non-attendee follow-up must identify a distinct directory recipient")
    return MeetingParticipant(name=profile.name, user_id=user_id, open_dingtalk_id=open_id)


def _decision_schema_extra(schema: dict[str, Any]) -> None:
    schema["description"] = render_meeting_alignment_cross_field_rules()
    _strict_planner_object(schema, "trigger_reasons", "mention_names", "mention_targets")
    # The provider rejects a description beside a $ref.
    schema["properties"]["risk"].pop("description", None)


class MeetingAlignmentDecision(StrictModel):
    model_config = ConfigDict(
        extra="forbid", json_schema_extra=_decision_schema_extra
    )

    action: Literal["send", "skip_interview", "skip_no_content"] = Field(
        description=(
            "send=发送会议总结；skip_interview=面试，由 Derek 单独处理，不发送；"
            "skip_no_content=没有可共享的信息量，不发送。skip_* 时 final_message 为空串、"
            "target 为 null、sensitive_private_messages 为 []。"
        )
    )
    audience_scope: Literal["business", "personal"] = Field(
        description=(
            "business=业务承接群总结；没有合适业务群时可发给相关参会人单聊；"
            "personal=整场均为个人事项的完整日历 1:1。"
            "sensitive_private_messages 非空时必须是 business。"
        )
    )
    trigger_reasons: list[
        Literal[
            "aligned_disagreement",
            "unresolved_disagreement",
            "derek_viewpoint",
            "meeting_summary",
        ]
    ] = Field(default_factory=list)
    topics: list[AlignmentTopic]
    derek_viewpoint: DerekViewpoint | None
    key_questions: list[KeyQuestion] = Field(
        description="记录会上仍需要回答的具体问题及负责人，可以为空。"
    )
    mention_names: list[str] = Field(default_factory=list)
    mention_targets: list[MeetingParticipant] = Field(default_factory=list)
    target: DeliveryTarget | None = Field(
        description=(
            "有普通内容时必填且不能为 null；只有敏感内容时写 null 并使用 sensitive_private_messages 的目标。group 与 direct 两种形态的字段互斥，但 kind、"
            "conversation_id、direct_user_id、title、candidates 五个键在任何形态下都必须"
            "出现，未使用的一侧要显式写成空值而不是省略："
            "audience_scope=business 时优先 target.kind=group；没有合适业务群时可 target.kind=direct，"
            "目标必须是来源中稳定匹配的相关参会人，不能是当前用户；"
            "kind=group 时 conversation_id 选择有证据的候选群 ID、direct_user_id 写空串；"
            "kind=direct 时，"
            "conversation_id 必须是 \"\"、candidates 必须是 []，direct_user_id 写对方"
            "在来源里的真实 user_id；业务私信必须非空，唯一匹配来源参会人或已核验日历组织者，"
            "不得是当前用户或其已核验别名；只有个人完整日历 1:1 名册解析不出 user_id 时才写 \"\"。"
        )
    )
    message_title: str = Field(
        default="会议跟进", min_length=1,
        description=(
            "面向实际接收受众核验后的消息标题，同时用于正文首行和推送。"
            "仅在该受众有权知道原会议标题时沿用原题；否则写中性业务标题。"
            "裁员、减员、人员优化本身即敏感，没有名单也不得在业务标题中暗示。"
        ),
    )
    final_message: str = Field(
        description=(
            "普通总结正文；只有敏感内容时写空字符串、target=null、mention_names=[] 并只投递 sensitive_private_messages。按实际内容、业务目的和披露范围核验近期讨论与业务承接；含人员敏感信息时，"
            "必须移除全部敏感详情及间接暗示，发送到业务群的内容仅保留普通业务总结；"
            "普通业务群选群无需逐一核验成员披露授权。"
        )
    )
    principal_notification_reason: str = Field(
        default="",
        max_length=320,
        description="历史提醒原因。新候选填空字符串。",
    )
    principal_notification_kind: Literal["", "decision", "confirmation", "time_sensitive_action"] = Field(
        default="",
        description="历史提醒类型。新候选填空字符串。",
    )
    principal_notification_action: str = Field(
        default="",
        max_length=600,
        description="历史提醒正文。新候选填空字符串。",
    )
    follow_up_calendar_references: list[MeetingCalendarReference] = Field(
        default_factory=list,
        description="Select event_id from the existing DingTalk invitations in follow_up_calendar. The service reads the title and start time from that event.",
    )
    follow_up_todos: list[MeetingFollowUpTodo] = Field(
        default_factory=list,
        description="Separate DingTalk TODOs for verified owners.",
    )
    ordinary_follow_up_messages: list[OrdinaryMeetingFollowUp] = Field(
        default_factory=list,
        description=(
            "仅在发送普通业务总结时填写。会议明确指派且需要独立提醒的普通业务工作，"
            "按来源中身份唯一匹配的负责人，每人一条 direct 消息，附明确分工证据。"
            "普通跟进不得包含敏感内容；无符合项则为 []。"
        ),
    )
    sensitive_private_messages: list[SensitivePrivateMessage] = Field(
        default_factory=list,
        description=(
            "没有人员敏感内容时写 []；只要存在人员敏感内容就必须独立私聊；每个收件人一条，正文与证据单独对应，即使业务群是 HR 群或参会人高度匹配也不得合并；"
            "按具体敏感内容选择来源中身份唯一匹配的应知情个人，可包括有依据的当前用户，不自动发给本人。"
            "recipient_evidence 记录稳定来源身份及参与该敏感讨论、承担相关决定或后续工作的依据；"
            "非空时 audience_scope 必须是 business。"
        )
    )
    audit_summary: str = Field(min_length=1)
    risk: DecisionRisk = Field(
        default=DecisionRisk.LOW,
        description="Acting on an incorrect meeting decision is low, medium, or high risk.",
    )
    confidence: float = Field(
        ge=0,
        le=1,
        description="Confidence in the meeting decision, from 0 to 1.",
    )
    rule_coverage: float = Field(
        default=1.0,
        ge=0,
        le=1,
        description="How completely the meeting Skill rules cover this case.",
    )
    information_completeness: float = Field(
        default=1.0,
        ge=0,
        le=1,
        description="How complete the evidence needed for this decision is.",
    )

    @model_serializer(mode="wrap")
    def omit_absent_mention_targets(self, handler):
        payload = handler(self)
        if not self.mention_targets:
            payload.pop("mention_targets", None)
        return payload

    @property
    def display_mention_names(self) -> list[str]:
        return [person.name for person in self.mention_targets] or self.mention_names

    def render_mention_names(self, text: str) -> str:
        names = {person.user_id: person.name for person in self.mention_targets}
        names.update({person.open_dingtalk_id: person.name for person in self.mention_targets})
        return MEETING_MENTION_TOKEN.sub(
            lambda match: f"@{names[match[1]]}" if match[1] in names else match[0], text,
        )

    def decision_quality(self) -> DecisionQualityResult:
        """Classify this meeting decision with the shared result-quality rules."""
        return classify_decision_quality(
            risk=self.risk,
            confidence=self.confidence,
            rule_coverage=self.rule_coverage,
            information_completeness=self.information_completeness,
        )

    @model_validator(mode="before")
    @classmethod
    def read_legacy_private_message(cls, value: Any) -> Any:
        if (isinstance(value, dict) and "sensitive_private_message" in value
                and "sensitive_private_messages" not in value):
            payload = dict(value)
            message = payload.pop("sensitive_private_message")
            payload["sensitive_private_messages"] = [] if message is None else [message]
            return payload
        return value

    @model_validator(mode="after")
    def validate_action_payload(self, info: ValidationInfo) -> Self:
        if (info.context or {}).get("planner_output") or "trigger_reasons" not in self.model_fields_set:
            reasons = []
            if self.action == "send":
                states = {topic.state for topic in self.topics}
                if "aligned" in states:
                    reasons.append("aligned_disagreement")
                if "unresolved" in states:
                    reasons.append("unresolved_disagreement")
                if self.derek_viewpoint is not None:
                    reasons.append("derek_viewpoint")
                if not reasons:
                    reasons.append("meeting_summary")
            self.trigger_reasons = reasons
        if self.action != "send":
            if (
                self.final_message.strip()
                or self.target is not None
                or self.mention_names
                or self.mention_targets
                or self.ordinary_follow_up_messages
                or self.follow_up_calendar_references
                or self.follow_up_todos
                or self.sensitive_private_messages
            ):
                raise ValueError(NO_SEND_EMPTY_RULE.message)
            return self
        recipient_ids = {message.target.direct_user_id.strip() for message in self.sensitive_private_messages}
        if len(recipient_ids) != len(self.sensitive_private_messages):
            raise ValueError(DISTINCT_PRIVATE_RECIPIENTS_RULE.message)
        ordinary_followups = self.ordinary_follow_up_messages
        if ordinary_followups and (
            self.audience_scope != "business" or self.target is None or not self.final_message.strip()
        ):
            raise ValueError(ORDINARY_FOLLOW_UP_SUMMARY_RULE.message)
        if len({item.target.direct_user_id.strip() for item in ordinary_followups}) != len(ordinary_followups):
            raise ValueError(DISTINCT_ORDINARY_FOLLOW_UP_RECIPIENTS_RULE.message)
        if not self.final_message.strip() and (
            self.target is not None or not self.sensitive_private_messages or self.mention_names
        ):
            raise ValueError(SEND_FINAL_MESSAGE_RULE.message)
        if self.target is None and (self.final_message.strip() or not self.sensitive_private_messages):
            raise ValueError(SEND_TARGET_RULE.message)
        if self.target is not None and self.target.kind == "group":
            if (
                not self.target.conversation_id.strip()
                or not self.target.candidates
            ):
                raise ValueError(GROUP_TARGET_FIELDS_RULE.message)
            if self.target.direct_user_id.strip():
                raise ValueError(GROUP_TARGET_NO_DIRECT_USER_RULE.message)
            if all(candidate.conversation_id != self.target.conversation_id for candidate in self.target.candidates):
                raise ValueError(GROUP_TARGET_CANDIDATE_RULE.message)
        elif self.target is not None:
            if self.target.conversation_id.strip() or self.target.candidates:
                raise ValueError(DIRECT_TARGET_NO_GROUP_FIELDS_RULE.message)
            if not self.target.direct_user_id.strip() and not self.target.title.strip():
                raise ValueError(DIRECT_TARGET_TITLE_RULE.message)
        if (
            self.sensitive_private_messages
            and self.audience_scope != "business"
        ):
            raise ValueError(PRIVATE_MESSAGE_BUSINESS_SCOPE_RULE.message)
        return self


class MeetingAlignmentAuditFeedback(StrictModel):
    rule: str = Field(min_length=1)
    observation: str = Field(min_length=1)
    requested_revision: str = Field(min_length=1)


class MeetingAlignmentAuditResult(StrictModel):
    """Independent, read-only review of one exact meeting outbound candidate."""

    outcome: Literal["approve", "return", "reject"]
    summary: str = Field(min_length=1)
    feedback: MeetingAlignmentAuditFeedback | None

    @model_validator(mode="after")
    def require_feedback_for_return(self) -> Self:
        if (self.outcome == "return") != (self.feedback is not None):
            raise ValueError(MEETING_AUDIT_FEEDBACK_RULE.message)
        return self


def meeting_alignment_decision_digest(decision: MeetingAlignmentDecision) -> str:
    payload = decision.model_dump(mode="json")
    for field in ("principal_notification_reason", "principal_notification_kind", "principal_notification_action"):
        if not payload[field]:
            payload.pop(field)
    for field in ("follow_up_calendar_references", "follow_up_todos"):
        if not payload[field]:
            payload.pop(field)
    if not payload["ordinary_follow_up_messages"]:
        payload.pop("ordinary_follow_up_messages")
    messages = payload["sensitive_private_messages"]
    if len(messages) < 2:
        # Preserve the exact Audit digest of stored zero/one-recipient decisions.
        payload.pop("sensitive_private_messages")
        payload["sensitive_private_message"] = messages[0] if messages else None
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def meeting_audit_result_from_record(
    raw: Any, *, digest: str | None = None,
) -> MeetingAlignmentAuditResult:
    """Read a stored Audit result.

    Results stored before the service took over the candidate binding carry the
    digest the model copied; when `digest` is given such a copy must equal it.
    """
    if not isinstance(raw, dict):
        raise ValueError("stored Meeting Audit result is not an object")
    fields = dict(raw)
    legacy = fields.pop("candidate_sha256", None)
    if legacy is not None and digest is not None and legacy != digest:
        raise ValueError("stored Meeting Audit result is bound to another candidate")
    return MeetingAlignmentAuditResult.model_validate(fields)


def persist_audited_meeting_decision(
    decision: MeetingAlignmentDecision,
    audit: MeetingAlignmentAuditResult,
    *,
    audit_session_id: str = "",
    audit_transcript_start_line: int = 0,
    audit_transcript_end_line: int = 0,
    feedback_cycles: int = 0,
) -> str:
    digest = meeting_alignment_decision_digest(decision)
    payload = decision.model_dump(mode="json")
    payload["_service_audit"] = {
        "version": 1,
        "feedback_cycles": feedback_cycles,
        "candidate_sha256": digest,
        "result": audit.model_dump(mode="json"),
        "session_id": audit_session_id,
        "transcript_start_line": audit_transcript_start_line,
        "transcript_end_line": audit_transcript_end_line,
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def previous_meeting_audit_feedback(raw: str) -> tuple[MeetingAlignmentAuditFeedback | None, int]:
    try:
        payload = json.loads(raw)
        audit = payload.get("_service_audit") if isinstance(payload, dict) else None
        if not isinstance(audit, dict) or audit.get("version") != 1:
            return None, 0
        result = meeting_audit_result_from_record(audit.get("result"))
        cycles = int(audit.get("feedback_cycles", 0))
        if cycles < 0:
            return None, 0
        return (result.feedback if result.outcome == "return" else None), cycles
    except (TypeError, ValueError, json.JSONDecodeError):
        return None, 0


def meeting_decision_audit_is_approved(raw: str) -> bool:
    try:
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return False
        audit = payload.get("_service_audit")
        if not isinstance(audit, dict) or audit.get("version") != 1:
            return False
        decision_payload = {key: value for key, value in payload.items() if key != "_service_audit"}
        if "audience_scope" not in decision_payload and decision_payload.get("action") == "send":
            target = decision_payload.get("target")
            if isinstance(target, dict):
                target_kind = target.get("kind")
                if target_kind == "group":
                    decision_payload["audience_scope"] = "business"
                elif target_kind == "direct":
                    decision_payload["audience_scope"] = "personal"
        decision = MeetingAlignmentDecision.model_validate(decision_payload)
        digest = meeting_alignment_decision_digest(decision)
        result = meeting_audit_result_from_record(audit.get("result"), digest=digest)
        return audit.get("candidate_sha256") == digest and result.outcome == "approve"
    except (TypeError, ValueError, json.JSONDecodeError):
        return False


def load_persisted_meeting_alignment_decision(
    raw: str,
) -> tuple[MeetingAlignmentDecision, str]:
    """Load a stored decision and canonicalize the one retired scope omission.

    `audience_scope` is required for all current Agent output. Older stored send
    decisions predate that field, but their target kind already determines the
    same scope without re-analyzing the meeting: groups are business delivery
    and direct targets are personal delivery.
    """
    payload: Any = json.loads(raw)
    if not isinstance(payload, dict):
        raise ValueError("persisted meeting decision must be a JSON object")
    if "audience_scope" not in payload and payload.get("action") == "send":
        target = payload.get("target")
        if isinstance(target, dict):
            target_kind = target.get("kind")
            if target_kind == "group":
                payload["audience_scope"] = "business"
            elif target_kind == "direct":
                payload["audience_scope"] = "personal"
    audit = payload.pop("_service_audit", None)
    decision = MeetingAlignmentDecision.model_validate(payload)
    canonical_payload = decision.model_dump(mode="json")
    if audit is not None:
        canonical_payload["_service_audit"] = audit
    return decision, json.dumps(canonical_payload, ensure_ascii=False, separators=(",", ":"))


MeetingAlignmentQueueStatus = Literal[
    "waiting",
    "pending",
    "processing",
    "no_action",
    "ready_to_send",
    "sent",
    "retry",
    "failed",
    "quarantined",
    "skipped",
    "needs_human",
]


class MeetingAlignmentJob(StrictModel):
    id: int
    meeting_id: str
    title: str
    source_json: str
    participants_json: str
    ended_at: str
    eligible_at: str
    status: MeetingAlignmentQueueStatus
    attempts: int
    locked_at: str | None = None
    delivery_claim_token: str = ""
    available_at: str
    error: str
    decision_json: str
    target_kind: str
    target_id: str
    target_title: str
    mentions_json: str
    final_message: str
    send_result_json: str
    calendar_summary_status: str = "not_started"
    calendar_summary_result_json: str = "{}"
    created_at: str
    updated_at: str


class MeetingAlignmentRun(StrictModel):
    id: int
    task_id: int | None = None
    job_id: int | None = None
    codex_session_id: str
    codex_transcript_start_line: int
    codex_transcript_end_line: int
    decision_json: str
    audit_tool_events_json: str
    audit_summary: str
    status: str
    error: str
    created_at: str
    finished_at: str = ""
    updated_at: str = ""
    native_available: bool = False
    native_reason: str = "native_source_unavailable"
    tool_events_available: bool = False
    tool_events_reason: str = "native_source_unavailable"
