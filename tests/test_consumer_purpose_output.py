import pytest
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from app.consumer_purpose import purpose_output_model


@pytest.mark.parametrize(('purpose', 'action', 'target', 'payload', 'locations'), [
    ('oa', 'approve', {'process_instance_id': 'p', 'task_id': 't'},
     {'task_id': 't'}, {('payload', 'remark'), ('payload', 'task_id')}),
    ('oa', 'approve', {'process_instance_id': 'p', 'remark': 'misplaced'},
     {'remark': 'Reviewed'}, {('target', 'task_id'), ('target', 'remark')}),
    ('general', 'reply', {'conversation_id': 123, 'message_id': 'm'},
     {'content': 'Reply'}, {('target', 'conversation_id')}),
    ('general', 'reply', {'conversation_id': 'c', 'message_id': 'm'},
     {'message_id': 'm'}, {('payload', 'content'), ('payload', 'message_id')}),
    ('general', 'plan', {}, {'objective': 'Review', 'actions': [
        {'description': 'Reply', 'action_identity': 'reply', 'capability': 'dingtalk-chat',
         'operation': 'reply', 'target': {'conversation_id': 'c', 'message_id': 'm'}}],
         'sourced_facts': [], 'authored_judgment': 'Review'},
     {('payload', 'actions', 0, 'payload'), ('payload', 'actions')}),
])
def test_action_validation_keeps_the_enclosing_field_path(
    purpose, action, target, payload, locations,
):
    with pytest.raises(ValidationError) as raised:
        purpose_output_model(purpose).model_validate({
            'action': action, 'reason': 'Review', 'target': target,
            'payload': payload, 'evidence_refs': [],
        })
    assert {error['loc'] for error in raised.value.errors()} == locations


def test_oa_return_is_a_real_business_action():
    output = purpose_output_model('oa').model_validate({
        'action': 'return', 'reason': 'Access denied; unable to request access',
        'target': {'process_instance_id': 'process', 'task_id': '001', 'target_activity_id': 'applicant'},
        'payload': {'remark': 'Please provide readable materials', 'revert_action': 'REVERT_FOR_RESUBMIT'},
        'evidence_refs': ['read:denied'],
    })
    action = output.to_proposal().actions[0]
    assert (action.capability, action.operation) == ('dingtalk-oa', 'revert_task')
    assert action.target['task_id'] == '001'


@pytest.mark.parametrize('change', [
    {'action': 'invented'},
    {'target': {'process_instance_id': 'p', 'task_id': 123, 'target_activity_id': 'a'}},
    {'payload': {'remark': 'r'}},
    {'target': {'process_instance_id': 'p', 'task_id': 't'}},
])
def test_oa_action_contract_is_strict_in_parser_and_schema(change):
    value = {'action': 'return', 'reason': 'r',
             'target': {'process_instance_id': 'p', 'task_id': 't', 'target_activity_id': 'a'},
             'payload': {'remark': 'r', 'revert_action': 'REVERT_FOR_RESUBMIT'}, 'evidence_refs': ['read:r']}
    value.update(change)
    model = purpose_output_model('oa')
    with pytest.raises(ValidationError):
        model.model_validate(value)
    assert list(Draft202012Validator(model.model_json_schema()).iter_errors(value))


def test_purpose_schema_does_not_offer_other_purposes_actions():
    schema = purpose_output_model('general').model_json_schema()
    assert 'return' not in schema['properties']['action']['enum']
    with pytest.raises(ValidationError):
        purpose_output_model('general').model_validate({
            'action': 'return', 'reason': 'r', 'target': {}, 'payload': {}, 'evidence_refs': []})


def test_retry_has_no_business_proposal_and_requires_evidence():
    model = purpose_output_model('oa')
    value = {'action': 'retry', 'reason': 'access requested', 'target': {}, 'payload': {},
             'evidence_refs': ['request-receipt']}
    result = model.model_validate(value)
    assert result.to_proposal() is None
    value['evidence_refs'] = []
    with pytest.raises(ValidationError):
        model.model_validate(value)


def test_oa_access_request_is_scoped_to_one_file_and_identity():
    model = purpose_output_model('oa')
    first = model.model_validate({
        'action': 'request_access', 'reason': 'Need to read this supporting file',
        'target': {'process_instance_id': 'p', 'file_id': 'file-a'},
        'payload': {'content': 'Please grant read-only access to file A'},
        'evidence_refs': ['file:file-a'],
    })
    second = first.model_copy(update={
        'target': {'process_instance_id': 'p', 'file_id': 'file-b'},
    })

    first_action = first.to_proposal().actions[0]
    second_action = second.to_proposal().actions[0]
    assert first_action.action_identity != second_action.action_identity
    assert first_action.target['file_id'] == 'file-a'
    assert second_action.target['file_id'] == 'file-b'
    with pytest.raises(ValidationError):
        model.model_validate({
            'action': 'request_access', 'reason': 'Need access',
            'target': {'process_instance_id': 'p'},
            'payload': {'content': 'Please grant read access'},
            'evidence_refs': ['file:file-a'],
        })


def test_general_access_request_converts_to_an_ordinary_reviewed_reply():
    from app.agent_wire_contracts import consumer_wire_model

    request = {
        "action": "request_access",
        "reason": "Request read access",
        "target": {"conversation_id": "chat", "message_id": "message"},
        "payload": {"content": "Please grant read access."},
        "evidence_refs": ["source"],
        "summary": "Request read access",
        "risk": "low",
        "confidence": 1.0,
        "rule_coverage": 1.0,
        "information_completeness": 1.0,
    }
    model = consumer_wire_model("general")
    assert model.model_validate(request).to_result() == model.model_validate(
        {**request, "action": "reply"}
    ).to_result()


def test_historical_candidate_serialization_does_not_add_new_metadata():
    from test_agent_orchestrator import candidate
    from app.agent_contracts import parse_persisted_consumer_result
    original = candidate().model_dump(mode='json')
    original.pop('purpose_output', None)
    restored = parse_persisted_consumer_result(original)
    assert restored.model_dump(mode='json') == original


def test_retry_wire_schema_does_not_offer_a_technical_error_state():
    from app.agent_wire_contracts import consumer_wire_model
    model = consumer_wire_model('oa')
    value = {'action': 'retry', 'reason': 'access requested', 'target': {}, 'payload': {},
             'evidence_refs': ['receipt'], 'summary': 'Waiting for permission',
             'risk': 'low', 'confidence': 1.0, 'rule_coverage': 1.0,
             'information_completeness': 0.3}
    schema = model.model_json_schema()
    validator = Draft202012Validator(schema)
    assert not list(validator.iter_errors(value))
    assert model.model_validate(value).to_result().outcome.value == 'retry'
    for bad in [{'error_code': 'access_requested'}, {'error_retryable': True},
                {'error_authorization_required': True}]:
        invalid = {**value, **bad}
        assert list(validator.iter_errors(invalid))
        with pytest.raises(ValidationError):
            model.model_validate(invalid)


def test_action_schema_reuses_fixed_models_without_sharing_mutable_output(monkeypatch):
    from app import consumer_purpose as purpose

    class CurrentContent(purpose.Content):
        pass

    original_contracts = purpose.action_contracts
    builds = []
    original_schema = CurrentContent.model_json_schema

    def generated(cls, **kwargs):
        builds.append(cls)
        return original_schema(**kwargs)

    def contracts(name):
        return {action: (target, CurrentContent if payload is purpose.Content else payload, capability, operation)
                for action, (target, payload, capability, operation) in original_contracts(name).items()}

    monkeypatch.setattr(CurrentContent, 'model_json_schema', classmethod(generated))
    monkeypatch.setattr(purpose, 'action_contracts', contracts)
    model = purpose_output_model('general')
    first = model.model_json_schema()
    reply = next(b for b in first['allOf'][0]['oneOf']
                 if b['properties']['action']['const'] == 'reply')
    reply['properties']['payload']['properties']['content']['minLength'] = 99
    for _ in range(4):
        current = model.model_json_schema()
        branch = next(b for b in current['allOf'][0]['oneOf']
                      if b['properties']['action']['const'] == 'reply')
        assert branch['properties']['payload']['properties']['content']['minLength'] == 1
    assert builds == [CurrentContent]


@pytest.mark.parametrize("action", ["handoff_authentication", "handoff_email_approval", "handoff_principal"])
def test_dingtalk_operator_handoff_has_no_outbound_plan(action):
    from app.agent_wire_contracts import consumer_wire_model

    request = {
        'action': action,
        'reason': 'The account holder needs to handle a sign-in request personally.',
        'target': {'conversation_id': 'conversation', 'message_id': 'original-message'},
        'payload': {},
        'evidence_refs': ['message:original-message'],
        'summary': 'Authentication needs the account holder.',
        'risk': 'high', 'confidence': 1.0, 'rule_coverage': 1.0,
        'information_completeness': 1.0,
        'handoff_options': [{
            'key': 'continue', 'label': 'Continue', 'instruction': 'Continue after the account holder acts.',
            'consequence': 'The task proceeds to review.',
        }],
    }
    wire = consumer_wire_model('general')
    result = wire.model_validate(request).to_result()
    assert result.outcome.value == 'no_action'
    assert result.proposal is None
    assert not result.decision_options
    assert result.purpose_output['action'] == action
    assert not list(Draft202012Validator(wire.model_json_schema()).iter_errors(request))
    with pytest.raises(ValidationError):
        wire.model_validate({**request, 'payload': {'content': 'Reply to the group'}})
    with pytest.raises(ValidationError):
        consumer_wire_model('oa').model_validate(request)


def test_handoff_contract_states_original_message_reference_format():
    from app.agent_wire_contracts import consumer_wire_model

    description = consumer_wire_model('general').model_json_schema()['$defs']['_ConsumerWire'][
        'properties']['evidence_refs']['description']
    assert 'message:<message_id>' in description


def test_handoff_rejection_names_the_original_message(tmp_path):
    from test_agent_orchestrator import task_and_context
    from app.agent_result import ResultParseError
    from app.agent_wire_contracts import consumer_wire_model
    from app.consumer_agent import _prepare_reviewable_candidate

    store, task, context = task_and_context(tmp_path)
    result = consumer_wire_model('general').model_validate({
        'action': 'handoff_authentication', 'reason': 'Needs authentication.',
        'target': {'conversation_id': task.conversation_id, 'message_id': 'another-message'},
        'payload': {}, 'evidence_refs': [f'message:{task.trigger_message_id}'],
        'summary': 'handoff', 'risk': 'high', 'confidence': 1.0, 'rule_coverage': 1.0,
        'information_completeness': 1.0,
        'handoff_options': [{
            'key': 'continue', 'label': 'Continue', 'instruction': 'Continue after the account holder acts.',
            'consequence': 'The task proceeds to review.',
        }],
    }).to_result()
    with pytest.raises(ResultParseError) as error:
        _prepare_reviewable_candidate(result, store=store, task=task, context=context,
                                       proposal_revision=1, source_client=None)
    assert task.trigger_message_id in str(error.value)
