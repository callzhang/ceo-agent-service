"""Attention row DTOs and root-cause grouping."""

import re
import sqlite3
from datetime import UTC, datetime
from typing import Any, Iterable

from pydantic import BaseModel, ConfigDict, Field

from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
from app.agent_runtime_router import route_unavailable_code
from app.dispatcher.adapters import ReplyQueueAdapter, ScheduledExecutionQueueAdapter
from app.service_supervisor import SERVICE_WORKER_COMPONENT
from app.state_definitions import state_projection
from app.store import NATIVE_AGENT_RUN_SQL, NATIVE_MEETING_RUN_SQL, NATIVE_REPLY_TASK_CURRENT_SQL
from app.web_api.common import ApiListMeta, normalize_display_value


class AttentionRecord(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: str
    category: str
    status: str
    context: str
    root_cause: str = ""
    error_code: str = ""
    summary: str
    updated_at: str
    error: str = ""
    detail_label: str = ""
    detail: str = ""
    detail_url: str = ""
    reminder_id: str = ""


class AffectedReplyTask(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: int
    title: str
    detail_url: str


class AttentionGroup(BaseModel):
    model_config = ConfigDict(extra="forbid")

    category: str
    root_cause: str
    error_code: str = ""
    context: str
    severity: str
    count: int
    summary: str
    error: str = ""
    detail_label: str = ""
    detail: str = ""
    updated_at: str
    records: list[AttentionRecord] = Field(default_factory=list)
    affected_tasks: list[AffectedReplyTask] = Field(default_factory=list)


class AttentionListEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid")

    items: list[AttentionGroup] = Field(default_factory=list)
    meta: ApiListMeta


_ATTENTION_TAG_RE = re.compile(r"<[^>]+>")
_ATTENTION_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_ATTENTION_TIME_RE = re.compile(r"<time\b[^>]*>(.*?)</time>", re.DOTALL | re.IGNORECASE)
_ATTENTION_MARKDOWN_LINK_RE = re.compile(r"!?\[([^]]*)\]\([^)]*\)")
_ATTENTION_MARKDOWN_EMPHASIS_RE = re.compile(r"[*_]{1,3}([^*_\n]+)[*_]{1,3}")
_ATTENTION_CODE_RE = re.compile(r"`([^`\n]+)`")
_ATTENTION_TECHNICAL_TAIL_RE = re.compile(
    r"(?:;|\n|\s+)\b(?:command|cmd|path|stderr|traceback|stack)\s*[:=].*$",
    re.IGNORECASE,
)
_ATTENTION_WHITESPACE_RE = re.compile(r"\s+")
_ATTENTION_SUMMARY_LIMIT = 240


def _humanized_summary(value: Any) -> str:
    """Keep Attention's primary line readable without discarding evidence."""
    text = normalize_display_value(value)
    text = {
        "invalid_needs_human_projection": "人工决策结果结构不完整，未进入人工决策队列",
        "external_action_authorization_required": "外部动作授权缺失（仅技术失败，不是待你决策）",
        "needs_human": "需要人工规则反馈，但当前结果未通过结构校验",
    }.get(text, text)
    text = _ATTENTION_COMMENT_RE.sub("", text)
    text = _ATTENTION_TIME_RE.sub(lambda match: match.group(1), text)
    text = _ATTENTION_MARKDOWN_LINK_RE.sub(lambda match: match.group(1), text)
    text = _ATTENTION_MARKDOWN_EMPHASIS_RE.sub(lambda match: match.group(1), text)
    text = _ATTENTION_CODE_RE.sub(lambda match: match.group(1), text)
    text = _ATTENTION_TAG_RE.sub("", text)
    text = re.sub(r"^\s*>\s*", "", text)
    text = _ATTENTION_TECHNICAL_TAIL_RE.sub("", text)
    text = _ATTENTION_WHITESPACE_RE.sub(" ", text).strip().rstrip(" ;")
    if len(text) <= _ATTENTION_SUMMARY_LIMIT:
        return text
    return text[: _ATTENTION_SUMMARY_LIMIT - 1].rstrip() + "…"


def _record(row: dict[str, Any]) -> AttentionRecord:
    error = normalize_display_value(row.get("error"))
    status = normalize_display_value(row.get("status"))
    default_detail_label, default_detail = _detail(status, error)
    if row.get("category") == "OA approval" and status == "pending" and not error:
        default_detail_label = "待审批"
        default_detail = normalize_display_value(row.get("root_cause")) or "钉钉仍待审批。"
    detail_label = normalize_display_value(row.get("detail_label")) or default_detail_label
    detail = normalize_display_value(row.get("detail")) or default_detail
    context = normalize_display_value(row.get("context"))
    root_cause = _humanized_summary(row.get("root_cause"))
    error_code = normalize_display_value(row.get("error_code"))
    if not root_cause:
        root_cause = _humanized_summary(error) or error_code or detail or context or "unknown"
    return AttentionRecord(
        id=normalize_display_value(row.get("id")),
        category=normalize_display_value(row.get("category")),
        status=status,
        context=context,
        root_cause=root_cause,
        error_code=error_code,
        summary=_humanized_summary(row.get("summary")),
        updated_at=normalize_display_value(row.get("updated_at")),
        error=error,
        detail_label=detail_label,
        detail=detail,
        detail_url=normalize_display_value(row.get("detail_url")),
        reminder_id=str(row.get("reminder_id") or ""),
    )


def _detail(status: str, error: str) -> tuple[str, str]:
    if error:
        return "错误", error
    normalized = status.strip().lower()
    if normalized == "pending":
        return "状态", "已入队，等待执行。"
    if normalized == "processing":
        return "状态", "正在执行。"
    if normalized == "failed":
        return "错误", "任务失败，但未记录具体错误；请检查执行历史和服务日志。"
    return "状态", f"当前状态：{status or '未提供'}。"


DISPATCHER_COMPONENT = "agent-cron-dispatcher"


_DISPATCH_COMPONENT_CAUSES = {
    SERVICE_WORKER_COMPONENT: "任务工作进程不可用",
    DISPATCHER_COMPONENT: "任务派发组件不可用",
}


def dispatcher_failure_attention_row(store) -> dict[str, Any] | None:
    """Project the confirmed worker or dispatcher outage and the Reply Tasks it blocks."""
    components = {item["component"]: item for item in store.list_service_health_components()}
    component = next(
        (components[name] for name in _DISPATCH_COMPONENT_CAUSES
         if name in components and components[name]["state"] == "degraded"
         and components[name]["status"] == "failed" and components[name]["latest_error_at"]),
        None,
    )
    if component is None:
        return None
    name = component["component"]
    now = datetime.now(UTC)
    affected = [
        {"id": task_id, "title": title or f"Task #{task_id}", "detail_url": f"/history/tasks/{task_id}"}
        for queue in (ReplyQueueAdapter(store), ScheduledExecutionQueueAdapter(store))
        for task_id, title in queue.unclaimed_due_tasks(now)
    ]
    return {
        "category": "组件故障",
        "id": f"{name}:{component['latest_error_at']}",
        "status": "failed",
        "context": name,
        "root_cause": _DISPATCH_COMPONENT_CAUSES[name],
        "summary": f"{len(affected)} 个已到期的回复任务等待派发。",
        "error": component["latest_error"] or component["detail"],
        "updated_at": component["latest_error_at"],
        "detail_url": "/status",
        "affected_tasks": affected,
    }


def runtime_route_outage_attention_row(
    store, route_names: tuple[str, ...], *, now: datetime | None = None,
) -> dict[str, Any] | None:
    """Summarize one outage proved by the same active pauses used by routing."""
    if not route_names:
        return None
    current_time = (now or datetime.now(UTC)).isoformat()
    parameters = ", ".join("?" for _ in route_names)
    with store._connect() as db:
        rows = db.execute(
            f"select route_name, failure_code, opened_at from ({state_projection('runtime_route_pauses')}) "
            f"where route_name in ({parameters}) and julianday(retry_at)>julianday(?)",
            (*route_names, current_time),
        ).fetchall()
        if {row["route_name"] for row in rows} != set(route_names):
            return None
        affected = [
            {"id": int(row["id"]), "title": str(row["conversation_title"] or f"Task #{row['id']}"),
             "detail_url": f"/history/tasks/{row['id']}"}
            for row in db.execute(
                f"select id,conversation_title from ({NATIVE_REPLY_TASK_CURRENT_SQL}) "
                "where status='pending' and error in ('runtime_provider_unreachable','runtime_provider_auth_failed') "
                "order by id",
            )
        ]
    opened_at = max(str(row["opened_at"]) for row in rows)
    code = route_unavailable_code(tuple((row["route_name"], f"paused:{row['failure_code']}") for row in rows))
    signed_out = code == "runtime_provider_auth_failed"
    return {
        "category": "组件故障",
        "id": f"runtime-routes:{opened_at}",
        "status": "failed",
        "context": "模型线路",
        "root_cause": "所有模型线路均已暂停",
        "error_code": code,
        "summary": f"{len(affected)} 个回复任务正在等待模型线路恢复。",
        "detail_label": "恢复方式",
        "detail": "请恢复至少一条可用模型线路的登录。" if signed_out else "模型线路恢复后，等待任务按现有队列继续。",
        "updated_at": opened_at,
        "detail_url": "/status",
        "affected_tasks": affected,
    }


def _keep_after_automatic_reevaluation(row: dict[str, Any]) -> bool:
    """Keep only current decisions or unresolved business blockers.

    Historical provider read failures and completed projections are retained in
    History, but they do not belong in the live Attention queue after the
    retryable source handling has been deployed.
    """
    category = normalize_display_value(row.get("category"))
    root = normalize_display_value(row.get("root_cause"))
    # Runtime failures and meeting/mail/scheduled work belong to the Agent
    # recovery queue. They are not principal decisions unless the source
    # explicitly projects a current "待本人处理" or OA approval state.
    if category in {"Meeting", "Reply task", "Email classification", "Work item", "Service error", "Scheduled task"}:
        return False
    error = normalize_display_value(row.get("error"))
    combined = f"{root} {error}"
    if category == "OA approval" and "All approved actions verified" in combined:
        return False
    if category == "Meeting" and (
        "未耗尽待办分页" in combined
        or "pagination_limit_reached" in combined
        or "transcript_unavailable" in combined
        or "no_summary_and_no_transcript_yet" in combined
    ):
        return False
    if category == "Scheduled task" and (
        "no_summary_and_no_transcript_yet" in combined
        or "transcript_unavailable" in combined
        or "pagination_limit_reached" in combined
        or "未耗尽待办分页" in combined
    ):
        return False
    return True


def group_attention_rows(rows: Iterable[dict[str, Any]]) -> list[AttentionGroup]:
    grouped: dict[tuple[str, str, str], list[AttentionRecord]] = {}
    affected_by_group: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for row in rows:
        if not _keep_after_automatic_reevaluation(row):
            continue
        record = _record(row)
        cause_key = record.root_cause or record.error_code or "unknown"
        key = (record.category, cause_key, record.context)
        grouped.setdefault(key, []).append(record)
        if row.get("affected_tasks"):
            affected_by_group[key] = row["affected_tasks"]
    result = []
    for (category, root_cause, context), records in grouped.items():
        latest = max(records, key=lambda item: item.updated_at)
        severity = "error" if any(item.status == "failed" for item in records) else "warning"
        result.append(
            AttentionGroup(
                category=category,
                root_cause=root_cause,
                error_code=next(
                    (record.error_code for record in records if record.error_code),
                    "",
                ),
                context=context,
                severity=severity,
                count=len(records),
                summary=latest.summary,
                error=latest.error,
                detail_label=latest.detail_label,
                detail=latest.detail,
                updated_at=latest.updated_at,
                records=records,
                affected_tasks=affected_by_group.get((category, root_cause, context), []),
            )
        )
    return sorted(result, key=lambda group: (group.updated_at, group.category), reverse=True)


def attention_record_detail_url(
    db: sqlite3.Connection, category: str, record_id: str
) -> str:
    """Resolve persisted source identities without treating a Task ID as an Attempt."""
    if category == "Reply task":
        return f"/history/tasks/{record_id}"
    if category == "OA approval":
        attempt = db.execute(
            f"select a.id from ({REPLY_ATTEMPT_COMMON_SQL}) a "
            f"join ({NATIVE_AGENT_RUN_SQL}) g on g.id=a.agent_run_id "
            f"join ({NATIVE_REPLY_TASK_CURRENT_SQL}) t on t.id=g.reply_task_id "
            "and t.execution_generation=g.execution_generation "
            "where t.id=? order by a.id desc limit 1",
            (int(record_id),),
        ).fetchone()
        return f"/attempts/{attempt[0]}" if attempt else ""
    if category == "Meeting":
        run = db.execute(
            f"select id from ({NATIVE_MEETING_RUN_SQL}) "
            "where job_id=? order by id desc limit 1",
            (int(record_id),),
        ).fetchone()
        return f"/meeting-attempts/{run[0]}" if run else ""
    return ""
