"""Native, typed handlers for reviewed service-owned actions."""

import json
from datetime import datetime, timedelta, timezone
from hashlib import sha256

from app.agent_contracts import ProposedAction
from app.dingtalk_models import DINGTALK_CALENDAR_RESPONSE_STATUSES, DingTalkConversation, DingTalkMessage
from app.dws_client import DwsError
from app.oa_return_target import OA_REVERT_FOR_APPROVAL, previous_approval_activity
from app.service_message_sender import ServiceMessageSender, agent_message_delivery_key
from app.system_executor import ActionOutcome

# How long an accepted DingTalk message may take to appear in a readback.
READBACK_SETTLE = timedelta(minutes=10)


class DingTalkMessageHandler:
    def __init__(self, store: object, dws: object, *, sender: ServiceMessageSender | None = None) -> None:
        self.store = store
        self.dws = dws
        self.sender = sender or ServiceMessageSender(store=store, dingtalk=dws)

    def _prepared(self, action: ProposedAction, candidate: dict[str, object], *, earlier_generation: bool = False):
        task, delivery_key = self.prepared_owner_reference(
            action, candidate, earlier_generation=earlier_generation,
        )
        if task is None or delivery_key is None:
            return task, None
        prepared = self.store.get_outbound_postfix("dingtalk", delivery_key)
        body = action.payload.get("content", action.payload.get("text", action.payload.get("reply_text")))
        if prepared is None or not isinstance(body, str) or body != prepared.final_body:
            return task, None
        return task, prepared

    def prepared_owner_reference(self, action: ProposedAction, candidate: dict[str, object], *, earlier_generation: bool = False):
        """Return the exact source delivery identity for this reviewed message.

        Reading back an attempt from an earlier generation of the same Task
        uses that attempt's generation in the delivery identity.
        """
        task = self.store.get_reply_task_for_execution(
            candidate["task_id"], candidate["execution_generation"]
        )
        if task is None and earlier_generation:
            task = self.store.get_reply_task(candidate["task_id"])
        if task is None:
            return None, None
        delivery_key = agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity=(
                action.action_identity + ":" + str(candidate["option_key"])
                if candidate.get("selection_id") is not None else action.action_identity
            ),
            execution_generation=candidate["execution_generation"],
            proposal_revision=candidate["proposal_revision"],
        )
        return task, delivery_key

    def _verified(self, provider_result: object) -> ActionOutcome:
        if not isinstance(provider_result, dict):
            return ActionOutcome("uncertain", {"reason": "provider_result_invalid"})
        verification = self.dws.verify_message_send_result(provider_result)
        state = verification.get("state")
        if state == "sent":
            return ActionOutcome("verified", {"provider_result": provider_result, "verification": verification})
        if state == "failed":
            return ActionOutcome("failed", {"provider_result": provider_result, "verification": verification})
        return ActionOutcome("uncertain", {"provider_result": provider_result, "verification": verification})

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        task, prepared = self._prepared(action, candidate)
        if prepared is None:
            return ActionOutcome("failed", {"reason": "reviewed_message_preparation_mismatch"})
        target = action.target
        if action.operation == "reply_to_message":
            trigger = DingTalkMessage.model_validate_json(task.trigger_message_json)
            if (target.get("conversation_id") != trigger.open_conversation_id
                    or target.get("message_id") != trigger.open_message_id):
                return ActionOutcome("failed", {"reason": "reply_target_mismatch"})
            if (trigger.open_message_id != task.trigger_message_id
                    or trigger.single_chat is not task.single_chat):
                return ActionOutcome("failed", {"reason": "reply_trigger_mismatch"})
            conversation = DingTalkConversation(
                open_conversation_id=trigger.open_conversation_id,
                title=trigger.conversation_title,
                single_chat=trigger.single_chat, unread_point=0,
            )
            receipt = self.sender.send_dingtalk_reply_to_trigger_prepared(
                prepared, conversation=conversation, trigger=trigger,
            )
        else:
            conversation_id = target.get("conversation_id")
            user_id = target.get("user_id")
            open_dingtalk_id = target.get("open_dingtalk_id")
            if action.operation == "send_direct_message":
                conversation_id = None
            elif action.operation == "send_group_message":
                user_id = None
                open_dingtalk_id = None
            if conversation_id:
                user_id = None
                open_dingtalk_id = None
            elif user_id:
                open_dingtalk_id = None
            if not conversation_id and not user_id and not open_dingtalk_id:
                return ActionOutcome("failed", {"reason": "exact_message_target_missing"})
            receipt = self.sender.send_dingtalk_prepared(
                prepared, conversation_id=conversation_id, user_id=user_id,
                open_dingtalk_id=open_dingtalk_id,
            )
        return self._verified(receipt.provider_result)

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        task, prepared = self._prepared(action, candidate, earlier_generation=True)
        if task is None:
            return ActionOutcome("failed", {"reason": "reply_task_missing"})
        body = action.payload.get("content", action.payload.get("text", action.payload.get("reply_text")))
        if not isinstance(body, str) or not body:
            return ActionOutcome("failed", {"reason": "reviewed_message_body_missing"})
        delivery_key = prepared.delivery_key if prepared is not None else agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity=(
                action.action_identity + ":" + str(candidate["option_key"])
                if candidate.get("selection_id") is not None else action.action_identity
            ),
            execution_generation=candidate["execution_generation"],
            proposal_revision=candidate["proposal_revision"],
        )
        receipt = self.store.get_outbound_postfix_receipt("dingtalk", delivery_key)
        if receipt is not None:
            return self._verified(receipt)
        if action.operation == "reply_to_message":
            if prepared is None:
                return ActionOutcome("failed", {"reason": "reviewed_message_preparation_mismatch"})
            try:
                trigger = DingTalkMessage.model_validate_json(task.trigger_message_json)
            except ValueError:
                conversation = DingTalkConversation(
                    open_conversation_id=task.conversation_id,
                    title=task.conversation_title,
                    single_chat=task.single_chat, unread_point=0,
                )
                if (task.input_compacted is not True
                        or not isinstance(task.trigger_message_id, str)
                        or not task.trigger_message_id
                        or not isinstance(task.trigger_sender, str)
                        or not task.trigger_sender
                        or not isinstance(task.trigger_create_time, str)
                        or not task.trigger_create_time):
                    return ActionOutcome("uncertain", {"reason": "compacted_trigger_metadata_unavailable"})
                trigger = self.dws.read_message_by_id(conversation, task.trigger_message_id)
                trigger_sender_user_id = getattr(task, "trigger_sender_user_id", "")
                if (trigger is None
                        or trigger.open_message_id != task.trigger_message_id
                        or trigger.single_chat is not task.single_chat
                        or trigger.sender_name != task.trigger_sender
                        or trigger.create_time != task.trigger_create_time
                        or (trigger_sender_user_id
                            and trigger.sender_user_id != trigger_sender_user_id)):
                    return ActionOutcome("uncertain", {"reason": "compacted_trigger_readback_mismatch"})
            if (action.target.get("conversation_id") != trigger.open_conversation_id
                    or action.target.get("message_id") != trigger.open_message_id):
                return ActionOutcome("uncertain", {"reason": "reply_target_mismatch"})
            if (trigger.open_message_id != task.trigger_message_id
                    or trigger.single_chat is not task.single_chat):
                return ActionOutcome("uncertain", {"reason": "reply_trigger_mismatch"})
            conversation = DingTalkConversation(
                open_conversation_id=trigger.open_conversation_id,
                title=trigger.conversation_title,
                single_chat=trigger.single_chat, unread_point=0,
            )
            receipt = self.dws.reconcile_reply_to_trigger(conversation, trigger, prepared.final_body)
            if receipt is None:
                return None
            result = self._readback(receipt, candidate, prepared)
            if result.status == "verified":
                self.store.record_outbound_postfix_receipt(
                    "dingtalk", prepared.delivery_key, receipt,
                    operation="send_reply_to_trigger",
                )
            return result
        target = action.target
        conversation_id = target.get("conversation_id")
        user_id = target.get("user_id")
        open_id = target.get("open_dingtalk_id")
        if action.operation == "send_group_message":
            user_id = None
            open_id = None
        elif action.operation == "send_direct_message":
            conversation_id = None
        elif action.operation == "send_message":
            if conversation_id != task.conversation_id:
                return ActionOutcome("failed", {"reason": "message_reconciliation_target_not_bound_to_task"})
            if task.single_chat and not (user_id or open_id):
                user_id = getattr(task, "trigger_sender_user_id", "") or None
                open_id = getattr(task, "trigger_sender_open_dingtalk_id", "") or None
        if conversation_id:
            user_id = None
            open_id = None
        elif user_id:
            open_id = None
        conversation = DingTalkConversation(
            open_conversation_id=conversation_id or "",
            title=task.conversation_title,
            single_chat=(
                task.single_chat if action.operation == "send_message"
                else action.operation == "send_direct_message"
            ),
            unread_point=0, direct_user_id=user_id or "",
            direct_open_dingtalk_id=open_id or "",
        )
        boundary = datetime.fromisoformat(candidate["action_attempt"]["created_at"])
        if boundary.tzinfo is None:
            return None
        receipt = self.dws.reconcile_message_send(conversation, body, not_before=boundary)
        if receipt is None:
            return None
        result = self._readback(receipt, candidate, prepared)
        if result.status == "verified" and prepared is not None:
            self.store.record_outbound_postfix_receipt(
                "dingtalk", prepared.delivery_key, receipt,
                operation="send_message",
            )
        return result

    def _readback(self, receipt: object, candidate: dict[str, object], prepared: object) -> ActionOutcome:
        """Read a complete provider window back.

        An accepted message can take a while to appear in the provider's
        list, so an empty window proves nothing was sent only for an attempt
        an earlier execution made at least READBACK_SETTLE ago.
        """
        result = self._verified(receipt)
        verification = result.provider_result.get("verification")
        if not (result.status == "failed" and isinstance(verification, dict)
                and verification.get("reason") == "complete_readback_no_exact_match"
                and verification.get("readback_verification", {}).get("completeWindowReadback") is True):
            return result
        attempt = candidate.get("action_attempt") or {}
        prior_result = json.loads(attempt.get("result_json", "{}"))
        if prepared is None and prior_result.get("reason") == "reviewed_message_preparation_mismatch":
            return ActionOutcome("confirmed_no_effect", result.provider_result)
        if candidate.get("earlier_execution") is not True:
            return result
        try:
            started = datetime.fromisoformat(str(attempt.get("created_at") or ""))
        except ValueError:
            started = None
        if started is None or started.tzinfo is None:
            return ActionOutcome("uncertain", {**result.provider_result, "reason": "readback_attempt_time_unknown"})
        if datetime.now(timezone.utc) - started < READBACK_SETTLE:
            return ActionOutcome("uncertain", {**result.provider_result, "reason": "readback_not_settled"})
        return ActionOutcome("confirmed_no_effect", result.provider_result)


def native_dingtalk_message_handlers(store: object, dws: object) -> dict[tuple[str, str], DingTalkMessageHandler]:
    handler = DingTalkMessageHandler(store, dws)
    return {
        ("dingtalk-chat", "send_message"): handler,
        ("dingtalk-chat", "send_group_message"): handler,
        ("dingtalk-chat", "send_direct_message"): handler,
        ("dingtalk-chat", "reply_to_message"): handler,
    }


class CalendarResponseHandler:
    """Serialize provider writes per account and event, then verify live state."""

    def __init__(self, dws: object, store: object) -> None:
        self.dws = dws
        self.store = store

    def _current_response(self, event_id: str) -> str | None:
        event = self.dws.get_calendar_event(event_id)
        if event is None or event.event_id != event_id:
            return None
        return event.self_response_status

    @staticmethod
    def _verified(event_id: str, principal_id: str, response: str, method: str) -> ActionOutcome:
        return ActionOutcome("verified", {
            "event_id": event_id, "calendar_response_principal": principal_id,
            "self_response_status": response, "verification_method": method,
        })

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        event_id = action.target.get("event_id")
        response = action.payload.get("response_status")
        if not isinstance(event_id, str) or not event_id or response not in DINGTALK_CALENDAR_RESPONSE_STATUSES:
            return ActionOutcome("failed", {"reason": "calendar_response_identity_missing_or_invalid"})
        attempt = candidate["action_attempt"]
        try:
            principal_id = self.dws.get_current_user_id()
            if not principal_id:
                return ActionOutcome("confirmed_no_effect", {"reason": "calendar_account_unavailable"})
            if not self.store.reserve_calendar_response(
                attempt["execution_id"], candidate["execution_owner"], attempt["action_index"], principal_id, event_id,
            ):
                return ActionOutcome("confirmed_no_effect", {"reason": "calendar_response_in_progress"})
            event = self.dws.get_calendar_event(event_id)
        except DwsError as exc:
            return ActionOutcome("confirmed_no_effect", {
                "reason": "calendar_preflight_unavailable", "source_code": exc.code, "source": exc.server_key,
            })
        current = event.self_response_status if event is not None and event.event_id == event_id else None
        if current not in DINGTALK_CALENDAR_RESPONSE_STATUSES:
            return ActionOutcome("confirmed_no_effect", {"reason": "calendar_response_state_unavailable"})
        if current == response:
            return self._verified(event_id, principal_id, response, "already_in_effect")
        if (getattr(event, "organizer_details", None) or {}).get("self") is True:
            # DingTalk refuses to change the organizer's own response, so a
            # dispatch could never read back and would stay uncertain.
            return ActionOutcome("confirmed_no_effect", {
                "reason": "calendar_organizer_response_not_changeable", "event_id": event_id,
            })
        receipt = self.dws.respond_calendar_event(event_id, response)
        if isinstance(receipt, dict) and receipt.get("success") is False:
            return ActionOutcome("failed", {"reason": "calendar_response_provider_rejected"})
        if self._current_response(event_id) == response:
            return self._verified(event_id, principal_id, response, "post_response_readback")
        return ActionOutcome("uncertain", {"event_id": event_id, "expected_response": response})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        event_id = action.target.get("event_id")
        response = action.payload.get("response_status")
        if not isinstance(event_id, str) or not event_id or response not in DINGTALK_CALENDAR_RESPONSE_STATUSES:
            return ActionOutcome("failed", {"reason": "calendar_response_identity_missing_or_invalid"})
        principal_id = self.dws.get_current_user_id()
        attempt = candidate.get("action_attempt", {})
        expected_principal = json.loads(attempt.get("result_json", "{}")).get("calendar_response_principal")
        if principal_id and (expected_principal is None or principal_id == expected_principal):
            if self._current_response(event_id) == response:
                return self._verified(event_id, principal_id, response, "reconciled_readback")
        return ActionOutcome("uncertain", {"event_id": event_id, "expected_response": response})


class OaDecisionHandler:
    """Execute an exact OA node decision and verify that node's provider state."""

    _decisions = {"approve": ("通过", "AGREE"), "reject": ("拒绝", "REFUSE")}

    def __init__(self, dws: object) -> None:
        self.dws = dws

    def _task_state(self, action: ProposedAction) -> tuple[str, dict[str, object]]:
        process_id = action.target.get("process_instance_id")
        task_id = action.target.get("task_id")
        if not isinstance(process_id, str) or not process_id or not isinstance(task_id, str) or not task_id:
            return "invalid", {}
        data = self.dws.read_oa_approval_detail(process_id)
        detail = data.get("result") if isinstance(data, dict) else None
        if not isinstance(detail, dict) or str(detail.get("processInstanceId") or "") != process_id:
            return "unknown", {}
        tasks = detail.get("tasks")
        if not isinstance(tasks, list):
            return "unknown", {}
        matching = [item for item in tasks if isinstance(item, dict) and str(item.get("taskId")) == task_id]
        if len(matching) != 1:
            return "unknown", {}
        task = matching[0]
        owner_id = str(task.get("userid") or task.get("userId") or "").strip()
        current_user_id = self.dws.get_current_user_id()
        if not owner_id or not current_user_id:
            return "unknown", task
        if owner_id != current_user_id:
            return "conflict", task
        status = str(task.get("taskStatus") or "").upper()
        result = str(task.get("taskResult") or "").upper()
        expected = self._decisions[action.operation][1]
        if status == "COMPLETED":
            return ("verified" if result == expected else "conflict"), task
        if status == "RUNNING":
            return "running", task
        return "unknown", task

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        if action.operation not in self._decisions:
            return ActionOutcome("failed", {"reason": "unsupported_oa_decision"})
        state, task = self._task_state(action)
        if state == "verified":
            return ActionOutcome("verified", {"readback": task})
        if state == "conflict":
            return ActionOutcome("business_state_changed", {"reason": "oa_task_state_conflict", "readback": task})
        if state == "invalid":
            return ActionOutcome("failed", {"reason": "oa_task_target_invalid"})
        if state != "running":
            return ActionOutcome("uncertain", {"reason": "oa_current_task_unresolved"})
        if action.operation == "reject":
            return ActionOutcome("business_state_changed", {
                "reason": "oa_rejection_reserved_for_principal",
                "readback": task,
            })
        receipt = self.dws.execute_oa_approval_action(
            action.target["process_instance_id"], action.target["task_id"],
            self._decisions[action.operation][0], action.payload["remark"],
        )
        if not isinstance(receipt, dict) or receipt.get("success") is False:
            return ActionOutcome("failed", {"reason": "oa_provider_rejected"})
        return self.reconcile(action, action_key=action_key, candidate=candidate)

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        state, task = self._task_state(action)
        if state == "verified":
            return ActionOutcome("verified", {"readback": task})
        if state == "conflict":
            return ActionOutcome("business_state_changed", {"reason": "oa_task_state_conflict", "readback": task})
        if state == "invalid":
            return ActionOutcome("failed", {"reason": "oa_task_target_invalid"})
        return ActionOutcome("uncertain", {"reason": "oa_task_result_unverified", "readback": task})


class OaRevertHandler(OaDecisionHandler):
    _decisions = {"revert_task": ("退回", "REDIRECT_PROCESS")}

    @staticmethod
    def _accepted(response: object) -> bool:
        return (isinstance(response, dict) and response.get("success") is True
            and response.get("result") is True and response.get("dingOpenErrcode") == 0)

    @staticmethod
    def _has_bound_attempt(candidate: dict[str, object], action_key: str) -> bool:
        attempt = candidate.get("action_attempt")
        return (
            isinstance(attempt, dict)
            and attempt.get("external_action_key") == action_key
            and attempt.get("status") in ("dispatched", "uncertain")
        )

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        target_activity = action.target.get("target_activity_id")
        revert_action = action.payload.get("revert_action")
        remark = action.payload.get("remark")
        if not all(isinstance(value, str) and value.strip() for value in (target_activity, revert_action, remark)):
            return ActionOutcome("failed", {"reason": "oa_revert_parameters_missing"})
        if not self._has_bound_attempt(candidate, action_key):
            return ActionOutcome("uncertain", {"reason": "oa_return_journal_unbound"})
        if candidate["action_attempt"]["status"] == "uncertain":
            return self.reconcile(action, action_key=action_key, candidate=candidate)
        state, task = self._task_state(action)
        if state == "verified":
            return self.reconcile(action, action_key=action_key, candidate=candidate)
        if state == "conflict":
            if task.get("taskStatus") == "CANCELED":
                return self.reconcile(action, action_key=action_key, candidate=candidate)
            return ActionOutcome("business_state_changed", {"reason": "oa_task_state_conflict", "readback": task})
        if state == "invalid":
            return ActionOutcome("failed", {"reason": "oa_task_target_invalid"})
        if state != "running":
            return ActionOutcome("uncertain", {"reason": "oa_current_task_unresolved"})
        if revert_action != OA_REVERT_FOR_APPROVAL:
            return ActionOutcome("business_state_changed", {"reason": "oa_return_to_previous_member_only"})
        process_id, task_id = action.target["process_instance_id"], action.target["task_id"]
        try:
            activities = self.dws.read_oa_revert_activities(task_id)
            native = self.dws.read_oa_approval_detail(process_id)
        except DwsError:
            return ActionOutcome("business_state_changed", {"reason": "oa_previous_return_route_unavailable"})
        previous_activity = previous_approval_activity(activities, native, process_id, task_id)
        if previous_activity != target_activity:
            return ActionOutcome("business_state_changed", {"reason": "oa_return_to_previous_member_only"})
        receipt = self.dws.revert_oa_approval_task(
            process_instance_id=process_id,
            task_id=task_id,
            target_activity_id=target_activity,
            revert_action=revert_action,
            remark=remark,
        )
        if isinstance(receipt, dict) and (receipt.get("success") is False or receipt.get("result") is False):
            return ActionOutcome("failed", {"reason": "oa_revert_provider_rejected", "provider_response": receipt})
        # Save the response before another provider read can fail or the process stops.
        accepted = self._accepted(receipt)
        return ActionOutcome("uncertain", {
            "reason": "oa_return_readback_pending" if accepted else "oa_return_acceptance_unconfirmed",
            "provider_response": receipt,
            "dispatch_principal_user_id": str(task.get("userid") or task.get("userId") or ""),
            "accepted_action_digest": sha256(action.model_dump_json().encode()).hexdigest(),
        })

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        attempt = candidate.get("action_attempt")
        prior = json.loads(attempt.get("result_json", "{}")) if isinstance(attempt, dict) else {}
        unresolved = ActionOutcome("uncertain", {**prior, "reason": "oa_return_evidence_unverified"})
        principal = self.dws.get_current_user_id()
        if (not self._has_bound_attempt(candidate, action_key)
            or not self._accepted(prior.get("provider_response"))
            or not principal or prior.get("dispatch_principal_user_id") != principal
            or prior.get("accepted_action_digest") != sha256(action.model_dump_json().encode()).hexdigest()):
            return unresolved
        process_id = action.target["process_instance_id"]
        native = self.dws.read_oa_approval_detail(process_id)
        detail = native.get("result") if isinstance(native, dict) else None
        if (not isinstance(native, dict) or native.get("success") is not True
            or not isinstance(detail, dict) or detail.get("processInstanceId") != process_id
            or not isinstance(detail.get("businessId"), str) or not detail["businessId"]):
            return unresolved
        data = self.dws.read_oa_process_instance_openapi(process_id)
        source = data.get("process_instance") if isinstance(data, dict) else None
        if (not isinstance(data, dict) or data.get("errcode") != 0 or not isinstance(source, dict)
            or source.get("business_id") != detail["businessId"]
            or not isinstance(source.get("tasks"), list) or not isinstance(source.get("operation_records"), list)):
            return unresolved
        source_tasks = [task for task in source["tasks"] if isinstance(task, dict)
            and str(task.get("taskid")) == action.target["task_id"]]
        if len(source_tasks) != 1 or source_tasks[0].get("task_status") != "CANCELED":
            return unresolved

        approved_remark = action.payload["remark"]
        matching_records = []
        for record in source["operation_records"]:
            if not isinstance(record, dict):
                return unresolved
            operation_type = record.get("operation_type")
            author = record.get("userid")
            remark = record.get("remark")
            if isinstance(operation_type, str) and operation_type and operation_type != "REDIRECT_PROCESS":
                continue
            if isinstance(author, str) and author and author != principal:
                continue
            if isinstance(remark, str) and remark and remark != approved_remark:
                continue
            if operation_type != "REDIRECT_PROCESS" or author != principal or remark != approved_remark:
                return unresolved
            matching_records.append(record)
        if len(matching_records) != 1:
            return unresolved

        target_activity_id = action.target["target_activity_id"]
        # Repeated returns can create multiple tasks at the same activity. This
        # readback shows the activity exists without attributing those task IDs
        # to this particular return.
        destination_observed = any(
            isinstance(task, dict)
            and task.get("activity_id") == target_activity_id
            and task.get("taskid") is not None
            and str(task["taskid"]).strip()
            and str(task["taskid"]) != action.target["task_id"]
            for task in source["tasks"]
        )
        if not destination_observed:
            return unresolved
        return ActionOutcome("verified", {
            **prior,
            "process_instance_id": process_id,
            "task_id": action.target["task_id"],
            "destination_activity_id": target_activity_id,
            "return_record": {
                "type": matching_records[0]["operation_type"],
                "user_id": principal,
                "date": matching_records[0].get("date"),
                "remark_sha256": sha256(approved_remark.encode()).hexdigest(),
            },
        })


class OaRedirectHandler:
    def __init__(self, dws: object) -> None:
        self.dws = dws

    def _state(self, action: ProposedAction) -> ActionOutcome:
        process_id = action.target.get("process_instance_id")
        task_id = action.target.get("task_id")
        new_owner = action.target.get("to_actioner_id")
        if not all(isinstance(value, str) and value.strip() for value in (process_id, task_id, new_owner)):
            return ActionOutcome("failed", {"reason": "oa_redirect_target_invalid"})
        response = self.dws.read_oa_approval_detail(process_id)
        detail = response.get("result") if isinstance(response, dict) else None
        if not isinstance(detail, dict) or str(detail.get("processInstanceId") or "") != process_id:
            return ActionOutcome("uncertain", {"reason": "oa_detail_unavailable"})
        tasks = detail.get("tasks")
        if not isinstance(tasks, list):
            return ActionOutcome("uncertain", {"reason": "oa_tasks_unavailable"})
        source = next((item for item in tasks if isinstance(item, dict) and str(item.get("taskId")) == task_id), None)
        if source is None:
            return ActionOutcome("uncertain", {"reason": "oa_source_task_missing"})
        owner = source.get("userid", source.get("userId"))
        current_user = self.dws.get_current_user_id()
        if not owner or not current_user:
            return ActionOutcome("uncertain", {"reason": "oa_redirect_owner_unavailable", "readback": source})
        if owner != current_user:
            return ActionOutcome("business_state_changed", {"reason": "oa_redirect_source_owner_conflict", "readback": source})
        status = str(source.get("taskStatus") or "").upper()
        result = str(source.get("taskResult") or "").upper()
        new_task = next((item for item in tasks if isinstance(item, dict)
                         and str(item.get("taskId")) != task_id
                         and item.get("userid", item.get("userId")) == new_owner
                         and str(item.get("taskStatus") or "").upper() == "RUNNING"), None)
        if status == "COMPLETED" and result in {"REDIRECT", "REDIRECT_PROCESS"} and new_task:
            return ActionOutcome("verified", {"source_task": source, "new_task": new_task})
        if status == "RUNNING":
            return ActionOutcome("confirmed_no_effect", {"source_task": source})
        if status == "COMPLETED":
            return ActionOutcome("business_state_changed", {"reason": "oa_redirect_result_conflict", "source_task": source})
        return ActionOutcome("uncertain", {"source_task": source})

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        remark = action.payload.get("remark", "")
        if not isinstance(remark, str):
            return ActionOutcome("failed", {"reason": "oa_redirect_remark_invalid"})
        before = self._state(action)
        if before.status != "confirmed_no_effect":
            return before
        response = self.dws.redirect_oa_approval_task(
            action.target["task_id"], action.target["to_actioner_id"], remark,
        )
        if not isinstance(response, dict) or response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response if isinstance(response, dict) else {}})
        after = self._state(action)
        return ActionOutcome("uncertain", after.provider_result) if after.status == "confirmed_no_effect" else after

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        return self._state(action)


class OaAppendApproverHandler:
    """Add one approver (加签) to the principal's own running OA task.

    Only ``before`` and ``parallel`` are registered: both put a running task in
    front of the appended person at once, which is what the readback checks.
    ``after`` would not create their task until the principal acts, so its
    result could not be verified here.
    """

    def __init__(self, dws: object) -> None:
        self.dws = dws

    def _read(self, action: ProposedAction) -> tuple[ActionOutcome | None, list[dict[str, object]], dict[str, object] | None]:
        process_id = action.target.get("process_instance_id")
        task_id = action.target.get("task_id")
        appender = action.target.get("appender_user_id")
        kind = action.payload.get("type")
        if (not all(isinstance(value, str) and value.strip() for value in (process_id, task_id, appender))
                or kind not in ("before", "parallel")):
            return ActionOutcome("failed", {"reason": "oa_append_parameters_invalid"}), [], None
        response = self.dws.read_oa_approval_detail(process_id)
        detail = response.get("result") if isinstance(response, dict) else None
        if not isinstance(detail, dict) or str(detail.get("processInstanceId") or "") != process_id:
            return ActionOutcome("uncertain", {"reason": "oa_detail_unavailable"}), [], None
        tasks = detail.get("tasks")
        if not isinstance(tasks, list):
            return ActionOutcome("uncertain", {"reason": "oa_tasks_unavailable"}), [], None
        tasks = [item for item in tasks if isinstance(item, dict)]
        source = next((item for item in tasks if str(item.get("taskId")) == task_id), None)
        if source is None:
            return ActionOutcome("uncertain", {"reason": "oa_source_task_missing"}), tasks, None
        return None, tasks, source

    @staticmethod
    def _owner(task: dict[str, object]) -> object:
        return task.get("userid", task.get("userId"))

    def _appender_tasks(self, tasks: list[dict[str, object]], action: ProposedAction) -> list[dict[str, object]]:
        return [item for item in tasks
                if self._owner(item) == action.target["appender_user_id"]
                and str(item.get("taskStatus") or "").upper() == "RUNNING"]

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        problem, tasks, source = self._read(action)
        if problem is not None:
            return problem
        current_user = self.dws.get_current_user_id()
        if not current_user:
            return ActionOutcome("uncertain", {"reason": "oa_append_owner_unavailable", "readback": source})
        if self._owner(source) != current_user:
            return ActionOutcome("business_state_changed", {"reason": "oa_append_source_owner_conflict", "readback": source})
        if str(source.get("taskStatus") or "").upper() != "RUNNING":
            return ActionOutcome("business_state_changed", {"reason": "oa_append_source_not_running", "readback": source})
        if self._appender_tasks(tasks, action):
            # They already have a task here, so a "new" one could not be told
            # apart from it afterwards.
            return ActionOutcome("business_state_changed", {"reason": "oa_append_approver_already_pending"})
        known = {str(item.get("taskId")) for item in tasks}
        response = self.dws.append_oa_approval_task(
            process_instance_id=action.target["process_instance_id"],
            task_id=action.target["task_id"],
            appender_user_id=action.target["appender_user_id"],
            kind=action.payload["type"],
        )
        if not isinstance(response, dict) or response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response if isinstance(response, dict) else {}})
        problem, after, _ = self._read(action)
        if problem is not None:
            return ActionOutcome("uncertain", {**problem.provider_result, "provider_result": response})
        added = [item for item in self._appender_tasks(after, action) if str(item.get("taskId")) not in known]
        if added:
            return ActionOutcome("verified", {"source_task_id": action.target["task_id"],
                                              "new_tasks": added, "provider_result": response})
        return ActionOutcome("uncertain", {"reason": "oa_append_task_not_visible", "provider_result": response})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        problem, tasks, source = self._read(action)
        if problem is not None:
            return problem
        added = self._appender_tasks(tasks, action)
        if added:
            return ActionOutcome("verified", {"source_task": source, "new_tasks": added})
        if str(source.get("taskStatus") or "").upper() == "RUNNING":
            return ActionOutcome("confirmed_no_effect", {"source_task": source})
        return ActionOutcome("uncertain", {"source_task": source})


def _provider_identity(response: object, field: str) -> str:
    if not isinstance(response, dict) or response.get("success") is False or response.get("errcode") not in (None, 0):
        return ""
    direct = response.get(field)
    nested = response.get("result")
    value = direct if isinstance(direct, str) else nested.get(field) if isinstance(nested, dict) else None
    return value.strip() if isinstance(value, str) else ""


class DocumentCreateHandler:
    """Verify a newly created document by ID, name, and exact body."""

    def __init__(self, dws: object) -> None:
        self.dws = dws

    def _readback(self, action: ProposedAction, node_id: str, response: dict[str, object] | None = None) -> ActionOutcome:
        name = action.target["name"]
        content = action.payload["content"]
        info = self.dws.doc_info(node_id)
        doc = self.dws.read_doc(node_id)
        info_result = info.get("result", info) if isinstance(info, dict) else None
        doc_result = doc.get("result", doc) if isinstance(doc, dict) else None
        if (isinstance(info_result, dict) and info_result.get("nodeId") == node_id
                and info_result.get("name") == name and isinstance(doc_result, dict)
                and doc_result.get("markdown") == content):
            return ActionOutcome("verified", {"nodeId": node_id, "provider_result": response or {},
                                               "readback": {"nodeId": node_id, "name": name}})
        return ActionOutcome("uncertain", {"reason": "document_readback_mismatch", "nodeId": node_id})

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        name = action.target.get("name")
        content = action.payload.get("content")
        if set(action.target) != {"name"} or not isinstance(name, str) or not name.strip() or not isinstance(content, str) or not content.strip():
            return ActionOutcome("failed", {"reason": "document_creation_parameters_invalid"})
        response = self.dws.create_markdown_doc(name, content)
        node_id = _provider_identity(response, "nodeId")
        if node_id:
            return self._readback(action, node_id, response)
        if isinstance(response, dict) and response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response})
        return ActionOutcome("uncertain", {"reason": "document_node_id_missing"})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        attempt = candidate.get("action_attempt")
        raw = attempt.get("result_json") if isinstance(attempt, dict) else None
        try:
            prior = json.loads(raw) if isinstance(raw, str) else {}
        except json.JSONDecodeError:
            prior = {}
        node_id = prior.get("nodeId") if isinstance(prior, dict) else None
        if isinstance(node_id, str) and node_id:
            return self._readback(action, node_id)
        # A bounded document search cannot prove absence after an unknown create.
        return None


class DocumentCommentHandler:
    def __init__(self, dws: object) -> None:
        self.dws = dws

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        node_id = action.target.get("node_id")
        content = action.payload.get("content")
        if not isinstance(node_id, str) or not node_id.strip() or not isinstance(content, str) or not content.strip():
            return ActionOutcome("failed", {"reason": "document_comment_parameters_invalid"})
        response = self.dws.create_doc_comment(node_id, content)
        comment_key = _provider_identity(response, "commentKey")
        if comment_key:
            return ActionOutcome("verified", {"commentKey": comment_key, "node_id": node_id, "provider_result": response})
        if isinstance(response, dict) and response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response})
        return ActionOutcome("uncertain", {"reason": "document_comment_key_missing"})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        return ActionOutcome("uncertain", {
            "reason": "comment_operation_identity_unavailable",
            "node_id": action.target["node_id"],
            "readback": self.dws.read_doc_comments(action.target["node_id"]),
        })


class OaCommentHandler:
    def __init__(self, dws: object) -> None:
        self.dws = dws

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        process_id = action.target.get("process_instance_id")
        content = action.payload.get("content")
        if not isinstance(process_id, str) or not process_id.strip() or not isinstance(content, str) or not content.strip():
            return ActionOutcome("failed", {"reason": "oa_comment_parameters_invalid"})
        dispatch_started_at = datetime.now(timezone.utc).isoformat()
        response = self.dws.comment_oa_approval(process_id, content)
        comment_key = _provider_identity(response, "commentKey") or _provider_identity(response, "commentId")
        if comment_key:
            return ActionOutcome("verified", {"comment_id": comment_key, "process_instance_id": process_id, "provider_result": response})
        if isinstance(response, dict) and response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response})
        return self.reconcile(
            action,
            action_key=action_key,
            candidate={"action_attempt": {
                "status": "uncertain",
                "external_action_key": action_key,
                "created_at": dispatch_started_at,
            }},
        )

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        process_id = action.target.get("process_instance_id")
        content = action.payload.get("content")
        unresolved = ActionOutcome("uncertain", {
            "reason": "comment_operation_identity_unavailable",
            "process_instance_id": process_id,
        })
        if not isinstance(process_id, str) or not process_id.strip() or not isinstance(content, str) or not content.strip():
            return unresolved
        # The records endpoint contains only operation summaries. The native
        # detail owns complete remarks, authors and millisecond event times.
        response = self.dws.read_oa_approval_detail(process_id)
        detail = response.get("result") if isinstance(response, dict) else None
        if (
            not isinstance(response, dict) or response.get("success") is not True
            or not isinstance(detail, dict) or detail.get("processInstanceId") != process_id
            or response.get("hasMore") is True or detail.get("hasMore") is True
        ):
            return unresolved
        records = detail.get("operationRecords")
        attempt = candidate.get("action_attempt")
        if (
            not isinstance(records, list) or not isinstance(attempt, dict)
            or attempt.get("status") != "uncertain"
            or attempt.get("external_action_key") != action_key
        ):
            return unresolved
        try:
            boundary = datetime.fromisoformat(attempt["created_at"])
        except (KeyError, TypeError, ValueError):
            return unresolved
        if boundary.tzinfo is None:
            return unresolved
        principal = self.dws.get_current_user_id()
        if not isinstance(principal, str) or not principal:
            return unresolved
        matches = []
        observed_at = datetime.now(timezone.utc).timestamp() * 1000
        for record in records:
            if not isinstance(record, dict) or record.get("type") != "ADD_REMARK":
                continue
            author = record.get("userId")
            remark = record.get("remark")
            if isinstance(author, str) and author and author != principal:
                continue
            if isinstance(remark, str) and remark and remark != content:
                continue
            event_time = record.get("date")
            if type(event_time) is not int or event_time <= 0 or event_time > observed_at:
                return unresolved
            if event_time < boundary.timestamp() * 1000:
                continue
            if author != principal or remark != content:
                return unresolved
            matches.append(record)
        if len(matches) != 1:
            return unresolved
        record = matches[0]
        return ActionOutcome("verified", {
            "process_instance_id": process_id,
            "operation_record": {
                "type": record["type"], "user_id": principal, "date": record["date"],
            },
            "content_sha256": sha256(content.encode("utf-8")).hexdigest(),
        })


class MessageEmotionHandler:
    def __init__(self, dws: object) -> None:
        self.dws = dws

    def _emoji_readback(self, action: ProposedAction) -> ActionOutcome:
        response = self.dws.list_message_emotion_replies(action.target["message_id"])
        result = response.get("result") if isinstance(response, dict) else None
        messages = result.get("messages") if isinstance(result, dict) else None
        if not isinstance(messages, list):
            return ActionOutcome("uncertain", {"reason": "reaction_readback_unavailable"})
        current_user = self.dws.get_current_user_id()
        for message in messages:
            if not isinstance(message, dict) or message.get("openMessageId") != action.target["message_id"]:
                continue
            replies = message.get("emotionReplyList")
            if not isinstance(replies, list):
                break
            for reply in replies:
                if (isinstance(reply, dict) and reply.get("emoji") == action.payload.get("emoji")
                        and isinstance(reply.get("replyUsers"), list)):
                    # The native API returns participant names/nicks, not user IDs.
                    for name in reply["replyUsers"]:
                        if not isinstance(name, str) or not name.strip():
                            continue
                        profiles = self.dws.search_user_profiles(name)
                        identities = {
                            profile.user_id for profile in profiles
                            if name in (profile.name, profile.nick)
                        }
                        if current_user and identities == {current_user}:
                            return ActionOutcome("verified", {
                                "readback": reply, "message_id": action.target["message_id"],
                                "user_id": current_user,
                            })
        return ActionOutcome("uncertain", {"reason": "reaction_not_in_readback"})

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        conversation_id = action.target.get("conversation_id")
        message_id = action.target.get("message_id")
        if not isinstance(conversation_id, str) or not conversation_id.strip() or not isinstance(message_id, str) or not message_id.strip():
            return ActionOutcome("failed", {"reason": "reaction_target_invalid"})
        if action.operation == "add_message_emoji":
            emoji = action.payload.get("emoji")
            if not isinstance(emoji, str) or not emoji.strip():
                return ActionOutcome("failed", {"reason": "emoji_missing"})
            response = self.dws.add_message_emoji(conversation_id, message_id, emoji)
            if isinstance(response, dict) and response.get("success") is False:
                return ActionOutcome("failed", {"provider_result": response})
            return self._emoji_readback(action)
        elif action.operation == "add_message_text_emotion":
            fields = ("text", "emotion_id", "emotion_name", "background_id")
            values = {field: action.payload.get(field) for field in fields}
            if not all(isinstance(value, str) and value.strip() for value in values.values()):
                return ActionOutcome("failed", {"reason": "text_emotion_parameters_invalid"})
            response = self.dws.add_message_text_emotion(
                conversation_id, message_id, **values,
            )
        else:
            return ActionOutcome("failed", {"reason": "unsupported_reaction_operation"})
        reaction_id = _provider_identity(response, "reactionId")
        if reaction_id:
            return ActionOutcome("verified", {"reactionId": reaction_id, "message_id": message_id, "provider_result": response})
        if isinstance(response, dict) and response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response})
        return ActionOutcome("uncertain", {"reason": "reaction_id_missing"})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        if action.operation == "add_message_emoji":
            return self._emoji_readback(action)
        return None


class TextEmotionCreateHandler:
    def __init__(self, dws: object) -> None:
        self.dws = dws

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        text = action.payload.get("text")
        emotion_name = action.payload.get("emotion_name")
        background_id = action.payload.get("background_id", "")
        if action.target != {"resource": "text_emotion_template"} or not isinstance(text, str) or not text.strip() or not isinstance(emotion_name, str) or not emotion_name.strip() or not isinstance(background_id, str):
            return ActionOutcome("failed", {"reason": "text_emotion_creation_parameters_invalid"})
        response = self.dws.create_message_text_emotion(
            text=text, emotion_name=emotion_name, background_id=background_id,
        )
        emotion_id = _provider_identity(response, "emotionId")
        if emotion_id:
            return ActionOutcome("verified", {"emotionId": emotion_id, "provider_result": response})
        if isinstance(response, dict) and response.get("success") is False:
            return ActionOutcome("failed", {"provider_result": response})
        return ActionOutcome("uncertain", {"reason": "emotion_id_missing"})

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        return None


class WechatPrepareReplyHandler:
    """Verify a local draft for the receipt written by SystemExecutor."""

    def __init__(self, store: object) -> None:
        self.store = store

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        from app.wechat.standard_context import stored_wechat_trigger, wechat_reply_target

        task = self.store.get_reply_task_for_execution(
            candidate["task_id"], candidate["execution_generation"],
        )
        if task is None or task.channel != "wechat":
            return ActionOutcome("failed", {"reason": "wechat_task_unavailable"})
        trigger = stored_wechat_trigger(task)
        account_id = trigger.account_id if trigger is not None else action.target["account_id"]
        if action.effect != "none" or action.target != wechat_reply_target(task, account_id):
            return ActionOutcome("failed", {"reason": "wechat_draft_target_mismatch"})
        delivery_key = agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity=action.action_identity,
            execution_generation=task.execution_generation,
            proposal_revision=candidate["proposal_revision"],
        )
        prepared = self.store.get_outbound_postfix("wechat", delivery_key)
        if prepared is None or action.payload["text"] != prepared.final_body:
            return ActionOutcome("failed", {"reason": "reviewed_message_preparation_mismatch"})
        return ActionOutcome("verified", {
            "kind": "wechat_reply_draft",
            "draft_id": candidate["candidate_id"],
            "conversation_title": task.conversation_title,
            "trigger_message_id": task.trigger_message_id,
            "trigger_at": task.trigger_create_time,
            "trigger_text": task.trigger_text[:240],
        })

    # The receipt is the local effect. Repeating verification after an interrupted
    # dispatch lets the executor write it without a separate draft or send operation.
    reconcile = dispatch


class WechatSendMessageHandler:
    """Send one reviewed WeChat message and report the delivery's outcome.

    The reviewed text is already the final prepared body (as for DingTalk), so
    the handler checks it against the persisted prepared message, creates the
    delivery from the approved action, and drives the existing Sender. The send
    gate in the store re-checks that the standard review approved exactly this
    target and text. Outcomes come from the delivery's own status, so a send the
    Sender could not confirm stays uncertain and is settled by the existing
    read-only reconciliation, never re-sent.
    """

    def __init__(self, store: object, *, sender_factory=None, reader_factory=None,
                 account_factory=None, send_enabled=None) -> None:
        self.store = store
        self._sender_factory = sender_factory
        self._reader_factory = reader_factory
        self._account_factory = account_factory
        self._send_enabled = send_enabled

    def _sending_allowed(self) -> bool:
        if self._send_enabled is not None:
            return bool(self._send_enabled())
        from app import config

        return config.wechat_sender_enabled() and config.wechat_send_mode() == "auto"

    def _runtime(self):
        from app.wechat import service as wechat_service

        account = (self._account_factory() if self._account_factory
                   else _wechat_account(self.store, wechat_service))
        reader = self._reader_factory() if self._reader_factory else wechat_service.build_reader()
        runner = self._sender_factory() if self._sender_factory else wechat_service.build_sender()
        return account, reader, runner

    def _task_and_prepared(self, action: ProposedAction, candidate: dict[str, object]):
        task = self.store.get_reply_task_for_execution(
            candidate["task_id"], candidate["execution_generation"]
        )
        if task is None or task.channel != "wechat":
            return None, None
        delivery_key = agent_message_delivery_key(
            business_object_key=task.business_object_key,
            action_identity=action.action_identity,
            execution_generation=task.execution_generation,
            proposal_revision=candidate["proposal_revision"],
        )
        prepared = self.store.get_outbound_postfix("wechat", delivery_key)
        body = action.payload.get("text")
        if prepared is None or not isinstance(body, str) or body != prepared.final_body:
            return task, None
        return task, prepared

    @staticmethod
    def _from_delivery(delivery) -> ActionOutcome:
        status = delivery.status
        if status == "sent":
            return ActionOutcome("verified", {"delivery_id": delivery.id})
        if status == "superseded":
            return ActionOutcome("business_state_changed", {
                "reason": "wechat_delivery_superseded", "error": delivery.error})
        if status in ("sending", "send_unknown"):
            return ActionOutcome("uncertain", {
                "reason": delivery.error or "wechat_send_unconfirmed", "delivery_id": delivery.id})
        if status == "failed" and delivery.pre_action_failure:
            return ActionOutcome("failed", {
                "reason": delivery.error or "wechat_send_failed_before_action",
                "delivery_id": delivery.id})
        if status == "failed":
            return ActionOutcome("uncertain", {
                "reason": delivery.error or "wechat_send_failed", "delivery_id": delivery.id})
        return ActionOutcome("uncertain", {"reason": f"wechat_delivery_{status}", "delivery_id": delivery.id})

    def dispatch(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome:
        from app.wechat import service as wechat_service
        from app.wechat.accessibility import WechatSender

        task, prepared = self._task_and_prepared(action, candidate)
        if task is None:
            return ActionOutcome("failed", {"reason": "wechat_task_unavailable"})
        if prepared is None:
            return ActionOutcome("failed", {"reason": "reviewed_message_preparation_mismatch"})
        if not self._sending_allowed():
            return ActionOutcome("failed", {"reason": "wechat_sending_not_enabled"})
        try:
            delivery_id = self.store.create_standard_wechat_delivery(
                candidate_id=candidate["candidate_id"], review_id=candidate["review_id"],
                action_identity=action.action_identity,
            )
        except ValueError as exc:
            return ActionOutcome("failed", {"reason": "wechat_delivery_not_creatable", "detail": str(exc)})
        delivery = self.store.get_wechat_delivery_by_id(delivery_id)
        if delivery is None:
            return ActionOutcome("failed", {"reason": "wechat_delivery_missing"})
        if delivery.status != "ready_to_send":
            return self._from_delivery(delivery)
        if not self.store.wechat_delivery_review_approved(delivery_id):
            return ActionOutcome("failed", {"reason": "wechat_delivery_not_approved", "delivery_id": delivery_id})
        scope = self.store.get_wechat_reply_scope(delivery.account_id, delivery.target_type, delivery.target_id)
        if scope is None:
            return ActionOutcome("failed", {"reason": "wechat_reply_scope_missing", "delivery_id": delivery_id})
        try:
            account, reader, runner = self._runtime()
            if account is None:
                return ActionOutcome("failed", {"reason": "wechat_account_not_ready", "delivery_id": delivery_id})
            refreshed = wechat_service._refresh_direct_binding_evidence(delivery, reader, account)
            if refreshed is None:
                return ActionOutcome("failed", {"reason": "wechat_current_conversation_unreadable", "delivery_id": delivery_id})
            if (scope.target_type == "direct" and scope.binding_status == "unverified"
                    and runner is not None):
                wechat_service.verify_wechat_binding(
                    self.store, scope, runner=runner, is_unique=True,
                    expected_recent_text=refreshed.evidence.get("trigger_text") or "",
                )
                scope = self.store.get_wechat_reply_scope(
                    delivery.account_id, delivery.target_type, delivery.target_id)
                if scope is None:
                    return ActionOutcome("failed", {"reason": "wechat_reply_scope_missing", "delivery_id": delivery_id})
            WechatSender(self.store, runner).send(refreshed, scope, prepared=prepared)
        except ValueError as exc:
            return ActionOutcome("failed", {"reason": "wechat_send_preconditions_failed", "detail": str(exc)})
        except Exception as exc:
            # Whether anything reached WeChat is unknown; reconciliation settles it.
            return ActionOutcome("uncertain", {"reason": "wechat_send_interrupted", "detail": str(exc)[:200],
                                               "delivery_id": delivery_id})
        return self._from_delivery(self.store.get_wechat_delivery_by_id(delivery_id))

    def reconcile(self, action: ProposedAction, *, action_key: str, candidate: dict[str, object]) -> ActionOutcome | None:
        prior = candidate.get("action_attempt")
        if isinstance(prior, dict) and prior.get("status") == "failed":
            return self._reconcile_failed_delivery(action, candidate, prior)
        delivery = self.store.get_wechat_delivery_for_task(candidate["task_id"])
        if delivery is None or delivery.execution_generation != candidate["execution_generation"]:
            return None
        if delivery.status == "superseded":
            return self._from_delivery(delivery)
        if delivery.status != "sent":
            return self._from_delivery(delivery)
        task, prepared = self._task_and_prepared(action, candidate)
        body = action.payload.get("text")
        if (task is None or prepared is None or not isinstance(body, str)
                or body != delivery.reply_text or body != prepared.final_body):
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_candidate_mismatch", "delivery_id": delivery.id,
            })
        evidence = delivery.evidence
        if (evidence.get("standard_candidate_id") != str(candidate.get("candidate_id", candidate.get("id", "")))
                or evidence.get("standard_review_id") != str(candidate.get("review_id", ""))
                or evidence.get("standard_action_identity") != action.action_identity):
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_review_mismatch", "delivery_id": delivery.id,
            })
        return self._readback_delivery(delivery, body)

    def _reconcile_failed_delivery(self, action, candidate, prior) -> ActionOutcome:
        result = json.loads(prior.get("result_json", "{}"))
        if result.get("reason") == "wechat_delivery_not_creatable":
            evidence = self.store.wechat_pre_delivery_rejection(prior, candidate["task_id"])
            if evidence is not None:
                return ActionOutcome("confirmed_no_effect", evidence)
        delivery_id = result.get("delivery_id")
        delivery = self.store.get_wechat_delivery_by_id(delivery_id) if type(delivery_id) is int else None
        old = self.store.get_review_candidate(prior["execution_id"])
        execution = self.store.get_candidate_execution(prior["execution_id"])
        if (delivery is None or old is None or execution is None
                or delivery.status != "failed" or not delivery.pre_action_failure
                or not delivery.action_started_at
                or delivery.task_id != candidate["task_id"] or old["task_id"] != delivery.task_id
                or delivery.execution_generation != old["execution_generation"]
                or delivery.evidence.get("standard_candidate_id") != str(old["id"])
                or delivery.evidence.get("standard_review_id") != str(execution["review_id"])
                or delivery.evidence.get("standard_action_identity") != action.action_identity
                or action.target != {"account_id": delivery.account_id,
                    "target_type": delivery.target_type, "target_id": delivery.target_id,
                    "conversation_id": delivery.conversation_id}):
            return ActionOutcome("uncertain", {"reason": "wechat_prior_delivery_proof_mismatch"})
        return self._readback_delivery(delivery, delivery.reply_text,
            require_scope=True, confirm_no_effect=True)

    def _readback_delivery(self, delivery, body: str, *, require_scope: bool = False,
                          confirm_no_effect: bool = False) -> ActionOutcome:
        try:
            account, reader = self._reader_runtime()
            if account is None or account.account_id != delivery.account_id:
                return ActionOutcome("uncertain", {
                    "reason": "wechat_readback_account_mismatch", "delivery_id": delivery.id,
                })
            messages = reader.read_messages(
                account,
                conversation_id=delivery.conversation_id,
                conversation_type=delivery.target_type,
                since=self._utc_instant(delivery.action_started_at).isoformat(),
                limit=200,
                order="newest",
            )
        except Exception as exc:
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_unavailable", "exception_type": type(exc).__name__,
                "delivery_id": delivery.id,
            })
        if require_scope and any(
            message.account_id != delivery.account_id
            or message.conversation_id != delivery.conversation_id
            or message.conversation_type != delivery.target_type
            for message in messages
        ):
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_scope_mismatch", "delivery_id": delivery.id,
            })
        matches = [
            message for message in messages
            if message.account_id == delivery.account_id
            and message.conversation_id == delivery.conversation_id
            and message.conversation_type == delivery.target_type
            and message.direction == "outbound"
            and message.text == body
            and self._utc_instant(message.sent_at) >= self._utc_instant(delivery.action_started_at)
            and message.message_id
        ]
        window_complete = len(messages) < 200
        if confirm_no_effect:
            proof = {"delivery_id": delivery.id, "readback": {
                "window_complete": window_complete, "match_count": len(matches),
                "account_id": delivery.account_id, "conversation_id": delivery.conversation_id,
                "conversation_type": delivery.target_type, "since": delivery.action_started_at,
                "text_sha256": sha256(body.encode("utf-8")).hexdigest(),
            }}
            if window_complete and not matches:
                return ActionOutcome("confirmed_no_effect", proof)
            return ActionOutcome("uncertain", {**proof, "reason": "wechat_prior_send_not_excluded"})
        if len(matches) == 1 and not window_complete:
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_window_incomplete", "delivery_id": delivery.id,
                "match_count": len(matches), "window_complete": False,
            })
        if len(matches) != 1:
            return ActionOutcome("uncertain", {
                "reason": "wechat_readback_not_unique", "delivery_id": delivery.id,
                "match_count": len(matches), "window_complete": window_complete,
            })
        message = matches[0]
        return ActionOutcome("verified", {
            "delivery_id": delivery.id,
            "readback": {
                "message_id": message.message_id,
                "account_id": message.account_id,
                "conversation_id": message.conversation_id,
                "direction": message.direction,
                "sent_at": message.sent_at,
                "text": message.text,
            },
        })

    @staticmethod
    def _utc_instant(value: str) -> datetime:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc)

    def _reader_runtime(self):
        """Build only the read path; reconciliation must never construct Sender."""
        from app.wechat import service as wechat_service

        account = (self._account_factory() if self._account_factory
                   else _wechat_account(self.store, wechat_service))
        reader = self._reader_factory() if self._reader_factory else wechat_service.build_reader()
        return account, reader


def _wechat_account(store: object, wechat_service: object):
    state = wechat_service.ready_account_state(store)
    return wechat_service.account_from_state(state) if state is not None else None


def native_dws_handlers(store: object, dws: object) -> dict[tuple[str, str], object]:
    from app.dingtang_okr_action import DingtangOkrScoreHandler
    from app.oa_review_request import OaReviewRequestHandler

    from app.dingtalk_file_delivery import DingTalkFileHandler

    handlers: dict[tuple[str, str], object] = native_dingtalk_message_handlers(store, dws)
    handlers[("dingtalk-chat", "send_file")] = DingTalkFileHandler(store, dws)
    handlers[("dingtang-okr", "score_kr")] = DingtangOkrScoreHandler()
    handlers[("dingtalk-calendar", "respond_calendar_event")] = CalendarResponseHandler(dws, store)
    oa = OaDecisionHandler(dws)
    handlers[("dingtalk-oa", "approve")] = oa
    handlers[("dingtalk-oa", "reject")] = oa
    handlers[("dingtalk-oa", "revert_task")] = OaRevertHandler(dws)
    handlers[("dingtalk-oa", "redirect_task")] = OaRedirectHandler(dws)
    handlers[("dingtalk-oa", "append_task")] = OaAppendApproverHandler(dws)
    handlers[("wechat", "prepare_reply")] = WechatPrepareReplyHandler(store)
    handlers[("dingtalk-oa", "comment")] = OaCommentHandler(dws)
    handlers[("dingtalk-oa", "request_review")] = OaReviewRequestHandler(store)
    handlers[("dingtalk-chat", "add_message_emoji")] = MessageEmotionHandler(dws)
    handlers[("dingtalk-chat", "add_message_text_emotion")] = MessageEmotionHandler(dws)
    handlers[("dingtalk-chat", "create_message_text_emotion")] = TextEmotionCreateHandler(dws)
    handlers[("dingtalk-doc", "create_doc_comment")] = DocumentCommentHandler(dws)
    handlers[("dingtalk-doc", "create_document")] = DocumentCreateHandler(dws)
    return handlers
