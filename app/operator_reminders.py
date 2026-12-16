"""Identity and persisted closure history for a local operator reminder."""

import json
from collections.abc import Mapping
from typing import Any

from app.consumer_purpose import EMAIL_APPROVAL_HANDOFF, PRINCIPAL_HANDOFF


def reminder_evidence_refs(row: Mapping[str, Any]) -> list[str]:
    return json.loads(row["evidence_refs"] or "[]")


def reminder_mail_source(row: Mapping[str, Any]) -> tuple[str, str] | None:
    keys = {
        (mailbox, message_id)
        for _, mailbox, message_id in (
            ref.split(":", 2) for ref in reminder_evidence_refs(row)
            if isinstance(ref, str) and ref.startswith("mail:") and ref.count(":") >= 2
        )
        if mailbox and message_id
    }
    return next(iter(keys)) if len(keys) == 1 else None


def reminder_identity(row: Mapping[str, Any]) -> tuple[str, ...]:
    if row["action"] == PRINCIPAL_HANDOFF and row["oa_process_instance_id"]:
        return "oa", row["oa_process_instance_id"]
    if row["action"] == EMAIL_APPROVAL_HANDOFF and (source := reminder_mail_source(row)):
        return "mail", *source
    return "attempt", str(row["id"])


def reminder_events(resolution: str) -> list[dict[str, Any]]:
    try:
        value = json.loads(resolution or "null")
    except (TypeError, ValueError):
        return []
    if isinstance(value, dict) and value.get("kind") == "operator_reminder":
        return value["events"]
    return []


def reminder_resolution(events: list[dict[str, Any]]) -> str:
    return json.dumps({"kind": "operator_reminder", "events": events}, ensure_ascii=False)
