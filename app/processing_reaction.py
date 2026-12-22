"""Service-owned temporary DingTalk progress reactions."""
from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime, timezone
from threading import RLock
from time import time

from app.external_retry import retry_delay_seconds
from app.state_definitions import state_projection
from app.state_storage import update_state_rows
from app.task_entity_storage import get_task

logger = logging.getLogger(__name__)
TEMPLATE_KEY = 'dingtalk_processing_reaction_template'
SOURCE_PREFIX = 'dingtalk_processing_reaction:'
_LOCK = RLock()


class ProcessingReaction:
    def __init__(self, store, dws):
        self.store = store
        self.dws = dws

    @staticmethod
    def _key(conversation_id, message_id):
        source = json.dumps([conversation_id, message_id], ensure_ascii=False)
        return SOURCE_PREFIX + hashlib.sha256(source.encode()).hexdigest()

    @staticmethod
    def _require_success(result):
        if not isinstance(result, dict) or result.get('success') is not True:
            raise RuntimeError('DingTalk progress reaction was not confirmed')

    def _template(self):
        saved = self.store.get_service_state(TEMPLATE_KEY)
        if saved:
            return json.loads(saved)
        result = self.dws.create_message_text_emotion(text='处理中', emotion_name='处理中')
        self._require_success(result)
        template = {
            'text': '处理中', 'emotion_name': '处理中',
            'emotion_id': str(result['result']['emotionId']),
            'background_id': str(result['result']['backgroundId']),
        }
        self.store.set_service_state(TEMPLATE_KEY, json.dumps(template, ensure_ascii=False))
        return template

    def _begin_attempt(self, key, state, *, removing):
        """Persist the next retry before I/O, including across restarts."""
        now = time()
        same_intent = state['removing'] == removing
        if same_intent and now < state.get('retry_at', 0):
            return None
        previous = state.get('retry_delay', 0) if same_intent else 0
        delay = retry_delay_seconds(previous, 1) if previous else 60
        state.update(removing=removing, retry_delay=delay, retry_at=now + delay)
        saved = json.dumps(state, ensure_ascii=False)
        self.store.set_service_state(key, saved)
        return saved

    def start(self, conversation_id, message_id):
        """Persist add intent first; failed cosmetics never fail a business task."""
        try:
            with _LOCK:
                task = self.store.get_reply_task_for_message(conversation_id, message_id)
                if task is None or task.status not in {'pending', 'processing'}:
                    return
                if self.store.has_sent_reply_for_trigger(conversation_id, message_id):
                    return
                key = self._key(conversation_id, message_id)
                saved = self.store.get_service_state(key)
                state = json.loads(saved) if saved else {
                    'conversation_id': conversation_id, 'message_id': message_id,
                    'template': self._template(), 'added': False, 'removing': False,
                }
                if state['added'] or state['removing']:
                    return
                if self._begin_attempt(key, state, removing=False) is None:
                    return
                result = self.dws.add_message_text_emotion(conversation_id, message_id,
                                                         **state['template'])
                self._require_success(result)
                state['added'] = True
                self.store.set_service_state(key, json.dumps(state, ensure_ascii=False))
        except Exception:
            logger.warning('Could not add processing reaction for %s', message_id, exc_info=True)

    def finish(self, conversation_id, message_id):
        """Keep removal intent until provider confirmation, including across restart."""
        try:
            with _LOCK:
                key = self._key(conversation_id, message_id)
                saved = self.store.get_service_state(key)
                if not saved:
                    return
                state = json.loads(saved)
                if state.get('reconciliation') is not None:
                    return
                retry = state['removing']
                saved = self._begin_attempt(key, state, removing=True)
                if saved is None:
                    return
                if retry and state['added'] is False:
                    if self._reconcile_alias_removal(key, saved, state):
                        return
                result = self.dws.remove_message_text_emotion(conversation_id, message_id,
                                                            **state['template'])
                self._require_success(result)
                with self.store._connect() as db:
                    db.execute("delete from state where record_type='service_state' and key=?", (key,))
        except Exception:
            logger.warning('Could not remove processing reaction for %s', message_id, exc_info=True)

    def _reconcile_alias_removal(self, key, saved, state) -> bool:
        """Handle a proved alias without sending a removal to either conversation."""
        alias, message_id = state['conversation_id'], state['message_id']
        if self._key(alias, message_id) != key:
            return True
        task = self.store.get_reply_task_for_message(alias, message_id, channel='dingtalk')
        if task is None or task.status not in {'done', 'skipped', 'failed'}:
            return False
        source = self.dws.read_exact_message_by_id(message_id)
        if (source is None or source.open_message_id != message_id
                or not source.open_conversation_id or source.open_conversation_id == alias):
            return False
        response = self.dws.list_message_emotion_replies(message_id)
        replies = self._exact_reaction_list(response, message_id)
        if replies is None or not self._progress_is_absent(replies, state['template']):
            return True

        state['reconciliation'] = {
            'outcome': 'confirmed_absent',
            'task_id': task.id,
            'execution_generation': task.execution_generation,
            'message_id': message_id,
            'conversation_id': source.open_conversation_id,
            'matching_reactions': 0,
            'provider_reactions': len(replies),
            'observed_at': datetime.now(timezone.utc).isoformat(),
        }
        with self.store._immediate_write_transaction() as db:
            current = get_task(db, task.id)
            if (current is not None and current['status'] == task.status
                    and current['execution_generation'] == task.execution_generation
                    and current['input_version'] == task.input_version):
                update_state_rows(
                    db, 'service_state',
                    {'value': json.dumps(state, ensure_ascii=False)},
                    where_sql='key=? and value=?', parameters=(key, saved),
                )
        return True

    @staticmethod
    def _exact_reaction_list(response, message_id):
        if not isinstance(response, dict) or response.get('success') is not True:
            return None
        result = response.get('result')
        messages = result.get('messages') if isinstance(result, dict) else None
        if not isinstance(messages, list) or len(messages) != 1:
            return None
        message = messages[0]
        if not isinstance(message, dict) or message.get('openMessageId') != message_id:
            return None
        replies = message.get('emotionReplyList')
        return replies if isinstance(replies, list) else None

    @staticmethod
    def _progress_is_absent(replies, template) -> bool:
        expected = {template['text'], template['emotion_name'], template['emotion_id']}
        for reply in replies:
            if not isinstance(reply, dict):
                return False
            identities = {
                str(value)
                for field in ('emoji', 'text', 'emotionName', 'emotionId')
                if type(value := reply.get(field)) in (str, int) and value != ''
            }
            if not identities or identities & expected:
                return False
        return True

    def sync(self):
        """Recover progress using existing delivery/task facts on normal passes."""
        try:
            with _LOCK:
                with self.store._connect() as db:
                    rows = db.execute(
                        'select value from (' + state_projection('service_state') + ') where key like ?'
                        " and json_type(value, '$.reconciliation') is null",
                        (SOURCE_PREFIX + '%',),
                    ).fetchall()
                for row in rows:
                    state = json.loads(row['value'])
                    cid, mid = state['conversation_id'], state['message_id']
                    task = self.store.get_reply_task_for_message(cid, mid)
                    if (state['removing'] or task is None
                            or task.status not in {'pending', 'processing'}
                            or self.store.has_sent_reply_for_trigger(cid, mid)):
                        self.finish(cid, mid)
                    elif not state['added']:
                        self.start(cid, mid)
        except Exception:
            logger.warning('Could not refresh processing reactions', exc_info=True)
