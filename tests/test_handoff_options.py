import pytest
from pydantic import ValidationError

from app.agent_contracts import ConsumerAgentResult
from app.agent_wire_contracts import ConsumerAgentWireResult


def _wire(action='handoff_principal', options=None):
    value = {
        'summary': '当前事项需要本人决定', 'error_code': None,
        'error_retryable': False, 'error_authorization_required': False,
        'risk': 'high', 'confidence': .9, 'rule_coverage': .9,
        'information_completeness': .9, 'action': action,
        'reason': '需要本人选择', 'target': {'conversation_id': 'c', 'message_id': 'm'},
        'payload': {}, 'evidence_refs': ['message:m'],
        'decision_options': [], 'requested_input': None,
        'needs_human_reason': None, 'decision_basis': None,
    }
    if options is not None:
        value['handoff_options'] = options
    return value


def test_handoff_requires_one_to_three_current_options():
    with pytest.raises(ValidationError):
        ConsumerAgentWireResult.model_validate(_wire(options=[]))
    option = {'key': 'continue', 'label': '继续处理', 'instruction': '按当前证据继续', 'consequence': '系统会进入下一步审核'}
    result = ConsumerAgentWireResult.model_validate(_wire(options=[option])).to_result()
    assert [item.key for item in result.handoff_options] == ['continue']
    with pytest.raises(ValidationError):
        ConsumerAgentWireResult.model_validate(_wire(options=[option] * 4))


def test_handoff_choices_are_not_reusable_decision_options():
    option = {'key': 'wait', 'label': '暂缓', 'instruction': '等待补充材料', 'consequence': '本事项暂不继续'}
    result = ConsumerAgentWireResult.model_validate(_wire(options=[option])).to_result()
    assert result.decision_options == ()
    assert result.purpose_output['handoff_options'][0]['key'] == 'wait'
