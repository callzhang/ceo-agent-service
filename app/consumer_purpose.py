"""Common purpose output, with action contracts selected before inference."""

from functools import lru_cache
from copy import deepcopy
from hashlib import sha256
import json
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, RootModel, ValidationInfo, field_validator, model_validator


class _Strict(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)


class Empty(_Strict):
    pass


class OATask(_Strict):
    process_instance_id: str = Field(min_length=1)
    task_id: str = Field(min_length=1)


class OAReturnTarget(OATask):
    target_activity_id: str = Field(min_length=1)


class OAAppendTarget(OATask):
    appender_user_id: str = Field(min_length=1)


class AppendPayload(_Strict):
    type: Literal['before', 'parallel']


class OAProcess(_Strict):
    process_instance_id: str = Field(min_length=1)


class OAMaterialTarget(OAProcess):
    file_id: str = Field(min_length=1)


class Remark(_Strict):
    remark: str = Field(min_length=1)


class ReturnPayload(Remark):
    revert_action: Literal['REVERT_FOR_APPROVAL', 'REVERT_FOR_RESUBMIT']


class Content(_Strict):
    content: str = Field(min_length=1)


class ReviewReason(_Strict):
    reason: str = Field(min_length=1)


class MessageTarget(_Strict):
    conversation_id: str = Field(min_length=1)
    message_id: str = Field(min_length=1)


class OAApprovalHandoff(_Strict):
    oa_process_instance_id: str = Field(
        min_length=1,
        description=(
            "Use only when the principal must act on the original OA approval itself. "
            "Provide the exact DingTalk process ID and its oa: or dingtalk-oa: evidence reference. "
            "Omit for advice, follow-up or other actions merely related to an approval."
        ),
    )


class PrincipalHandoff(RootModel[Empty | OAApprovalHandoff]):
    pass


def oa_handoff_evidence_ids(references: list[str]) -> set[str]:
    return {
        process_id
        for prefix, _, process_id in (reference.partition(":") for reference in references)
        if prefix in {"oa", "dingtalk-oa"}
        and process_id and process_id == process_id.strip() and ":" not in process_id
    }


class Emoji(_Strict):
    emoji: str = Field(min_length=1)


class HandoffOption(_Strict):
    """A one-time choice for the current principal handoff.

    This is deliberately separate from ``DecisionOption``.  A handoff choice
    changes the current run only.  It is evidence for the next revision and
    does not silently become a reusable task-class rule.
    """

    key: str = Field(min_length=1, max_length=64)
    label: str = Field(min_length=1, max_length=120)
    instruction: str = Field(min_length=1, max_length=500)
    consequence: str = Field(min_length=1, max_length=500)


AUTHENTICATION_HANDOFF = "handoff_authentication"
EMAIL_APPROVAL_HANDOFF = "handoff_email_approval"
PRINCIPAL_HANDOFF = "handoff_principal"
OPERATOR_HANDOFF_ACTIONS = (AUTHENTICATION_HANDOFF, EMAIL_APPROVAL_HANDOFF, PRINCIPAL_HANDOFF)


def action_contracts(purpose: str):
    from app.agent_contracts import ConsumerProposal

    common = {
        'plan': (Empty, ConsumerProposal, '', ''),
        'no_action': (Empty, Empty, '', ''),
        'retry': (Empty, Empty, '', ''),
        # These two use the existing typed assessment/decision metadata.
        'failed': (Empty, Empty, '', ''),
        'needs_human': (Empty, Empty, '', ''),
    }
    if purpose == 'oa':
        return {**common,
            'approve': (OATask, Remark, 'dingtalk-oa', 'approve'),
            'return': (OAReturnTarget, ReturnPayload, 'dingtalk-oa', 'revert_task'),
            'add_approver': (OAAppendTarget, AppendPayload, 'dingtalk-oa', 'append_task'),
            'comment': (OAProcess, Content, 'dingtalk-oa', 'comment'),
            'request_access': (OAMaterialTarget, Content, 'dingtalk-oa', 'comment'),
        }
    if purpose == 'general':
        return {**common,
            'reply': (MessageTarget, Content, 'dingtalk-chat', 'reply_to_message'),
            'react': (MessageTarget, Emoji, 'dingtalk-chat', 'add_message_emoji'),
            AUTHENTICATION_HANDOFF: (MessageTarget, Empty, '', ''),
            EMAIL_APPROVAL_HANDOFF: (MessageTarget, Empty, '', ''),
            PRINCIPAL_HANDOFF: (MessageTarget, PrincipalHandoff, '', ''),
            'request_access': (MessageTarget, Content, 'dingtalk-chat', 'reply_to_message'),
            'request_oa_review': (OAProcess, ReviewReason, 'dingtalk-oa', 'request_review'),
        }
    raise ValueError(f'unknown Consumer purpose: {purpose}')


@lru_cache(maxsize=128)
def _action_model_schema(definition):
    return definition.model_json_schema(ref_template='#/$defs/{model}')


def _purpose_schema(schema, model):
    definitions = action_contracts(model.purpose)
    schema['properties']['action']['enum'] = list(definitions)
    branches = []
    for name, (target, payload, _, _) in definitions.items():
        fields = {'action': {'const': name}}
        for field, definition in [('target', target), ('payload', payload)]:
            shape = deepcopy(_action_model_schema(definition))
            schema.setdefault('$defs', {}).update(shape.pop('$defs', {}))
            fields[field] = shape
        if name == 'retry' or name in OPERATOR_HANDOFF_ACTIONS:
            fields['evidence_refs'] = {'minItems': 1}
        if name in OPERATOR_HANDOFF_ACTIONS:
            fields['handoff_options'] = {
                'type': 'array', 'minItems': 1, 'maxItems': 3,
                'items': {'$ref': '#/$defs/HandoffOption'},
            }
            schema.setdefault('$defs', {})['HandoffOption'] = HandoffOption.model_json_schema()
        required = ['action', 'target', 'payload']
        if name in OPERATOR_HANDOFF_ACTIONS:
            required.append('handoff_options')
        branches.append({'properties': fields, 'required': required})
    schema['allOf'] = [{'oneOf': branches}]


class ConsumerPurposeOutput(_Strict):
    purpose: ClassVar[str] = 'general'

    action: str = Field(min_length=1)
    reason: str = Field(min_length=1)
    target: dict[str, JsonValue]
    payload: dict[str, JsonValue]
    evidence_refs: list[str] = Field(
        description=(
            "Required on every purpose output. List the source or artifact "
            "references supporting this action when available; use an empty "
            "list when none apply. For retry, include at least one reference "
            "that verifies the access request. A handoff_* action must include "
            "the original trigger message as message:<message_id>."
        )
    )
    handoff_options: list[HandoffOption] = Field(default_factory=list, max_length=3)

    @classmethod
    def model_json_schema(cls, **kwargs):
        schema = super().model_json_schema(**kwargs)
        _purpose_schema(schema, cls)
        return schema

    @field_validator('target', 'payload')
    @classmethod
    def validate_action_fields(cls, value, info: ValidationInfo):
        definition = action_contracts(cls.purpose).get(info.data.get('action'))
        if definition is not None:
            target_model, payload_model, _, _ = definition
            field_model = {'target': target_model, 'payload': payload_model}[info.field_name]
            field_model.model_validate(value)
        return value

    @model_validator(mode='after')
    def validate_action(self):
        definition = action_contracts(self.purpose).get(self.action)
        if definition is None:
            raise ValueError(f'action {self.action!r} is not available for {self.purpose}')
        if any(not ref.strip() for ref in self.evidence_refs):
            raise ValueError('evidence references must be nonempty')
        if self.action == 'retry' and not self.evidence_refs:
            raise ValueError('retry requires verified request evidence')
        if self.action in OPERATOR_HANDOFF_ACTIONS and not self.evidence_refs:
            raise ValueError('operator handoff requires the original message as evidence')
        if self.action in OPERATOR_HANDOFF_ACTIONS:
            if not 1 <= len(self.handoff_options) <= 3:
                raise ValueError('operator handoff requires one to three current-instance options')
            keys = [option.key for option in self.handoff_options]
            if len(keys) != len(set(keys)):
                raise ValueError('handoff option keys must be unique')
        elif self.handoff_options:
            raise ValueError('handoff_options are only valid for operator handoff')
        if self.action == PRINCIPAL_HANDOFF:
            process_id = self.payload.get('oa_process_instance_id')
            if process_id is not None and oa_handoff_evidence_ids(self.evidence_refs) != {process_id}:
                raise ValueError('OA handoff requires one exact OA evidence reference')
        return self

    def to_proposal(self):
        from app.agent_contracts import ConsumerProposal

        if self.action == 'plan':
            return ConsumerProposal.model_validate(self.payload)
        _, _, capability, operation = action_contracts(self.purpose)[self.action]
        if not capability:
            return None
        identity = sha256(json.dumps(
            [capability, operation, self.action, self.target],
            ensure_ascii=False, sort_keys=True, separators=(',', ':'),
        ).encode()).hexdigest()[:24]
        return ConsumerProposal.model_validate({
            'objective': self.reason,
            'actions': [{'description': self.reason, 'action_identity': identity,
                         'capability': capability, 'operation': operation,
                         'target': self.target, 'payload': self.payload}],
            'sourced_facts': [], 'authored_judgment': self.reason,
        })


@lru_cache
def purpose_output_model(purpose: str):
    action_contracts(purpose)
    return type(f'{purpose.title()}PurposeOutput', (ConsumerPurposeOutput,), {'purpose': purpose})


def purpose_for_context(context, task=None) -> str:
    if ((task is not None and task.oa_url)
            or 'dingtalk-oa-approval' in context.skill_names
            or context.required_proposal_action.get('capability') == 'dingtalk-oa'):
        return 'oa'
    return 'general'
