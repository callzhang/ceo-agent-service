import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.agent_cron.commands import (
    SERVICE_COMMAND_CONSUMER_CONTEXT_KEY,
    current_service_command_consumer_context,
)
from app.consumer_purpose_retry import RETRY_EXHAUSTED
from app.dingtalk_models import DingTalkMessage
from app.dws_client import (
    DINGTALK_MESSAGE_TIME_ZONE,
    OA_PENDING_PAGE_SIZE_MAX,
    is_transient_dependency_error,
)
from app.minutes_todo_context import minutes_full_summary, todo_transcript_excerpts
from app.oa_notification_routing import oa_node_key
from app.oa_review_request import (
    mark_oa_review_request_queued,
    pending_oa_review_request,
)
from app.store import AutoReplyStore
from app.task_models import WorkItem
from app.skill_features import FeatureRegistry

AI_MINUTES_SCANNER = "ai_minutes"
MEETING_TODO_SCANNER = "meeting_todos"
OA_PENDING_SCANNER = "oa_pending"
OA_RESUBMISSION_ACTIVITY = "sid-startevent"


class OAPendingListUnavailable(RuntimeError):
    """A transient pending-list read failed before any OA task work began."""


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _scan_now(now: datetime | None = None) -> datetime:
    return now if now is not None else datetime.now().astimezone()


def _task_scheduled_consumer_payload(context: Any) -> dict[str, object]:
    """Serialize the scheduled context needed by Task without frozen Skill bodies."""
    payload = context.to_payload().copy()
    payload.pop("skill_materials", None)
    return payload


def _oa_review_skill_digest(context: Any) -> str:
    """Fingerprint the exact selected Skill bodies that govern a review round."""
    if context is None:
        return ""
    materials = getattr(context, "skill_materials", ()) or ()
    snapshot = [
        {
            "name": str(getattr(material, "name", "") or ""),
            "sha256": hashlib.sha256(
                str(getattr(material, "content", "") or "").encode("utf-8")
            ).hexdigest(),
        }
        for material in materials
    ]
    if not snapshot:
        return ""
    return hashlib.sha256(
        json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()


def _read_text_excerpt_and_digest(path: Path, limit: int = 6000) -> tuple[str, str]:
    try:
        raw = path.read_bytes()
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return "", ""
    return text[:limit], hashlib.sha256(raw).hexdigest()


def scan_ai_minutes(
    store: AutoReplyStore,
    dws,
    *,
    enqueue_existing_on_first_scan: bool = False,
    max_new_items: int | None = None,
    feature_registry: FeatureRegistry | None = None,
) -> int:
    if not (feature_registry or FeatureRegistry()).feature_enabled("work_tracking"):
        return 0
    list_minutes = getattr(dws, "list_minutes", None)
    list_minutes_page = getattr(dws, "list_minutes_page", None)
    if list_minutes is None and list_minutes_page is None:
        store.set_daily_scan_state(
            AI_MINUTES_SCANNER,
            last_success_at="",
            cursor_json="{}",
            last_error="dws list_minutes unavailable",
        )
        return 0

    state = store.get_daily_scan_state(AI_MINUTES_SCANNER) or {}
    raw_cursor = state.get("cursor_json") or "{}"
    try:
        cursor = json.loads(raw_cursor)
    except json.JSONDecodeError:
        cursor = {}
        raw_cursor = "{}"
    previous_seen_ids = set(str(value) for value in (cursor.get("seen_ids") or []))
    previous_oldest_at = str(cursor.get("oldest_seen_at") or "").strip()

    pagination_error = ""
    try:
        if list_minutes_page is not None:
            minutes_items, oldest_seen_at, pagination_error = (
                _list_incremental_ai_minutes(
                    list_minutes_page,
                    oldest_seen_at=previous_oldest_at,
                    has_prior_cursor=bool(previous_seen_ids or previous_oldest_at),
                )
            )
        else:
            minutes_items = list_minutes()
            oldest_seen_at = _oldest_minutes_item_time(minutes_items)
    except Exception as exc:
        store.set_daily_scan_state(
            AI_MINUTES_SCANNER,
            last_success_at=state.get("last_success_at") or "",
            cursor_json=raw_cursor,
            last_error=str(exc),
        )
        return 0

    first_scan = not previous_seen_ids
    seen_ids = set(previous_seen_ids)
    count = 0
    for minutes in minutes_items:
        minutes_id = str(
            minutes.get("taskUuid")
            or minutes.get("minutesId")
            or minutes.get("id")
            or minutes.get("task_uuid")
            or minutes.get("uuid")
            or ""
        )
        if not minutes_id:
            continue
        if minutes_id in previous_seen_ids:
            continue
        if first_scan and not enqueue_existing_on_first_scan:
            seen_ids.add(minutes_id)
            continue
        if max_new_items is not None and count >= max_new_items:
            continue
        title = str(minutes.get("title") or f"AI minutes {minutes_id}")
        item = WorkItem.model_validate(
            {
                "source": {
                    "type": "ai_minutes",
                    "ref": minutes_id,
                    "title": title,
                    "created_at": str(
                        minutes.get("createdAt")
                        or minutes.get("startTimeISO")
                        or minutes.get("startTime")
                        or ""
                    ),
                },
                "summary": json.dumps(minutes, ensure_ascii=False),
                "project_name": title,
                "context": {
                    "sender": "",
                    "participants": [],
                    "source_conversation_kind": "minutes",
                    "source_conversation_title": title,
                },
            }
        )
        store.enqueue_work_summary_input(
            source_type=item.source.type.value,
            source_ref=item.source.ref,
            payload_json=item.model_dump_json(),
        )
        seen_ids.add(minutes_id)
        count += 1

    cursor_state: dict[str, object] = {
        "seen_ids": sorted(seen_ids),
        "oldest_seen_at": oldest_seen_at,
    }
    if pagination_error:
        cursor_state.update(
            {
                "pagination_deferred": True,
                "pagination_error": pagination_error,
            }
        )
    store.set_daily_scan_state(
        AI_MINUTES_SCANNER,
        last_success_at=_utc_now(),
        cursor_json=json.dumps(cursor_state, sort_keys=True),
        last_error="",
    )
    return count


def _minutes_id(minutes: dict[str, Any]) -> str:
    return str(
        minutes.get("taskUuid")
        or minutes.get("minutesId")
        or minutes.get("id")
        or minutes.get("task_uuid")
        or minutes.get("uuid")
        or ""
    ).strip()


def _minutes_todo_actions(payload: Any) -> list[Any] | None:
    """Return the explicit action-item collection from supported DWS shapes.

    ``None`` means the payload did not contain a recognized collection. This is
    deliberately different from an explicit empty list: an unknown response
    must be retried instead of being recorded as a meeting with no Todo.
    """
    if not isinstance(payload, dict):
        return None
    for key in ("actions", "actionItems", "action_items", "todos"):
        value = payload.get(key)
        if isinstance(value, list):
            return value
    for key in ("result", "data"):
        nested = payload.get(key)
        if isinstance(nested, dict):
            actions = _minutes_todo_actions(nested)
            if actions is not None:
                return actions
    return None


def _actions_digest(actions: list[Any]) -> str:
    """Identity of a meeting's action items; a meeting is queued again when this changes."""
    canonical_actions = json.dumps(
        actions,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical_actions.encode("utf-8")).hexdigest()


def _canonical_minutes_todos_payload(
    *,
    minutes: dict[str, Any],
    todos_payload: dict[str, Any],
    transcript_excerpts: list[dict[str, Any]],
    meeting_summary: str = "",
) -> str:
    payload = {
        "meeting": minutes,
        "todos": todos_payload,
        **({"transcript_excerpts": transcript_excerpts} if transcript_excerpts else {}),
        **({"meeting_summary": meeting_summary} if meeting_summary else {}),
    }
    return json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def minutes_work_item(
    minutes: dict[str, Any],
    *,
    minutes_id: str,
    digest: str,
    canonical: str,
    scheduled_consumer: Any = None,
    transcript_unavailable: bool = False,
) -> WorkItem:
    """The Work Item a meeting's action items become; the scan and the owner backfill build it the same way."""
    title = str(minutes.get("title") or f"AI minutes {minutes_id}").strip()
    return WorkItem.model_validate(
        {
            "source": {
                "type": "ai_minutes",
                "ref": f"{minutes_id}#todos-sha256={digest}",
                "title": f"{title}行动项",
                "created_at": _minutes_item_time(minutes),
            },
            "summary": canonical,
            "project_name": title,
            "context": {
                "sender": "",
                "participants": [],
                "source_conversation_kind": "minutes",
                "source_conversation_title": title,
                "source_transcript_unavailable": transcript_unavailable,
            },
            "scheduled_consumer": (
                _task_scheduled_consumer_payload(scheduled_consumer)
                if scheduled_consumer
                else {}
            ),
        }
    )


def scan_meeting_todos(
    store: AutoReplyStore,
    dws,
    *,
    max_new_items: int | None = None,
    feature_registry: FeatureRegistry | None = None,
) -> int:
    """Queue new or revised DingTalk meeting Todos for the Tasks consumer."""
    if not (feature_registry or FeatureRegistry()).feature_enabled("work_tracking"):
        return 0
    list_minutes = getattr(dws, "list_minutes", None)
    get_minutes_todos = getattr(dws, "get_minutes_todos", None)
    get_minutes_transcript = getattr(dws, "get_all_minutes_transcription", None)
    get_minutes_summary = getattr(dws, "get_minutes_summary", None)
    if list_minutes is None or get_minutes_todos is None or get_minutes_transcript is None or get_minutes_summary is None:
        missing = (
            "list_minutes" if list_minutes is None
            else "get_minutes_todos" if get_minutes_todos is None
            else "get_all_minutes_transcription" if get_minutes_transcript is None
            else "get_minutes_summary"
        )
        store.set_daily_scan_state(
            MEETING_TODO_SCANNER,
            last_success_at="",
            cursor_json="{}",
            last_error=f"dws {missing} unavailable",
        )
        return 0

    state = store.get_daily_scan_state(MEETING_TODO_SCANNER) or {}
    raw_cursor = state.get("cursor_json") or "{}"
    try:
        cursor = json.loads(raw_cursor)
    except json.JSONDecodeError:
        cursor = {}
        raw_cursor = "{}"
    previous_digests = {
        str(key): str(value)
        for key, value in dict(cursor.get("todo_digests") or {}).items()
    }
    todo_digests = dict(previous_digests)

    try:
        minutes_items = [
            item for item in list_minutes(limit=50) if isinstance(item, dict)
        ]
    except Exception as exc:
        store.set_daily_scan_state(
            MEETING_TODO_SCANNER,
            last_success_at=state.get("last_success_at") or "",
            cursor_json=raw_cursor,
            last_error=str(exc),
        )
        return 0

    scheduled_consumer = current_service_command_consumer_context()
    errors: list[str] = []
    count = 0
    for minutes in minutes_items:
        minutes_id = _minutes_id(minutes)
        if not minutes_id:
            continue
        try:
            todos_payload = get_minutes_todos(minutes_id)
        except Exception as exc:
            errors.append(f"{minutes_id}: {exc}")
            continue
        actions = _minutes_todo_actions(todos_payload)
        if actions is None:
            errors.append(f"{minutes_id}: unrecognized minutes todos response")
            continue
        digest = _actions_digest(actions)
        if previous_digests.get(minutes_id) == digest:
            continue
        if not actions:
            todo_digests[minutes_id] = digest
            continue
        if max_new_items is not None and count >= max_new_items:
            continue
        # Who is asked to do each action item is in the conversation around it,
        # not in the action item (its executor list is empty). A transcript that
        # cannot be read is retried next scan rather than queued without it.
        transcript_unavailable = False
        try:
            paragraphs = get_minutes_transcript(minutes_id)["paragraphs"]
        except Exception:
            # Meeting Todos and the DingTalk summary are independent evidence.
            # Keep processing the item when the transcript endpoint alone is
            # unavailable; Task receives an explicit marker so it cannot infer
            # owners from a transcript it did not read.
            paragraphs = []
            transcript_unavailable = True
        # The DingTalk-generated summary is a second source for who owns each item;
        # a meeting whose summary is not ready yet is retried next scan rather than
        # queued without it, same as an unreadable transcript.
        try:
            meeting_summary = minutes_full_summary(get_minutes_summary(minutes_id))
        except Exception as exc:
            errors.append(f"{minutes_id}: summary: {exc}")
            continue
        canonical = _canonical_minutes_todos_payload(
            minutes=minutes,
            todos_payload=todos_payload,
            transcript_excerpts=todo_transcript_excerpts(todos_payload, paragraphs),
            meeting_summary=meeting_summary,
        )

        item = minutes_work_item(
            minutes,
            minutes_id=minutes_id,
            digest=digest,
            canonical=canonical,
            scheduled_consumer=scheduled_consumer,
            transcript_unavailable=transcript_unavailable,
        )
        store.enqueue_work_summary_input(
            source_type=item.source.type.value,
            source_ref=item.source.ref,
            payload_json=item.model_dump_json(),
        )
        todo_digests[minutes_id] = digest
        count += 1

    last_success_at = (
        (state.get("last_success_at") or "") if errors else _utc_now()
    )
    store.set_daily_scan_state(
        MEETING_TODO_SCANNER,
        last_success_at=last_success_at,
        cursor_json=json.dumps(
            {"todo_digests": todo_digests},
            ensure_ascii=False,
            sort_keys=True,
        ),
        last_error="; ".join(errors),
    )
    return count


def scan_pending_oa_approvals(
    store: AutoReplyStore,
    dws,
    *,
    now: datetime | None = None,
    lookback_days: int | None = None,
    page_size: int = OA_PENDING_PAGE_SIZE_MAX,
    max_pages: int = 10,
    max_new_items: int | None = None,
    skill_options: Any = None,
) -> int:
    previous_state = store.get_daily_scan_state(OA_PENDING_SCANNER)
    previous_cursor = previous_state["cursor_json"] if previous_state is not None else "{}"
    list_pending = getattr(dws, "list_pending_oa_approvals", None)
    read_tasks = getattr(dws, "read_oa_approval_tasks", None)
    # The DWS OA detail adapter can receive a valid DingTalk response and then
    # fail while decoding it.  The service-owned OA reader returns the original
    # typed process instance and is the single detail source for this workflow.
    read_detail = getattr(dws, "read_oa_process_instance_openapi", None)
    read_records = getattr(dws, "read_oa_approval_records", None)
    if list_pending is None:
        store.set_daily_scan_state(
            OA_PENDING_SCANNER,
            last_success_at="",
            cursor_json=previous_cursor,
            last_error="dws list_pending_oa_approvals unavailable",
        )
        return 0
    if read_tasks is None:
        store.set_daily_scan_state(
            OA_PENDING_SCANNER,
            last_success_at="",
            cursor_json=previous_cursor,
            last_error="dws read_oa_approval_tasks unavailable",
        )
        return 0
    if read_detail is None:
        store.set_daily_scan_state(
            OA_PENDING_SCANNER,
            last_success_at="",
            cursor_json=previous_cursor,
            last_error="DingTalk OA detail reader unavailable",
        )
        return 0

    scan_time = _scan_now(now)
    scan_date = scan_time.date().isoformat()
    scan_timestamp = scan_time.strftime("%Y-%m-%d %H:%M:%S")
    window_start = window_end = None
    if lookback_days is not None:
        window_start = (scan_time - timedelta(days=lookback_days)).isoformat(timespec="seconds")
        window_end = scan_time.isoformat(timespec="seconds")
    approvals = []
    pending_scan_complete = False
    try:
        for page in range(1, max_pages + 1):
            page_items = list_pending(
                page=page,
                size=page_size,
                start=window_start,
                end=window_end,
            )
            approvals.extend(page_items)
            if len(page_items) < page_size:
                pending_scan_complete = True
                break
    except Exception as exc:
        store.set_daily_scan_state(
            OA_PENDING_SCANNER,
            last_success_at="",
            cursor_json=previous_cursor,
            last_error=str(exc),
        )
        if is_transient_dependency_error(exc):
            raise OAPendingListUnavailable(f"scan-oa-approvals incomplete: {exc}") from exc
        return 0

    store.backfill_oa_audit_metadata()
    reconciled_completed_attempt_ids: list[int] = []
    reconciliation_read_failures: list[str] = []
    detail_cache: dict[str, Any] = {}
    tasks_cache: dict[str, Any] = {}
    pending_task_ids_by_process: dict[str, set[str]] = {}
    unverified_pending_process_ids: set[str] = set()
    for approval in approvals:
        process_instance_id = str(
            getattr(approval, "process_instance_id", "") or ""
        ).strip()
        if not process_instance_id or process_instance_id in tasks_cache:
            continue
        try:
            tasks_payload = read_tasks(process_instance_id)
            detail_payload = read_detail(process_instance_id)
        except Exception:
            reconciliation_read_failures.append(process_instance_id)
            continue
        tasks_cache[process_instance_id] = tasks_payload
        detail_cache[process_instance_id] = detail_payload

    current_user_id = ""
    get_current_user_id = getattr(dws, "get_current_user_id", None)
    if get_current_user_id is not None:
        try:
            current_user_id = str(get_current_user_id() or "")
        except Exception:
            current_user_id = ""
    for process_instance_id, tasks_payload in tasks_cache.items():
        process_tasks = _oa_task_records(
            {"result": [detail_cache[process_instance_id], tasks_payload]}
        )
        current_user_tasks = {
            _oa_task_field(task, ("taskId", "taskid", "task_id", "id"))
            for task in process_tasks
            if _oa_task_field(task, ("userId", "userid", "user_id"))
            == current_user_id
            and current_user_id
            and _oa_task_field(task, ("taskId", "taskid", "task_id", "id"))
            and _oa_task_is_open(task)
        }
        if current_user_id:
            if any(
                _oa_task_field(task, ("userId", "userid", "user_id")) == current_user_id
                and not _oa_task_field(task, ("status", "taskStatus", "task_status"))
                for task in process_tasks
            ):
                unverified_pending_process_ids.add(process_instance_id)
            pending_task_ids_by_process[process_instance_id] = current_user_tasks

    resubmission_keys = {
        oa_node_key(approval.process_instance_id, approval.task_id)
        for approval in approvals
        if getattr(approval, "activity_id", "") == OA_RESUBMISSION_ACTIVITY
        and approval.task_id in pending_task_ids_by_process.get(approval.process_instance_id, ())
    }

    for attempt in store.list_open_oa_needs_human_attempts():
        process_instance_id = attempt.oa_process_instance_id.strip()
        try:
            detail_payload = detail_cache.get(process_instance_id)
            if detail_payload is None:
                detail_payload = read_detail(process_instance_id)
                detail_cache[process_instance_id] = detail_payload
        except Exception:
            reconciliation_read_failures.append(process_instance_id)
            continue
        terminal_state = _oa_terminal_process_state(detail_payload)
        process_result = ""
        if terminal_state is not None:
            _status, process_result = terminal_state
        elif (pending_scan_complete and current_user_id and attempt.oa_task_id.strip()
              and process_instance_id not in unverified_pending_process_ids):
            pending_task_ids = pending_task_ids_by_process.get(
                process_instance_id, set()
            )
            if attempt.oa_task_id.strip() not in pending_task_ids:
                process_result = _oa_principal_completed_task_result(
                    detail_payload,
                    task_id=attempt.oa_task_id,
                    current_user_id=current_user_id,
                )
                if not process_result and _oa_principal_explicitly_returned_process(
                    detail_payload,
                    task_id=attempt.oa_task_id,
                    current_user_id=current_user_id,
                ):
                    process_result = "OA_RETURNED"
        if not process_result:
            continue
        if store.resolve_completed_oa_needs_human_attempt(
            attempt.id,
            process_instance_id=process_instance_id,
            process_result=process_result,
        ):
            reconciled_completed_attempt_ids.append(attempt.id)

    previous_revisions: dict[str, str] = {}
    previous_skill_digests: dict[str, str] = {}
    previous_queued_days: dict[str, str] = {}
    previous_pending_keys: set[str] = set()
    previous_resubmission_keys: set[str] = set()
    reconciled_legacy_oa_attempt_ids: set[int] = set()
    if previous_state is not None:
        try:
            cursor = json.loads(previous_state["cursor_json"])
            previous_pending_keys = set(cursor.get("pending_business_object_keys", []))
            previous_resubmission_keys = set(cursor.get("pending_oa_resubmission_keys", []))
            reconciled_legacy_oa_attempt_ids = {
                int(value)
                for value in cursor.get("reconciled_legacy_oa_attempt_ids", [])
                if str(value).isdigit()
            }
            revisions = cursor.get("process_revisions", {})
            if isinstance(revisions, dict):
                previous_revisions = {
                    str(process_id): str(revision)
                    for process_id, revision in revisions.items()
                }
            skill_digests = cursor.get("skill_digests", {})
            if isinstance(skill_digests, dict):
                previous_skill_digests = {
                    str(process_id): str(digest)
                    for process_id, digest in skill_digests.items()
                }
            queued_days = cursor.get("queued_days", {})
            if isinstance(queued_days, dict):
                previous_queued_days = {
                    str(process_id): str(day)
                    for process_id, day in queued_days.items()
                }
        except (json.JSONDecodeError, KeyError, TypeError):
            pass

    queued = 0
    skipped_missing_task_id: list[str] = []
    read_failures: list[str] = []
    seen_process_ids: set[str] = set()
    queued_process_ids: list[str] = []
    process_revisions: dict[str, str] = dict(previous_revisions)
    process_skill_digests: dict[str, str] = dict(previous_skill_digests)
    queued_days: dict[str, str] = dict(previous_queued_days)
    scheduled_consumer = current_service_command_consumer_context()
    skill_binding_checked = False
    active_review_tasks = {
        task.conversation_id: task
        for task in store.list_reply_tasks(
            statuses=("pending", "processing"), channel="dingtalk"
        )
        if task.conversation_id.startswith("oa_pending_scan:")
    }
    failed_review_tasks = {
        task.conversation_id: task
        for task in store.list_reply_tasks(statuses=("failed",), channel="dingtalk")
        if task.conversation_id.startswith("oa_pending_scan:")
    }

    # Older versions stored new OA replies without ever claiming them.
    unread = {}
    for blocked in store.list_reply_tasks(statuses=("needs_human",), channel="dingtalk"):
        if (blocked.error == RETRY_EXHAUSTED
                and blocked.conversation_id.startswith("oa_pending_scan:")
                and blocked.input_version > blocked.claimed_input_version
                and json.loads(blocked.trigger_message_json).get("raw_payload", {}).get(
                    "oa_review_has_new_evidence"
                ) is True):
            unread[blocked.business_object_key] = blocked.current_input_id

    def bind_current_oa_skills_for_new_round() -> None:
        nonlocal scheduled_consumer, skill_binding_checked
        if skill_binding_checked or scheduled_consumer is None or skill_options is None:
            return
        from app.agent_cron.context import ScheduledAgentContextBuilder

        scheduled_task = store.get_scheduled_task(
            scheduled_consumer.scheduled_task_id
        )
        if scheduled_task is None:
            raise ValueError("selected OA scheduled task is unavailable")
        scheduled_consumer = ScheduledAgentContextBuilder(
            skill_options
        ).refresh_oa_review_context(scheduled_consumer, scheduled_task)
        skill_binding_checked = True

    skill_digest = ""
    for approval in approvals:
        process_instance_id = str(
            getattr(approval, "process_instance_id", "") or ""
        ).strip()
        if not process_instance_id or process_instance_id in seen_process_ids:
            continue
        seen_process_ids.add(process_instance_id)
        if max_new_items is not None and queued >= max_new_items:
            continue
        try:
            tasks_payload = tasks_cache.get(process_instance_id)
            if tasks_payload is None:
                tasks_payload = read_tasks(process_instance_id)
            detail_payload = detail_cache.get(process_instance_id)
            if detail_payload is None:
                detail_payload = read_detail(process_instance_id)
        except Exception:
            read_failures.append(process_instance_id)
            continue
        task_ids = _pending_oa_task_ids_for_current_user(
            {"result": [detail_payload, tasks_payload]},
            current_user_id=current_user_id,
        )
        if len(task_ids) != 1:
            skipped_missing_task_id.append(process_instance_id)
            continue
        task_id = task_ids[0]
        is_applicant_resubmission = oa_node_key(process_instance_id, task_id) in resubmission_keys
        if (
            not skill_binding_checked
            and scheduled_consumer is not None
            and skill_options is not None
        ):
            try:
                bind_current_oa_skills_for_new_round()
            except ValueError as exc:
                store.set_daily_scan_state(
                    OA_PENDING_SCANNER,
                    last_success_at="",
                    cursor_json=previous_cursor,
                    last_error=f"could not bind current OA Skills: {exc}",
                )
                return 0
            skill_digest = _oa_review_skill_digest(scheduled_consumer)
        store.adopt_oa_notification_events(process_instance_id, task_id)
        applicant_user_id, applicant_open_dingtalk_id = _cache_oa_applicant_profile(
            store,
            dws,
            detail_payload,
        )
        records_payload: Any = {}
        if read_records is not None:
            try:
                records_payload = read_records(process_instance_id)
            except Exception:
                pass
        revision = _oa_pending_approval_revision(
            task_id,
            records_payload,
            current_user_id=current_user_id,
        )
        if not revision:
            continue
        previous_revision = previous_revisions.get(process_instance_id)
        previous_skill_digest = previous_skill_digests.get(process_instance_id)
        current_source_with_previous_skill = revision
        if previous_skill_digest:
            current_source_with_previous_skill = hashlib.sha256(
                f"{revision}:{previous_skill_digest}".encode("utf-8")
            ).hexdigest()
        new_source_records = bool(
            _oa_operation_records(records_payload) and previous_revision
            and previous_revision != current_source_with_previous_skill
        )
        if skill_digest:
            revision = hashlib.sha256(
                f"{revision}:{skill_digest}".encode("utf-8")
            ).hexdigest()
        active_task = active_review_tasks.get(
            f"oa_pending_scan:{process_instance_id}"
        )
        changed_skill = (
            skill_digest
            and previous_skill_digests.get(process_instance_id) != skill_digest
        )
        if active_task is not None and changed_skill:
            # A changed Skill requires another review, but never run two OA
            # decisions for one approval concurrently. Keep the last queued
            # revision so a later scan queues the new rule after this turn ends.
            if active_task.trigger_message_id.startswith(
                f"oa-pending:{process_instance_id}:{revision}:"
            ):
                process_revisions[process_instance_id] = revision
                process_skill_digests[process_instance_id] = skill_digest
            continue
        # A conversation Agent asked for another look (`request_review`): the
        # reason it carries is new evidence the OA records do not show.
        review_request = pending_oa_review_request(store, process_instance_id)
        failed_task = failed_review_tasks.get(
            f"oa_pending_scan:{process_instance_id}"
        )
        if (
            review_request is None
            and failed_task is not None
            and failed_task.trigger_message_id.startswith(
                f"oa-pending:{process_instance_id}:{revision}:"
            )
        ):
            # A terminal technical failure has already exhausted this exact
            # evidence/Skill revision's retry budget. A daily pending scan
            # must not add a new input and rotate the task generation, which
            # would otherwise reset the Consumer/Audit failure counters.
            # New DWS evidence or a new Skill revision produces a new digest
            # and is admitted as a genuinely new review round.
            continue
        process_revisions[process_instance_id] = revision
        if skill_digest:
            process_skill_digests[process_instance_id] = skill_digest
        # An unchanged approval is normally skipped, but it can still be waiting
        # on the principal: a turn that ended without a decision and without a
        # comment leaves it pending forever, because nothing else will change
        # its revision. Look at that one again once a day so it cannot fall out
        # of the pipeline silently.
        #
        # Once the review comment is there, the ball is in someone else's court
        # and a daily reminder is just noise: wait for new activity instead. The
        # revision already excludes the principal's own records, so it moves
        # only when somebody else comments or acts -- which is exactly the
        # wake-up signal.
        unread_id = unread.get(f"oa:{process_instance_id}:{task_id}")
        if not unread_id and review_request is None and previous_revisions.get(process_instance_id) == revision and (
            _oa_principal_has_commented(
                records_payload, current_user_id=current_user_id
            )
            or previous_queued_days.get(process_instance_id) == scan_date
        ):
            continue
        queued_days[process_instance_id] = scan_date
        title = str(getattr(approval, "title", "") or "").strip()
        process_name = str(getattr(approval, "process_name", "") or "").strip()
        label = title or process_name or process_instance_id
        oa_url = (
            "https://aflow.dingtalk.com/detail?"
            f"procInstId={quote(process_instance_id)}&taskId={quote(task_id)}"
        )
        trigger = DingTalkMessage(
            # One conversation per approval. The Agent session is keyed by this
            # id, so a shared one let every approval after the first resume the
            # transcript of the previous approval and answer "已在当前会话中完成
            # 处理" without making a single tool call -- one of them reporting an
            # approval it never executed.
            open_conversation_id=f"oa_pending_scan:{process_instance_id}",
            # The day is part of the trigger identity so a daily revisit is a
            # new input for the same business object: without it the id repeats
            # and the enqueue is deduplicated away.
            open_message_id=f"oa-pending:{process_instance_id}:{revision}:{scan_date}"
            + (
                ":r" + hashlib.sha256(
                    str(review_request["request_key"]).encode("utf-8")
                ).hexdigest()[:12]
                if review_request is not None
                else f":unread-{unread_id}" if unread_id else ""
            ),
            conversation_title="审批待办",
            single_chat=True,
            sender_name="Derek OA",
            message_type="text",
            create_time=scan_timestamp,
            content=(
                "审批待办扫描发现新增或有新消息的待处理审批："
                f"{label}\n"
                f"[查看审批]({oa_url})\n"
                # Name the principal outright. The turn was only ever handed the
                # applicant's id, so it had to work out which id was Derek's and
                # sometimes picked the one it had: on one contract approval it
                # took the applicant's id for Derek's, concluded Derek's own task
                # belonged to someone else, and skipped it twice.
                + (
                    f"当前钉钉任务 {task_id} 是发起人补正节点，待办属于 Derek"
                    f"（userId {current_user_id}）。按补正节点说明状态。\n"
                    if is_applicant_resubmission
                    else f"本条待办属于审批人 Derek（userId {current_user_id}），"
                    f"当前任务 taskId {task_id} 就是他的待办；"
                    "表单与流水里出现的 originatorUserid 是申请人，不是审批人，"
                    "不要用申请人的 userId 判断待办归属。\n"
                    if current_user_id
                    else ""
                )
                +
                # The审批 rules live in our own Skill. Naming the vendor's
                # dingtalk-misc reference here sent every turn to read that
                # instead: run 20020 read dingtalk-oa-approval zero times and
                # dingtalk-misc seven. Worse, `dws upgrade` overwrites the
                # vendor Skills, so a rule written there does not survive.
                "请先完整读取 ~/.agents/skills/dingtalk-oa-approval/SKILL.md，"
                "并按其中的原则、风险与确信度口径、information_completeness 与 "
                "rule_coverage 评分规则和动作选择执行；"
                "dingtalk-misc 的 references/oa.md 只作为 dws 命令用法参考，"
                # The action mapping is the generic Skill's decision table.
                # This sentence used to make every template's action obey a
                # processCode-matched rule card; only the finance templates have
                # cards, so every other approval had no action authority and
                # stopped at needs_human from 2026-09-22. Finance cards are
                # criteria too: their old "no action authorized" column kept
                # every registered payment at needs_human (2026-09-24).
                "判断标准由本次所选的星尘业务 Skill 提供，动作一律按通用 Skill 的完整决策表；"
                "财务模板（processCode 在财务 Skill 登记表内）以其规则卡为判断标准，动作同样按决策表，"
                "其他审批类型没有规则卡不是规则缺口。所选 Skill 明确引用的规则卡、登记表等规范材料必须读取；"
                "未被适用 Skill 引用的背景材料可以跳过。"
                "在此前提下审阅完整审批材料、历史处理记录和当前节点。"
                + (
                    "\n会话 Agent 请求重新审阅本审批（来源会话 "
                    f"{review_request.get('source_conversation_id', '')}，消息 "
                    f"{review_request.get('source_message_id', '')}）：{review_request['reason']}"
                    if review_request is not None
                    else ""
                )
            ),
            raw_payload={
                "source": "oa_pending_scan",
                "processInstanceId": process_instance_id,
                "taskId": task_id,
                **({"principalUserid": current_user_id} if current_user_id else {}),
                "processName": process_name,
                "title": title,
                "oa_review_has_new_evidence": new_source_records or review_request is not None or bool(unread_id),
                **(
                    {"originatorUserid": applicant_user_id}
                    if applicant_user_id
                    else {}
                ),
                **(
                    {"originatorOpenDingTalkId": applicant_open_dingtalk_id}
                    if applicant_open_dingtalk_id
                    else {}
                ),
                **(
                    {
                        SERVICE_COMMAND_CONSUMER_CONTEXT_KEY: (
                            scheduled_consumer.to_payload()
                        )
                    }
                    if scheduled_consumer
                    else {}
                ),
            },
        )
        inserted = store.enqueue_reply_task(
            conversation_id=trigger.open_conversation_id,
            conversation_title=trigger.conversation_title,
            single_chat=trigger.single_chat,
            trigger_message_id=trigger.open_message_id,
            trigger_create_time=trigger.create_time,
            trigger_sender=trigger.sender_name,
            trigger_text=trigger.content,
            trigger_message_json=trigger.model_dump_json(),
            oa_url=oa_url,
            channel="dingtalk",
        )
        if review_request is not None:
            mark_oa_review_request_queued(
                store, process_instance_id, review_request, trigger.open_message_id
            )
        if inserted:
            # Each scan is an independent look at the approval's external
            # state, so the turn must not resume the previous turn's session.
            # A resumed one answers "已在此前一次运行中完成实时审阅" from its own
            # transcript and makes no tool call at all: four consecutive runs on
            # 98194 returned the same text, byte for byte, without reading
            # DingTalk once.
            store.clear_conversation_runtime_sessions(trigger.open_conversation_id)
            queued += 1
            queued_process_ids.append(process_instance_id)

    pending_business_object_keys = {
        f"oa:{process_id}:{task_id}"
        for process_id, task_ids in pending_task_ids_by_process.items()
        for task_id in task_ids
    }
    legacy_attempts = store.list_oa_task_not_pending_attempts()
    for attempt in legacy_attempts:
        key = f"oa:{attempt.oa_process_instance_id}:{attempt.oa_task_id}"
        if not pending_scan_complete or not current_user_id:
            pending_business_object_keys.add(key)
            continue
        if attempt.oa_task_id in pending_task_ids_by_process.get(
            attempt.oa_process_instance_id, set()
        ):
            reconciled_legacy_oa_attempt_ids.add(attempt.id)
            continue
        try:
            detail_payload = detail_cache.get(attempt.oa_process_instance_id)
            if detail_payload is None:
                detail_payload = read_detail(attempt.oa_process_instance_id)
                detail_cache[attempt.oa_process_instance_id] = detail_payload
        except Exception:
            reconciliation_read_failures.append(attempt.oa_process_instance_id)
            continue
        terminal_state = _oa_terminal_process_state(detail_payload)
        process_result = terminal_state[1] if terminal_state else ""
        if not process_result and (
            _oa_principal_explicitly_returned_process(
                detail_payload,
                task_id=attempt.oa_task_id,
                current_user_id=current_user_id,
            )
        ):
            process_result = "OA_RETURNED"
        if process_result and store.correct_legacy_oa_task_not_pending_resolution(
            attempt.id,
            process_instance_id=attempt.oa_process_instance_id,
            task_id=attempt.oa_task_id,
            process_result=process_result,
        ):
            reconciled_legacy_oa_attempt_ids.add(attempt.id)
            continue
        if process_result:
            continue
        if _oa_task_is_no_longer_current_user_action(
            detail_payload,
            task_id=attempt.oa_task_id,
            current_user_id=current_user_id,
        ):
            continue
        pending_business_object_keys.add(key)

    reconciled_handoff_ids, handoff_read_failures = reconcile_bound_oa_handoffs(
        store, dws, current_user_id=current_user_id, detail_cache=detail_cache,
    )
    reconciliation_read_failures.extend(handoff_read_failures)
    reconciled_reply_task_ids = reconcile_failed_oa_reply_tasks(store, dws)
    reconciled_unbound_attempt_ids = reconcile_unbound_failed_oa_attempts(
        store, dws, current_user_id=current_user_id
    )

    # A partial scan or unreadable source cannot prove that a process is done.
    for key in previous_pending_keys:
        process_instance_id, task_id = _oa_business_object_parts(key)
        if not process_instance_id or not task_id:
            pending_business_object_keys.add(key)
            continue
        if pending_task_ids_by_process.get(process_instance_id):
            continue
        if (
            not pending_scan_complete
            or not current_user_id
            or process_instance_id in reconciliation_read_failures
            or process_instance_id in unverified_pending_process_ids
        ):
            pending_business_object_keys.add(key)
            continue
        try:
            detail_payload = detail_cache.get(process_instance_id)
            if detail_payload is None:
                detail_payload = read_detail(process_instance_id)
                detail_cache[process_instance_id] = detail_payload
        except Exception:
            reconciliation_read_failures.append(process_instance_id)
            pending_business_object_keys.add(key)
            continue
        if _oa_terminal_process_state(detail_payload) is not None or (
            _oa_principal_explicitly_returned_process(
                detail_payload,
                task_id=task_id,
                current_user_id=current_user_id,
            )
        ):
            continue
        if _oa_task_is_no_longer_current_user_action(
            detail_payload,
            task_id=task_id,
            current_user_id=current_user_id,
        ):
            continue
        pending_business_object_keys.add(key)
    store.set_daily_scan_state(
        OA_PENDING_SCANNER,
        last_success_at=_utc_now(),
        cursor_json=json.dumps(
            {
                "scan_date": scan_date,
                "window_end": window_end,
                "window_start": window_start,
                "seen_process_instance_ids": sorted(seen_process_ids),
                "pending_business_object_keys": sorted(pending_business_object_keys),
                "pending_oa_resubmission_keys": sorted(
                    (resubmission_keys | previous_resubmission_keys) & pending_business_object_keys
                ),
                "queued_process_instance_ids": queued_process_ids,
                "process_revisions": process_revisions,
                "skill_digests": process_skill_digests,
                "queued_days": queued_days,
                "skipped_missing_task_id_process_instance_ids": skipped_missing_task_id,
                "read_failure_process_instance_ids": read_failures,
                "reconciliation_read_failure_process_instance_ids": (
                    reconciliation_read_failures
                ),
                "reconciled_completed_attempt_ids": (
                    reconciled_completed_attempt_ids
                ),
                "reconciled_oa_handoff_attempt_ids": reconciled_handoff_ids,
                "reconciled_reply_task_ids": reconciled_reply_task_ids,
                "reconciled_unbound_oa_attempt_ids": reconciled_unbound_attempt_ids,
                "reconciled_legacy_oa_attempt_ids": sorted(
                    reconciled_legacy_oa_attempt_ids
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
        ),
        # Keep per-process read failures in the cursor. The list scan itself
        # completed, so this is follow-up evidence rather than scanner failure.
        last_error="",
    )
    return queued


def oa_handoff_process_detail(payload: Any, process_id: str) -> dict[str, Any]:
    """Accept one successful process-instance response for the exact request."""
    value = payload
    while isinstance(value, dict):
        if value.get("success") is False or value.get("errcode") not in (None, 0, "0"):
            break
        observed_ids = {
            str(value[key]) for key in ("process_instance_id", "processInstanceId")
            if value.get(key)
        }
        if observed_ids and observed_ids != {process_id}:
            raise ValueError("DingTalk OA returned a different process instance")
        if any(value.get(key) for key in ("status", "processInstanceStatus", "process_instance_status")):
            return value
        value = next((
            value[key] for key in ("process_instance", "processInstance", "result", "data")
            if isinstance(value.get(key), dict)
        ), None)
    raise ValueError("DingTalk OA detail did not contain an explicit process status")


def _oa_handoff_time(value: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=DINGTALK_MESSAGE_TIME_ZONE)


def _oa_handoff_principal_decisions(
    detail: dict[str, Any], current_user_id: str,
) -> list[tuple[str, str, datetime]]:
    decisions = []
    if not current_user_id:
        return decisions
    for task in _oa_task_records(detail):
        owner = _oa_task_field(task, ("userId", "userid", "user_id"))
        if owner and owner != current_user_id:
            continue
        status = _oa_task_field(task, ("status", "taskStatus", "task_status")).upper()
        if status == "PAUSED" or _oa_task_is_open(task):
            # An unassigned live node could still be ours in a partial readback.
            return []
        if not owner:
            continue
        task_id = _oa_task_field(task, ("taskId", "taskid", "task_id", "id"))
        result = _oa_principal_completed_task_result(
            detail, task_id=task_id, current_user_id=current_user_id,
        )
        finished_at = _oa_handoff_time(_oa_task_field(task, ("finishTime", "finish_time")))
        if task_id and result and finished_at is not None:
            decisions.append((task_id, result, finished_at))
    return decisions


def reconcile_bound_oa_handoffs(
    store: AutoReplyStore, dws: Any, *, current_user_id: str | None = None,
    detail_cache: dict[str, Any] | None = None,
    only_process: str | None = None,
) -> tuple[list[int], list[str]]:
    from app.consumer_purpose import PRINCIPAL_HANDOFF

    by_process: dict[str, list] = {}
    for row in store.list_current_operator_handoffs():
        process_id = row["oa_process_instance_id"]
        if (row["action"] == PRINCIPAL_HANDOFF and process_id
                and (only_process is None or process_id == only_process)):
            by_process.setdefault(process_id, []).append(row)
    cache = detail_cache if detail_cache is not None else {}
    resolved: list[int] = []
    unreadable: list[str] = []
    for process_id, rows in by_process.items():
        try:
            if process_id not in cache:
                cache[process_id] = dws.read_oa_process_instance_openapi(process_id)
            detail = oa_handoff_process_detail(cache[process_id], process_id)
        except Exception:
            unreadable.append(process_id)
            continue
        terminal = _oa_terminal_process_state(detail)
        if terminal:
            attempts = {row["id"]: row["agent_run_id"] for row in rows}
            resolved.extend(store.resolve_terminal_oa_handoffs(process_id, terminal[0], attempts))
            continue
        status = _oa_task_field(detail, ("status", "processInstanceStatus", "process_instance_status"))
        if status.upper() != "RUNNING" or not _oa_task_records(detail):
            continue
        if current_user_id is None:
            try:
                current_user_id = dws.get_current_user_id()
            except Exception:
                current_user_id = ""
        if not current_user_id:
            unreadable.append(process_id)
            continue
        decisions = _oa_handoff_principal_decisions(detail, current_user_id)
        by_decision: dict[tuple[str, str], dict[int, int]] = {}
        for row in rows:
            requested_at = _oa_handoff_time(row["trigger_create_time"] or "")
            if requested_at is None:
                continue
            matches = [(task, result) for task, result, finished in decisions if finished >= requested_at]
            if len(matches) == 1:
                by_decision.setdefault(matches[0], {})[row["id"]] = row["agent_run_id"]
        for (task_id, result), attempts in by_decision.items():
            resolved.extend(store.resolve_decided_oa_handoffs(process_id, task_id, result, attempts))
    return resolved, unreadable


def reconcile_failed_oa_reply_tasks(store: AutoReplyStore, dws: Any) -> list[int]:
    """Settle failed chat tasks only when their exact OA candidate is terminal."""
    read_detail = getattr(dws, "read_oa_process_instance_openapi", None)
    if read_detail is None:
        return []
    reconciled: list[int] = []
    for task in store.list_reply_tasks(
        statuses=("failed", "needs_human"), limit=500
    ):
        if (
            task.channel != "dingtalk"
            or task.error not in {"audit_revision_exhausted", "external_action_uncertain"}
            or not task.execution_generation
        ):
            continue
        try:
            runs = store.list_agent_runs_for_task_generation(
                task.id, task.execution_generation, load_events=False
            )
        except Exception:
            continue
        candidates = [
            run
            for run in runs
            if getattr(run, "role", None) is not None
            and str(getattr(run.role, "value", run.role)) == "consumer"
            and run.status == "completed"
            and str(run.adopted_result_json or "").strip()
        ]
        if not candidates:
            continue
        latest = max(
            candidates,
            key=lambda run: (
                run.proposal_revision,
                run.turn_attempt,
                run.id,
            ),
        )
        try:
            candidate = json.loads(latest.adopted_result_json)
        except (TypeError, json.JSONDecodeError):
            continue
        if not isinstance(candidate, dict):
            continue
        proposal = candidate.get("proposal")
        actions = proposal.get("actions") if isinstance(proposal, dict) else None
        actions = actions if isinstance(actions, list) else []
        oa_targets = []
        for action in actions:
            if not isinstance(action, dict) or action.get("capability") != "dingtalk-oa":
                continue
            if action.get("operation") not in {
                "approve", "reject", "revert_task", "redirect_task", "append_task", "comment"
            }:
                continue
            target = action.get("target")
            if not isinstance(target, dict):
                continue
            process_id = str(target.get("process_instance_id") or "").strip()
            task_id = str(target.get("task_id") or "").strip()
            if process_id and task_id:
                oa_targets.append((process_id, task_id))
        if not oa_targets:
            business_object_key = str(
                getattr(task, "business_object_key", "") or ""
            ).strip()
            if business_object_key.startswith("oa:"):
                process_id, separator, task_id = business_object_key[3:].rpartition(":")
                process_id = process_id.strip()
                task_id = task_id.strip()
                if separator and process_id and task_id:
                    oa_targets.append((process_id, task_id))
        for process_id, oa_task_id in oa_targets:
            try:
                detail = read_detail(process_id)
            except Exception:
                continue
            process_state = _oa_terminal_process_state(detail)
            if process_state is None:
                continue
            exact_task = next(
                (
                    row
                    for row in _oa_task_records(detail)
                    if _oa_task_field(row, ("taskId", "taskid", "task_id", "id"))
                    == oa_task_id
                ),
                None,
            )
            if exact_task is None:
                continue
            task_state = _oa_task_field(
                exact_task, ("status", "taskStatus", "task_status")
            ).upper()
            if task_state not in {
                "COMPLETED", "FINISHED", "CANCELED", "CANCELLED", "TERMINATED"
            }:
                continue
            evidence = (
                "Verified live DingTalk OA terminal state for exact reviewed candidate: "
                f"process_instance_id={process_id}; task_id={oa_task_id}; "
                f"process_status={process_state[0]}; process_result={process_state[1]}; "
                f"task_status={task_state}; consumer_run_id={latest.id}; "
                f"execution_generation={task.execution_generation}"
            )
            if task.error == "external_action_uncertain":
                settled = store.skip_unresolved_reply_task_for_terminal_oa_source(
                    task.id,
                    expected_execution_generation=task.execution_generation,
                    process_instance_id=process_id,
                    oa_task_id=oa_task_id,
                    settled_evidence=evidence,
                )
            else:
                settled = store.close_unresolved_reply_task_already_settled(
                    task.id,
                    expected_execution_generation=task.execution_generation,
                    settled_evidence=evidence,
                )
            if settled:
                reconciled.append(task.id)
            break
    return reconciled


def reconcile_unbound_failed_oa_attempts(
    store: AutoReplyStore, dws: Any, *, current_user_id: str = "", limit: int = 20
) -> list[int]:
    """Skip only failed OA Attempts whose exact process and task are settled.

    Settled means the process is terminal, or the principal's own return
    canceled this exact task and left nothing pending for the principal.

    This covers legacy Attempts that predate a locally owning Reply Task or
    Consumer run. Each Attempt is closed only after the same read-only source
    check, and a repeated process detail is read once per scan. An incomplete
    or mismatched state leaves the original failure actionable.
    """
    read_detail = getattr(dws, "read_oa_process_instance_openapi", None)
    if read_detail is None:
        return []
    reconciled: list[int] = []
    detail_by_process: dict[str, Any] = {}
    for attempt in store.list_unbound_failed_oa_attempts(limit=limit):
        process_id = str(attempt.oa_process_instance_id or "").strip()
        oa_task_id = str(attempt.oa_task_id or "").strip()
        if not process_id or not oa_task_id:
            continue
        if process_id not in detail_by_process:
            try:
                detail_by_process[process_id] = read_detail(process_id)
            except Exception:
                detail_by_process[process_id] = None
        detail = detail_by_process[process_id]
        if detail is None:
            continue
        process_state = _oa_terminal_process_state(detail)
        if process_state is None and _oa_principal_explicitly_returned_process(
            detail, task_id=oa_task_id, current_user_id=current_user_id
        ):
            process_state = ("RUNNING", "OA_RETURNED")
        if process_state is None:
            continue
        exact_task = next(
            (
                row for row in _oa_task_records(detail)
                if _oa_task_field(row, ("taskId", "taskid", "task_id", "id"))
                == oa_task_id
            ),
            None,
        )
        if exact_task is None:
            continue
        task_state = _oa_task_field(
            exact_task, ("status", "taskStatus", "task_status")
        ).upper()
        if task_state not in {
            "COMPLETED", "FINISHED", "CANCELED", "CANCELLED", "TERMINATED"
        }:
            continue
        evidence = json.dumps({
            "source": "exact original DingTalk OA process and task readback",
            "process_instance_id": process_id,
            "oa_task_id": oa_task_id,
            "process_status": process_state[0],
            "process_result": process_state[1],
            "oa_task_status": task_state,
            "external_action_count": 0,
            "delivery": "unverified; no delivery conclusion",
        }, ensure_ascii=False, sort_keys=True)
        if store.skip_unbound_failed_oa_attempt(
            attempt.id,
            process_instance_id=process_id,
            oa_task_id=oa_task_id,
            terminal_evidence=evidence,
        ):
            reconciled.append(attempt.id)
    return reconciled


def _oa_terminal_process_state(value: Any) -> tuple[str, str] | None:
    """Extract a definite terminal process state, never a task-row status."""

    if not isinstance(value, dict):
        return None
    status = str(
        value.get("status")
        or value.get("processInstanceStatus")
        or value.get("process_instance_status")
        or ""
    ).strip().upper()
    terminal_statuses = {
        "CANCELED",
        "CANCELLED",
        "CLOSED",
        "COMPLETED",
        "REVOKED",
        "TERMINATED",
    }
    if status in terminal_statuses:
        result = str(
            value.get("processInstanceResult")
            or value.get("process_instance_result")
            or status.casefold()
        ).strip()
        return status, result
    for key in ("result", "data", "process_instance", "processInstance"):
        nested = _oa_terminal_process_state(value.get(key))
        if nested is not None:
            return nested
    return None


def _oa_business_object_parts(key: str) -> tuple[str, str]:
    prefix = "oa:"
    if not key.startswith(prefix):
        return "", ""
    process_instance_id, separator, task_id = key[len(prefix):].rpartition(":")
    if not separator:
        return "", ""
    return process_instance_id, task_id


def _cache_oa_applicant_profile(
    store: AutoReplyStore,
    dws: Any,
    detail_payload: Any,
) -> tuple[str, str]:
    """Cache the live OA originator mapping for later direct-user delivery."""
    if not isinstance(detail_payload, dict):
        return "", ""
    applicant_user_id = oa_originator_user_id(detail_payload)
    if not applicant_user_id:
        return "", ""
    get_profiles = getattr(dws, "get_user_profiles", None)
    if get_profiles is None:
        return applicant_user_id, ""
    try:
        profiles = get_profiles([applicant_user_id])
    except Exception:
        return applicant_user_id, ""
    for profile in profiles:
        if str(getattr(profile, "user_id", "") or "").strip() != applicant_user_id:
            continue
        open_dingtalk_id = str(
            getattr(profile, "open_dingtalk_id", "") or ""
        ).strip()
        store.upsert_org_user_profile(
            user_id=applicant_user_id,
            name=str(getattr(profile, "name", "") or ""),
            title=str(getattr(profile, "title", "") or ""),
            open_dingtalk_id=open_dingtalk_id or None,
            manager_user_id=getattr(profile, "manager_user_id", None),
            manager_name=str(getattr(profile, "manager_name", "") or ""),
            department_ids=set(getattr(profile, "department_ids", set()) or set()),
            department_names=set(
                getattr(profile, "department_names", set()) or set()
            ),
            org_labels=list(getattr(profile, "org_labels", []) or []),
            has_subordinate=getattr(profile, "has_subordinate", None),
        )
        return applicant_user_id, open_dingtalk_id
    cached = store.get_org_user_profile(applicant_user_id)
    return applicant_user_id, (cached.open_dingtalk_id or "") if cached else ""


def oa_originator_user_id(value: Any) -> str:
    if isinstance(value, dict):
        for key in (
            "originatorUserid",
            "originatorUserId",
            "originator_userid",
            "originator_user_id",
        ):
            candidate = value.get(key)
            if candidate is not None and str(candidate).strip():
                return str(candidate).strip()
        for nested in value.values():
            candidate = oa_originator_user_id(nested)
            if candidate:
                return candidate
    elif isinstance(value, list):
        for nested in value:
            candidate = oa_originator_user_id(nested)
            if candidate:
                return candidate
    return ""


def _pending_oa_task_id_for_current_user(
    payload: Any,
    *,
    current_user_id: str = "",
) -> str:
    task_ids = _pending_oa_task_ids_for_current_user(
        payload, current_user_id=current_user_id
    )
    return task_ids[0] if task_ids else ""


def _pending_oa_task_ids_for_current_user(
    payload: Any,
    *,
    current_user_id: str = "",
) -> list[str]:
    tasks = _oa_task_records(payload)
    if not tasks:
        return []
    if not current_user_id:
        return []
    running_for_current_user: list[str] = []
    for task in tasks:
        task_id = _oa_task_field(task, ("taskId", "taskid", "task_id", "id"))
        if not task_id:
            continue
        user_id = _oa_task_field(task, ("userId", "userid", "user_id"))
        is_open = _oa_task_is_open(task)
        if is_open and user_id == current_user_id:
            running_for_current_user.append(task_id)
    return list(dict.fromkeys(running_for_current_user))


def _oa_task_is_open(task: dict[str, Any]) -> bool:
    status = _oa_task_field(task, ("status", "taskStatus", "task_status")).upper()
    if not status:
        return True
    return status not in {
        "COMPLETED", "FINISHED", "CANCELED", "CANCELLED", "CLOSED",
        "REVOKED", "TERMINATED", "RETURNED", "REJECTED", "PAUSED",
    }


def _oa_task_is_no_longer_current_user_action(
    payload: Any,
    *,
    task_id: str,
    current_user_id: str,
) -> bool:
    """Prove that this exact node is complete or no longer assigned to the principal."""
    task_id = task_id.strip()
    current_user_id = current_user_id.strip()
    if not task_id or not current_user_id:
        return False
    matches = [
        task for task in _oa_task_records(payload)
        if _oa_task_field(task, ("taskId", "taskid", "task_id", "id")) == task_id
    ]
    if not matches:
        return False
    no_longer_owned = True
    for task in matches:
        owner = _oa_task_field(task, ("userId", "userid", "user_id"))
        status = _oa_task_field(task, ("status", "taskStatus", "task_status")).upper()
        if owner == current_user_id and status not in {
            "COMPLETED", "CANCELED", "CANCELLED", "FINISHED", "TERMINATED",
            "PAUSED",
        }:
            return False
        if owner != current_user_id and status not in {
            "COMPLETED", "CANCELED", "CANCELLED", "FINISHED", "TERMINATED",
            "PAUSED",
        } and not owner:
            no_longer_owned = False
    return no_longer_owned


def _oa_approval_revision(
    task_id: str,
    records_payload: Any,
    *,
    exclude_user_id: str = "",
) -> str:
    records = _oa_operation_records(records_payload)
    if exclude_user_id:
        records = [
            record
            for record in records
            if _oa_task_field(record, ("userId", "userid", "user_id"))
            != exclude_user_id
        ]
    latest_operation = max(
        records,
        key=lambda record: (
            _oa_task_field(record, ("operationTime", "operation_time", "date", "time")),
            _oa_task_field(record, ("operationType", "operation_type", "type")),
            _oa_task_field(record, ("userId", "userid", "user_id")),
        ),
        default={},
    )
    marker = "|".join(
        (
            _oa_task_field(latest_operation, ("operationTime", "operation_time", "date", "time")),
            _oa_task_field(latest_operation, ("operationType", "operation_type", "type")),
            _oa_task_field(latest_operation, ("userId", "userid", "user_id")),
            _oa_task_field(latest_operation, ("operationResult", "operation_result", "result")),
        )
    )
    return hashlib.sha256(f"{task_id}|{marker}".encode()).hexdigest()[:16]


# Commenting on an approval is not deciding it; DingTalk records both as
# operation records by the same user.
OA_COMMENT_OPERATION_TYPES = frozenset({"ADD_REMARK", "add_remark", "COMMENT"})


def _oa_principal_has_commented(
    records_payload: Any,
    *,
    current_user_id: str,
) -> bool:
    """Return whether the principal has already left a comment on the approval."""
    if not current_user_id:
        return False
    return any(
        _oa_task_field(record, ("userId", "userid", "user_id")) == current_user_id
        and _oa_task_field(record, ("operationType", "operation_type", "type"))
        in OA_COMMENT_OPERATION_TYPES
        for record in _oa_operation_records(records_payload)
    )


def _oa_principal_completed_task_result(
    payload: Any,
    *,
    task_id: str,
    current_user_id: str,
) -> str:
    """Read the decision of the original node, independently of the wider process."""
    matches = [
        row for row in _oa_task_records(payload)
        if _oa_task_field(row, ("taskId", "taskid", "task_id", "id")) == task_id.strip()
    ]
    if len(matches) != 1:
        return ""
    task = matches[0]
    if (
        _oa_task_field(task, ("userId", "userid", "user_id")) != current_user_id
        or _oa_task_field(task, ("status", "taskStatus", "task_status")).upper()
        not in {"COMPLETED", "FINISHED"}
    ):
        return ""
    result = _oa_task_field(task, ("taskResult", "task_result", "result")).upper()
    if result == "AGREE":
        return "OA_NODE_APPROVED"
    if result in {"REFUSE", "REJECT"}:
        return "OA_NODE_REJECTED"
    return ""


def _oa_principal_explicitly_returned_process(
    process_payload: Any,
    *,
    task_id: str,
    current_user_id: str,
) -> bool:
    """Verify that this exact node was canceled by the principal's return."""
    if not current_user_id:
        return False
    tasks = _oa_task_records(process_payload)
    returned_task_id = task_id.strip()
    if not any(
        _oa_task_field(task, ("taskId", "taskid", "task_id", "id"))
        == returned_task_id
        and _oa_task_field(task, ("status", "taskStatus", "task_status")).upper()
        == "CANCELED"
        for task in tasks
    ):
        return False
    if _pending_oa_task_ids_for_current_user(
        process_payload, current_user_id=current_user_id
    ):
        return False

    transitions = [
        record
        for record in _oa_operation_records(process_payload)
        if _oa_task_field(record, ("operationType", "operation_type", "type"))
        not in OA_COMMENT_OPERATION_TYPES | {"PROCESS_CC"}
    ]
    latest_transition = max(
        transitions,
        key=lambda record: (
            _oa_task_field(record, ("operationTime", "operation_time", "date", "time")),
            _oa_task_field(record, ("operationType", "operation_type", "type")),
            _oa_task_field(record, ("userId", "userid", "user_id")),
        ),
        default={},
    )
    return (
        _oa_task_field(latest_transition, ("operationType", "operation_type", "type"))
        == "REDIRECT_PROCESS"
        and _oa_task_field(latest_transition, ("userId", "userid", "user_id"))
        == current_user_id
    )


def _oa_pending_approval_revision(
    task_id: str,
    records_payload: Any,
    *,
    current_user_id: str,
) -> str:
    """Return a revision only when the newest OA record still needs review.

    A record written by the principal normally means the approval has been
    dealt with. Ignore provider-generated copy events before checking who
    acted. A comment does not settle the task: the agent posts one as the principal
    whenever it reviews without deciding, and the approval stays `RUNNING`
    and still waiting on them.  Treating that comment as "dealt with" made
    the approval permanently invisible to this scan.
    """
    latest_operation = max(
        (
            record
            for record in _oa_operation_records(records_payload)
            if _oa_task_field(record, ("operationType", "operation_type", "type"))
            != "PROCESS_CC"
        ),
        key=lambda record: (
            _oa_task_field(record, ("operationTime", "operation_time", "date", "time")),
            _oa_task_field(record, ("operationType", "operation_type", "type")),
            _oa_task_field(record, ("userId", "userid", "user_id")),
        ),
        default={},
    )
    if (
        current_user_id
        and _oa_task_field(latest_operation, ("userId", "userid", "user_id"))
        == current_user_id
        and _oa_task_field(latest_operation, ("operationType", "operation_type", "type"))
        not in OA_COMMENT_OPERATION_TYPES
    ):
        return ""
    return _oa_approval_revision(
        task_id,
        records_payload,
        exclude_user_id=current_user_id,
    )


def _oa_operation_records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        records: list[dict[str, Any]] = []
        nested = value.get("operationRecords")
        if not isinstance(nested, list):
            nested = value.get("operation_records")
        if isinstance(nested, list):
            records.extend(item for item in nested if isinstance(item, dict))
        for key in ("result", "data", "process_instance"):
            records.extend(_oa_operation_records(value.get(key)))
        return records
    if isinstance(value, list):
        return [
            record
            for item in value
            for record in _oa_operation_records(item)
        ]
    return []


def _oa_task_records(value: Any) -> list[dict[str, Any]]:
    if isinstance(value, dict):
        records: list[dict[str, Any]] = []
        for key in ("tasks", "taskList", "taskIdList"):
            nested = value.get(key)
            if isinstance(nested, list):
                records.extend(item for item in nested if isinstance(item, dict))
        for key in ("result", "data", "process_instance"):
            records.extend(_oa_task_records(value.get(key)))
        return records
    if isinstance(value, list):
        records: list[dict[str, Any]] = []
        for item in value:
            if isinstance(item, dict):
                if any(
                    key in item
                    for key in ("taskId", "taskid", "task_id", "id")
                ):
                    records.append(item)
                records.extend(_oa_task_records(item))
        return records
    return []


def _oa_task_field(task: dict[str, Any], names: tuple[str, ...]) -> str:
    for name in names:
        value = task.get(name)
        if value is not None:
            return str(value).strip()
    return ""


def _minutes_item_time(item: dict) -> str:
    return str(
        item.get("createdAt")
        or item.get("startTimeISO")
        or item.get("startTime")
        or ""
    ).strip()


def _parse_minutes_item_time(value: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _oldest_minutes_item_time(items: list[dict]) -> str:
    dated_items = [
        (_parse_minutes_item_time(_minutes_item_time(item)), _minutes_item_time(item))
        for item in items
    ]
    dated_items = [item for item in dated_items if item[0] is not None]
    if not dated_items:
        return ""
    return min(dated_items, key=lambda item: item[0])[1]


def _list_incremental_ai_minutes(
    list_minutes_page,
    *,
    oldest_seen_at: str,
    has_prior_cursor: bool,
) -> tuple[list[dict], str, str]:
    """Read from newest until the durable time boundary, without full rescans."""
    items: list[dict] = []
    cursor = ""
    seen_tokens: set[str] = set()
    boundary = _parse_minutes_item_time(oldest_seen_at)
    completed_pages = 0
    for _ in range(100):
        try:
            page = list_minutes_page(limit=50, cursor=cursor)
        except Exception as exc:
            if not completed_pages:
                raise
            return (
                items,
                oldest_seen_at or _oldest_minutes_item_time(items),
                str(exc),
            )
        completed_pages += 1
        page_items = [item for item in (page.get("items") or []) if isinstance(item, dict)]
        if boundary is None:
            items.extend(page_items)
            page_oldest = _oldest_minutes_item_time(page_items)
            # Existing ID-only cursors and dated first scans establish a durable
            # boundary from one newest page instead of walking stale history.
            if has_prior_cursor or page_oldest:
                return items, page_oldest, ""
        else:
            newer_items = [
                item
                for item in page_items
                if (
                    (item_time := _parse_minutes_item_time(_minutes_item_time(item)))
                    is not None
                    and item_time > boundary
                )
            ]
            items.extend(newer_items)
            if len(newer_items) != len(page_items):
                return items, oldest_seen_at, ""
        cursor = str(page.get("next_token") or "")
        has_more = bool(page.get("has_more"))
        if not has_more or not cursor or cursor in seen_tokens:
            break
        seen_tokens.add(cursor)
    return items, oldest_seen_at or _oldest_minutes_item_time(items), ""
