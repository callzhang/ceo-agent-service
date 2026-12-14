from datetime import UTC, datetime
from hashlib import sha256
import json

import pytest
from pydantic import ValidationError

import app.meeting_alignment_delivery as meeting_alignment_delivery
from app.dingtalk_models import DingTalkMessage
from app.dws_client import DwsError, DwsUserProfile
from app.service_message_sender import ServiceMessageSender
from app.store import AutoReplyStore
from app.meeting_alignment_delivery import (
    MeetingDeliveryError,
    MeetingDeliveryRetry,
    MeetingPreDispatchTargetError,
    deliver_meeting_alignment as _deliver_meeting_alignment,
)
from app.meeting_alignment_models import MeetingAlignmentDecision, MeetingParticipant, MeetingSource
from app.outbound_postfix import compose_outbound_postfix


class _MemoryPostfixStore:
    def __init__(self):
        self.messages = {}
        self.receipts = {}
        self.targets = {}
        self.dispatch_times = {}

    def prepare_meeting_alignment_message(self, *, delivery_key, target_kind, target_id, body, original_text, **kwargs):
        key = ("dingtalk", delivery_key)
        target = (target_kind, target_id.strip())
        if key in self.targets and self.targets[key] != target:
            raise ValueError("meeting prepared target binding conflicts")
        if key in self.messages and key not in self.targets:
            raise ValueError("meeting prepared target is unverified")
        prepared = self.prepare_outbound_postfix("dingtalk", delivery_key, body, original_text, **kwargs)
        self.targets[key] = target
        return prepared

    def resolve_meeting_alignment_delivery_key(self, delivery_key, *, target_kind, target_id):
        legacy_key = delivery_key.strip()
        key = ("dingtalk", legacy_key)
        target = (target_kind, target_id.strip())
        bound = self.targets.get(key)
        prepared = self.messages.get(key)
        if bound == target and prepared is not None:
            return legacy_key
        if bound is not None and prepared is None:
            raise ValueError("meeting prepared target binding conflicts")
        if bound is None and (prepared is not None or key in self.receipts):
            raise ValueError("meeting prepared target is unverified")
        target_json = json.dumps({"kind": target_kind, "id": target[1]}, sort_keys=True)
        return f"{legacy_key}:target:{sha256(target_json.encode()).hexdigest()}"

    def verify_meeting_alignment_target(self, delivery_key, *, target_kind, target_id):
        if self.targets.get(("dingtalk", delivery_key)) != (target_kind, target_id.strip()):
            raise ValueError("meeting prepared target binding conflicts")

    def prepare_outbound_postfix(self, channel, delivery_key, body, original_text, **_):
        key = (channel, delivery_key)
        if key not in self.messages:
            self.messages[key] = compose_outbound_postfix(
                channel=channel,
                delivery_key=delivery_key,
                body=body,
                original_text=original_text,
                feedback_base_url="",
            )
        return self.messages[key]

    def get_outbound_postfix(self, channel, delivery_key):
        return self.messages.get((channel, delivery_key))

    def claim_meeting_message_dispatch(self, delivery_key):
        if delivery_key in self.dispatch_times:
            return None
        self.dispatch_times[delivery_key] = datetime.now(UTC)
        return len(self.dispatch_times)

    def get_prepared_dispatch_time(self, channel, delivery_key, *, operation):
        assert channel == "dingtalk" and operation == "send_message"
        return self.dispatch_times.get(delivery_key)

    def get_outbound_postfix_receipt(self, channel, delivery_key):
        return self.receipts.get((channel, delivery_key))

    def record_outbound_postfix_receipt(
        self, channel, delivery_key, provider_result, *, operation
    ):
        assert operation
        return self.receipts.setdefault((channel, delivery_key), provider_result)


def deliver_meeting_alignment(decision, source, dws, **kwargs):
    postfix_store = getattr(dws, "_postfix_store", None)
    if postfix_store is None:
        postfix_store = _MemoryPostfixStore()
        dws._postfix_store = postfix_store
    sender = kwargs.pop(
        "message_sender", ServiceMessageSender(store=postfix_store, dingtalk=dws)
    )
    delivery_key = kwargs.pop(
        "delivery_key",
        "meeting-test:" + sha256(
            f"{source.meeting_id}|{decision.final_message}|{decision.target}".encode()
        ).hexdigest(),
    )
    return _deliver_meeting_alignment(
        decision,
        source,
        dws,
        message_sender=sender,
        delivery_key=delivery_key,
        **kwargs,
    )


def meeting_source(*, one_to_one: bool = False, unresolved_other: bool = False):
    participants = [
        {"name": "Derek", "user_id": "u-derek", "open_dingtalk_id": "open-derek"},
        {
            "name": "A",
            "user_id": "" if unresolved_other else "u-a",
            "open_dingtalk_id": "" if unresolved_other else "open-a",
        },
    ]
    if not one_to_one:
        participants.append(
            {"name": "B", "user_id": "u-b", "open_dingtalk_id": "open-b"}
        )
    return MeetingSource.model_validate(
        {
            "meeting_id": "minutes-1",
            "title": "上线评审",
            "status": "ended",
            "started_at": "2026-07-14T09:00:00+08:00",
            "ended_at": "2026-07-14T10:00:00+08:00",
            "participants": participants,
            "attendee_evidence": "calendar",
            "attendee_roster_complete": True,
            "creator": participants[1] if not one_to_one else None,
            "current_user_id": "u-derek",
            "summary": "",
            "transcript": [],
        }
    )


def send_decision(*, target="group", mention_names=None):
    resolved_mention_names = mention_names if mention_names is not None else ["A", "B"]
    if target == "group":
        target_payload = {
            "kind": "group",
            "conversation_id": "cid-first",
            "direct_user_id": "",
            "title": "项目群",
            "candidates": [
                {
                    "conversation_id": "cid-first",
                    "title": "项目群",
                    "evidence": ["最近讨论"],
                },
                {
                    "conversation_id": "cid-second",
                    "title": "备用群",
                    "evidence": ["参会人重合"],
                },
            ],
        }
    elif target == "direct":
        target_payload = {
            "kind": "direct",
            "conversation_id": "",
            "direct_user_id": "u-a",
            "title": "A",
            "candidates": [],
        }
    else:
        target_payload = None
    return MeetingAlignmentDecision.model_validate(
        {
            "action": "send",
            "message_title": "上线评审",
            "audience_scope": "personal" if target == "direct" else "business",
            "trigger_reasons": ["unresolved_disagreement"],
            "topics": [
                {
                    "title": "上线范围",
                    "state": "unresolved",
                    "views": [
                        {"speaker": "A", "view": "全量", "reason": "效率"},
                        {"speaker": "B", "view": "灰度", "reason": "风险"},
                    ],
                    "conclusion": "",
                    "alignment_reason": "",
                }
            ],
            "derek_viewpoint": None,
            "key_questions": [
                {"question": "选择哪个范围？", "answer_owner_names": ["A"]}
            ],
            "mention_names": resolved_mention_names,
            "target": target_payload,
            "final_message": "会后对齐｜上线评审\n\n"
            + "\n".join(
                f"@{name} 请确认对应事项。" for name in resolved_mention_names
            ),
            "audit_summary": "发现未对齐议题",
            "confidence": 0.7,
        }
    )


def business_group_payload(payload):
    payload["audience_scope"] = "business"
    payload["target"] = {
        "kind": "group",
        "conversation_id": "cid-first",
        "direct_user_id": "",
        "title": "项目群",
        "candidates": [{
            "conversation_id": "cid-first",
            "title": "项目群",
            "evidence": ["承接本次会议业务"],
        }],
    }
    return payload


def message(sender_name, *, user_id="", open_id=""):
    return DingTalkMessage(
        open_conversation_id="cid-first",
        open_message_id=f"msg-{sender_name}",
        conversation_title="项目群",
        single_chat=False,
        sender_name=sender_name,
        sender_user_id=user_id or None,
        sender_open_dingtalk_id=open_id or None,
        create_time="2026-07-14 10:01:00",
        content="上下文",
    )


class FakeDws:
    def __init__(self):
        self.conversation_info = {
            "openConversationId": "cid-first",
            "title": "项目群",
            "singleChat": False,
            "memberCount": 3,
        }
        self.profiles: dict[str, list[DwsUserProfile]] = {}
        self.recent_messages: list[DingTalkMessage] = []
        self.group_member_open_ids = {"open-derek", "open-a", "open-b"}
        self.group_member_queries: list[str] = []
        self.send_result = {"success": True, "result": {"openMessageId": "msg-sent"}}
        self.send_status_result = {"success": True, "result": {"status": "SUCCESS"}}
        self.send_error = None
        self.verify_error = None
        self.sent: list[dict] = []
        self.status_queries: list[str] = []
        self.search_queries: list[str] = []
        self.hr_user_ids: set[str] = set()

    def get_conversation_info(self, conversation_id):
        return {**self.conversation_info, "openConversationId": conversation_id}

    def list_group_member_open_dingtalk_ids(self, conversation_id):
        self.group_member_queries.append(conversation_id)
        return set(self.group_member_open_ids)

    def search_user_profiles(self, query):
        self.search_queries.append(query)
        return list(self.profiles.get(query, []))

    def is_hr_user(self, user_id):
        return user_id in self.hr_user_ids

    def read_recent_messages(self, conversation, limit=50):
        return self.recent_messages[:limit]

    def send_message(self, conversation_id, text, **kwargs):
        self.sent.append(
            {"conversation_id": conversation_id, "text": text, **kwargs}
        )
        if self.send_error is not None:
            raise self.send_error
        return self.send_result

    def verify_message_send_result(self, send_result):
        if self.verify_error is not None:
            raise self.verify_error
        task_id = send_result.get("result", {}).get("openTaskId", "")
        if send_result.get("result", {}).get("openMessageId"):
            return {"state": "sent", "open_task_id": "", "status_result": {}}
        if not task_id:
            return {"state": "ambiguous", "open_task_id": "", "status_result": {}}
        self.status_queries.append(task_id)
        status = self.send_status_result.get("result", {}).get("status")
        state = {"SUCCESS": "sent", "FAILED": "failed"}.get(status, "ambiguous")
        return {
            "state": state,
            "open_task_id": task_id,
            "status_result": self.send_status_result,
        }


def test_group_delivery_uses_explicit_group_id_independently_of_candidate_order(tmp_path):
    dws = FakeDws()
    sender = ServiceMessageSender(
        store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws
    )

    decision = send_decision()
    target = decision.target.model_copy(update={
        "candidates": list(reversed(decision.target.candidates)),
    })
    assert target.candidates[0].conversation_id != target.conversation_id
    result = deliver_meeting_alignment(
        decision.model_copy(update={"target": target}),
        meeting_source(),
        dws,
        message_sender=sender,
        delivery_key="meeting-alignment:minutes-1:job-1",
    )

    assert result.status == "sent"
    assert dws.sent[0]["conversation_id"] == "cid-first"
    assert dws.sent[0]["at_open_dingtalk_ids"] == ["open-a", "open-b"]
    assert dws.sent[0]["at_open_dingtalk_names"] == ["A", "B"]
    assert dws.sent[0]["title"] == "会议跟进｜上线评审"
    assert dws.sent[0].get("user_id") is None
    # The DingTalk `title` above only reaches the push banner and the
    # conversation list; the body has to name the meeting itself.
    assert dws.sent[0]["text"].startswith(
        "# 上线评审\n*时间：2026-07-14 09:00-10:00*\n\n---\n\n"
    )
    assert send_decision().final_message in dws.sent[0]["text"]
    assert dws.sent[0]["text"].endswith("（by明哥分身）")
    assert result.message_text == dws.sent[0]["text"]

    changed = send_decision().model_copy(update={"final_message": "改写后的内容"})
    recovered = deliver_meeting_alignment(
        changed, meeting_source(), dws, message_sender=sender,
        delivery_key="meeting-alignment:minutes-1:job-1",
    )
    assert recovered.message_text == result.message_text
    assert changed.final_message not in recovered.message_text
    assert len(dws.sent) == 1
    replay = deliver_meeting_alignment(
        send_decision(),
        meeting_source(),
        dws,
        message_sender=sender,
        delivery_key="meeting-alignment:minutes-1:job-1",
    )
    assert replay.message_text == result.message_text
    assert len(dws.sent) == 1


def test_mixed_recruiting_summary_sends_sanitized_group_message_and_private_hr_note(
    tmp_path,
):
    dws = FakeDws()
    sender = ServiceMessageSender(
        store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws
    )
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    payload["final_message"] = "招聘站会｜确认下周面试安排和材料负责人。"
    payload["sensitive_private_message"] = {
        "target": {
            "kind": "direct",
            "conversation_id": "",
            "direct_user_id": "u-a",
            "title": "A",
            "candidates": [],
        },
        "message": "人员评价：候选人的管理成熟度仍需进一步验证。",
        "reason": "人员评价不应发送到产品招聘群。",
        "recipient_evidence": ["A 是本次会议中负责招聘事项的 HR"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)

    result = deliver_meeting_alignment(
        decision,
        meeting_source(),
        dws,
        message_sender=sender,
        delivery_key="meeting-alignment:recruiting:job-1",
    )
    replay = deliver_meeting_alignment(
        decision,
        meeting_source(),
        dws,
        message_sender=sender,
        delivery_key="meeting-alignment:recruiting:job-1",
    )

    assert result.sensitive_private_deliveries
    assert result.sensitive_private_deliveries[0].target_id == "u-a"
    assert dws.sent[0]["conversation_id"] == "cid-first"
    assert dws.sent[0]["title"] == "会议跟进｜上线评审"
    assert "管理成熟度" not in dws.sent[0]["text"]
    assert dws.sent[1]["conversation_id"] is None
    assert dws.sent[1]["user_id"] == "u-a"
    assert dws.sent[1]["title"] == "会议跟进｜上线评审"
    assert "管理成熟度" in dws.sent[1]["text"]
    assert replay.send_result == result.send_result
    assert len(dws.sent) == 2


@pytest.mark.parametrize("primary_receipt", [False, True])
@pytest.mark.parametrize("feedback_base_url", ["", "https://feedback.example"])
def test_same_audience_recovery_preserves_bound_split(tmp_path, primary_receipt, feedback_base_url):
    dws = FakeDws()
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "u-a", "title": "A", "candidates": []},
        "message": "Private personnel assessment.",
        "reason": "A owns this personnel decision.",
        "recipient_evidence": ["Verified current responsibility for this issue"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)
    source = meeting_source()
    key = "meeting-alignment:legacy-split"
    ordinary = meeting_alignment_delivery.meeting_followup_message(decision, source)
    prepared = sender.prepare_meeting_alignment(target_kind="group", target_id="cid-first", delivery_key=key, body=ordinary,
                              feedback_base_url=feedback_base_url)
    if primary_receipt:
        sender.send_dingtalk_prepared(prepared, conversation_id="cid-first")
    original_body = prepared.final_body

    result = deliver_meeting_alignment(
        decision, source, dws, message_sender=sender, delivery_key=key
    )
    replay = deliver_meeting_alignment(
        decision, source, dws, message_sender=sender, delivery_key=key
    )

    assert result.sensitive_private_merged is False
    assert result.sensitive_private_deliveries
    assert result.message_text == original_body
    assert len(dws.sent) == 2
    assert payload["sensitive_private_message"]["message"] not in dws.sent[0]["text"]
    assert payload["sensitive_private_message"]["message"] in dws.sent[1]["text"]
    assert replay.sensitive_private_deliveries == result.sensitive_private_deliveries


@pytest.mark.parametrize("feedback_base_url", ["", "https://feedback.example"])
def test_business_summary_keeps_hr_sensitive_content_in_private_message(tmp_path, feedback_base_url):
    dws = FakeDws()
    dws.hr_user_ids.add("u-a")
    sender = ServiceMessageSender(
        store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws
    )
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["final_message"] = "招聘事项已确认，后续按流程推进。"
    payload["sensitive_private_message"] = {
        "target": {
            "kind": "direct",
            "conversation_id": "",
            "direct_user_id": "u-a",
            "title": "A",
            "candidates": [],
        },
        "message": "人员评价：候选人的管理成熟度仍需进一步验证。",
        "reason": "HR 可直接接收该招聘判断。",
        "recipient_evidence": ["A 是本次会议中负责招聘事项的 HR"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)
    source = meeting_source()
    key = "meeting-alignment:recruiting:hr-primary"
    ordinary = meeting_alignment_delivery.meeting_followup_message(decision, source)
    sender.prepare_meeting_alignment(target_kind="group", target_id="cid-first", delivery_key=key, body=ordinary,
                   feedback_base_url=feedback_base_url)

    result = deliver_meeting_alignment(
        decision,
        source,
        dws,
        message_sender=sender,
        delivery_key=key,
    )

    assert result.sensitive_private_deliveries
    assert result.sensitive_private_merged is False
    assert len(dws.sent) == 2
    assert dws.sent[0]["conversation_id"] == "cid-first"
    assert dws.sent[1]["conversation_id"] is None
    assert dws.sent[1]["user_id"] == "u-a"
    assert payload["final_message"] in dws.sent[0]["text"]
    assert "管理成熟度" not in dws.sent[0]["text"]
    assert "管理成熟度" in dws.sent[1]["text"]
    replay = deliver_meeting_alignment(decision, source, dws, message_sender=sender, delivery_key=key)
    assert replay.sensitive_private_merged is False
    assert len(dws.sent) == 2


def test_conflicting_prepared_same_audience_body_fails_before_any_effect(tmp_path):
    dws = FakeDws()
    sender = ServiceMessageSender(store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws)
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "u-a", "title": "A", "candidates": []}, "message": "Sensitive assessment.",
        "reason": "Verified business need", "recipient_evidence": ["Current owner"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)
    sender.prepare_meeting_alignment(target_kind="group", target_id="cid-first", delivery_key="conflict", body="Different immutable body")
    with pytest.raises(MeetingDeliveryError, match="prepared meeting body"):
        deliver_meeting_alignment(decision, meeting_source(), dws, message_sender=sender, delivery_key="conflict")
    assert dws.sent == []


def test_changed_prose_recovers_confirmed_primary_without_resending(tmp_path):
    dws = FakeDws()
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    decision = send_decision(target="direct", mention_names=[])
    source = meeting_source(one_to_one=True)
    prepared = sender.prepare_meeting_alignment(target_kind="user", target_id="u-a",
        delivery_key="confirmed-original", body="Original delivered body")
    store.record_outbound_postfix_receipt("dingtalk", "confirmed-original",
        {"result": {"openMessageId": "original-message"}}, operation="send_message")
    result = deliver_meeting_alignment(decision, source, dws,
        message_sender=sender, delivery_key="confirmed-original")
    assert result.message_text == prepared.final_body
    assert result.send_result["result"]["openMessageId"] == "original-message"
    assert dws.sent == []


@pytest.mark.parametrize("bad_action", ["primary", "sensitive"])
def test_different_audience_recovery_rejects_old_disclosure_before_any_effect(tmp_path, bad_action):
    dws = FakeDws()
    sender = ServiceMessageSender(store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws)
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {"kind": "direct", "direct_user_id": "u-b", "title": "B", "conversation_id": "", "candidates": []},
        "message": "RESTRICTED_TO_B", "reason": "Only B owns this issue",
        "recipient_evidence": ["Verified responsibility and disclosure scope"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)
    source = meeting_source()
    key = "old-hr-merge"
    if bad_action == "primary":
        body = meeting_alignment_delivery.meeting_followup_message(
            decision, source, final_message=f"{decision.final_message}\n\nRESTRICTED_TO_B"
        )
        sender.prepare_meeting_alignment(target_kind="group", target_id="cid-first", delivery_key=key, body=body)
    else:
        sender.prepare_meeting_alignment(target_kind="user", target_id="u-b", delivery_key=f"{key}:sensitive", body="Unexpected private content")
    if bad_action == "primary":
        with pytest.raises(MeetingDeliveryError, match="prepared meeting body"):
            deliver_meeting_alignment(
                decision, source, dws, message_sender=sender, delivery_key=key
            )
        assert dws.sent == []
    else:
        result = deliver_meeting_alignment(
            decision, source, dws, message_sender=sender, delivery_key=key
        )
        assert result.sensitive_private_deliveries
        assert len(dws.sent) == 2
        assert "RESTRICTED_TO_B" not in dws.sent[0]["text"]
        assert "RESTRICTED_TO_B" in dws.sent[1]["text"]
        assert dws.sent[1]["text"] != "Unexpected private content"
        assert dws.sent[1]["text"] == result.sensitive_private_deliveries[0].message_text


@pytest.mark.parametrize("slot", ["primary", "sensitive"])
def test_recovery_never_borrows_receipt_for_a_different_target(tmp_path, slot):
    dws = FakeDws()
    sender = ServiceMessageSender(store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws)
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {"kind": "direct", "direct_user_id": "u-b", "title": "B", "conversation_id": "", "candidates": []},
        "message": "Private section", "reason": "Verified owner",
        "recipient_evidence": ["Verified current scope"],
    }
    first = MeetingAlignmentDecision.model_validate(payload)
    base_key = "target-binding"
    original_primary_key = sender.store.resolve_meeting_alignment_delivery_key(
        base_key, target_kind="group", target_id="cid-first"
    )
    first_result = deliver_meeting_alignment(
        first, meeting_source(), dws, message_sender=sender, delivery_key=base_key
    )
    original_sensitive_key = original_primary_key + ":sensitive"
    assert sender.store.get_outbound_postfix_receipt("dingtalk", original_primary_key)
    assert sender.store.get_outbound_postfix_receipt("dingtalk", original_sensitive_key)
    if slot == "primary":
        payload["target"] = {
            "kind": "group", "conversation_id": "cid-second", "direct_user_id": "",
            "title": "备用群", "candidates": [
                {"conversation_id": "cid-second", "title": "备用群", "evidence": ["当前业务承接"]}
            ],
        }
    else:
        payload["sensitive_private_message"]["target"] = {
            "kind": "direct", "conversation_id": "", "direct_user_id": "u-a",
            "title": "A", "candidates": [],
        }
    changed = MeetingAlignmentDecision.model_validate(payload)
    if slot == "sensitive":
        with pytest.raises(MeetingDeliveryError, match="target binding"):
            deliver_meeting_alignment(
                changed, meeting_source(), dws,
                message_sender=sender, delivery_key=base_key,
            )
        assert len(dws.sent) == 2
    else:
        changed_primary_target = payload["target"]["conversation_id"]
        changed_primary_key = sender.store.resolve_meeting_alignment_delivery_key(
            base_key, target_kind="group", target_id=changed_primary_target
        )
        assert changed_primary_key != original_primary_key
        changed_result = deliver_meeting_alignment(
            changed, meeting_source(), dws,
            message_sender=sender, delivery_key=base_key,
        )
        assert len(dws.sent) == 4
        assert first_result.send_result == changed_result.send_result
        assert changed_result.sensitive_private_merged is False
        assert sender.store.get_outbound_postfix_receipt("dingtalk", changed_primary_key)


def test_legacy_prepared_target_is_not_backfilled_from_a_new_decision(tmp_path):
    dws = FakeDws()
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    decision = send_decision(mention_names=[])
    body = meeting_alignment_delivery.meeting_followup_message(decision, meeting_source())
    prepared = sender.prepare(channel="dingtalk", delivery_key="legacy", body=body)
    with pytest.raises(MeetingDeliveryError, match="target is unverified"):
        deliver_meeting_alignment(decision, meeting_source(), dws, message_sender=sender, delivery_key="legacy")
    assert store.get_outbound_postfix("dingtalk", "legacy") == prepared
    assert store.get_service_state("meeting_delivery_target:v1:dingtalk:legacy") is None
    assert dws.sent == []


def test_target_binding_and_preparation_rollback_together(tmp_path, monkeypatch):
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    original = store._prepare_outbound_postfix_in_transaction
    def fail_after_preparing(db, **kwargs):
        original(db, **kwargs)
        raise RuntimeError("Interrupted preparation")
    monkeypatch.setattr(store, "_prepare_outbound_postfix_in_transaction", fail_after_preparing)
    with pytest.raises(RuntimeError, match="Interrupted"):
        store.prepare_meeting_alignment_message(delivery_key="atomic", body="Body", original_text="",
                                                target_kind="user", target_id="u-a")
    assert store.get_outbound_postfix("dingtalk", "atomic") is None
    assert store.get_service_state("meeting_delivery_target:v1:dingtalk:atomic") is None


def test_concurrent_preparation_cannot_replace_another_recipient(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import json
    from threading import Barrier

    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    barrier = Barrier(2)
    def prepare(target_id):
        barrier.wait()
        try:
            store.prepare_meeting_alignment_message(
                delivery_key="race", body="Same body", original_text="",
                target_kind="user", target_id=target_id,
            )
            return target_id
        except ValueError:
            return None
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(prepare, ["u-a", "u-b"]))
    winners = [value for value in results if value is not None]
    assert len(winners) == 1
    assert json.loads(store.get_service_state("meeting_delivery_target:v1:dingtalk:race")) == {"kind": "user", "id": winners[0]}


@pytest.mark.parametrize("refused_call", [1, 2])
def test_provider_refusal_is_not_reported_as_meeting_sent(tmp_path, refused_call):
    dws = FakeDws()
    original_send = dws.send_message
    def send(*args, **kwargs):
        result = original_send(*args, **kwargs)
        return {"success": False} if len(dws.sent) == refused_call else result
    dws.send_message = send
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {"kind": "direct", "direct_user_id": "u-b", "title": "B", "conversation_id": "", "candidates": []},
        "message": "Private section", "reason": "Verified owner",
        "recipient_evidence": ["Verified current scope"],
    }
    with pytest.raises(MeetingDeliveryError, match="provider rejected"):
        deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws,
                                 message_sender=sender, delivery_key="refused")
    assert len(dws.sent) == refused_call
    refused_key = "refused" if refused_call == 1 else "refused:sensitive"
    assert store.get_outbound_postfix_receipt("dingtalk", refused_key) is None


def test_private_retry_reuses_successful_group_delivery(tmp_path):
    class PrivateFailsOnceDws(FakeDws):
        def __init__(self):
            super().__init__()
            self.private_failures = 0

        def send_message(self, conversation_id, text, **kwargs):
            self.sent.append(
                {"conversation_id": conversation_id, "text": text, **kwargs}
            )
            if conversation_id is None and self.private_failures == 0:
                self.private_failures += 1
                error = DwsError("temporary private delivery preflight failure")
                error.pre_action_failure = True
                raise error
            return self.send_result

    dws = PrivateFailsOnceDws()
    sender = ServiceMessageSender(
        store=AutoReplyStore(tmp_path / "meeting.sqlite3"), dingtalk=dws
    )
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    payload["final_message"] = "招聘站会｜确认下周面试安排。"
    payload["sensitive_private_message"] = {
        "target": {
            "kind": "direct",
            "conversation_id": "",
            "direct_user_id": "u-a",
            "title": "A",
            "candidates": [],
        },
        "message": "人员评价仅私下同步。",
        "reason": "不得发送到招聘业务群。",
        "recipient_evidence": ["A 是本次会议中负责招聘事项的 HR"],
    }
    decision = MeetingAlignmentDecision.model_validate(payload)
    delivery_key = "meeting-alignment:recruiting:retry-private"

    with pytest.raises(MeetingDeliveryRetry, match="sensitive meeting"):
        deliver_meeting_alignment(
            decision,
            meeting_source(),
            dws,
            message_sender=sender,
            delivery_key=delivery_key,
        )

    result = deliver_meeting_alignment(
        decision,
        meeting_source(),
        dws,
        message_sender=sender,
        delivery_key=delivery_key,
    )

    assert result.sensitive_private_deliveries
    assert [item["conversation_id"] for item in dws.sent] == [
        "cid-first",
        None,
        None,
    ]


def test_group_delivery_uses_provider_mentions_without_rewriting_message():
    dws = FakeDws()
    decision = send_decision()
    payload = decision.model_dump()
    payload["final_message"] = "会后对齐｜上线评审\n\n请确认对应事项。"

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload),
        meeting_source(),
        dws,
    )

    assert result.status == "sent"
    assert dws.sent[0]["at_open_dingtalk_names"] == ["A", "B"]


def test_group_delivery_normalizes_a_leading_mention_roster_into_context():
    dws = FakeDws()
    decision = send_decision()
    payload = decision.model_dump()
    payload["final_message"] = "@A @B 请确认对应事项。"

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload),
        meeting_source(),
        dws,
    )

    assert result.status == "sent"
    assert "请 @A、@B 关注以下事项：" in dws.sent[0]["text"]
    assert dws.sent[0]["at_open_dingtalk_names"] == ["A", "B"]


def test_multi_person_delivery_requires_explicit_target():
    with pytest.raises(ValidationError, match="explicit delivery target"):
        send_decision(target=None)


def test_two_person_business_group_delivery_is_allowed():
    result = deliver_meeting_alignment(
        send_decision(mention_names=[]), meeting_source(one_to_one=True), FakeDws()
    )

    assert result.status == "sent"
    assert result.target_kind == "group"


def test_business_summary_direct_delivery_to_meeting_attendee():
    dws = FakeDws()
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["audience_scope"] = "business"

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws
    )

    assert result.status == "sent"
    assert result.target_kind == "direct"
    assert result.target_id == "u-a"
    assert len(dws.sent) == 1
    assert dws.sent[0]["user_id"] == "u-a"
    assert dws.sent[0]["conversation_id"] is None
    assert dws.search_queries == []


def test_approved_transcript_summary_sends_using_the_resolved_directory_id():
    class DirectoryDws(FakeDws):
        def get_user_profile(self, user_id):
            assert user_id == "u-a"
            return DwsUserProfile(user_id="u-a", name="Alex", open_dingtalk_id="open-a")

    dws = DirectoryDws()
    original = meeting_source()
    meeting = original.model_copy(update={
        "attendee_evidence": "transcript", "attendee_roster_complete": False,
        "participants": [original.participants[0], MeetingParticipant(name="Speaker", user_id="")],
    })
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["audience_scope"] = "business"
    result = deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting, dws)

    assert result.status == "sent"
    assert result.target_id == "u-a"
    assert [item["user_id"] for item in dws.sent] == ["u-a"]
    assert dws.search_queries == []


def test_delivery_rejects_principal_as_ordinary_fallback_before_any_send():
    private = False
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    target = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "u-derek",
        "title": "Derek", "candidates": [],
    }
    if private:
        payload["sensitive_private_message"] = {
            "target": target, "message": "Sensitive content", "reason": "Separate audience",
            "recipient_evidence": ["Current responsibility evidence"],
        }
    else:
        payload["target"] = target
        payload["audience_scope"] = "business"
    source = meeting_source().model_copy(update={"creator": meeting_source().participants[0]})
    dws = FakeDws()
    with pytest.raises(
        MeetingDeliveryError,
        match="principal",
    ):
        deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), source, dws)
    assert dws.sent == []
    assert dws.search_queries == []


@pytest.mark.parametrize("state", ["unsendable", "incomplete"])
def test_planned_group_unavailable_never_changes_audience(state):
    dws = FakeDws()
    dws.conversation_info["singleChat"] = True if state == "unsendable" else None
    with pytest.raises(MeetingDeliveryError, match="planned group"):
        deliver_meeting_alignment(send_decision(mention_names=[]), meeting_source(), dws)
    assert dws.sent == []
    assert dws.search_queries == []


def test_hr_primary_does_not_absorb_a_different_private_recipient():
    payload = business_group_payload(send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"}))
    payload["sensitive_private_message"] = {
        "target": {
            "kind": "direct", "conversation_id": "", "direct_user_id": "u-b",
            "title": "B", "candidates": [],
        },
        "message": "Restricted to B", "reason": "Different verified audience",
        "recipient_evidence": ["B current role and content authorization"],
    }
    dws = FakeDws()
    dws.hr_user_ids.add("u-a")
    result = deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws)
    assert result.sensitive_private_merged is False
    assert [message["conversation_id"] for message in dws.sent] == ["cid-first", None]
    assert dws.sent[1]["user_id"] == "u-b"
    assert "Restricted to B" not in dws.sent[0]["text"]


def test_planning_source_does_not_turn_organizer_name_into_delivery_identity():
    source = meeting_source()
    organizer = source.creator.model_copy(update={"user_id": "", "open_dingtalk_id": ""})
    source = source.model_copy(update={"creator": organizer})
    dws = FakeDws()
    dws.profiles["A"] = [DwsUserProfile(user_id="guessed-from-name", name="A")]
    result = meeting_alignment_delivery.resolve_meeting_creator_identity(source, dws)
    assert result.creator.user_id == ""
    assert dws.search_queries == []


def test_planning_source_resolves_organizer_only_from_exact_source_open_id():
    source = meeting_source()
    source = source.model_copy(update={"creator": source.creator.model_copy(update={"user_id": ""})})
    dws = FakeDws()
    result = meeting_alignment_delivery.resolve_meeting_creator_identity(source, dws)
    assert result.creator.user_id == "u-a"
    assert dws.search_queries == []


@pytest.mark.parametrize("alias", [False, True])
def test_personal_identity_resolution_cannot_send_to_principal(alias):
    source = meeting_source(one_to_one=True, unresolved_other=True)
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["target"]["direct_user_id"] = ""
    dws = FakeDws()
    dws.profiles["A"] = [
        DwsUserProfile(
            user_id="alias-user" if alias else "u-derek", name="A",
            open_dingtalk_id="open-derek" if alias else "",
        )
    ]
    with pytest.raises(
        MeetingDeliveryError,
        match="principal",
    ):
        deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), source, dws)
    assert dws.sent == []


@pytest.mark.parametrize("private", [False, True])
@pytest.mark.parametrize("problem", ["duplicate", "alias", "unknown_principal", "missing_evidence"])
def test_delivery_identity_and_evidence_gates_run_before_any_send(private, problem):
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    target = {
        "kind": "direct", "conversation_id": "", "direct_user_id": "u-a",
        "title": "A", "candidates": [],
    }
    if private:
        payload["sensitive_private_message"] = {
            "target": target, "message": "Restricted", "reason": "Different audience",
            "recipient_evidence": ["Current role and content evidence"],
        }
    else:
        payload["target"] = target
    source = meeting_source()
    if problem == "duplicate":
        source = source.model_copy(update={"participants": [*source.participants, source.participants[1]]})
    elif problem == "alias":
        source = source.model_copy(update={"participants": [source.participants[0], source.participants[1].model_copy(update={"open_dingtalk_id": "open-derek"}), source.participants[2]]})
    elif problem == "unknown_principal":
        source = source.model_copy(update={"current_user_id": ""})
    elif not private:
        payload["audit_summary"] = "   "
    decision = MeetingAlignmentDecision.model_validate(payload)
    if problem == "missing_evidence" and private:
        decision = decision.model_copy(update={"sensitive_private_messages": [decision.sensitive_private_messages[0].model_copy(update={"recipient_evidence": []})]})
    dws = FakeDws()
    if private and problem == "alias":
        result = deliver_meeting_alignment(decision, source, dws)
        assert result.sensitive_private_deliveries[0].target_id == 'u-a'
        assert len(dws.sent) == 2
        return
    with pytest.raises(MeetingDeliveryError):
        deliver_meeting_alignment(decision, source, dws)
    assert dws.sent == []
    assert dws.search_queries == []


def test_business_direct_delivery_sends_to_the_explicit_meeting_attendee():
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["audience_scope"] = "business"
    payload["target"].update(direct_user_id="u-b", title="Old display name")
    dws = FakeDws()

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws,
    )
    assert result.target_kind == "direct"
    assert dws.sent[0]["user_id"] == "u-b"
    assert dws.search_queries == []


def test_business_direct_delivery_uses_the_chosen_attendee_without_redirection():
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["audience_scope"] = "business"
    dws = FakeDws()

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload),
        meeting_source(),
        dws,
    )
    assert result.target_kind == "direct"
    assert dws.sent[0]["user_id"] == "u-a"
    assert dws.search_queries == []


def test_business_direct_delivery_rejects_empty_id_without_profile_search():
    payload = send_decision(target="direct", mention_names=[]).model_dump()
    payload["audience_scope"] = "business"
    payload["target"]["direct_user_id"] = ""
    dws = FakeDws()
    dws.profiles["A"] = [
        DwsUserProfile(user_id="u-a", name="A", open_dingtalk_id="open-a")
    ]
    source_payload = meeting_source().model_dump(mode="json")
    source_payload["creator"].update(user_id="", open_dingtalk_id="")

    with pytest.raises(MeetingDeliveryError, match="stable user_id"):
        deliver_meeting_alignment(
            MeetingAlignmentDecision.model_validate(payload),
            MeetingSource.model_validate(source_payload), dws,
        )
    assert dws.sent == []
    assert dws.search_queries == []


def test_personal_direct_delivery_rejects_incomplete_transcript_roster():
    source_payload = meeting_source(one_to_one=True).model_dump()
    source_payload["attendee_evidence"] = "transcript"
    source_payload["attendee_roster_complete"] = False
    dws = FakeDws()

    with pytest.raises(
        MeetingDeliveryError,
        match="complete calendar-backed two-person roster",
    ):
        deliver_meeting_alignment(
            send_decision(target="direct", mention_names=[]),
            MeetingSource.model_validate(source_payload),
            dws,
        )

    assert dws.sent == []


def test_unsendable_group_fails_closed_on_repeated_attempts():
    dws = FakeDws()
    dws.conversation_info["singleChat"] = True
    sender = ServiceMessageSender(store=_MemoryPostfixStore(), dingtalk=dws)

    for _ in range(2):
        with pytest.raises(MeetingDeliveryError, match="planned group"):
            deliver_meeting_alignment(
                send_decision(mention_names=[]), meeting_source(), dws,
                message_sender=sender, delivery_key="meeting-alignment:minutes-1:job-1",
            )
    assert dws.sent == []
    assert dws.search_queries == []


def test_unsendable_group_does_not_use_organizer_open_id():
    dws = FakeDws()
    dws.conversation_info["singleChat"] = True
    source_payload = meeting_source().model_dump(mode="json")
    source_payload["creator"]["user_id"] = ""

    with pytest.raises(MeetingDeliveryError, match="planned group"):
        deliver_meeting_alignment(
            send_decision(mention_names=[]), MeetingSource.model_validate(source_payload), dws,
        )
    assert dws.sent == []
    assert dws.search_queries == []


def test_unsendable_group_does_not_search_calendar_organizer():
    dws = FakeDws()
    dws.conversation_info["singleChat"] = True
    dws.profiles["A"] = [
        DwsUserProfile(user_id="u-a", name="A", open_dingtalk_id="open-a")
    ]
    source_payload = meeting_source().model_dump(mode="json")
    source_payload["creator"].update(user_id="", open_dingtalk_id="")

    with pytest.raises(MeetingDeliveryError, match="planned group"):
        deliver_meeting_alignment(
            send_decision(mention_names=[]), MeetingSource.model_validate(source_payload), dws,
        )
    assert dws.sent == []
    assert dws.search_queries == []


def test_unresolved_decision_can_reach_agent_selected_business_group():
    dws = FakeDws()
    dws.group_member_open_ids.add("open-frontline")
    dws.conversation_info["memberCount"] = 4

    result = deliver_meeting_alignment(send_decision(), meeting_source(), dws)

    assert result.status == "sent"
    assert dws.sent[0]["conversation_id"] == "cid-first"
    assert dws.group_member_queries == []


def test_aligned_decision_can_reach_relevant_team_group():
    dws = FakeDws()
    dws.group_member_open_ids.add("open-frontline")
    dws.conversation_info["memberCount"] = 4
    payload = send_decision().model_dump()
    payload["trigger_reasons"] = ["aligned_disagreement"]
    payload["topics"][0].update(
        state="aligned",
        conclusion="先灰度上线",
        alignment_reason="风险预算已明确",
    )
    payload["key_questions"] = []

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(payload),
        meeting_source(),
        dws,
    )

    assert result.status == "sent"
    assert dws.group_member_queries == []


def test_one_to_one_direct_delivery_resolves_empty_participant_id_uniquely():
    dws = FakeDws()
    dws.profiles["A"] = [
        DwsUserProfile(user_id="u-a", name="A", open_dingtalk_id="open-a")
    ]
    decision = send_decision(target="direct", mention_names=["A"])
    payload = decision.model_dump()
    payload["target"]["direct_user_id"] = ""
    decision = MeetingAlignmentDecision.model_validate(payload)

    result = deliver_meeting_alignment(
        decision, meeting_source(one_to_one=True, unresolved_other=True), dws
    )

    assert result.status == "sent"
    assert dws.sent[0]["conversation_id"] is None
    assert dws.sent[0]["user_id"] == "u-a"


def test_one_to_one_direct_delivery_uses_authoritative_open_id_without_search():
    dws = FakeDws()
    decision_payload = send_decision(
        target="direct", mention_names=["A"]
    ).model_dump()
    decision_payload["target"]["direct_user_id"] = ""
    source_payload = meeting_source(
        one_to_one=True, unresolved_other=True
    ).model_dump()
    source_payload["participants"][1]["open_dingtalk_id"] = "open-a"

    result = deliver_meeting_alignment(
        MeetingAlignmentDecision.model_validate(decision_payload),
        MeetingSource.model_validate(source_payload),
        dws,
    )

    assert result.status == "sent"
    assert dws.sent[0]["conversation_id"] is None
    assert dws.sent[0]["open_dingtalk_id"] == "open-a"
    assert dws.sent[0].get("user_id") is None
    assert dws.search_queries == []


def test_direct_delivery_conversation_id_comes_from_provider_result():
    dws = FakeDws()
    dws.send_result = {
        "success": True,
        "result": {
            "openTaskId": "task-1",
            "openConversationId": "cid-direct-claire",
        },
    }
    dws.send_status_result = {
        "success": True,
        "result": {
            "status": "SUCCESS",
            "openConversationId": "cid-direct-claire",
        },
    }

    result = deliver_meeting_alignment(
        send_decision(target="direct", mention_names=["A"]),
        meeting_source(one_to_one=True),
        dws,
    )

    assert (
        meeting_alignment_delivery.meeting_delivery_conversation_id(result)
        == "cid-direct-claire"
    )


def test_one_to_one_unresolved_identity_retries_without_sending():
    dws = FakeDws()
    dws.profiles["A"] = [
        DwsUserProfile(user_id="u-a-1", name="A", open_dingtalk_id="open-a-1"),
        DwsUserProfile(user_id="u-a-2", name="A", open_dingtalk_id="open-a-2"),
    ]
    decision = send_decision(target="direct", mention_names=["A"])
    payload = decision.model_dump()
    payload["target"]["direct_user_id"] = ""

    with pytest.raises(MeetingDeliveryRetry, match="1:1 target identity"):
        deliver_meeting_alignment(
            MeetingAlignmentDecision.model_validate(payload),
            meeting_source(one_to_one=True, unresolved_other=True),
            dws,
        )

    assert dws.sent == []


def test_ambiguous_mention_is_omitted_without_blocking_group_delivery():
    dws = FakeDws()
    dws.profiles["张三"] = [
        DwsUserProfile(user_id="u-1", name="张三", open_dingtalk_id="open-1"),
        DwsUserProfile(user_id="u-2", name="张三", open_dingtalk_id="open-2"),
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["张三"]), meeting_source(), dws
    )

    assert result.status == "sent"
    assert result.resolved_mentions == []
    assert result.unresolved_mention_names == ["张三"]
    assert dws.sent[0]["at_open_dingtalk_ids"] == []


def test_non_participant_mention_is_not_resolved_from_directory_only():
    dws = FakeDws()
    dws.profiles["曹督军"] = [
        DwsUserProfile(
            user_id="u-cao",
            name="曹督军",
            open_dingtalk_id="open-cao",
        )
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["曹督军"]),
        meeting_source(),
        dws,
    )

    assert result.resolved_mentions == []
    assert result.unresolved_mention_names == ["曹督军"]
    assert dws.sent[0]["at_open_dingtalk_ids"] == []


def test_non_participant_mention_is_allowed_when_transcript_assigns_task():
    dws = FakeDws()
    dws.profiles["曹督军"] = [
        DwsUserProfile(
            user_id="u-cao",
            name="曹督军",
            open_dingtalk_id="open-cao",
        )
    ]
    payload = meeting_source().model_dump()
    payload["transcript"] = [
        {
            "speaker_name": "A",
            "speaker_user_id": "u-a",
            "timestamp": "00:10:00",
            "text": "客户 sample 时间这个任务交给曹督军负责确认。",
        }
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["曹督军"]),
        MeetingSource.model_validate(payload),
        dws,
    )

    assert [mention.open_dingtalk_id for mention in result.resolved_mentions] == [
        "open-cao"
    ]
    assert result.unresolved_mention_names == []
    assert dws.sent[0]["at_open_dingtalk_ids"] == ["open-cao"]


def test_non_attendee_with_verified_todo_is_mentioned_without_assignment_keywords():
    from app.meeting_alignment_models import MeetingFollowUpTodo

    dws = FakeDws()
    payload = meeting_source().model_dump()
    payload["transcript"] = [{"speaker_name": "A", "text": "I’ll have Casey give you a thorough demo."}]
    decision = send_decision(mention_names=["Casey"]).model_copy(update={
        "follow_up_todos": [MeetingFollowUpTodo(
            kind="delivery", title="Demonstrate the product", executor_user_id="u-casey",
            executor_name="Casey", executor_open_dingtalk_id="open-casey", assignment_paragraphs=[1],
            source_excerpt="I’ll have Casey give you a thorough demo.",
        )],
    })

    result = deliver_meeting_alignment(decision, MeetingSource.model_validate(payload), dws)

    assert [m.open_dingtalk_id for m in result.resolved_mentions] == ["open-casey"]
    assert dws.sent[0]["at_open_dingtalk_ids"] == ["open-casey"]


def test_duplicate_canonical_participant_names_are_inherently_ambiguous():
    dws = FakeDws()
    dws.group_member_open_ids.add("open-a-duplicate")
    dws.conversation_info["memberCount"] = 4
    source_payload = meeting_source().model_dump()
    source_payload["participants"].append(
        {
            "name": " a ",
            "user_id": "u-a-duplicate",
            "open_dingtalk_id": "open-a-duplicate",
        }
    )
    dws.profiles["A"] = [
        DwsUserProfile(user_id="u-a", name="A", open_dingtalk_id="open-a")
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["A"]),
        MeetingSource.model_validate(source_payload),
        dws,
    )

    assert result.resolved_mentions == []
    assert result.unresolved_mention_names == ["A"]
    assert dws.sent[0]["at_open_dingtalk_ids"] == []
    assert dws.search_queries == []


def test_participant_user_id_mismatch_does_not_mention_wrong_person():
    dws = FakeDws()
    source = meeting_source()
    payload = source.model_dump()
    payload["participants"][1]["open_dingtalk_id"] = ""
    dws.profiles["A"] = [
        DwsUserProfile(
            user_id="u-someone-else",
            name="A",
            open_dingtalk_id="open-someone-else",
        )
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["A"]),
        MeetingSource.model_validate(payload),
        dws,
    )

    assert result.status == "sent"
    assert result.resolved_mentions == []
    assert result.unresolved_mention_names == ["A"]
    assert dws.sent[0]["at_open_dingtalk_ids"] == []


def test_single_fuzzy_name_match_is_not_selected():
    dws = FakeDws()
    dws.profiles["张三丰"] = [
        DwsUserProfile(user_id="u-1", name="张三", open_dingtalk_id="open-1")
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["张三丰"]), meeting_source(), dws
    )

    assert result.resolved_mentions == []
    assert result.unresolved_mention_names == ["张三丰"]


def test_department_and_title_context_uniquely_resolve_same_name():
    dws = FakeDws()
    dws.profiles["张三 销售 总监"] = [
        DwsUserProfile(
            user_id="u-1",
            name="张三",
            title="工程师",
            department_names={"研发"},
            open_dingtalk_id="open-1",
        ),
        DwsUserProfile(
            user_id="u-2",
            name="张三",
            title="总监",
            department_names={"销售"},
            open_dingtalk_id="open-2",
        ),
    ]
    source_payload = meeting_source().model_dump()
    source_payload["transcript"] = [
        {
            "speaker_name": "A",
            "speaker_user_id": "u-a",
            "timestamp": "00:11:00",
            "text": "客户报价这件事交给张三 销售 总监负责确认。",
        }
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["张三 销售 总监"]),
        MeetingSource.model_validate(source_payload),
        dws,
    )

    assert [mention.open_dingtalk_id for mention in result.resolved_mentions] == [
        "open-2"
    ]


def test_recent_group_sender_disambiguates_same_name():
    dws = FakeDws()
    dws.profiles["张三"] = [
        DwsUserProfile(user_id="u-1", name="张三", open_dingtalk_id="open-1"),
        DwsUserProfile(user_id="u-2", name="张三", open_dingtalk_id="open-2"),
    ]
    dws.recent_messages = [message("张三", user_id="u-2", open_id="open-2")]
    source_payload = meeting_source().model_dump()
    source_payload["transcript"] = [
        {
            "speaker_name": "A",
            "speaker_user_id": "u-a",
            "timestamp": "00:11:00",
            "text": "这个任务后面找张三跟进。",
        }
    ]

    result = deliver_meeting_alignment(
        send_decision(mention_names=["张三"]),
        MeetingSource.model_validate(source_payload),
        dws,
    )

    assert [mention.open_dingtalk_id for mention in result.resolved_mentions] == [
        "open-2"
    ]


def test_provider_success_is_terminal_without_status_readback():
    dws = FakeDws()
    dws.send_result = {"success": True, "result": {"openTaskId": "task-1"}}

    result = deliver_meeting_alignment(send_decision(), meeting_source(), dws)

    assert result.status == "sent"
    assert result.send_result == dws.send_result
    assert dws.status_queries == []
    assert len(dws.sent) == 1


def test_send_transport_failure_is_an_explicit_retryable_failure():
    dws = FakeDws()
    dws.send_error = DwsError("connection reset")

    with pytest.raises(MeetingDeliveryRetry, match="send failed"):
        deliver_meeting_alignment(send_decision(), meeting_source(), dws)

    assert len(dws.sent) == 1


def test_followup_header_says_when_a_meeting_is_summarised_again():
    """The people in this meeting already have a message covering part of it.

    Saying so in the header is the service's job, not the model's: a second
    follow-up that looks identical to the first reads as a duplicate.
    """
    first = meeting_alignment_delivery._meeting_followup_header(meeting_source(), title="上线评审")
    again = meeting_alignment_delivery._meeting_followup_header(
        meeting_source().model_copy(update={"resummary": True}), title="上线评审"
    )

    assert first == "# 上线评审\n*时间：2026-07-14 09:00-10:00*"
    assert again == first + "\n*说明：第二次总结，已合并后续录制内容*"


def test_business_delivery_does_not_reinsert_sensitive_source_title():
    source = meeting_source().model_copy(update={"title": "人员优化方案与项目交付"})
    decision = send_decision().model_copy(update={
        "message_title": "项目交付跟进", "final_message": "项目清单已确认。",
        "mention_names": [],
    })
    dws = FakeDws()
    result = deliver_meeting_alignment(decision, source, dws)
    assert source.title not in result.message_text
    assert "人员优化" not in result.message_text
    assert result.message_text.startswith("# 项目交付跟进\n")
    assert dws.sent[0]["title"] == "会议跟进｜项目交付跟进"


def test_unreviewed_old_decision_title_is_neutral_instead_of_source_title():
    source = meeting_source().model_copy(update={"title": "人员优化名单复核"})
    decision = send_decision().model_dump()
    decision.pop("message_title", None)
    body = meeting_alignment_delivery.meeting_followup_message(
        MeetingAlignmentDecision.model_validate(decision), source
    )
    assert body.startswith("# 会议跟进\n")
    assert source.title not in body


@pytest.mark.parametrize("confirmed", [False, True])
def test_cross_version_prepared_title_is_never_resent(confirmed):
    source = meeting_source().model_copy(update={"title": "人员优化方案与项目交付"})
    old = send_decision(mention_names=[]).model_dump()
    old.pop("message_title", None)
    old["final_message"] = "项目清单已确认。"
    decision = MeetingAlignmentDecision.model_validate(old)
    dws = FakeDws()
    store = _MemoryPostfixStore()
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    key = "old-prepared-sensitive-title"
    # Exact old-format bytes, not a body regenerated with the current renderer.
    prepared = sender.prepare_meeting_alignment(
        delivery_key=key, target_kind="group", target_id="cid-first",
        body="# 人员优化方案与项目交付\n*时间：2026-07-14 09:00-10:00*\n\n---\n\n项目清单已确认。",
    )
    if confirmed:
        receipt = {"result": {"openMessageId": "original-confirmed"}}
        store.record_outbound_postfix_receipt(
            "dingtalk", key, receipt, operation="send_message"
        )
        result = deliver_meeting_alignment(decision, source, dws,
            message_sender=sender, delivery_key=key)
        assert result.send_result == receipt
        assert result.message_text == prepared.final_body
    else:
        with pytest.raises(MeetingDeliveryError, match="prepared meeting body"):
            deliver_meeting_alignment(decision, source, dws,
                message_sender=sender, delivery_key=key)
    assert dws.sent == []


def test_split_private_notification_also_uses_reviewed_title():
    source = meeting_source().model_copy(update={"title": "其他保密人员事项与项目交付"})
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    payload.update(message_title="项目交付跟进", final_message="项目清单已确认。",
        sensitive_private_message={
            "target": {"kind": "direct", "conversation_id": "", "direct_user_id": "u-a",
                "title": "A", "candidates": []},
            "message": "仅向A披露已核验的人员方案。", "reason": "该方案仅授权A接收。",
            "recipient_evidence": ["独立核验A对该人员方案的披露权限。"],
        })
    dws = FakeDws()
    deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), source, dws)
    assert len(dws.sent) == 2
    assert {message["title"] for message in dws.sent} == {"会议跟进｜项目交付跟进"}
    assert all(source.title not in message["text"] for message in dws.sent)


def test_followup_header_names_the_meeting_it_came_from():
    """A follow-up lands in a group that holds many meetings' messages.

    The model is instructed not to repeat the title because "发送层会加会议标题
    和时间", but the sending layer only printed the time, so every follow-up
    arrived without saying which meeting produced it.
    """
    header = meeting_alignment_delivery._meeting_followup_header(
        meeting_source().model_copy(update={"title": "唐总Boehringer Ingelheim  friday试用"}),
        title="唐总Boehringer Ingelheim  friday试用"
    )

    assert header.splitlines()[0] == "# 唐总Boehringer Ingelheim friday试用"


def test_followup_header_prints_a_utc_meeting_in_beijing_time():
    """Minutes hands these timestamps over in UTC.

    The fixture above is written with a +08:00 offset, which is why formatting
    them unconverted went unnoticed: an 08:00 meeting reached its group as a
    00:00 meeting.
    """
    header = meeting_alignment_delivery._meeting_followup_header(
        meeting_source().model_copy(
            update={
                "started_at": "2026-09-24T00:00:00+00:00",
                "ended_at": "2026-09-24T00:59:36+00:00",
            }
        ), title="上线评审"
    )

    assert "*时间：2026-09-24 08:00-08:59*" in header


def test_group_and_sensitive_principal_private_are_both_delivered():
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    payload['final_message'] = 'Ordinary meeting conclusions.'
    payload['sensitive_private_message'] = {
        'target': {'kind': 'direct', 'conversation_id': '', 'direct_user_id': 'u-derek',
                   'title': 'Derek', 'candidates': []},
        'message': 'Restricted meeting conclusions.', 'reason': 'Different audience.',
        'recipient_evidence': ['Derek took part in this sensitive discussion and owns the decision.'],
    }
    dws = FakeDws()
    result = deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws)
    assert result.sensitive_private_deliveries[0].target_id == 'u-derek'
    assert len(dws.sent) == 2
    assert dws.sent[0]['conversation_id'] == 'cid-first'
    assert 'Restricted meeting conclusions.' not in dws.sent[0]['text']
    assert dws.sent[1]['user_id'] == 'u-derek'
    assert 'Restricted meeting conclusions.' in dws.sent[1]['text']


def test_sensitive_only_meeting_sends_one_private_message_without_group_placeholder():
    payload = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    payload.update(target=None, final_message='', sensitive_private_message={
        'target': {'kind': 'direct', 'conversation_id': '', 'direct_user_id': 'u-derek',
                   'title': 'Derek', 'candidates': []},
        'message': 'Restricted decision only.', 'reason': 'No ordinary business content.',
        'recipient_evidence': ['Derek made this restricted decision.'],
    })
    dws = FakeDws()
    result = deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws)
    assert len(dws.sent) == 1
    assert dws.sent[0]['user_id'] == 'u-derek'
    assert result.target_kind == 'direct'
    assert result.sensitive_private_deliveries[0].target_id == 'u-derek'
    assert 'Restricted decision only.' in result.message_text
    repeated = deliver_meeting_alignment(MeetingAlignmentDecision.model_validate(payload), meeting_source(), dws)
    assert len(dws.sent) == 1
    assert repeated.sensitive_private_deliveries[0].send_result == result.sensitive_private_deliveries[0].send_result


def _multi_private_decision(*, second_id="u-b"):
    data = send_decision(mention_names=[]).model_dump(exclude={"sensitive_private_messages"})
    data.pop("sensitive_private_message", None)
    data["sensitive_private_messages"] = [
        {
            "target": {"kind": "direct", "conversation_id": "", "direct_user_id": user_id,
                       "title": name, "candidates": []},
            "message": f"Private feedback for {name}.",
            "reason": f"Personal follow-up for {name}.",
            "recipient_evidence": [f"{name} owns the relevant follow-up."],
        }
        for name, user_id in (("A", "u-a"), ("B", second_id))
    ]
    return MeetingAlignmentDecision.model_validate(data)


def test_multiple_sensitive_messages_send_and_resume_by_exact_recipient(tmp_path):
    class FailOnceDws(FakeDws):
        def __init__(self):
            super().__init__()
            self.blocked = True

        def send_message(self, conversation_id, text, **kwargs):
            if kwargs.get("user_id") == "u-b" and self.blocked:
                self.blocked = False
                error = DwsError("provider rejected the dry-run before send")
                error.pre_action_failure = True
                raise error
            return super().send_message(conversation_id, text, **kwargs)

    decision = _multi_private_decision()
    dws = FailOnceDws()
    db = tmp_path / "meeting.sqlite3"
    key = "meeting-alignment:meeting-42:job-42"
    sender = ServiceMessageSender(store=AutoReplyStore(db), dingtalk=dws)
    with pytest.raises(MeetingDeliveryRetry):
        deliver_meeting_alignment(decision, meeting_source(), dws, message_sender=sender, delivery_key=key)
    assert [m.get("user_id") for m in dws.sent] == [None, "u-a"]

    sender = ServiceMessageSender(store=AutoReplyStore(db), dingtalk=dws)
    result = deliver_meeting_alignment(
        decision.model_copy(update={"sensitive_private_messages": list(reversed(decision.sensitive_private_messages))}),
        meeting_source(), dws, message_sender=sender, delivery_key=key,
    )
    assert [m.get("user_id") for m in dws.sent] == [None, "u-a", "u-b"]
    assert all("Private feedback" not in m["text"] for m in dws.sent if m["conversation_id"])
    assert "Private feedback for A." in dws.sent[1]["text"] and "Private feedback for B." not in dws.sent[1]["text"]
    assert "Private feedback for B." in dws.sent[2]["text"] and "Private feedback for A." not in dws.sent[2]["text"]
    assert {receipt.target_id for receipt in result.sensitive_private_deliveries} == {"u-a", "u-b"}


def test_invalid_second_sensitive_recipient_blocks_all_meeting_delivery():
    dws = FakeDws()
    with pytest.raises(MeetingDeliveryError):
        deliver_meeting_alignment(_multi_private_decision(second_id="unknown"), meeting_source(), dws)
    assert not dws.sent


def _ordinary_followup(name, user_id):
    return {
        "target": {"kind": "direct", "conversation_id": "", "direct_user_id": user_id,
                   "title": name, "candidates": []},
        "message": f"Ordinary task for {name}.",
        "assignment_evidence": f"The transcript explicitly assigned the ordinary task to {name}.",
    }


def test_ordinary_followups_deliver_separately_and_resume_by_exact_recipient(tmp_path):
    class FailOnceDws(FakeDws):
        blocked = True
        readback_ready = False

        def send_message(self, conversation_id, text, **kwargs):
            if kwargs.get("user_id") == "u-b" and "Ordinary task" in text and self.blocked:
                self.blocked = False
                super().send_message(conversation_id, text, **kwargs)
                raise TimeoutError("response lost after the provider accepted the message")
            return super().send_message(conversation_id, text, **kwargs)

        def reconcile_message_send(self, conversation, text, *, not_before):
            assert conversation.direct_user_id == "u-b"
            assert conversation.single_chat
            assert text == self.sent[2]["text"]
            assert not_before.tzinfo is not None
            return {"success": True, "result": {"openMessageId": "original-b"}} if self.readback_ready else None

    payload = _multi_private_decision().model_dump(mode="json")
    payload["ordinary_follow_up_messages"] = [
        _ordinary_followup("A", "u-a"), _ordinary_followup("B", "u-b"),
    ]
    decision = MeetingAlignmentDecision.model_validate(payload)
    dws = FailOnceDws()
    db = tmp_path / "meeting.sqlite3"
    key = "meeting-alignment:meeting-42:job-42"
    sender = ServiceMessageSender(store=AutoReplyStore(db), dingtalk=dws)
    with pytest.raises(MeetingDeliveryRetry):
        deliver_meeting_alignment(decision, meeting_source(), dws, message_sender=sender, delivery_key=key)
    assert [m.get("user_id") for m in dws.sent] == [None, "u-a", "u-b"]
    assert "Ordinary task for A." in dws.sent[1]["text"]

    with pytest.raises(MeetingDeliveryRetry):
        deliver_meeting_alignment(
            decision, meeting_source(), dws,
            message_sender=ServiceMessageSender(store=AutoReplyStore(db), dingtalk=dws), delivery_key=key,
        )
    assert [m.get("user_id") for m in dws.sent] == [None, "u-a", "u-b"]
    dws.readback_ready = True

    result = deliver_meeting_alignment(
        decision, meeting_source(), dws,
        message_sender=ServiceMessageSender(store=AutoReplyStore(db), dingtalk=dws), delivery_key=key,
    )
    assert [m.get("user_id") for m in dws.sent] == [None, "u-a", "u-b", "u-a", "u-b"]
    assert {r.target_id for r in result.ordinary_follow_up_deliveries} == {"u-a", "u-b"}
    assert {r.target_id for r in result.sensitive_private_deliveries} == {"u-a", "u-b"}
    assert result.ordinary_follow_up_deliveries[1].send_result["result"]["openMessageId"] == "original-b"
    assert "Private feedback" not in dws.sent[1]["text"]
    assert "Ordinary task" not in dws.sent[3]["text"]


def test_legacy_prepared_meeting_message_without_receipt_stays_read_only(tmp_path):
    from app.service_message_sender import MeetingSendAwaitingProof

    class ReadbackDws(FakeDws):
        def reconcile_message_send(self, conversation, text, *, not_before):
            assert conversation.open_conversation_id == "cid-first"
            assert text == prepared.final_body
            assert not_before.tzinfo is not None
            return None

    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    dws = ReadbackDws()
    sender = ServiceMessageSender(store=store, dingtalk=dws)
    prepared = sender.prepare_meeting_alignment(
        delivery_key="meeting-alignment:legacy", body="Prepared before the dispatch fence",
        target_kind="group", target_id="cid-first",
    )
    with store._immediate_write_transaction() as db:
        db.execute(
            "delete from action_receipts where operation='prepare_meeting_delivery' and target=?",
            (prepared.delivery_key,),
        )
    with pytest.raises(MeetingSendAwaitingProof, match="no verified delivery"):
        sender.send_meeting_alignment_prepared(prepared, conversation_id="cid-first")

    assert dws.sent == []
    assert store.get_outbound_postfix_receipt("dingtalk", prepared.delivery_key) is None


def test_unverified_ordinary_followup_blocks_every_send():
    payload = send_decision(mention_names=[]).model_dump(mode="json")
    payload["ordinary_follow_up_messages"] = [_ordinary_followup("B", "unknown")]
    decision = MeetingAlignmentDecision.model_validate(payload)
    class DirectoryDws(FakeDws):
        def get_user_profile(self, user_id):
            return DwsUserProfile(name="B", user_id="u-b", open_dingtalk_id="open-b")

    dws = DirectoryDws()
    with pytest.raises(MeetingDeliveryError):
        deliver_meeting_alignment(decision, meeting_source(), dws)
    assert not dws.sent


@pytest.mark.parametrize(
    ("summary_kind", "case"),
    [("group", case) for case in ("eligible", "wrapped_quote", "covered", "wrong_id", "no_quote", "sensitive", "paragraph", "changed_paragraph", "bad_paragraph")]
    + [("direct", case) for case in ("eligible", "wrong_id", "no_quote", "sensitive", "paragraph")],
)
def test_non_attendee_followup_requires_verified_assignment_and_uncovered_recipient(summary_kind, case):
    class DirectoryDws(FakeDws):
        def get_user_profile(self, user_id):
            assert user_id == ("u-wrong" if case == "wrong_id" else "u-c")
            return DwsUserProfile(name="C", user_id="u-c", open_dingtalk_id="open-c")

        def list_group_member_open_dingtalk_ids(self, conversation_id):
            assert summary_kind == "group"
            assert conversation_id == "cid-first"
            return {"open-a", "open-c" if case == "covered" else "open-b"}

    from app.meeting_alignment_models import TranscriptLine

    quote = "C will maintain the device account after setup."
    source = meeting_source().model_copy(update={"transcript": [TranscriptLine(speaker_name="A", text=quote)]})
    payload = send_decision(mention_names=[]).model_dump(mode="json")
    if summary_kind == "direct":
        payload["target"] = {"kind": "direct", "direct_user_id": "u-a", "title": "A", "conversation_id": "", "candidates": []}
    followup = _ordinary_followup("C", "u-wrong" if case == "wrong_id" else "u-c")
    followup["assignment_evidence"] = "An ungrounded claim" if case == "no_quote" else quote
    if case == "wrapped_quote":
        followup["assignment_evidence"] = f"逐字稿原句：“{quote}”"
    if case in {"paragraph", "changed_paragraph", "bad_paragraph"}:
        followup["target"]["title"] = "Former display name"
        followup["assignment_paragraphs"] = [2 if case == "bad_paragraph" else 1]
        if case == "changed_paragraph":
            followup["assignment_evidence"] = "Previously saved assignment."
    if case == "sensitive":
        payload["sensitive_private_messages"] = [{"target": followup["target"], "message": "Private content", "reason": "Sensitive", "recipient_evidence": [quote]}]
    else:
        payload["ordinary_follow_up_messages"] = [followup]
    decision = MeetingAlignmentDecision.model_validate(payload)
    dws = DirectoryDws()
    if case in {"eligible", "wrapped_quote", "paragraph"}:
        result = deliver_meeting_alignment(decision, source, dws)
        assert [m.get("user_id") for m in dws.sent] == ["u-a" if summary_kind == "direct" else None, "u-c"]
        assert result.ordinary_follow_up_deliveries[0].target_id == "u-c"
    else:
        with pytest.raises(MeetingDeliveryError):
            deliver_meeting_alignment(decision, source, dws)
        assert not dws.sent


def test_group_delivery_reuses_approved_account_for_assignee_with_same_display_name():
    dws = FakeDws()
    decision = send_decision().model_copy(update={
        "mention_names": [],
        "final_message": "Please have <@casey-2> demo the integration. A will attend.",
        "mention_targets": [MeetingParticipant(name="A", user_id="casey-2", open_dingtalk_id="open-casey")],
    })

    result = deliver_meeting_alignment(decision, meeting_source(), dws)

    assert result.status == "sent"
    assert result.resolved_mentions[0].user_id == "casey-2"
    assert dws.sent[0]["at_open_dingtalk_ids"] == ["open-casey"]
    assert dws.sent[0]["at_open_dingtalk_names"] == []
    assert "Please have <@open-casey> demo the integration. A will attend." in dws.sent[0]["text"]
    assert dws.search_queries == []


def test_group_delivery_rejects_unbound_native_mention_before_dispatch():
    dws = FakeDws()
    decision = send_decision().model_copy(update={"final_message": "<@unbound> will demo."})

    with pytest.raises(MeetingPreDispatchTargetError, match="no bound account"):
        deliver_meeting_alignment(decision, meeting_source(), dws)

    assert dws.sent == []
