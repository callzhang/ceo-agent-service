from __future__ import annotations

import hashlib
import json
import re
from urllib.parse import parse_qs, urlsplit


def oa_identifiers_from_url(url: str) -> tuple[str, str]:
    parsed = urlsplit(url)
    query_parts = [parsed.query]
    if parsed.fragment:
        fragment_query = urlsplit(parsed.fragment).query
        if not fragment_query and "=" in parsed.fragment:
            fragment_query = parsed.fragment.lstrip("?")
        query_parts.append(fragment_query)
    query = parse_qs("&".join(part for part in query_parts if part))
    values = {
        "".join(key.replace("_", "").casefold().split()): value
        for key, value in query.items()
    }
    process_values = values.get("procinstid") or values.get("processinstanceid")
    task_values = values.get("taskid")
    process_id = str(process_values[0]).strip() if process_values else ""
    task_id = str(task_values[0]).strip() if task_values else ""
    return process_id, task_id


def oa_identifiers_from_text(text: str) -> tuple[str, str]:
    for candidate in re.findall(r"https?://[^\s\]\)]+", text):
        process_id, task_id = oa_identifiers_from_url(candidate)
        if process_id:
            return process_id, task_id
    return "", ""


def oa_process_ids_from_message(text: str) -> set[str]:
    """Read DingTalk OA process IDs from official links in an exact source message."""
    process_ids = set()
    for link in re.findall(r"(?:dingtalk|https)://[^\s\]\)<>]+", text):
        parsed = urlsplit(link)
        links = [link]
        if (parsed.scheme, parsed.hostname, parsed.path) == (
            "dingtalk", "dingtalkclient", "/action/open_platform_link",
        ):
            query = parse_qs(parsed.query)
            links = query.get("pcLink", []) + query.get("mobileLink", [])
        for candidate in links:
            target = urlsplit(candidate)
            if (target.scheme, target.hostname) != ("https", "aflow.dingtalk.com"):
                continue
            process_id, _ = oa_identifiers_from_url(candidate)
            if process_id:
                process_ids.add(process_id)
    return process_ids


def reply_business_object_key(
    *,
    channel: str,
    conversation_id: str,
    trigger_message_id: str,
    oa_url: str = "",
    trigger_text: str = "",
    explicit_key: str = "",
) -> str:
    key = explicit_key.strip()
    if key:
        return key
    process_id, task_id = oa_identifiers_from_url(oa_url)
    if not process_id:
        process_id, task_id = oa_identifiers_from_text(trigger_text)
    if process_id:
        return f"oa:{process_id}:{task_id}"
    return f"message:{channel.strip()}:{conversation_id.strip()}:{trigger_message_id.strip()}"


def external_action_key(
    *,
    business_object_key: str,
    action_identity: str,
    operation: str,
    target_identifiers: dict[str, object],
) -> str:
    identity = {
        "business_object_key": business_object_key.strip(),
        "action_identity": action_identity.strip(),
        "operation": operation.strip(),
        "target_identifiers": target_identifiers,
    }
    required = ("business_object_key", "action_identity", "operation")
    if not all(identity[name] for name in required):
        raise ValueError("external action identity fields must be non-empty")
    encoded = json.dumps(
        identity, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()
