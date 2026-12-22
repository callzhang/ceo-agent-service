import json
from types import SimpleNamespace

import pytest

from app.dws_client import DwsClient
from app.processing_reaction import ProcessingReaction, TEMPLATE_KEY
from app.store import AutoReplyStore


class Provider:
    def __init__(self):
        self.calls = []
        self.reject = False

    def create_message_text_emotion(self, **kwargs):
        self.calls.append(('create', kwargs))
        return {'success': True, 'result': {'emotionId': 'e1', 'backgroundId': 'b1'}}

    def add_message_text_emotion(self, cid, mid, **kwargs):
        self.calls.append(('add', mid))
        return {'success': not self.reject}

    def remove_message_text_emotion(self, cid, mid, **kwargs):
        self.calls.append(('remove', mid))
        return {'success': not self.reject}


@pytest.fixture
def setup(tmp_path):
    store = AutoReplyStore(tmp_path / 'state.sqlite3')
    store.enqueue_reply_task(conversation_id='c1', conversation_title='chat', single_chat=True,
                             trigger_message_id='m1', trigger_create_time='2026-10-07 12:00:00',
                             trigger_sender='sender', trigger_text='hello', channel='dingtalk')
    provider = Provider()
    return store, provider, ProcessingReaction(store, provider)


def test_start_duplicate_and_restart_finish(setup):
    store, provider, progress = setup
    progress.start('c1', 'm1')
    progress.start('c1', 'm1')
    assert [c[0] for c in provider.calls] == ['create', 'add']
    assert json.loads(store.get_service_state(TEMPLATE_KEY))['emotion_id'] == 'e1'
    restarted = ProcessingReaction(AutoReplyStore(store.path), provider)
    restarted.finish('c1', 'm1')
    restarted.finish('c1', 'm1')
    assert [c[0] for c in provider.calls] == ['create', 'add', 'remove']


def test_pending_retry_retains_and_terminal_removes(setup):
    store, provider, progress = setup
    progress.start('c1', 'm1')
    progress.sync()
    assert provider.calls[-1] == ('add', 'm1')
    with store._connect() as db:
        db.execute("update tasks set status='done' where kind='reply'")
    progress.sync()
    assert provider.calls[-1] == ('remove', 'm1')


def test_replaced_trigger_cleans_old_message(setup):
    store, provider, progress = setup
    progress.start('c1', 'm1')
    with store._connect() as db:
        db.execute("update task_inputs set trigger_message_id='m2'")
    progress.sync()
    assert provider.calls[-1] == ('remove', 'm1')
    progress.start('c1', 'm2')
    assert provider.calls[-1] == ('add', 'm2')


@pytest.fixture
def clock(monkeypatch):
    now = [1000.0]
    monkeypatch.setattr("app.processing_reaction.time", lambda: now[0], raising=False)
    return now


def test_failed_remove_survives_restart_for_retry(setup, clock):
    store, provider, progress = setup
    progress.start('c1', 'm1')
    provider.reject = True
    progress.finish('c1', 'm1')
    restarted = ProcessingReaction(AutoReplyStore(store.path), provider)
    restarted.sync()
    restarted.finish("c1", "m1")
    assert provider.calls.count(("remove", "m1")) == 1
    clock[0] += 60
    restarted.sync()
    assert provider.calls.count(("remove", "m1")) == 2
    provider.reject = False
    clock[0] += 119
    restarted.sync()
    assert provider.calls.count(("remove", "m1")) == 2
    clock[0] += 1
    restarted.sync()
    assert provider.calls.count(("remove", "m1")) == 3
    assert not store.get_service_state(progress._key("c1", "m1"))


@pytest.mark.parametrize(
    ('source_conversation', 'returned_message', 'replies', 'settled'),
    [
        ('native-cid', 'm1', [], True),
        ('native-cid', 'm1', [{'emoji': '👍', 'replyUsers': ['someone']}], True),
        ('native-cid', 'm1', [{'text': '处理中', 'replyUsers': ['someone']}], False),
        ('native-cid', 'm1', [{'unknown': True}], False),
        ('native-cid', 'm1', None, False),
        ('native-cid', 'm1', ConnectionError('temporarily unavailable'), False),
        ('native-cid', 'different-message', [], False),
        ('c1', 'm1', [], False),
    ],
)
def test_reconcile_legacy_progress_only_with_exact_provider_absence(
    setup, source_conversation, returned_message, replies, settled, clock,
):
    store, provider, progress = setup
    provider.reject = True
    progress.start('c1', 'm1')
    progress.finish('c1', 'm1')
    with store._connect() as db:
        db.execute("update tasks set status='done' where kind='reply'")
    provider.calls.clear()

    def read_source(message_id):
        provider.calls.append(('read_source', message_id))
        return SimpleNamespace(open_message_id=message_id, open_conversation_id=source_conversation)

    def read_replies(message_id):
        provider.calls.append(('read_replies', message_id))
        if isinstance(replies, ConnectionError):
            raise replies
        return {'success': True, 'result': {'messages': [
            {'openMessageId': returned_message, 'emotionReplyList': replies},
        ]}}

    provider.read_exact_message_by_id = read_source
    provider.list_message_emotion_replies = read_replies
    clock[0] += 60
    progress.sync()
    key = progress._key('c1', 'm1')
    saved = json.loads(store.get_service_state(key))

    if not settled:
        assert 'reconciliation' not in saved
        assert saved['removing'] is True
        if source_conversation != 'c1':
            assert provider.calls == [('read_source', 'm1'), ('read_replies', 'm1')]
        return

    receipt = saved['reconciliation']
    assert receipt['message_id'] == 'm1'
    assert receipt['conversation_id'] == 'native-cid'
    assert receipt['matching_reactions'] == 0
    assert receipt['task_id'] == store.get_reply_task_for_message('c1', 'm1').id
    assert saved['added'] is False
    assert provider.calls == [('read_source', 'm1'), ('read_replies', 'm1')]

    restarted = ProcessingReaction(AutoReplyStore(store.path), provider)
    restarted.sync()
    restarted.finish('c1', 'm1')
    assert provider.calls == [('read_source', 'm1'), ('read_replies', 'm1')]
    assert json.loads(store.get_service_state(key)) == saved


def test_interrupted_add_intent_resumes(setup, clock):
    store, provider, progress = setup
    provider.reject = True
    progress.start('c1', 'm1')
    provider.reject = False
    restarted = ProcessingReaction(AutoReplyStore(store.path), provider)
    restarted.sync()
    assert provider.calls.count(("add", "m1")) == 1
    clock[0] += 60
    restarted.sync()
    assert provider.calls.count(("add", "m1")) == 2
    restarted.finish("c1", "m1")
    assert provider.calls[-1] == ("remove", "m1")
    assert len([c for c in provider.calls if c[0] == 'create']) == 1


def test_terminal_input_does_not_add(setup):
    store, provider, progress = setup
    with store._connect() as db:
        db.execute("update tasks set status='failed' where kind='reply'")
    progress.start('c1', 'm1')
    assert provider.calls == []


def test_native_remove_text_emotion_command():
    calls = []
    client = DwsClient()
    client.run_json = lambda argv: calls.append(argv) or {'success': True}
    client.remove_message_text_emotion('c1', 'm1', text='处理中', emotion_id='e1',
                                     emotion_name='处理中', background_id='b1')
    command = calls[0]
    assert command[1:3] == ['chat', '+messages-remove-text-emotion']
    assert command[command.index('--conversation-id') + 1] == 'c1'
    assert command[command.index('--msg-id') + 1] == 'm1'
    assert command[command.index('--emotion-id') + 1] == 'e1'


def test_worker_intake_adds_reaction_without_running_agent(tmp_path, monkeypatch):
    from tests.test_worker import FakeCodex, FakeDws, conversation, make_worker, message
    dws = FakeDws([], {})
    provider = Provider()
    dws.create_message_text_emotion = provider.create_message_text_emotion
    dws.add_message_text_emotion = provider.add_message_text_emotion
    dws.remove_message_text_emotion = provider.remove_message_text_emotion
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    assert worker._enqueue_reply_task(conversation(), message('please respond'))
    assert [c[0] for c in provider.calls] == ['create', 'add']
    assert worker.store.count_reply_tasks(status='pending') == 1


def test_synthetic_intake_has_no_reaction(tmp_path, monkeypatch):
    from tests.test_worker import FakeCodex, FakeDws, conversation, make_worker, message
    dws = FakeDws([], {})
    provider = Provider()
    dws.create_message_text_emotion = provider.create_message_text_emotion
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch)
    trigger = message('service work').model_copy(update={'raw_payload': {'service_task': True}})
    assert worker._enqueue_reply_task(conversation(), trigger)
    assert provider.calls == []


def test_dry_run_intake_has_no_reaction(tmp_path, monkeypatch):
    from tests.test_worker import FakeCodex, FakeDws, conversation, make_worker, message
    dws = FakeDws([], {})
    provider = Provider()
    dws.create_message_text_emotion = provider.create_message_text_emotion
    worker = make_worker(tmp_path, dws, FakeCodex([]), monkeypatch, dry_run=True)
    assert worker._enqueue_reply_task(conversation(), message('please respond'))
    assert provider.calls == []


@pytest.mark.parametrize('verified', [True, False])
def test_system_removes_progress_only_after_verified_delivery(monkeypatch, verified):
    from app.system_executor import ActionOutcome, SystemExecutor
    from tests.test_system_executor import FakeStore, Handler, _candidate
    import app.processing_reaction as module
    candidate = _candidate(actions=[{
        'description': 'Reply', 'action_identity': 'notice', 'capability': 'dingtalk-chat',
        'operation': 'send_message', 'target': {'conversation_id': 'cid'},
        'payload': {'content': 'Prepared text'},
    }])
    store = FakeStore(candidate)
    handler = Handler()
    if not verified:
        handler.dispatch = lambda *args, **kwargs: ActionOutcome('uncertain', {})
    class Progress:
        def __init__(self, passed_store, dws):
            assert passed_store is store
        def finish(self, cid, mid):
            assert 'sent_reply' in store.events
            assert (cid, mid) == ('cid', 'trigger')
            store.events.append('progress_removed')
    monkeypatch.setattr(module, 'ProcessingReaction', Progress)
    SystemExecutor(store, {('dingtalk-chat', 'send_message'): handler},
                   dws=object(), owner='worker').execute(store.get_reply_task(1), 1, 2)
    assert ('progress_removed' in store.events) is verified
