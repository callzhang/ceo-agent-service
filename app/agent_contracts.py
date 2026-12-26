from enum import StrEnum
from math import isfinite
from pathlib import Path
from typing import Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    JsonValue,
    StrictInt,
    StrictStr,
    ValidationInfo,
    field_validator,
    model_validator,
    model_serializer,
)

from app.agent_result import AgentError
from app.decision_quality import require_needs_human_decision_quality
from app.consumer_purpose import HandoffOption, OPERATOR_HANDOFF_ACTIONS


class RiskLevel(StrEnum):
    """Estimated consequence if the proposed result is acted on incorrectly."""

    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"


def _decision_option_json_schema(schema: dict[str, object]) -> None:
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return
    properties["applies_to"] = {
        "const": "task_class",
        "description": "Human feedback chooses a reusable rule for this task class, not this instance's action.",
        "type": "string",
    }
    required = schema.setdefault("required", [])
    if isinstance(required, list) and "applies_to" not in required:
        required.append("applies_to")
    schema["oneOf"] = [
        {
            "properties": {
                "plan": {"type": "object"},
                "terminal_outcome": {"type": "null"},
                "reason": {"type": "null"},
            },
            "required": ["plan"],
        },
        {
            "properties": {
                "plan": {"type": "null"},
                "terminal_outcome": {"const": "skipped"},
                "reason": {"type": "string", "minLength": 1},
            },
            "required": ["terminal_outcome", "reason"],
        },
    ]


def _consumer_result_json_schema(schema: dict[str, object]) -> None:
    required = schema.setdefault("required", [])
    for field in ("risk", "confidence", "rule_coverage", "information_completeness"):
        if field not in required:
            required.append(field)
    schema["oneOf"] = [
        {
            "type": "object",
            "properties": {
                "outcome": {"const": "proposal"},
                "proposal": {"type": "object"},
                "decision_options": {"type": "array", "maxItems": 0},
                "handoff_options": {"type": "array", "maxItems": 0},
                "requested_input": {"type": "null"},
                "needs_human_reason": {"type": "null"},
                "decision_basis": {"type": "null"},
            },
        },
        {
            "type": "object",
            "properties": {
                "outcome": {
                    "enum": ["no_action", "failed", "retry"],
                },
                "proposal": {"type": "null"},
                "decision_options": {"type": "array", "maxItems": 0},
                "handoff_options": {"type": "array", "maxItems": 0},
                "requested_input": {"type": "null"},
                "needs_human_reason": {"type": "null"},
                "decision_basis": {"type": "null"},
            },
        },
        {
            "type": "object",
            "properties": {
                "outcome": {"const": "needs_human"},
                "proposal": {"type": "null"},
                "decision_options": {"type": "array", "minItems": 2, "maxItems": 4},
                "handoff_options": {"type": "array", "maxItems": 0},
                "requested_input": {"type": "null"},
                "needs_human_reason": {"type": "string", "minLength": 1, "maxLength": 100},
                "decision_basis": {"type": "object"},
            },
            "required": [
                "outcome",
                "proposal",
                "decision_options",
                "requested_input",
                "needs_human_reason",
                "decision_basis",
            ],
        },
    ]
def _audit_result_json_schema(schema: dict[str, object]) -> None:
    required = schema.setdefault("required", [])
    for field in ("risk", "confidence", "rule_coverage", "information_completeness"):
        if field not in required:
            required.append(field)
    schema["oneOf"] = [
        {"properties": {"outcome": {"const": outcome}, "feedback": {"type": feedback_type}}}
        for outcome, feedback_type in (("approve", "null"), ("return", "object"), ("reject", "object"), ("failed", "null"))
    ]


class ConsumerOutcome(StrEnum):
    PROPOSAL = "proposal"
    RETRY = "retry"
    NO_ACTION = "no_action"
    NEEDS_HUMAN = "needs_human"  # legacy wire name; semantically a policy gap
    FAILED = "failed"


# Task channels whose reviewed candidates may send a DingTalk message through
# the service-owned path: DingTalk conversations, and scheduled tasks that
# notify Derek (the CEO daily report sends him its summary, Derek 2026-09-24).
DINGTALK_MESSAGE_CHANNELS = frozenset({"dingtalk", "scheduled"})


def dingtalk_chat_delivery(operation: str) -> Literal["reply", "group", "direct"]:
    """How a `dingtalk-chat` action is delivered, read from its operation name.

    Consumers name the same operation more than twenty ways (`reply`,
    `messages-reply`, `reply_to_message`, `dws chat +messages-reply`, ...).
    Task 384694 proposed a group reply as `reply_to_message`; the executor only
    knew three spellings, so Audit was refused six times with
    `dingtalk_message_action_unsupported` and the task failed. Every place that
    routes a chat action asks this one function instead of keeping its own set.
    """

    name = operation.strip().lower()
    if "reply" in name:
        return "reply"
    if "group" in name:
        return "group"
    return "direct"


_OA_ACTION_TARGET_FIELDS = {
    "approve": ("process_instance_id", "task_id"),
    "reject": ("process_instance_id", "task_id"),
    "revert_task": ("process_instance_id", "task_id", "target_activity_id"),
    "redirect_task": ("process_instance_id", "task_id", "to_actioner_id"),
    "append_task": ("process_instance_id", "task_id", "appender_user_id"),
    "comment": ("process_instance_id",),
    "request_review": ("process_instance_id",),
}

DINGTALK_MESSAGE_OPERATIONS = frozenset({
    "reply_to_message", "send_message", "send_group_message", "send_direct_message",
})

DINGTALK_MESSAGE_IDENTIFIER_FIELDS = (
    "conversation_id", "message_id", "source_message_id", "open_dingtalk_id",
    "user_id", "recipient_open_dingtalk_id", "sender_open_dingtalk_id",
    "verified_participant_open_dingtalk_id",
)


def _proposed_action_json_schema(schema: dict[str, object]) -> None:
    schema["allOf"] = [
        {
            "if": {
                "properties": {
                    "capability": {"const": "dingtalk-oa"},
                    "operation": {"enum": [
                        operation for operation, fields in _OA_ACTION_TARGET_FIELDS.items()
                        if field in fields
                    ]},
                },
                "required": ["capability", "operation"],
            },
            "then": {
                "properties": {
                    "target": {
                        "properties": {field: {"type": "string", "pattern": r"\S"}},
                        "required": [field],
                    },
                },
            },
        }
        for field in ("process_instance_id", "task_id", "target_activity_id", "to_actioner_id", "appender_user_id")
    ]
    schema["allOf"].append({
        "if": {"properties": {"capability": {"const": "dingtalk-chat"}},
               "required": ["capability"]},
        "then": {"properties": {"target": {"properties": {
            field: {"type": ["string", "null"], "pattern": r"\S"}
            for field in DINGTALK_MESSAGE_IDENTIFIER_FIELDS
        }}}},
    })


class ProposedAction(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_proposed_action_json_schema)

    description: str = Field(min_length=1)
    action_identity: str = Field(min_length=1)
    capability: str = Field(min_length=1)
    operation: str = Field(min_length=1)
    target: dict[str, JsonValue] = Field(min_length=1)
    payload: dict[str, JsonValue]
    # Whether performing this action changes anything outside the service.
    # `capability` and `operation` cannot answer that: they are free text, and
    # one September month spelled chat four ways and wrote `no-op`,
    # `accept_already_confirmed` and `event get verification` as operations. The
    # proposer states it here instead, before anyone knows whether the effect
    # will happen, and the evidence gate asks for a provider receipt only for
    # actions that claim one. It defaults to `external` so an action that says
    # nothing is still held to evidence.
    effect: Literal["external", "none"] = Field(
        default="external",
        description=(
            "Use external for an action that changes provider state, including "
            "sending a message. Use none for verification and local actions "
            "such as preparing a WeChat reply draft."
        ),
    )

    @model_validator(mode="after")
    def validate_dingtalk_message_target(self) -> "ProposedAction":
        if self.capability == "dingtang-okr" and self.operation == "score_kr":
            required_target = {
                "period_id", "objective_id", "batch_id", "kr_id", "evaluator_user_id"
            }
            if set(self.target) != required_target or any(
                not isinstance(self.target[key], str) or not self.target[key].strip()
                for key in required_target
            ):
                raise ValueError("dingtang-okr score_kr needs exact provider target IDs")
            score = self.payload.get("score")
            description = self.payload.get("score_description")
            if (
                set(self.payload) != {"score", "score_description"}
                or type(score) not in (int, float)
                or not isfinite(score)
                or not 0 <= score <= 1
                or not isinstance(description, str)
                or not description.strip()
                or self.effect != "external"
            ):
                raise ValueError("dingtang-okr score_kr needs a 0-1 score and description")
        if self.capability == "dingtalk-oa":
            for field in _OA_ACTION_TARGET_FIELDS.get(self.operation, ()):
                value = self.target.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"dingtalk-oa {self.operation} requires target.{field} as a nonempty string")
            remark = self.payload.get("remark")
            if self.operation in {"approve", "reject"} and (
                not isinstance(remark, str) or not remark.strip()
            ):
                raise ValueError(f"dingtalk-oa {self.operation} requires payload.remark as a nonempty string")
            if self.operation == "append_task" and self.payload.get("type") not in ("before", "parallel"):
                raise ValueError("dingtalk-oa append_task requires payload.type of before or parallel")
            reason = self.payload.get("reason")
            if self.operation == "request_review" and (
                set(self.payload) != {"reason"} or not isinstance(reason, str) or not reason.strip()
            ):
                raise ValueError("dingtalk-oa request_review requires exactly payload.reason as a nonempty string")
        if self.capability == "wechat" and self.operation in {"send_message", "prepare_reply"}:
            from app.wechat.standard_review import SEND_TARGET_FIELDS

            if self.operation == "prepare_reply" and set(self.target) != set(SEND_TARGET_FIELDS):
                raise ValueError("wechat prepare_reply requires exactly the task-bound target fields")
            for field in SEND_TARGET_FIELDS:
                value = self.target.get(field)
                if not isinstance(value, str) or not value.strip():
                    raise ValueError(f"wechat {self.operation} requires target.{field} as a nonempty string")
            if self.target.get("target_type") not in ("direct", "group"):
                raise ValueError(f"wechat {self.operation} target_type must be direct or group")
            text = self.payload.get("text")
            if set(self.payload) != {"text"} or not isinstance(text, str) or not text.strip():
                raise ValueError(f"wechat {self.operation} requires exactly payload.text as a nonempty string")
        if self.capability == "dingtalk-doc" and self.operation == "create_document":
            content = self.payload.get("content")
            if not isinstance(content, str) or not content.strip():
                raise ValueError("dingtalk-doc create_document requires payload.content")
        if self.capability != "dingtalk-chat":
            return self
        if self.operation in DINGTALK_MESSAGE_OPERATIONS and not any(
            isinstance(self.payload.get(key), str) and self.payload[key].strip()
            for key in ("content", "text", "reply_text")
        ):
            # Tasks 423015 and 422820: a reply_to_message carrying
            # {"no_reply": true} passed Audit and failed only when the
            # executor found no prepared message to send.
            raise ValueError(
                f"dingtalk-chat {self.operation} requires the message text in payload.content; "
                "to send nothing, propose no message action"
            )
        if self.operation == "send_file":
            if (len(self.target) != 1
                    or not set(self.target) <= {"conversation_id", "user_id", "open_dingtalk_id"}
                    or any(not isinstance(value, str) or not value.strip() for value in self.target.values())):
                raise ValueError("DingTalk file requires exactly one stable destination")
            name, digest = self.payload.get("name"), self.payload.get("sha256")
            if (set(self.payload) != {"name", "sha256"} or self.effect != "external"
                    or not isinstance(name, str) or not name or name in {".", ".."}
                    or Path(name).name != name or "\\" in name or "\x00" in name
                    or name.startswith(".task-artifact-") or len(name) > 255
                    or not isinstance(digest, str) or len(digest) != 64
                    or any(char not in "0123456789abcdef" for char in digest)):
                raise ValueError("DingTalk file requires task artifact name and exact SHA-256")
        if {"open_conversation_id", "reply_to_message_id"}.intersection(self.target):
            raise ValueError(
                "DingTalk proposal targets use conversation_id and message_id"
            )
        conversation_id = str(self.target.get("conversation_id") or "").strip()
        message_id = str(
            self.target.get("message_id") or self.target.get("source_message_id") or ""
        ).strip()
        recipient = str(
            self.target.get("open_dingtalk_id")
            or self.target.get("user_id")
            or self.target.get("recipient_open_dingtalk_id")
            or self.target.get("sender_open_dingtalk_id")
            or self.target.get("verified_participant_open_dingtalk_id")
            or ""
        ).strip()
        delivery = dingtalk_chat_delivery(self.operation)
        if delivery == "group" and not conversation_id:
            raise ValueError("DingTalk group target requires conversation_id")
        if delivery == "reply" and not (conversation_id and message_id):
            raise ValueError(
                "DingTalk reply target requires conversation_id and message_id"
            )
        if (
            self.operation
            in {
                "send_direct_message",
                "send_message_to_source_conversation",
            }
            and not recipient
        ):
            raise ValueError("DingTalk direct target requires a stable recipient id")
        return self


# Fields outside the ProposedAction schema that new proposals and older
# approved actions must supply before use.
_ACTION_REQUIRED_STRINGS = {
    ("dingtalk-oa", "revert_task"): (
        ("oa_revert_parameters_missing", ("payload.revert_action", "payload.remark")),
    ),
    ("dingtalk-oa", "comment"): (
        ("oa_comment_parameters_invalid", ("payload.content",)),
    ),
    ("dingtalk-doc", "create_document"): (
        ("document_creation_parameters_invalid", ("target.name",)),
    ),
    ("dingtalk-doc", "create_doc_comment"): (
        ("document_comment_parameters_invalid", ("target.node_id", "payload.content")),
    ),
    ("dingtalk-chat", "add_message_emoji"): (
        ("reaction_target_invalid", ("target.conversation_id", "target.message_id")),
        ("emoji_missing", ("payload.emoji",)),
    ),
    ("dingtalk-chat", "add_message_text_emotion"): (
        ("reaction_target_invalid", ("target.conversation_id", "target.message_id")),
        ("text_emotion_parameters_invalid", ("payload.text", "payload.emotion_id", "payload.emotion_name", "payload.background_id")),
    ),
    ("dingtalk-chat", "create_message_text_emotion"): (
        ("text_emotion_creation_parameters_invalid", ("payload.text", "payload.emotion_name")),
    ),
    ("dingtalk-calendar", "respond_calendar_event"): (
        ("calendar_response_identity_missing_or_invalid", ("target.event_id",)),
    ),
}


def static_action_field_error(action: ProposedAction) -> tuple[str, str] | None:
    """Return the stable execution reason and a field-specific correction."""
    pair = action.capability, action.operation
    description = "/".join(pair)

    def nonblank(value: JsonValue) -> bool:
        return isinstance(value, str) and bool(value.strip())

    for code, paths in _ACTION_REQUIRED_STRINGS.get(pair, ()):
        for path in paths:
            section, field = path.split(".")
            values = action.target if section == "target" else action.payload
            if not nonblank(values.get(field)):
                return code, f"{description} requires {path} as a nonempty string"
    if pair == ("dingtalk-doc", "create_document") and set(action.target) != {"name"}:
        return "document_creation_parameters_invalid", f"{description} requires exactly target.name"
    if pair == ("dingtalk-chat", "create_message_text_emotion") and (
        action.target != {"resource": "text_emotion_template"}
        or not isinstance(action.payload.get("background_id", ""), str)
    ):
        return "text_emotion_creation_parameters_invalid", (
            f"{description} requires target {{resource: text_emotion_template}} and a string payload.background_id"
        )
    if pair == ("dingtalk-calendar", "respond_calendar_event"):
        from app.dingtalk_models import DINGTALK_CALENDAR_RESPONSE_STATUSES

        if action.payload.get("response_status") not in DINGTALK_CALENDAR_RESPONSE_STATUSES:
            allowed = ", ".join(DINGTALK_CALENDAR_RESPONSE_STATUSES)
            return "calendar_response_identity_missing_or_invalid", (
                f"{description} payload.response_status must be one of: {allowed}"
            )
    if action.capability == "dingtalk-chat" and action.operation in {
        "send_message", "send_direct_message", "send_group_message"
    }:
        destinations = (
            ("conversation_id",) if action.operation == "send_group_message"
            else ("user_id", "open_dingtalk_id") if action.operation == "send_direct_message"
            else ("conversation_id", "user_id", "open_dingtalk_id")
        )
        if not any(nonblank(action.target.get(field)) for field in destinations):
            fields = ", ".join(f"target.{field}" for field in destinations)
            return "exact_message_target_missing", f"{description} requires one of {fields}"
    return None


class ProposalFact(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    assertion: str = Field(min_length=1)
    references: tuple[str, ...] = Field(min_length=1)

    @field_validator("references", mode="before")
    @classmethod
    def accept_json_array(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class ConsumerProposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    objective: str = Field(min_length=1)
    actions: tuple[ProposedAction, ...] = Field(min_length=1)
    sourced_facts: tuple[ProposalFact, ...]
    authored_judgment: str

    @field_validator("actions", "sourced_facts", mode="before")
    @classmethod
    def accept_json_arrays(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def validate_action_identities(self) -> "ConsumerProposal":
        identities = [action.action_identity for action in self.actions]
        if len(identities) != len(set(identities)):
            raise ValueError("action_identity must be unique within a proposal")
        return self


class DecisionOption(BaseModel):
    """One reusable rule choice for a class of business tasks."""

    model_config = ConfigDict(
        extra="forbid", strict=True,
        json_schema_extra=_decision_option_json_schema,
    )

    key: str = Field(min_length=1)
    label: str = Field(min_length=1)
    instruction: str = Field(min_length=1)
    consequence: str = Field(min_length=1)
    applies_to: Literal["task_class"] | None = Field(
        default=None,
        description="New human feedback must explicitly choose a reusable rule for this task class.",
    )
    plan: ConsumerProposal | None = None
    terminal_outcome: Literal["skipped"] | None = None
    reason: str | None = None

    @model_validator(mode="after")
    def validate_branch(self) -> "DecisionOption":
        if (self.plan is None) == (self.terminal_outcome is None):
            raise ValueError("option requires exactly one plan or terminal outcome")
        if self.terminal_outcome is not None and not self.reason:
            raise ValueError("terminal outcome requires a reason")
        if self.plan is not None and self.reason is not None:
            raise ValueError("reason is only valid for terminal outcome")
        return self


class DecisionBasis(BaseModel):
    """The compact evidence chain a person needs to assess an escalation."""

    model_config = ConfigDict(extra="forbid", strict=True)

    verified_facts: tuple[ProposalFact, ...] = Field(min_length=1)
    rule_evidence: tuple[ProposalFact, ...] = Field(min_length=1)
    quality_explanation: str = Field(min_length=1)
    no_external_action_evidence: tuple[ProposalFact, ...] = Field(min_length=1)
    conclusion: str = Field(min_length=1)

    @field_validator(
        "verified_facts",
        "rule_evidence",
        "no_external_action_evidence",
        mode="before",
    )
    @classmethod
    def accept_json_arrays(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class AuthorizationPlan(BaseModel):
    """One bounded, externally effective action awaiting a human decision."""

    model_config = ConfigDict(extra="forbid", strict=True)

    summary: str = Field(min_length=1)
    primary_action: ProposedAction
    follow_up_actions: tuple[ProposedAction, ...] = ()
    side_effects: tuple[str, ...] = Field(min_length=1)
    will_not_do: tuple[str, ...] = Field(min_length=1)
    readback: tuple[str, ...] = Field(min_length=1)

    @field_validator(
        "follow_up_actions",
        "side_effects",
        "will_not_do",
        "readback",
        mode="before",
    )
    @classmethod
    def accept_json_arrays(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def validate_explicit_external_action(self) -> "AuthorizationPlan":
        if self.summary != self.primary_action.description:
            raise ValueError("authorization plan summary must name the primary action")
        if self.primary_action.effect != "external":
            raise ValueError("authorization plan primary action must be external")
        action_ids = [self.primary_action.action_identity] + [
            action.action_identity for action in self.follow_up_actions
        ]
        if len(action_ids) != len(set(action_ids)):
            raise ValueError("authorization plan action identities must be unique")
        return self


class ReviewedSourceBinding(BaseModel):
    """Provider facts captured by the service before the candidate is reviewed."""
    model_config = ConfigDict(extra="forbid", strict=True)
    provider: Literal["task_context", "dingtalk-oa", "dingtalk-doc", "dingtalk-message-resource"]
    object_ref: str = Field(min_length=1)
    value: JsonValue


class ConsumerAgentResult(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        strict=True,
        json_schema_extra=_consumer_result_json_schema,
    )

    outcome: ConsumerOutcome
    summary: str = Field(min_length=1)
    proposal: ConsumerProposal | None
    decision_options: tuple[DecisionOption, ...] = ()
    handoff_options: tuple[HandoffOption, ...] = ()
    error: AgentError
    risk: RiskLevel
    confidence: float = Field(ge=0.0, le=1.0)
    rule_coverage: float = Field(ge=0.0, le=1.0)
    information_completeness: float = Field(ge=0.0, le=1.0)
    # Historical persisted results remain readable; new model output is bounded
    # by ConsumerAgentWireResult and the transport JSON Schema.
    needs_human_reason: str | None = None
    decision_basis: DecisionBasis | None = None
    requested_input: str | None = None
    stage_index: int = Field(default=0, ge=0)
    predecessor_review_id: int | None = Field(default=None, ge=1)
    continue_after_execution: bool = False
    purpose_output: dict[str, JsonValue] | None = None
    source_bindings: tuple[ReviewedSourceBinding, ...] = ()
    # Results stored while the system wrote task memories still carry this
    # field; it is read and dropped. The Agent writes Memory itself now.
    durable_memories: tuple[JsonValue, ...] = Field(default=(), exclude=True)

    @model_serializer(mode="wrap")
    def serialize_purpose_metadata(self, handler):
        data = handler(self)
        if self.purpose_output is None:
            data.pop("purpose_output", None)
        return data

    @field_validator("outcome", mode="before")
    @classmethod
    def accept_json_outcome(cls, value: object) -> object:
        return ConsumerOutcome(value) if isinstance(value, str) else value

    @field_validator("risk", mode="before")
    @classmethod
    def accept_json_risk(cls, value: object) -> object:
        return RiskLevel(value) if isinstance(value, str) else value

    @field_validator("decision_options", "handoff_options", "durable_memories", "source_bindings", mode="before")
    @classmethod
    def accept_json_decision_options(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def validate_payload(self, info: ValidationInfo) -> "ConsumerAgentResult":
        if self.stage_index == 0 and self.predecessor_review_id is not None:
            raise ValueError("stage_index=0 requires predecessor_review_id=null")
        if self.stage_index > 0 and self.predecessor_review_id is None:
            raise ValueError("stage_index>0 requires predecessor_review_id")
        if (self.outcome is ConsumerOutcome.PROPOSAL) != (self.proposal is not None):
            raise ValueError("proposal is required only for proposal outcome")
        if self.outcome is ConsumerOutcome.NEEDS_HUMAN:
            persisted_evidence = (info.context or {}).get("persisted_evidence", False)
            if not persisted_evidence:
                require_needs_human_decision_quality(
                    risk=self.risk,
                    confidence=self.confidence,
                    rule_coverage=self.rule_coverage,
                    information_completeness=self.information_completeness,
                )
            has_task_class_choices = (
                2 <= len(self.decision_options) <= 4
                and self.requested_input is None
                and all(option.applies_to == "task_class" for option in self.decision_options)
            )
            is_legacy_persisted_question = (
                persisted_evidence and not self.decision_options and bool(self.requested_input)
            )
            is_legacy_persisted_instance_decision = (
                persisted_evidence
                and 2 <= len(self.decision_options) <= 4
                and self.requested_input is None
                and all(option.applies_to is None for option in self.decision_options)
            )
            if not (
                has_task_class_choices
                or is_legacy_persisted_question
                or is_legacy_persisted_instance_decision
            ):
                raise ValueError("needs_human requires two to four task-class options")
            keys = [option.key for option in self.decision_options]
            if len(keys) != len(set(keys)):
                raise ValueError("decision option keys must be unique")
            if not self.needs_human_reason:
                raise ValueError("needs_human_reason is required for needs_human")
            if self.decision_basis is None:
                raise ValueError("decision_basis is required for needs_human")
            if self.error.code or self.error.retryable or self.error.authorization_required:
                raise ValueError("needs_human cannot carry a technical error")
            if self.continue_after_execution:
                raise ValueError("needs_human cannot continue after execution")
        elif self.decision_options:
            raise ValueError("decision options are only valid for needs_human")
        elif any(
            value is not None
            for value in (
                self.needs_human_reason,
                self.decision_basis,
                self.requested_input,
            )
        ):
            raise ValueError("needs_human fields are only valid for needs_human")
        action = (self.purpose_output or {}).get("action")
        if action in OPERATOR_HANDOFF_ACTIONS:
            persisted_evidence = (info.context or {}).get("persisted_evidence", False)
            if persisted_evidence and not self.handoff_options:
                return self
            if not 1 <= len(self.handoff_options) <= 3:
                raise ValueError("operator handoff requires one to three current-instance options")
            if len({option.key for option in self.handoff_options}) != len(self.handoff_options):
                raise ValueError("handoff option keys must be unique")
        elif self.handoff_options:
            raise ValueError("handoff options are only valid for operator handoff")
        if self.outcome is ConsumerOutcome.RETRY:
            if not self.purpose_output or self.purpose_output.get("action") != "retry":
                raise ValueError("retry requires a purpose retry output")
            if self.error.code:
                raise ValueError("purpose retry is not a technical error")
        if self.continue_after_execution and self.outcome is not ConsumerOutcome.PROPOSAL:
            raise ValueError("only a proposal can continue after execution")
        return self


def parse_persisted_consumer_result(
    value: str | bytes | dict[str, object],
) -> ConsumerAgentResult:
    """Read a result admitted and persisted by an earlier runtime.

    The score gate governs admission of new model output. It must not rewrite
    historical candidates while recovering a reviewed action, comparing a
    rejected parent, or reconstructing its recorded outcome. New candidates
    still pass the gate before persistence and Audit review.
    """
    context = {"persisted_evidence": True}
    if isinstance(value, (str, bytes)):
        return ConsumerAgentResult.model_validate_json(value, context=context)
    return ConsumerAgentResult.model_validate(value, context=context)


class AuditOutcome(StrEnum):
    APPROVE = "approve"
    RETURN = "return"
    REJECT = "reject"
    FAILED = "failed"


def json_value_type(value: JsonValue) -> str:
    if value is None:
        return "null"
    if type(value) is bool:
        return "boolean"
    if type(value) in (int, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    raise ValueError("value is not a JSON value")


class CandidateFieldAssertion(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    path: tuple[StrictStr | StrictInt, ...] = Field(min_length=1)
    value: JsonValue
    json_type: Literal["null", "boolean", "number", "string", "array", "object"]

    @field_validator("path", mode="before")
    @classmethod
    def accept_json_path(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value


class AuditFeedback(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    rule: str = Field(min_length=1)
    observation: str = Field(min_length=1)
    requested_revision: str = Field(min_length=1)
    observation_basis: Literal["business", "candidate_fields"] = Field(default="business",
        description="Use candidate_fields for claims about current candidate JSON values, types or paths; business for policy, authority and source judgments.")
    candidate_field_assertions: tuple[CandidateFieldAssertion, ...] = Field(default=(),
        description="For candidate_fields, supply the exact candidate-relative path, literal value and JSON type; System checks these before adopting feedback.")

    @field_validator("candidate_field_assertions", mode="before")
    @classmethod
    def accept_json_assertions(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def require_candidate_field_evidence(self) -> "AuditFeedback":
        if self.observation_basis == "candidate_fields" and not self.candidate_field_assertions:
            raise ValueError("candidate field feedback requires field assertions")
        return self


class AuditExternalResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    operation_id: str = Field(min_length=1)
    live_result_reference: dict[str, JsonValue]


class AuditAgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, json_schema_extra=_audit_result_json_schema)

    outcome: AuditOutcome
    summary: str = Field(min_length=1)
    proposal_revision: int = Field(ge=0)
    candidate_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    evidence_refs: tuple[str, ...] = ()
    feedback: AuditFeedback | None
    error: AgentError
    risk: RiskLevel
    confidence: float = Field(ge=0.0, le=1.0)
    rule_coverage: float = Field(ge=0.0, le=1.0)
    information_completeness: float = Field(ge=0.0, le=1.0)

    @field_validator("outcome", mode="before")
    @classmethod
    def accept_json_outcome(cls, value: object) -> object:
        return AuditOutcome(value) if isinstance(value, str) else value

    @field_validator("risk", mode="before")
    @classmethod
    def accept_json_risk(cls, value: object) -> object:
        return RiskLevel(value) if isinstance(value, str) else value

    @field_validator("evidence_refs", mode="before")
    @classmethod
    def accept_json_evidence_refs(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value

    @model_validator(mode="after")
    def validate_review(self) -> "AuditAgentResult":
        if self.outcome in (AuditOutcome.RETURN, AuditOutcome.REJECT):
            if self.feedback is None:
                raise ValueError("return or reject requires feedback")
        elif self.feedback is not None:
            raise ValueError("feedback is only valid for return or reject")
        return self


class SystemExecutionResult(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    outcome: Literal["executed", "skipped", "failed", "dry_run"]
    summary: str = Field(min_length=1)
    error: AgentError = Field(default_factory=lambda: AgentError(
        code="", retryable=False, authorization_required=False
    ))
    external_result: AuditExternalResult | None = None
    completed_action_keys: tuple[str, ...] = ()

    @field_validator("completed_action_keys", mode="before")
    @classmethod
    def accept_json_action_keys(cls, value: object) -> object:
        return tuple(value) if isinstance(value, list) else value
