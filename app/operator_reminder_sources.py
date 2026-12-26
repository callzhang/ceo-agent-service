"""Read and verify source evidence before closing a local operator reminder."""

import json
import re
import subprocess
import sys
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from app.consumer_purpose import AUTHENTICATION_HANDOFF, EMAIL_APPROVAL_HANDOFF
from app.dws_client import DINGTALK_MESSAGE_TIME_ZONE, DwsError
from app.minutes_todo_context import minutes_full_summary
from app.operator_reminders import reminder_evidence_refs, reminder_identity, reminder_mail_source


SOURCE_SCAN = "operator_reminder_sources"
MEETING_HOST = "shanji.dingtalk.com"
ON_DEVICE_READER = Path(__file__).with_name("operator_reminder_evidence.swift")
MAIL_THREAD_LIMIT = 12


class ReminderAssessmentUnavailable(RuntimeError):
    """This host could not check the text with its on-device model."""


class CompletionDecision(BaseModel):
    model_config = ConfigDict(extra="forbid")
    completed: bool
    paragraph: int = Field(strict=True, ge=0)


@dataclass(frozen=True)
class CompletionSource:
    label: str
    reference: str
    text: str
    url: str
    observed_at: datetime
    unchanged: Callable[[], bool]
    original_request: str = ""


def minutes_reference(value: str) -> str:
    if value.startswith("minutes:"):
        key = value.removeprefix("minutes:")
    elif value.startswith(f"https://{MEETING_HOST}/app/transcribes/"):
        key = value.removeprefix(f"https://{MEETING_HOST}/app/transcribes/").partition("?")[0]
    else:
        return ""
    return key if re.fullmatch(r"[a-zA-Z0-9_-]{16,160}", key) else ""


def linked_minutes(row: Mapping[str, Any]) -> str:
    candidates = {key for ref in reminder_evidence_refs(row) if (key := minutes_reference(ref))}
    return next(iter(candidates)) if len(candidates) == 1 else ""


def _source_time(value: Any) -> datetime | None:
    if isinstance(value, (int, float)) and value > 0:
        return datetime.fromtimestamp(value / 1000 if value > 10**11 else value, timezone.utc)
    if not isinstance(value, str):
        return None
    if value.isdecimal():
        return _source_time(int(value))
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=DINGTALK_MESSAGE_TIME_ZONE)


def _mail(dws: Any, leaf: str, mailbox: str, **arguments: str) -> dict[str, Any]:
    command = [dws.dws_bin, "mail", leaf, "--email", mailbox, "--format", "json"]
    for key, value in arguments.items():
        command.extend((f"--{key}", value))
    payload = dws.run_json(command)
    data = payload.get("data") if isinstance(payload, dict) and payload.get("ok") is True else None
    if not isinstance(data, dict):
        raise DwsError("DingTalk Mail did not return a verified result")
    return data


def _mail_object(dws: Any, leaf: str, mailbox: str, object_id: str) -> dict[str, Any]:
    value = _mail(dws, leaf, mailbox, id=object_id).get("value")
    if not isinstance(value, dict) or value.get("id") != object_id:
        raise DwsError("DingTalk Mail returned a different object")
    return value


def read_mail_completion(dws: Any, mailbox: str, original_id: str, since: datetime) -> CompletionSource | None:
    original = _mail_object(dws, "+message", mailbox, original_id)
    thread_id = original.get("conversationId")
    if not thread_id:
        return None
    thread = _mail_object(dws, "+thread", mailbox, thread_id)
    count, version, subject = (thread.get(key) for key in ("messageCount", "lastModifiedDateTime", "subject"))
    if not isinstance(count, int) or not 2 <= count <= MAIL_THREAD_LIMIT or not version or not subject:
        return None
    query = "subject:" + json.dumps(subject, ensure_ascii=False)
    search = _mail(dws, "+search-mail", mailbox, query=query, size="40")
    if search.get("nextCursor") not in (None, "", "$"):
        return None
    identities = {item["messageId"] for item in search.get("messages", []) if item.get("messageId")}
    if original_id not in identities or len(identities) > MAIL_THREAD_LIMIT:
        return None
    messages = [original]
    for message_id in sorted(identities - {original_id}):
        message = _mail_object(dws, "+message", mailbox, message_id)
        if message.get("conversationId") == thread_id:
            messages.append(message)
    if len(messages) != count:
        return None
    ordered = [(_source_time(message.get("receivedDateTime")), message) for message in messages]
    if any(when is None for when, _ in ordered):
        return None
    ordered.sort(key=lambda item: item[0])
    when, latest = ordered[-1]
    sender = latest.get("from") or {}
    if when <= since or (len(ordered) > 1 and when == ordered[-2][0]):
        return None
    if not isinstance(sender, dict) or str(sender.get("email") or "").casefold() != mailbox.casefold():
        return None
    sent = _mail(dws, "+search-mail", mailbox, query=f"folderId:1 AND {query}", size="40")
    if not any(message.get("messageId") == latest["id"] for message in sent.get("messages", [])):
        return None
    if latest.get("bodyHasMore") is not False:
        return None
    body = str(latest.get("markdownBody") or "").partition("\n>")[0].strip()
    if not body or len(body) > 12000:
        return None

    def unchanged() -> bool:
        current = _mail_object(dws, "+thread", mailbox, thread_id)
        return current.get("messageCount") == count and current.get("lastModifiedDateTime") == version

    original_request = str(original.get("markdownBody") or original.get("subject") or "")
    return CompletionSource("钉钉邮件", latest["id"], body, "", when, unchanged, original_request)


def read_minutes_completion(dws: Any, key: str, since: datetime) -> CompletionSource | None:
    info = dws.get_minutes_info(key)
    result = info.get("result", {})
    if info.get("success") is not True or not isinstance(result, dict):
        return None
    if result.get("taskUuid") != key:
        return None
    when = _source_time(result.get("startTimeISO") or result.get("startTime") or result.get("createdAt"))
    if when is None or when < since:
        return None

    def read_summary() -> str:
        summary = dws.get_minutes_summary(key)
        return minutes_full_summary(summary) if summary.get("success") is True else ""

    text = read_summary()
    if not text or len(text) > 24000:
        return None
    url = f"https://{MEETING_HOST}/app/transcribes/{key}"
    return CompletionSource("钉钉会议纪要", key, text, url, when, lambda: read_summary() == text)


def _assess_completion(prompt: str) -> CompletionDecision:
    if sys.platform != "darwin":
        raise ReminderAssessmentUnavailable("On-device evidence assessment requires macOS")
    build = Path.home() / ".agents" / "bin" / "mac-build"
    command = [str(build), "--", "/usr/bin/swift", str(ON_DEVICE_READER)]
    try:
        result = subprocess.run(command, input=prompt, capture_output=True, text=True, timeout=75, check=True)
        return CompletionDecision.model_validate_json(result.stdout)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        raise ReminderAssessmentUnavailable("The Mac could not assess this source on-device") from exc

def completion_prompt(
    source_label: str, paragraphs: list[str], original_request: str, review_summary: str = "",
) -> str:
    role = "本人的最新已发送回复" if source_label == "钉钉邮件" else "原会议纪要"
    return json.dumps({
        "source": role, "original_request": original_request[:6000],
        "review_summary": review_summary[:3000],
        "observed_paragraphs": [
            {"paragraph": number, "text": text} for number, text in enumerate(paragraphs, 1)
        ],
    }, ensure_ascii=False)


def check_linked_operator_reminder(
    store: Any, dws: Any, row: Mapping[str, Any], *,
    minutes_id: str = "", assess: Callable[[str], CompletionDecision] = _assess_completion,
) -> bool:
    since = _source_time(row["trigger_create_time"])
    if since is None or row["action"] == AUTHENTICATION_HANDOFF:
        return False
    identity = reminder_identity(row)
    related = [row]
    if identity[0] == "mail":
        related = [item for item in store.list_current_operator_handoffs()
                   if reminder_identity(item) == identity]
    source = None
    if minutes_id:
        source = read_minutes_completion(dws, minutes_id, since)
    elif row["action"] == EMAIL_APPROVAL_HANDOFF and (mail := reminder_mail_source(row)):
        source = read_mail_completion(dws, *mail, since)
    if source is None and not minutes_id and (key := linked_minutes(row)):
        source = read_minutes_completion(dws, key, since)
    if source is None:
        return False
    attempt = store.get_reply_attempt(row["id"])
    if attempt is None:
        return False
    original_request = attempt.trigger_text or source.original_request
    if not original_request:
        trigger = dws.read_exact_message_by_id(row["trigger_message_id"])
        if trigger is None or trigger.open_conversation_id != row["conversation_id"]:
            return False
        original_request = trigger.content
    if not original_request.strip():
        return False
    paragraphs = [
        text.strip() for text in re.split(r"\r?\n(?:[^\S\r\n]*\r?\n)+", source.text) if text.strip()
    ]
    if not paragraphs:
        return False
    if identity[0] == "mail" and source.label == "钉钉邮件":
        original_intro = source.original_request.strip().partition("\n\n")[0]
        approval_request = f"请本人审阅并回复该原邮件的审批意见。原邮件的请求：\n{original_intro}"
        prompt = completion_prompt(source.label, paragraphs, approval_request)
    else:
        prompt = completion_prompt(source.label, paragraphs, original_request, attempt.audit_summary)
    result = assess(prompt)
    if not result.completed or not 1 <= result.paragraph <= len(paragraphs) or not source.unchanged():
        return False
    observed = {item["id"]: item["agent_run_id"] for item in related
                if (created := _source_time(item["trigger_create_time"])) is not None
                and created <= source.observed_at and (source.label == "钉钉邮件" or row["id"] == item["id"])}
    return row["id"] in store.resolve_operator_reminders_from_source(
        identity, observed,
        evidence={"source": source.label, "reference": source.reference, "message": paragraphs[result.paragraph - 1],
                  "url": source.url},
    )


def reconcile_recalled_operator_reminder(store: Any, dws: Any, *, limit: int = 20) -> list[int]:
    """Close current reminders whose exact DingTalk trigger was later recalled.

    A recalled trigger no longer represents an open request.  This is a
    provider-backed closure of the local reminder only.  Read failures and
    messages that remain visible are left untouched so a temporary source
    outage cannot hide a real request.
    """
    rows = sorted(store.list_current_operator_handoffs(), key=lambda row: row["id"])
    resolved: list[int] = []
    for row in rows[: max(0, int(limit))]:
        try:
            message = dws.read_exact_message_by_id(
                row["trigger_message_id"],
                conversation_title=str(row["conversation_title"] or ""),
                single_chat=False,
            )
        except Exception:
            continue
        if message is None or message.open_conversation_id != row["conversation_id"]:
            continue
        if not message.is_recalled():
            continue
        observed = {int(row["id"]): int(row["agent_run_id"])}
        evidence = {
            "source": "钉钉原消息",
            "reference": f"message:{row['trigger_message_id']}",
            "message": "原钉钉消息已撤回，当前提醒不再需要处理。",
            "url": f"/api/console/history/{int(row['id'])}/trigger",
        }
        if int(row["id"]) in store.resolve_operator_reminders_from_source(
            ("attempt", str(row["id"])), observed, evidence=evidence,
        ):
            resolved.append(int(row["id"]))
    return resolved


def reconcile_linked_operator_reminder(store: Any, dws: Any) -> bool:
    """Check one linked reminder per scheduled scan, progressing even if a source is unavailable."""

    reconcile_recalled_operator_reminder(store, dws)
    rows = sorted((row for row in store.list_current_operator_handoffs()
                   if row["action"] != AUTHENTICATION_HANDOFF and (
                       reminder_identity(row)[0] == "mail" or linked_minutes(row)
                   )), key=lambda row: row["id"])
    if not rows:
        return False
    state = store.get_daily_scan_state(SOURCE_SCAN) or {}
    after = json.loads(state.get("cursor_json", "{}")).get("attempt_id", 0)
    row = next((row for row in rows if row["id"] > after), rows[0])
    try:
        result = check_linked_operator_reminder(store, dws, row)
    except (DwsError, ReminderAssessmentUnavailable):
        result = False
    store.set_daily_scan_state(SOURCE_SCAN, datetime.now(timezone.utc).isoformat(),
                               cursor_json=json.dumps({"attempt_id": row["id"]}))
    return result
