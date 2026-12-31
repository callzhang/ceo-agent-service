"""Deliver the native TODOs approved in the meeting candidate."""

import hashlib
import json
from typing import Any
from urllib.parse import urlsplit

from app.dws_client import DwsError
from app.meeting_alignment_models import MeetingFollowUpTodo
from app.store import AutoReplyStore
from app.todo_sync import _payload_candidate_dicts, _payload_task_id


def meeting_todo_key(job_id: int, todo: MeetingFollowUpTodo) -> str:
    identity = json.dumps([todo.kind, todo.executor_user_id, todo.title], ensure_ascii=False)
    digest = hashlib.sha256(identity.encode()).hexdigest()
    return f"meeting-todo:{job_id}:{digest}"


def meeting_todo_record(
    store: AutoReplyStore, job_id: int, todo: MeetingFollowUpTodo,
) -> dict[str, str]:
    state = store.get_service_state(meeting_todo_key(job_id, todo))
    if state is None:
        return {}
    if state == "creating":
        return {"status": state}
    return json.loads(state)


def _matches_todo(
    payload: dict[str, Any], todo: MeetingFollowUpTodo, dws: Any, executor_ids: set[str],
) -> bool:
    for item in _payload_candidate_dicts(payload):
        title = item.get("subject") or item.get("title")
        actual_ids = item.get("executorIds") or item.get("executorUserIds") or []
        if title != todo.title or not isinstance(actual_ids, list) or len(actual_ids) != 1:
            continue
        actual_id = str(actual_ids[0])
        if actual_id not in executor_ids and len(executor_ids) == 1:
            executor_ids.add(dws.resolve_todo_executor_uid(
                user_id=todo.executor_user_id, name=todo.executor_name,
            ))
        return actual_id in executor_ids
    return False


def deliver_meeting_todos(
    store: AutoReplyStore, dws: Any, job_id: int, todos: list[MeetingFollowUpTodo],
    *, inventory: list[dict[str, Any]] | None = None, allow_create: bool = True,
) -> None:
    recheck = inventory is not None
    for todo in todos:
        key = meeting_todo_key(job_id, todo)
        receipt = meeting_todo_record(store, job_id, todo)
        if receipt.get("status") == "verified" and not recheck:
            continue
        task_id = receipt.get("task_id")
        executor_ids = {todo.executor_user_id}
        if not task_id:
            if not receipt and todo.executor_open_dingtalk_id:
                profile = dws.get_user_profile(todo.executor_user_id)
                if (
                    profile.user_id.strip() != todo.executor_user_id
                    or (profile.open_dingtalk_id or "").strip() != todo.executor_open_dingtalk_id
                ):
                    raise ValueError("DingTalk TODO executor identity changed since audit")
            matches = set()
            if inventory is None and hasattr(dws, "list_created_todos"):
                inventory = dws.list_created_todos()
            for item in (inventory if inventory is not None else dws.search_todo_tasks(todo.title)):
                if (item.get("subject") or item.get("title")) != todo.title:
                    continue
                task_id = _payload_task_id(item)
                if not task_id:
                    raise DwsError("Missing DingTalk TODO identity")
                detail = dws.get_todo_task(task_id)
                if _payload_task_id(detail) != task_id or not any(
                    (x.get("subject") or x.get("title")) == todo.title
                    and (x.get("executorIds") or x.get("executorUserIds"))
                    for x in _payload_candidate_dicts(detail)
                ):
                    raise DwsError("Incomplete DingTalk TODO detail")
                if _matches_todo(detail, todo, dws, executor_ids):
                    matches.add(task_id)
            if len(matches) > 1:
                raise ValueError("Multiple matching DingTalk TODOs already exist")
            if matches:
                task_id = matches.pop()
            else:
                if not allow_create:
                    continue
                if receipt or not store.claim_meeting_todo_creation(key):
                    raise DwsError("DingTalk TODO creation outcome is unknown")
                result = dws.create_todo_task(
                    title=todo.title, executor_user_id=todo.executor_user_id,
                    due=todo.due, priority=20,
                )
                task_id = _payload_task_id(result)
                if not task_id:
                    raise DwsError("DingTalk TODO creation did not return a task ID")
            store.set_service_state(key, json.dumps({"status": "created", "task_id": task_id}))
        readback = dws.get_todo_task(task_id)
        if _payload_task_id(readback) != task_id or not _matches_todo(readback, todo, dws, executor_ids):
            raise DwsError("DingTalk TODO readback did not confirm the title and executor")
        state = {"status": "verified", "task_id": task_id}
        for item in _payload_candidate_dicts(readback):
            detail_url = item.get("detailUrl")
            if isinstance(detail_url, dict) and isinstance(detail_url.get("pcUrl"), str):
                url = urlsplit(detail_url["pcUrl"])
                if url.scheme == "dingtalk" and url.netloc == "dingtalkclient":
                    state["url"] = detail_url["pcUrl"]
                    break
        store.set_service_state(key, json.dumps(state))
