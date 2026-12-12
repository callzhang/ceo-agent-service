"""Registration for the React console's domain APIs.

The adapters in this module intentionally return resource-shaped JSON.  The
legacy HTML handlers remain available for the external bridge and for the
old form routes during the migration, but React never consumes their HTML.
"""

from collections.abc import Callable
from datetime import datetime, timezone
from html import unescape
import json
import re
import subprocess
from typing import Any
from urllib.parse import quote, urlencode
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.web_api.attention import AttentionListEnvelope, group_attention_rows
from app.web_api.attempts import build_attempt_detail, build_attempt_trigger
from app.web_api.common import ApiListMeta, ApiMeta, json_safe, normalize_display_value, snapshot_at
from app.web_api.tasks import (
    ConsoleBusinessAttentionDetailEnvelope,
    ConsoleBusinessAttentionListEnvelope,
    ConsoleBusinessProjectDetailEnvelope,
    ConsoleBusinessProjectEvidenceListEnvelope,
    ConsoleBusinessProjectListEnvelope,
    ConsoleBusinessTaskSignalDetailEnvelope,
    ConsoleBusinessTaskDetailEnvelope,
    ConsoleBusinessTaskListEnvelope,
    ConsoleTaskDetail,
    ConsoleTaskDetailEnvelope,
    ConsoleSentTodo,
    ConsoleSentTodoListEnvelope,
    business_attention_detail,
    business_attention_list_response,
    business_signal_view,
    business_project_detail,
    business_project_evidence_response,
    business_project_list_response,
    business_task_detail,
    business_task_list_response,
    business_task_sent_todo_payload,
    sent_todo_payload,
    task_detail,
)
from app.web_api.settings import info_payload
from app.web_api.status import StatusEnvelope, StatusMeta, WorkerStatus
from app.web_api.skill_installation import register_skill_installation_routes
from app.skill_discovery import SkillDiscoveryService
from app.skill_installation import SkillInstallationService
from app.web_api.email import register_email_routes
from app.web_api.history_tasks import annotate_task_identity, register_history_task_routes
from app.web_api.recovery import register_meeting_recovery_routes, register_reply_attempt_recovery_routes
from app.web_api.scheduled_tasks import register_scheduled_task_routes
from app.agent_cron.options import ScheduledTaskOptionService
from app import history_types
from app.skill_features import FeatureRegistry
from app.skill_files import (
    SkillFileService,
    SkillFileValidationError,
)
from app.managed_skills import (
    ManagedSkillValidationError,
    import_repository_managed_skills,
    export_managed_skill_revision,
    validate_managed_skill_name,
    repository_installed_skill_names,
)
from app.feedback_processing import (
    FeedbackIterationDecision,
    FeedbackIterationAssociationMismatchError,
    FeedbackIterationDisabledError,
    FeedbackProcessingBatchError,
    FeedbackProcessingClaimError,
    FeedbackProcessingReopenError,
    ResolutionEvidence,
    build_feedback_start_message,
    detail_references,
    persisted_feedback_summary,
    project_feedback_status,
)
from app.dws_client import DwsError
from app.meeting_alignment import queue_recent_meeting_alignment_replay


def _validate_workbench_public_reference(value: str, *, field: str) -> str:
    if (not value.isascii() or not value.isdecimal()
            or int(value) <= 0 or str(int(value)) != value):
        raise HTTPException(status_code=422, detail=f"{field} must be a canonical Workbench ID")
    return value


def _legacy_settings_error_message(body_text: str) -> str:
    """Extract the legacy form validation text before returning a JSON error."""
    match = re.search(r'<p class="attempt-warning">(.*?)</p>', body_text, flags=re.DOTALL)
    if not match:
        return "保存失败，请检查字段"
    return unescape(re.sub(r"<[^>]+>", "", match.group(1))).strip() or "保存失败，请检查字段"


class ReminderCloseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    note: str = Field(default="", max_length=500)


class ReminderUndoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: str = Field(pattern=r"^[a-f0-9]{32}$")


class ReminderCheckRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    minutes_url: str = Field(default="", max_length=512)


def register_console_routes(
    app: FastAPI,
    store_factory: Callable[[], Any],
    *,
    status_payload_factory: Callable[[], Any],
    connector_status_factory: Callable[[], Any] | None = None,
    feedback_backlog_factory: Callable[[], Any],
    attention_rows_factory: Callable[[], Any],
    history_chart_factory: Callable[[int], Any] | None = None,
    email_store_factory: Callable[[], Any] | None = None,
    email_learning_factory: Callable[[], Any] | None = None,
    email_source_reader_factory: Callable[[], Any] | None = None,
    feature_registry_factory: Callable[[], FeatureRegistry] | None = None,
    skill_file_service_factory: Callable[[], SkillFileService] | None = None,
    skill_discovery_factory: Callable[[], Any] | None = None,
    skill_installation_factory: Callable[[], Any] | None = None,
    dws_factory: Callable[[], Any] | None = None,
    scheduled_task_option_service_factory: Callable[
        [], ScheduledTaskOptionService
    ] | None = None,
    scheduled_task_wake_callback: Callable[[], None] | None = None,
    scheduled_task_now: Callable[[], Any] | None = None,
) -> None:
    from app.web_api.native_trajectory import register_native_trajectory_routes
    register_native_trajectory_routes(app, store_factory)
    feature_registry_factory = feature_registry_factory or FeatureRegistry
    skill_file_service_factory = skill_file_service_factory or SkillFileService

    def source_reader(store):
        return store.business_source_reader(provider_reader=dws_factory() if dws_factory else None)

    def list_meta(*, page: int, page_size: int, total: int, snapshot: str):
        return ApiListMeta(
            snapshot_at=snapshot, page=page, page_size=page_size, total=total,
            next_cursor=str(page + 1) if page * page_size < total else "",
            has_more=page * page_size < total,
        )

    def list_envelope(items: list[Any], *, page: int, page_size: int, total: int):
        return {"items": [json_safe(item) for item in items], "meta": list_meta(
            page=page, page_size=page_size, total=total, snapshot=snapshot_at()
        ).model_dump(mode="json")}

    def item_envelope(item: Any):
        return {"item": json_safe(item), "meta": {"snapshot_at": snapshot_at()}}

    def history_log_detail_url(log: Any) -> str:
        source_table = str(getattr(log, "source_table", "") or "")
        source_id = int(getattr(log, "source_id", 0) or 0)
        project_id = int(getattr(log, "project_id", 0) or 0)
        todo_id = int(getattr(log, "todo_id", 0) or 0)
        follow_up_id = int(getattr(log, "follow_up_id", 0) or 0)
        if source_table == "meeting_alignment_runs":
            return f"/meeting-attempts/{source_id}"
        if source_table == "follow_up_drafts":
            return f"/tasks/legacy-project/{project_id}#follow-up-{follow_up_id or source_id}"
        if source_table in {
            "work_updates",
            "todo_evidence_candidates",
            "work_todo_dingtalk_links",
        }:
            if project_id and todo_id:
                return f"/tasks/legacy-project/{project_id}#todo-{todo_id}"
            if project_id:
                return f"/tasks/legacy-project/{project_id}"
        if source_table == "reply_attempts":
            return f"/attempts/{source_id}"
        if source_table == "scheduled_task_runs":
            # There is no page per trigger; the task's page lists its runs.
            conversation_id = str(getattr(log, "conversation_id", "") or "")
            task_id = conversation_id.removeprefix("scheduled-task:")
            return f"/scheduled-tasks?id={task_id}" if task_id.isdigit() else "/scheduled-tasks"
        if str(getattr(log, "history_type", "") or "") == history_types.EMAIL_ACTION:
            classification_id = str(getattr(log, "conversation_id", "") or "")
            if classification_id.isdigit():
                return f"/email?tab=all&selected={classification_id}"
            return "/email?tab=all"
        return ""

    def first_line(text: str) -> str:
        return next((line.strip() for line in str(text).splitlines() if line.strip()), "")

    def readable_history_title(title: str, trigger_text: str) -> str:
        """Name the thing, not the channel it arrived on.

        Derek, 2026-09-25: an approval waiting on him showed as 审批待办 or
        工作通知:公司名, with the scanner's prompt as the body, so he could not
        tell which approval it was without opening it. The scanner's first
        line already names it.
        """
        line = first_line(trigger_text)
        for marker in ("待处理审批：", "待处理审批:"):
            if marker in line:
                name = line.split(marker, 1)[1].strip()
                if name:
                    return name
        reminded = re.match(r"^\[Ding\]\s*(.+?)提醒您审批[他她]?的?(.+)$", line)
        if reminded:
            return f"{reminded.group(2).strip()}（{reminded.group(1).strip()}催办）"
        mentioned = re.match(r"^(.+?)在(.+?)里提到了你", line)
        if mentioned:
            return f"{mentioned.group(2).strip()}（{mentioned.group(1).strip()}提到你）"
        return title

    def history_log_item(log: Any) -> dict[str, Any]:
        source_table = str(getattr(log, "source_table", "") or "")
        history_type = str(getattr(log, "history_type", "") or "")
        if source_table == "meeting_alignment_runs":
            kind = "meeting"
        elif source_table in {"work_updates", "todo_evidence_candidates", "follow_up_drafts", "work_todo_dingtalk_links"}:
            kind = "task"
        elif source_table == "scheduled_task_runs":
            kind = "scheduled_run"
        elif history_type == history_types.EMAIL_ACTION:
            kind = "email_action"
        else:
            kind = "reply"
        title = normalize_display_value(getattr(log, "context", "") or getattr(log, "summary", "") or getattr(log, "category", ""))
        summary = normalize_display_value(getattr(log, "summary", ""))
        detail = normalize_display_value(getattr(log, "detail", ""))
        if source_table == "meeting_alignment_runs":
            input_text = normalize_display_value(getattr(log, "context", ""))
            output_text = summary
        elif source_table == "follow_up_drafts":
            input_text = summary
            output_text = detail
        elif source_table == "todo_evidence_candidates":
            input_text = summary
            output_text = detail or summary
        elif source_table == "work_updates":
            input_text = summary
            output_text = detail
        elif source_table == "work_todo_dingtalk_links":
            input_text = summary
            output_text = detail
        elif source_table == "scheduled_task_runs":
            # No question and answer here: one result line (the command's
            # summary or error).
            input_text = ""
            output_text = ""
        elif history_type == history_types.EMAIL_ACTION:
            # Direct email effects use Action identity and receipt projections;
            # this label is presentation metadata, not a source DTO selector.
            input_text = ""
            output_text = ""
            if detail:
                summary = f"{summary}：{detail}"
        else:
            input_text = summary
            output_text = detail or summary
        status_text = normalize_display_value(getattr(log, "status", ""))
        title = readable_history_title(title, input_text)
        display_summary = summary or output_text or input_text
        if status_text.strip().lower() == "needs_human" and output_text:
            # What he has to decide, not the trigger that started it.
            display_summary = first_line(output_text)
        return {
            "id": str(getattr(log, "source_id", 0) or 0),
            "occurred_at": getattr(log, "occurred_at", ""),
            "title": title,
            "type": history_type or kind,
            "status": status_text,
            "summary": display_summary,
            "actor": normalize_display_value(getattr(log, "source_actor", "")),
            "detail_url": history_log_detail_url(log),
            "kind": kind,
            "input": input_text,
            "output": output_text,
            "action": normalize_display_value(getattr(log, "action", "")),
        }

    def queue_history_item(
        task: Any, *, scheduled_task_ids: dict[int, int] | None = None
    ) -> dict[str, Any]:
        """Render a live queue item without presenting it as an execution run."""
        status = str(getattr(task, "status", "") or "").strip().lower()
        progress = (
            "正在由执行器处理。"
            if status == "processing"
            else "已入队，等待执行器领取。"
        )
        error = normalize_display_value(getattr(task, "error", ""))
        if error:
            progress = f"{progress} {error}"
        task_id = int(getattr(task, "id", 0) or 0)
        # A scheduled task's own reply task has no Attempt yet while it is
        # still running, so it goes to that scheduled task's run history
        # instead of the generic Status page (Derek, 2026-09-27).
        scheduled_task_id = (scheduled_task_ids or {}).get(task_id)
        detail_url = (
            f"/scheduled-tasks?id={scheduled_task_id}"
            if scheduled_task_id is not None
            else "/workers"
        )
        return {
            "id": f"task-{task_id}",
            "occurred_at": str(getattr(task, "updated_at", "") or ""),
            "title": normalize_display_value(getattr(task, "conversation_title", "")),
            "type": "queue",
            "status": status,
            "summary": progress,
            "actor": normalize_display_value(getattr(task, "trigger_sender", "")),
            "detail_url": detail_url,
            "kind": "queue",
            "input": normalize_display_value(getattr(task, "trigger_text", "")),
            "output": progress,
            "action": "reply_task",
        }

    def queue_history_matches(task: Any, *, query: str, statuses: tuple[str, ...] = ()) -> bool:
        task_status = str(getattr(task, "status", "") or "").strip().lower()
        if statuses and task_status not in statuses:
            return False
        query_text = query.strip().casefold()
        if not query_text:
            return True
        searchable = " ".join(
            str(getattr(task, field, "") or "")
            for field in (
                "conversation_id", "conversation_title", "trigger_message_id",
                "trigger_sender", "trigger_text", "status", "error",
            )
        ).casefold()
        return query_text in searchable

    def stored_json(value: str, fallback: Any):
        try:
            return json.loads(value or "")
        except (TypeError, json.JSONDecodeError):
            return fallback

    def command_result(*, item: Any = None, message: str = "已完成", ok: bool = True):
        return {"ok": ok, "item": json_safe(item), "message": message,
                "meta": {"updated_at": snapshot_at()}}

    if email_store_factory is not None:
        register_email_routes(
            app,
            email_store_factory,
            email_learning_factory=email_learning_factory,
            email_source_reader_factory=email_source_reader_factory,
        )

    if scheduled_task_option_service_factory is not None:
        register_scheduled_task_routes(
            app,
            store_factory,
            option_service_factory=scheduled_task_option_service_factory,
            wake_callback=scheduled_task_wake_callback,
            now=scheduled_task_now,
        )

    async def json_object(request: Request) -> dict[str, Any]:
        if "application/json" not in request.headers.get("content-type", ""):
            raise HTTPException(status_code=415, detail="JSON Content-Type required")
        try:
            payload = await request.json()
        except Exception as exc:
            raise HTTPException(status_code=400, detail="Invalid JSON body") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=400, detail="JSON object required")
        return payload

    @app.get("/api/console/tasks", response_model=ConsoleBusinessTaskListEnvelope)
    def console_tasks(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        q: str = "",
        stage: str = "",
        status: str = "",
        business_relevance: str = "",
    ):
        return business_task_list_response(
            store_factory(),
            page=page,
            page_size=page_size,
            query=q,
            stage=stage,
            status=status,
            business_relevance=business_relevance,
        )

    @app.get("/api/console/tasks/attention", response_model=ConsoleBusinessAttentionListEnvelope)
    def console_business_attention(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        q: str = "", category: str = "", status: str = "active",
    ):
        return business_attention_list_response(store_factory(), page=page, page_size=page_size, query=q, category=category, status=status)

    @app.get("/api/console/tasks/all", response_model=ConsoleBusinessTaskListEnvelope)
    def console_all_business_tasks(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        q: str = "", stage: str = "", status: str = "", business_relevance: str = "",
        owner: str = "", sort: str = "updated",
    ):
        try:
            return business_task_list_response(store_factory(), page=page, page_size=page_size, query=q, stage=stage, status=status, business_relevance=business_relevance, owner=owner, sort=sort)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc))

    @app.get("/api/console/tasks/projects", response_model=ConsoleBusinessProjectListEnvelope)
    def console_business_projects(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100), q: str = "",
        group_by_customer: bool = False,
        candidate_page: int = Query(default=1, ge=1),
        candidate_page_size: int = Query(default=20, ge=1, le=100),
    ):
        return business_project_list_response(
            store_factory(), page=page, page_size=page_size, query=q,
            candidate_page=candidate_page, candidate_page_size=candidate_page_size,
            group_by_customer=group_by_customer,
        )

    @app.get("/api/console/tasks/sent-todos", response_model=ConsoleSentTodoListEnvelope)
    def console_sent_todos(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=5000, ge=1, le=5000),
    ):
        store = store_factory()
        rows = [sent_todo_payload(record) for record in store.list_sent_todo_records(limit=5000)]
        offset = 0
        while links := store.list_business_task_dingtalk_links(limit=200, offset=offset):
            rows.extend(
                payload for link in links
                if (payload := business_task_sent_todo_payload(store, link)) is not None
            )
            offset += len(links)
        total = len(rows)
        start = (page - 1) * page_size
        return ConsoleSentTodoListEnvelope(
            items=[ConsoleSentTodo.model_validate(row) for row in rows[start : start + page_size]],
            meta=list_meta(page=page, page_size=page_size, total=total, snapshot=snapshot_at()),
        )

    @app.get("/api/console/tasks/attention/{attention_id}", response_model=ConsoleBusinessAttentionDetailEnvelope)
    def console_business_attention_detail(attention_id: int):
        store = store_factory()
        with store.read_snapshot():
            item = business_attention_detail(store, attention_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Attention item not found")
        return ConsoleBusinessAttentionDetailEnvelope(item=item, meta=ApiMeta(snapshot_at=snapshot_at()))

    @app.get("/api/console/tasks/items/{task_id}", response_model=ConsoleBusinessTaskDetailEnvelope)
    def console_business_task_detail(task_id: int):
        store = store_factory()
        with store.read_snapshot():
            item = business_task_detail(store, task_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Business task not found")
        return ConsoleBusinessTaskDetailEnvelope(item=item, meta=ApiMeta(snapshot_at=snapshot_at()))

    @app.post("/api/console/tasks/items/{task_id}/follow-ups/{follow_up_id}/send")
    async def console_business_task_follow_up_send(task_id: int, follow_up_id: int, request: Request):
        # Derek, 2026-09-25: 催办 is sent only when he clicks this button.
        payload = await json_object(request)
        if dws_factory is None:
            return JSONResponse({"ok": False, "code": "send_unavailable", "message": "当前服务未配置钉钉发送通道", "details": {}}, status_code=503)
        from app.config import feedback_spike_vercel_base_url
        from app.follow_up import FollowUpNotSendable, send_business_task_follow_up
        store = store_factory()
        follow_up = next(
            (row for row in store.list_business_task_follow_ups(business_task_id=task_id) if int(row["id"]) == follow_up_id),
            None,
        )
        if follow_up is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "这条催办不存在", "details": {}}, status_code=404)
        try:
            status, _result = send_business_task_follow_up(
                store, dws_factory(), follow_up_id=follow_up_id,
                expected_revision=int(payload.get("revision") or 0),
                now=datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S"),
                feedback_base_url=feedback_spike_vercel_base_url(),
            )
        except FollowUpNotSendable as exc:
            return JSONResponse({"ok": False, "code": "not_sendable", "message": str(exc), "details": {}}, status_code=409)
        if status != "sent":
            message = "发送失败，结果已记在这条催办上" if status == "failed" else "发送结果未知，请到钉钉确认后再决定是否重发"
            return JSONResponse({"ok": False, "code": f"send_{status}", "message": message, "details": {}}, status_code=409)
        return command_result(item={"status": status}, message="催办已发送")

    @app.post("/api/console/tasks/items/{task_id}/candidate-decision")
    async def console_business_task_candidate_decision(task_id: int, request: Request):
        # Derek, 2026-09-25: he can set a candidate Task aside, or take that back.
        from app.config import principal_display_name
        from app.task_console_actions import CandidateActionNotApplicable, decide_candidate
        payload = await json_object(request)
        try:
            status = decide_candidate(store_factory(), task_id, str(payload.get("action") or ""), operator_name=principal_display_name())
        except LookupError:
            return JSONResponse({"ok": False, "code": "not_found", "message": "这个任务不存在", "details": {}}, status_code=404)
        except CandidateActionNotApplicable as exc:
            return JSONResponse({"ok": False, "code": "not_applicable", "message": str(exc), "details": {}}, status_code=409)
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "invalid_action", "message": str(exc), "details": {}}, status_code=400)
        return command_result(item={"status": status.value}, message="已忽略这个候选任务" if status.value == "cancelled" else "已恢复这个候选任务")

    @app.post("/api/console/tasks/project-candidates/{candidate_id}/confirm")
    async def console_business_project_candidate_confirm(candidate_id: int, request: Request):
        from app.task_project_candidate_actions import (
            ProjectCandidateActionNotApplicable,
            confirm_project_candidate,
        )
        payload = await json_object(request)
        raw_project_id = payload.get("project_id")
        if raw_project_id in (None, ""):
            project_id = None
        else:
            try:
                project_id = int(raw_project_id)
            except (TypeError, ValueError):
                return JSONResponse(
                    {"ok": False, "code": "invalid_project", "message": "正式项目 ID 无效", "details": {}},
                    status_code=400,
                )
        try:
            confirmed_project_id = confirm_project_candidate(
                store_factory(), candidate_id, project_id=project_id
            )
        except LookupError:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "这个项目线索不存在", "details": {}},
                status_code=404,
            )
        except ProjectCandidateActionNotApplicable as exc:
            return JSONResponse(
                {"ok": False, "code": "not_applicable", "message": str(exc), "details": {}},
                status_code=409,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "code": "invalid_candidate", "message": str(exc), "details": {}},
                status_code=409,
            )
        return command_result(
            item={"candidate_id": candidate_id, "project_id": confirmed_project_id},
            message="项目线索已确认，正式项目和关联任务已更新",
        )

    @app.get("/api/console/tasks/projects/{project_id}", response_model=ConsoleBusinessProjectDetailEnvelope)
    def console_business_project_detail(project_id: int):
        store = store_factory()
        with store.read_snapshot():
            item = business_project_detail(store, project_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Business project not found")
        return ConsoleBusinessProjectDetailEnvelope(item=item, meta=ApiMeta(snapshot_at=snapshot_at()))

    @app.get(
        "/api/console/tasks/projects/{project_id}/evidence",
        response_model=ConsoleBusinessProjectEvidenceListEnvelope,
    )
    def console_business_project_evidence(
        project_id: int,
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
    ):
        store = store_factory()
        with store.read_snapshot():
            response = business_project_evidence_response(
                store,
                project_id,
                page=page,
                page_size=page_size,
            )
        if response is None:
            raise HTTPException(status_code=404, detail="Business project not found")
        return response

    @app.get(
        "/api/console/tasks/signals/{signal_id}",
        response_model=ConsoleBusinessTaskSignalDetailEnvelope,
    )
    def console_business_task_signal_detail(signal_id: int):
        store = store_factory()
        with store.read_snapshot():
            item = store.get_business_task_signal(signal_id)
        if item is None:
            raise HTTPException(status_code=404, detail="Business task signal not found")
        return ConsoleBusinessTaskSignalDetailEnvelope(
            item=business_signal_view(store, item, source_reader=source_reader(store)),
            meta=ApiMeta(snapshot_at=snapshot_at()),
        )

    @app.post("/api/console/tasks/projects/{project_id}/crm-customer-search")
    async def console_business_project_crm_customer_search(project_id: int, request: Request):
        from app.fxiaoke_customer_lookup import lookup_account_customers

        payload = await json_object(request)
        label = str(payload.get("customer_label") or "").strip()
        if not label:
            return JSONResponse(
                {"ok": False, "code": "customer_label_required", "message": "请输入 CRM 客户名称", "details": {}},
                status_code=400,
            )
        store = store_factory()
        if store.get_business_project(project_id) is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "正式项目不存在", "details": {}},
                status_code=404,
            )
        lookup = lookup_account_customers(label)
        status = "needs_confirmation" if lookup.status == "matched" else lookup.status
        candidates = [
            {
                "customer_id": item.customer_id,
                "name": item.name,
                "alias": item.alias,
                "registered_name": item.registered_name,
                "matched_fields": list(item.matched_fields),
            }
            for item in lookup.candidates
        ]
        with store.business_task_transaction() as db:
            store.update_business_project_crm_customer_lookup_in_transaction(
                project_id=project_id,
                label=label,
                evidence=None,
                lookup_status=status,
                candidates=candidates,
                _db=db,
            )
        detail = business_project_detail(store, project_id)
        assert detail is not None
        return command_result(
            item=detail.summary.model_dump(mode="json"),
            message="CRM 查询完成；客户关联仍需人工确认" if status == "needs_confirmation" else "CRM 查询完成",
        )

    @app.post("/api/console/tasks/projects/{project_id}/crm-customer")
    async def console_business_project_crm_customer_confirm(project_id: int, request: Request):
        payload = await json_object(request)
        customer_id = str(payload.get("customer_id") or "").strip()
        if not customer_id:
            return JSONResponse(
                {"ok": False, "code": "customer_id_required", "message": "请选择一个 CRM 客户", "details": {}},
                status_code=400,
            )
        store = store_factory()
        if store.get_business_project(project_id) is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "正式项目不存在", "details": {}},
                status_code=404,
            )
        if not store.confirm_business_project_crm_customer(project_id=project_id, customer_id=customer_id):
            return JSONResponse(
                {"ok": False, "code": "customer_not_in_search_results", "message": "只能确认本项目最近一次查询返回的客户", "details": {}},
                status_code=409,
            )
        return command_result(item={"project_id": project_id, "customer_id": customer_id}, message="项目客户关联已确认")

    @app.delete("/api/console/tasks/projects/{project_id}/crm-customer")
    def console_business_project_crm_customer_clear(project_id: int):
        store = store_factory()
        if not store.clear_business_project_crm_customer(project_id=project_id):
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "正式项目不存在", "details": {}},
                status_code=404,
            )
        return command_result(item={"project_id": project_id}, message="项目客户关联已解除")

    @app.get("/api/console/tasks/legacy-projects/{project_id}", response_model=ConsoleTaskDetailEnvelope)
    def console_legacy_project_detail(project_id: int):
        store = store_factory()
        with store.read_snapshot():
            item = task_detail(store, project_id)
        if item is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Task project not found", "details": {"project_id": project_id}},
                status_code=404,
            )
        return ConsoleTaskDetailEnvelope(
            item=ConsoleTaskDetail.model_validate(item),
            meta=ApiMeta(snapshot_at=snapshot_at()),
        )

    @app.get(
        "/api/console/status",
        response_model=StatusEnvelope,
    )
    def console_status():
        item = WorkerStatus.model_validate(json_safe(status_payload_factory()))
        return StatusEnvelope(item=item, meta=StatusMeta(snapshot_at=snapshot_at()))

    @app.get("/api/console/attention", response_model=AttentionListEnvelope)
    def console_attention():
        groups = group_attention_rows(attention_rows_factory())
        return AttentionListEnvelope(
            items=groups,
            meta=ApiListMeta(
                snapshot_at=snapshot_at(),
                total=sum(group.count for group in groups),
            ),
        )

    @app.get("/api/console/history")
    def console_history(
        page: int = Query(default=1, ge=1),
        page_size: int = Query(default=20, ge=1, le=100),
        q: str = "",
        status: str = "",
        object_type: str = "",
        chart_range: str = Query(default="24h"),
        # Failure polling is also used by the runtime health loop.  A chart
        # is useful for the interactive History page, but it adds a large
        # aggregate query to the failure endpoint and can hold a SQLite read
        # snapshot open on the production database.  Keep the UI default for
        # ordinary history while making the bare failed-status probe cheap.
        include_chart: bool | None = Query(default=None),
    ):
        store = store_factory()
        # Both filters take several comma-separated values (Derek 2026-09-25:
        # the History menus are checkbox lists).
        status_keys = tuple(dict.fromkeys(
            value.strip().lower() for value in status.split(",") if value.strip()
        ))
        statuses = tuple(dict.fromkeys(
            expanded
            for value in status_keys
            for expanded in (("done", "sent") if value == "done" else (value,))
        )) or None
        # A value that is no longer a History type (the retired `replay`, or
        # a typo) filters nothing, so an old link opens the whole list rather
        # than an empty page the filter menu cannot name.
        type_keys = tuple(dict.fromkeys(
            value.strip().lower()
            for value in object_type.split(",")
            if value.strip().lower() in history_types.HISTORY_TYPE_VALUES
        ))
        log_types = tuple(value for value in type_keys if value != history_types.QUEUE)
        selected_history_types = log_types or None
        visible_source_tables = history_types.HISTORY_SOURCE_TABLES
        queue_items: list[dict[str, Any]] = []
        if not type_keys or history_types.QUEUE in type_keys:
            queued_reply_tasks = [
                task
                for task in store.list_reply_tasks(statuses=("pending", "processing"))
                if queue_history_matches(task, query=q, statuses=status_keys)
            ]
            scheduled_task_ids = store.scheduled_task_ids_for_reply_tasks(
                tuple(
                    int(task.id)
                    for task in queued_reply_tasks
                    if str(task.channel) == "scheduled"
                )
            )
            queue_items = [
                queue_history_item(task, scheduled_task_ids=scheduled_task_ids)
                for task in queued_reply_tasks
            ]
        if type_keys == (history_types.QUEUE,):
            log_total, rows = 0, []
        else:
            log_total, rows = store.list_operation_logs_with_count(
                # Queue rows can only displace log rows from the requested page.
                # Fetch through that page before merging both ordered sources.
                limit=page * page_size,
                offset=0,
                query=q,
                statuses=statuses,
                history_types=selected_history_types,
                source_tables=visible_source_tables,
            )
        all_items = [*queue_items, *(history_log_item(row) for row in rows)]
        # Anything waiting on Derek sits at the top, newest first within that.
        # Sorted by time alone it slides down the page as ordinary work lands
        # above it, which is the opposite of what the status means: it is the
        # only status that needs him to read it, and the only one that never
        # resolves itself.
        all_items.sort(
            key=lambda item: (
                str(item.get("status") or "").strip().lower() == "needs_human",
                str(item.get("occurred_at") or ""),
            ),
            reverse=True,
        )
        total = log_total + len(queue_items)
        start = (page - 1) * page_size
        items = all_items[start:start + page_size]
        annotate_task_identity(store, items)
        response = list_envelope(items, page=page, page_size=page_size, total=total)
        render_chart = (
            include_chart
            if include_chart is not None
            else status_keys != ("failed",)
        )
        if render_chart and history_chart_factory is not None:
            chart_hours = {"24h": 24, "1w": 24 * 7, "1m": 24 * 30}.get(chart_range.strip().lower(), 24)
            response["chart"] = json_safe(history_chart_factory(chart_hours))
        return response

    @app.get("/api/console/history/chart")
    def console_history_chart(range: str = Query(default="24h")):
        if history_chart_factory is None:
            return {"chart": {}}
        chart_hours = {"24h": 24, "1w": 24 * 7, "1m": 24 * 30}.get(range.strip().lower(), 24)
        return {"chart": json_safe(history_chart_factory(chart_hours)), "meta": {"snapshot_at": snapshot_at()}}

    @app.get("/api/console/history/types")
    def console_history_types():
        """The History type filter, in order, with the label the page shows."""
        items = [
            {"value": item.value, "label": item.label}
            for item in history_types.HISTORY_TYPES
        ]
        return list_envelope(items, page=1, page_size=len(items), total=len(items))

    @app.get("/api/console/repairs/{source}/{source_id}")
    def console_repair_detail(source: str, source_id: int):
        from app.automatic_repair import repair_presentation
        return item_envelope(repair_presentation(store_factory(), source, source_id))

    @app.get("/api/console/history/errors/{error_id}")
    def console_error_detail(error_id: int):
        error = store_factory().get_error(error_id)
        if error is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Error record not found", "details": {}},
                status_code=404,
            )
        from app.web_api.native_trajectory import error_trajectory_links
        resolved = bool(error.resolved_at)
        return item_envelope({
            "id": error.id,
            "title": error.kind,
            "kind": error.kind,
            "status": "resolved" if resolved else "failed",
            "summary": error.detail,
            "error": error.detail,
            "created_at": error.created_at,
            "updated_at": error.resolved_at or error.created_at,
            "resolved_at": error.resolved_at,
            "resolution": error.resolution,
            "context": "service error",
            "runtime_attempts": error_trajectory_links(store_factory(), error),
            "repair": console_repair_detail("errors", error.id)["item"],
            "runtime": {
                "conversation_id": error.conversation_id or "",
                "message_id": error.message_id or "",
            },
        })

    register_history_task_routes(app, store_factory, dws_factory=dws_factory)
    register_reply_attempt_recovery_routes(app, store_factory, dws_factory=dws_factory)
    register_meeting_recovery_routes(app, store_factory, dws_factory=dws_factory)

    @app.get("/api/console/history/{attempt_id}")
    def console_history_detail(attempt_id: int):
        status, payload = build_attempt_detail(
            store_factory(),
            attempt_id,
            email_store_factory=email_store_factory,
        )
        if payload is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Attempt not found", "details": {}}, status_code=404)
        return JSONResponse(item_envelope(payload), status_code=status)

    @app.post("/api/console/attention/reminders/{attempt_id}/close")
    def close_operator_reminder(attempt_id: int, payload: ReminderCloseRequest):
        try:
            token = store_factory().change_operator_reminder(attempt_id, note=payload.note.strip())
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"token": token}

    @app.post("/api/console/attention/reminders/{attempt_id}/undo")
    def undo_operator_reminder(attempt_id: int, payload: ReminderUndoRequest):
        try:
            store_factory().change_operator_reminder(attempt_id, undo_token=payload.token)
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"token": payload.token}

    @app.post("/api/console/attention/reminders/{attempt_id}/check")
    def check_operator_reminder(attempt_id: int, payload: ReminderCheckRequest | None = None):
        from app.operator_reminder_sources import (
            ReminderAssessmentUnavailable, check_linked_operator_reminder, minutes_reference,
        )
        from app.task_scanners import reconcile_bound_oa_handoffs

        store = store_factory()
        row = next((row for row in store.list_current_operator_handoffs() if row["id"] == attempt_id), None)
        if row is None:
            raise HTTPException(409, "提醒已变化，请刷新查看结果。")
        if dws_factory is None:
            raise HTTPException(503, "原系统暂时无法核对。")
        dws = dws_factory()
        url = payload.minutes_url.strip() if payload else ""
        if row["oa_process_instance_id"]:
            if url:
                raise HTTPException(422, "已有原审批的提醒通过钉钉 OA 核对。")
            resolved, unreadable = reconcile_bound_oa_handoffs(
                store, dws, only_process=row["oa_process_instance_id"],
            )
            if unreadable:
                raise HTTPException(503, "暂时无法核对钉钉原审批。")
            return {"closed": attempt_id in resolved}
        key = minutes_reference(url) if url.startswith("https://") else ""
        if url and not key:
            raise HTTPException(422, "请输入钉钉听记的原始链接。")
        try:
            return {"closed": check_linked_operator_reminder(store, dws, row, minutes_id=key)}
        except (DwsError, ReminderAssessmentUnavailable) as exc:
            raise HTTPException(503, "原系统证据暂时无法核对，提醒仍保留。") from exc

    @app.get("/api/console/attention/reminders/{attempt_id}/evidence")
    def operator_reminder_evidence(attempt_id: int):
        from app.operator_reminders import reminder_events

        attempt = store_factory().get_reply_attempt(attempt_id)
        events = reminder_events(attempt.resolution) if attempt else []
        source = next((event for event in reversed(events) if event["method"] == "source"), None)
        if source is None:
            raise HTTPException(404, "这条提醒暂无已保存的原系统证据。")
        return {key: value for key, value in source.items() if key != "url"}

    @app.get("/api/console/history/{attempt_id}/trigger")
    def console_history_trigger(attempt_id: int):
        try:
            status, payload = build_attempt_trigger(
                store_factory(), attempt_id, dws_factory=dws_factory,
            )
        except DwsError:
            return JSONResponse({"ok": False, "code": "trigger_source_unavailable",
                                 "message": "原消息读取失败，请稍后刷新重试。", "details": {}}, status_code=503)
        if payload is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Attempt not found", "details": {}}, status_code=404)
        return JSONResponse(item_envelope(payload), status_code=status)

    @app.post("/api/console/history/{attempt_id}/feedback")
    async def console_history_feedback(attempt_id: int, request: Request):
        payload = await json_object(request)
        store = store_factory()
        feedback = str(payload.get("feedback") or payload.get("reviewer_feedback") or "")
        if not store.record_reply_feedback(
            attempt_id,
            feedback=feedback,
            corrected_reply_text=str(payload.get("corrected_reply") or ""),
        ):
            return JSONResponse({"ok": False, "code": "not_found", "message": "Attempt not found", "details": {}}, status_code=404)
        from app.audit_web import _record_feedback_event_for_attempt
        _record_feedback_event_for_attempt(store, attempt_id, feedback)
        return command_result(message="反馈已保存")

    @app.get("/api/console/reply-tasks/{task_id}")
    async def console_reply_task_state(task_id: int):
        task = store_factory().get_reply_task(task_id)
        if task is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Reply task not found", "details": {}},
                status_code=404,
            )
        return item_envelope({
            "id": task.id,
            "status": task.status,
            "error": task.error,
            "execution_generation": task.execution_generation,
        })

    @app.post("/api/console/reply-tasks/{task_id}/skip")
    async def console_skip_uncertain_reply_task(task_id: int, request: Request):
        payload = await json_object(request)
        generation = str(payload.get("execution_generation") or "")
        reason = str(payload.get("reason") or "")
        try:
            skipped = store_factory().skip_unresolved_reply_task(
                task_id,
                expected_execution_generation=generation,
                reason=reason,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "code": "invalid_skip", "message": str(exc), "details": {}},
                status_code=422,
            )
        if not skipped:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "reply_task_not_skippable",
                    "message": "Reply task is no longer failed in this execution generation",
                    "details": {},
                },
                status_code=409,
            )
        return command_result(message="已记录为 skipped；原失败原因保留")

    def _record_console_command(attempt_id: int, command: str, request: Request) -> None:
        """Keep who asked for an Attempt command: the console UI sends
        ``X-Console-Actor: console-ui``; a script or another agent calling the
        API shows up by its user agent and client address instead."""
        store_factory().record_console_attempt_command(
            attempt_id, command,
            actor=request.headers.get("x-console-actor", ""),
            client=request.client.host if request.client else "",
            user_agent=request.headers.get("user-agent", ""),
        )

    @app.post("/api/console/history/{attempt_id}/rerun")
    async def console_history_rerun(attempt_id: int, request: Request):
        from app.audit_web import handle_rerun_attempt_post
        status, _headers, body = handle_rerun_attempt_post(
            store_factory(),
            attempt_id,
            return_to="/history",
            skill_options_factory=scheduled_task_option_service_factory,
        )
        if status >= 400:
            return JSONResponse({"ok": False, "code": "rerun_failed", "message": "无法重跑该 Attempt", "details": {"technical": normalize_display_value(body)}}, status_code=status)
        _record_console_command(attempt_id, "rerun", request)
        return command_result(message="重跑已提交")

    @app.post("/api/console/history/{attempt_id}/retry")
    async def console_history_retry(attempt_id: int, request: Request):
        """Reconcile native reply evidence through a read-only recovery path."""
        from app.reply_action_reconciliation import reconcile_reply_attempt

        binding = await json_object(request) if await request.body() else {}
        reply_id = binding.get("principal_reply_message_id")
        if set(binding) == {"action_attempt_id", "execution_generation"}:
            if (type(binding["action_attempt_id"]) is not int or binding["action_attempt_id"] <= 0
                    or not isinstance(binding["execution_generation"], str) or not binding["execution_generation"].strip()):
                raise HTTPException(status_code=422, detail="exact action attempt and generation are required")
            arguments = binding
        else:
            if binding and (set(binding) != {"principal_reply_message_id"}
                            or not isinstance(reply_id, str) or not reply_id.strip()):
                raise HTTPException(status_code=422, detail="principal_reply_message_id is required")
            arguments = {"principal_reply_message_id": reply_id.strip()} if reply_id else {}
        try:
            result = reconcile_reply_attempt(store_factory(), attempt_id, **arguments)
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "code": "retry_not_applicable", "message": str(exc), "details": {}},
                status_code=409,
            )
        if result.get("outcome") not in {"done", "skipped", "reconciled"}:
            return JSONResponse(
                {"ok": False, "code": "retry_unresolved", "message": "当前失败无法由精确读回安全恢复", "details": result},
                status_code=409,
            )
        _record_console_command(attempt_id, "retry", request)
        return command_result(message="已通过原生证据恢复该任务", item=result)

    @app.post("/api/console/history/{attempt_id}/resend-wechat")
    @app.post("/api/console/history/{attempt_id}/open-wechat-message")
    def retired_wechat_attempt_action(attempt_id: int):
        raise HTTPException(status_code=410, detail="请在微信中本人发送。")

    @app.post("/api/console/history/{attempt_id}/recall")
    async def console_history_recall(attempt_id: int, request: Request):
        del request
        if dws_factory is None:
            return JSONResponse({"ok": False, "code": "recall_unavailable", "message": "当前服务未配置撤回通道", "details": {}}, status_code=503)
        from app.audit_web import handle_recall_post
        status, _headers, body = handle_recall_post(
            store_factory(), dws_factory(), attempt_id, return_to="/history"
        )
        if status >= 400:
            return JSONResponse({"ok": False, "code": "recall_failed", "message": "无法撤回该 Attempt", "details": {"technical": normalize_display_value(body)}}, status_code=status)
        return command_result(message="撤回已提交")

    @app.post("/api/console/history/{attempt_id}/human-decision")
    async def console_history_human_decision(attempt_id: int, request: Request):
        payload = await json_object(request)
        kind = payload.get("kind")
        allowed = (
            {"kind", "candidate_id", "review_id", "candidate_digest", "option_key"}
            if kind == "select" else
            {"kind", "candidate_id", "review_id", "candidate_digest", "instruction"}
            if kind == "supplement" else set()
        )
        if not allowed or not set(payload).issubset(allowed):
            return JSONResponse({"ok": False, "code": "decision_invalid", "message": "人工决策请求字段无效", "details": {}}, status_code=400)
        from app.audit_web import handle_needs_human_decision_post
        form = urlencode({key: str(value) for key, value in payload.items()}).encode("utf-8")
        status, _headers, body = handle_needs_human_decision_post(
            store_factory(), attempt_id, form, return_to="/history",
            skill_options_factory=scheduled_task_option_service_factory,
        )
        if status >= 400:
            return JSONResponse({"ok": False, "code": "decision_failed", "message": "无法提交人工决策", "details": {"technical": normalize_display_value(body)}}, status_code=status)
        return command_result(message="人工决策已提交")

    @app.get("/api/console/meeting-attempts/{run_id}")
    def console_meeting_detail(run_id: int):
        store = store_factory()
        run = store.get_meeting_alignment_run(run_id)
        if run is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Meeting attempt not found", "details": {}}, status_code=404)
        job = store.get_meeting_alignment_job(run.task_id) if run.task_id is not None else None
        task_unavailable = job is None
        title = job.title if job is not None else "Meeting Task unavailable"
        meeting_id = job.meeting_id if job is not None else "unavailable"
        task_status = job.status if job is not None else "unavailable"
        final_message = job.final_message if job is not None else ""
        decision = stored_json(run.decision_json, {})
        if not isinstance(decision, dict):
            decision = {}
        trigger_reasons = decision.get("trigger_reasons")
        trigger_text = ", ".join(str(item) for item in trigger_reasons) if isinstance(trigger_reasons, list) else ""
        target = decision.get("target")
        decision_target = ""
        if isinstance(target, dict):
            decision_target = str(target.get("title") or target.get("conversation_id") or "")
        participants = stored_json(job.participants_json, []) if job is not None else []
        if job is not None and not participants:
            source = stored_json(job.source_json, {})
            if isinstance(source, dict):
                evidence = source.get("calendar_evidence")
                if isinstance(evidence, dict):
                    participants = evidence.get("participants") or []
        participant_names = [
            str(item.get("name") or "").strip()
            for item in participants
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        participant_preview = ", ".join(participant_names)
        mentions = stored_json(job.mentions_json, []) if job is not None else []
        mention_values = []
        if isinstance(mentions, list):
            for mention in mentions:
                if isinstance(mention, dict):
                    value = mention.get("display_name") or mention.get("name") or mention.get("mention_name") or mention.get("user_id") or ""
                else:
                    value = mention
                if str(value).strip():
                    mention_values.append(str(value).strip())
        mention_text = ", ".join(mention_values)
        run_status = run.status
        if run_status == "no_action":
            run_status = "skipped"
        elif run_status in {"retry", "failed"}:
            run_status = "failed"
        elif run_status == "ready_to_send" and job is not None and job.status == "sent":
            run_status = "sent"
        elif (run_status == "ready_to_send" and job is not None and run.task_id is not None
              and store.has_later_meeting_alignment_run(run.task_id, run.id)):
            run_status = "ready_to_send"
        elif run_status == "ready_to_send" and job is not None and job.status in {"retry", "failed"}:
            run_status = "failed"
        fields = [
            {"label": "meeting id", "value": meeting_id},
            {"label": "Task", "value": "unavailable" if task_unavailable else str(job.id)},
            {"label": "source provenance job id", "value": str(run.job_id) if run.job_id is not None else "unavailable"},
            {"label": "action", "value": str(decision.get("action") or "")},
            {"label": "status", "value": run_status},
            {"label": "job status", "value": task_status},
            {"label": "target kind", "value": job.target_kind if job is not None else ""},
            {"label": "delivery target", "value": (job.target_title or job.target_id) if job is not None else ""},
            {"label": "decision target", "value": decision_target},
            {"label": "Mention resolution", "value": mention_text},
            {"label": "ended at", "value": job.ended_at if job is not None else ""},
            {"label": "participants", "value": participant_preview},
        ]
        if job is not None:
            from app.history_actions import meeting_delivery_summary

            fields.append({"label": "当前任务投递进度", "value": meeting_delivery_summary(job)})
        if run_status in {"ready_to_send", "sent", "failed"}:
            from app.meeting_alignment_models import MeetingAlignmentDecision
            from app.meeting_follow_up import meeting_todo_record

            try:
                follow_ups = MeetingAlignmentDecision.model_validate(decision)
            except ValueError:
                follow_ups = None
            if follow_ups is not None:
                fields.extend(
                    {"label": "钉钉日程", "value": f"{event.title} · {event.start_time} · {event.event_id}"}
                    for event in follow_ups.follow_up_calendar_references
                )
                if job is not None:
                    for todo in follow_ups.follow_up_todos:
                        receipt = meeting_todo_record(store, job.id, todo)
                        if receipt.get("status") == "verified":
                            detail = f"已核验 · {receipt['task_id']}"
                        else:
                            detail = "待核验" if receipt else "未投递"
                        fields.append({
                            "label": "钉钉待办",
                            "value": f"{todo.executor_name} · {todo.title} · {detail}",
                            "href": receipt.get("url", ""),
                        })
        principal_notification = None
        notification_reason = str(decision.get("principal_notification_reason") or "").strip()
        if notification_reason and (
            (decision.get("action") == "send" and run.status in {"ready_to_send", "sent"})
            or (decision.get("action") == "skip_no_content" and run.status == "no_action")
        ):
            action = str(decision.get("principal_notification_action") or "").strip()
            principal_notification = {"action": action or notification_reason, "reason": notification_reason if action else ""}
        conversation_id = ""
        if isinstance(target, dict):
            conversation_id = str(target.get("conversation_id") or "").strip()
        if not conversation_id and job is not None:
            conversation_id = str(job.target_id or "").strip()
        dingtalk_url = (
            f"/open-dingtalk-popup?conversation_id={quote(conversation_id, safe='')}"
            if conversation_id
            else ""
        )
        from app.web_api.native_trajectory import run_trajectory_links
        trajectories = run_trajectory_links(store, run.id)
        from app.audit_web import _audit_event_uses_for_attempt

        tool_uses = _audit_event_uses_for_attempt(run)
        return item_envelope({
            "id": run.id,
            "task_id": run.task_id,
            "source_job_id": run.job_id,
            "task_available": not task_unavailable,
            "title": title,
            "type": "meeting",
            "status": run_status,
            "conversation": {
                "label": "会议",
                "title": title,
                "subtitle": f"参会人：{participant_preview}" if participant_preview else "",
            },
            "metadata": fields,
            "principal_notification": principal_notification,
            # Keep the generic resource fields for API consumers while the
            # meeting-specific presentation uses the structured sections below.
            "input": {
                "meeting_id": meeting_id,
                "ended_at": job.ended_at if job is not None else "",
                "participants": participants,
            },
            "decision": decision,
            "output": final_message,
            "trigger": {
                "title": "Trigger",
                "text": "\n".join([
                    f"title: {title}",
                    f"meeting id: {meeting_id}",
                    f"task id: {run.task_id if run.task_id is not None else 'unavailable'}",
                    f"source provenance job id: {run.job_id if run.job_id is not None else 'unavailable'}",
                    f"ended at: {job.ended_at if job is not None else ''}",
                    f"participants: {participant_preview}",
                    *([f"trigger reasons: {trigger_text}"] if trigger_text else []),
                ]),
            },
            "audit_explanation": {"title": "Codex reason", "text": run.audit_summary},
            "generated_reply": {"title": "生成回复", "text": final_message or ("Meeting Task unavailable." if task_unavailable else "No generated reply recorded.")},
            "audit_summary": run.audit_summary,
            "tool_uses": tool_uses,
            "native_available": run.native_available,
            "native_reason": run.native_reason,
            "tool_events_available": run.tool_events_available,
            "tool_events_reason": run.tool_events_reason,
            "runtime": {
                "run_status": run.status,
                "job_status": task_status,
                "audit_summary": run.audit_summary,
                "audit_tool_events": stored_json(run.audit_tool_events_json, []),
                "error": run.error or (job.error if job is not None else ""),
                "created_at": run.created_at,
                "finished_at": run.finished_at,
                "updated_at": run.updated_at,
            },
            "actions": {
                "agent_url": trajectories[0]["url"] if trajectories else (f"/codex/{run.codex_session_id}" if run.codex_session_id else ""),
                "dingtalk_url": dingtalk_url,
            },
        })

    @app.post("/api/console/meeting-attempts/{run_id}/rerun")
    async def console_meeting_history_rerun(run_id: int, request: Request):
        del request
        store = store_factory()
        run = store.get_meeting_alignment_run(run_id)
        if run is None or run.task_id is None:
            return JSONResponse({
                "ok": False, "code": "not_found",
                "message": "Meeting attempt not found", "details": {},
            }, status_code=404)
        job = store.get_meeting_alignment_job(run.task_id)
        if job is None:
            return JSONResponse({
                "ok": False, "code": "not_found",
                "message": "Meeting task not found", "details": {},
            }, status_code=404)
        latest_runs = store.list_meeting_alignment_runs(job.id)
        if not latest_runs or latest_runs[0].id != run_id:
            return JSONResponse({
                "ok": False, "code": "attempt_not_latest",
                "message": "Meeting rerun is available only for the latest attempt",
                "details": {},
            }, status_code=409)
        if run.status not in {"failed", "retry"}:
            return JSONResponse({
                "ok": False, "code": "attempt_not_failed",
                "message": "Only a failed latest Meeting attempt can be rerun",
                "details": {},
            }, status_code=409)
        if dws_factory is None:
            return JSONResponse({
                "ok": False, "code": "meeting_source_unavailable",
                "message": "Meeting source refresh is unavailable",
                "details": {},
            }, status_code=503)
        try:
            replay = queue_recent_meeting_alignment_replay(
                store,
                dws_factory(),
                now=datetime.now().astimezone(),
                limit=1,
                meeting_id=job.meeting_id,
                feature_registry=feature_registry_factory(),
            )
        except DwsError as exc:
            return JSONResponse({
                "ok": False, "code": "meeting_source_refresh_failed",
                "message": "Meeting source could not be refreshed",
                "details": {"technical": normalize_display_value(str(exc))},
            }, status_code=502)
        result = replay[0] if len(replay) == 1 else {}
        if (
            result.get("outcome") != "queued"
            or result.get("meeting_id") != job.meeting_id
            or result.get("job_id") != job.id
        ):
            return JSONResponse({
                "ok": False, "code": "meeting_not_rerunnable",
                "message": "Meeting task is not eligible for a safe rerun",
                "details": {
                    "outcome": normalize_display_value(result.get("outcome")),
                    "reason": normalize_display_value(result.get("error")),
                },
            }, status_code=409)
        return command_result(message="已刷新这场会议的来源并提交重跑；原 Attempt 保留，后续仍经正常分析与独立 Audit")

    @app.post("/api/console/meeting-attempts/{run_id}/audit-recovery")
    async def console_meeting_audit_recovery(run_id: int, request: Request):
        payload = await request.json()
        candidate_sha256 = (
            str(payload.get("candidate_sha256") or "").strip()
            if isinstance(payload, dict) else ""
        )
        if not re.fullmatch(r"[0-9a-f]{64}", candidate_sha256):
            return JSONResponse({
                "ok": False, "code": "candidate_digest_invalid",
                "message": "candidate_sha256 must be a lowercase SHA-256 digest",
                "details": {},
            }, status_code=400)
        store = store_factory()
        run = store.get_meeting_alignment_run(run_id)
        if run is None:
            return JSONResponse({
                "ok": False, "code": "not_found",
                "message": "Meeting attempt not found", "details": {},
            }, status_code=404)
        job = store.get_meeting_alignment_job(run.task_id)
        if job is None:
            return JSONResponse({
                "ok": False, "code": "not_found",
                "message": "Meeting job not found", "details": {},
            }, status_code=404)
        latest_runs = store.list_meeting_alignment_runs(job.id)
        if not latest_runs or latest_runs[0].id != run_id:
            return JSONResponse({
                "ok": False, "code": "attempt_not_latest",
                "message": "Audit recovery is available only for the latest Meeting attempt",
                "details": {},
            }, status_code=409)
        requested = store.request_failed_meeting_audit_recovery(
            job.id, expected_candidate_sha256=candidate_sha256,
        )
        if requested is None:
            return JSONResponse({
                "ok": False, "code": "candidate_not_recoverable",
                "message": "The failed Meeting candidate changed or is not eligible for Audit-only recovery",
                "details": {},
            }, status_code=409)
        return command_result(
            message="已将冻结 Meeting 候选交给独立 Audit；只有精确 approve 才会进入原投递流程"
        )

    @app.get("/api/console/oa-approvals/{process_instance_id:path}")
    def console_oa_detail(process_instance_id: str):
        store = store_factory()
        histories = store.list_oa_attempt_histories([process_instance_id])
        attempts = histories.get(process_instance_id, [])
        if not attempts:
            return JSONResponse({"ok": False, "code": "not_found", "message": "OA approval not found", "details": {}}, status_code=404)
        latest = attempts[0]
        _, latest_detail = build_attempt_detail(store, latest.id)
        current_status = (
            latest_detail["status"]["raw"]
            if latest_detail is not None else latest.send_status
        )
        return item_envelope({"process_instance_id": process_instance_id,
                              "status": current_status,
                              "title": latest.conversation_title,
                              "approval_review": latest_detail.get("approval_review") if latest_detail else None,
                              "attempts": [{"id": a.id,
                                            "status": current_status if index == 0 else a.send_status,
                                            "recorded_status": a.send_status,
                                            "action": a.oa_action, "remark": a.oa_remark,
                                            "created_at": a.created_at}
                                           for index, a in enumerate(attempts)]})

    def _feedback_repair(store, processing):
        from app.automatic_repair import repair_presentation
        from app.feedback_repair import SOURCE

        if not processing or not processing.current_round_id or processing.status == "resolved":
            return None
        return repair_presentation(store, SOURCE, processing.current_round_id)

    @app.get("/api/console/feedback")
    def console_feedback(page: int = Query(default=1, ge=1), page_size: int = Query(default=20, ge=1, le=100), q: str = "", status: str = ""):
        store = store_factory()
        all_rows = store.list_user_feedback_items(limit=10000, offset=0)
        needle = q.strip().casefold()
        filtered = []
        for row in all_rows:
            processing = store.get_feedback_processing_item(row.key)
            row_status = project_feedback_status(row, processing)
            haystack = " ".join((row.comment, row.conversation_title, row.trigger_sender, row.trigger_text, row_status)).casefold()
            if (status.strip() and row_status != status.strip()) or (needle and needle not in haystack):
                continue
            refs = detail_references(row)
            filtered.append({
                "id": row.key, "feedback_key": row.key,
                "attempt_id": str(row.attempt_id) if row.attempt_id else "",
                "status": row_status, "processing_status": row_status,
                "rating": row.rating_label or row.rating,
                "comment": row.comment or "未填写评语",
                "context": " · ".join(x for x in (row.conversation_title, row.trigger_sender, row.trigger_text[:140]) if x),
                "created_at": row.received_at or row.updated_at, "key": row.key,
                "summary": persisted_feedback_summary(row), "references": refs,
                "batch_id": processing.batch_id if processing else "",
                "processing_task_id": processing.workbench_task_id if processing else "",
                "repair": _feedback_repair(store, processing),
            })
        start = (page - 1) * page_size
        envelope = list_envelope(filtered[start:start + page_size], page=page, page_size=page_size, total=len(filtered))
        envelope["pending_count"] = sum(
            1 for row in all_rows
            if project_feedback_status(row, store.get_feedback_processing_item(row.key)) == "pending"
        )
        return envelope

    def _feedback_items_for_batch(store: Any, batch_id: str) -> list[dict[str, Any]]:
        batch_rounds = store.list_feedback_processing_rounds_for_batch(batch_id)
        source_rows = {
            row.key: row
            for row in store.list_user_feedback_items_by_keys(
                [round_item.feedback_key for round_item in batch_rounds]
            )
        }
        rows = []
        for round_item in batch_rounds:
            row = source_rows.get(round_item.feedback_key)
            projected = json_safe(round_item)
            if not round_item.scope_receipt:
                projected.pop("scope_receipt", None)
            projected.update({
                "processing_status": round_item.status,
                "summary": persisted_feedback_summary(row) if row else "",
                "references": detail_references(row) if row else [],
                "processing_task_id": round_item.workbench_task_id,
            })
            rows.append(projected)
        return rows

    def _feedback_processing_state(store: Any, feedback_key: str) -> dict[str, Any] | None:
        processing = store.get_feedback_processing_item(feedback_key)
        if processing is None:
            return None
        history = store.list_feedback_processing_rounds(feedback_key)
        current = next(
            (
                round_item
                for round_item in history
                if round_item.id == processing.current_round_id
            ),
            None,
        )
        payload = json_safe(processing)
        payload["current_processing"] = json_safe(current) if current else None
        payload["processing_history"] = [json_safe(round_item) for round_item in history]
        return payload

    def _feedback_iteration_runtime_context(store: Any) -> dict[str, object]:
        """Project only the exact active runtime identity into a feedback turn."""
        config = store.get_active_runtime_skill_config()
        if config is None:
            return {}
        revisions: list[dict[str, object]] = []
        for binding in store.list_runtime_skill_bindings(config.id):
            if not binding.enabled:
                continue
            revision = store.get_managed_skill_revision(binding.revision_id)
            if revision is not None:
                revisions.append({
                    "skill_id": revision.skill_id,
                    "revision_number": revision.revision_number,
                    "sha256": revision.sha256,
                })
        return {"config_id": config.id, "loaded_revisions": revisions}

    @app.post("/api/console/feedback/batches")
    async def console_feedback_batch_claim(request: Request):
        payload = await json_object(request)
        raw_keys = payload.get("feedback_keys", payload.get("keys"))
        if not isinstance(raw_keys, list) or not raw_keys or any(not isinstance(key, str) or not key.strip() for key in raw_keys):
            raise HTTPException(status_code=400, detail="feedback_keys must be a non-empty string array")
        keys = list(dict.fromkeys(key.strip() for key in raw_keys))
        batch_id = payload.get("batch_id")
        if batch_id is not None and (not isinstance(batch_id, str) or not batch_id.strip()):
            raise HTTPException(status_code=400, detail="batch_id must be a non-empty string")
        task_id = payload.get("workbench_task_id", payload.get("task_id", ""))
        turn_id = payload.get("workbench_turn_id", payload.get("turn_id", ""))
        if task_id is not None and not isinstance(task_id, str):
            raise HTTPException(status_code=400, detail="workbench_task_id must be a string")
        if turn_id is not None and not isinstance(turn_id, str):
            raise HTTPException(status_code=400, detail="workbench_turn_id must be a string")
        cleaned_batch_id = batch_id.strip() if isinstance(batch_id, str) else uuid4().hex
        if task_id and task_id.strip():
            task_id = _validate_workbench_public_reference(task_id.strip(), field="workbench_task_id")
        if turn_id and turn_id.strip():
            turn_id = _validate_workbench_public_reference(turn_id.strip(), field="workbench_turn_id")
        claim_store = store_factory()
        known_rows = claim_store.list_user_feedback_items(limit=10000, offset=0)
        known_keys = {row.key for row in known_rows}
        missing = [key for key in keys if key not in known_keys]
        if missing:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback not found", "details": {"feedback_keys": missing}}, status_code=404)
        try:
            claimed = claim_store.claim_feedback_processing_items(cleaned_batch_id, keys)
        except FeedbackIterationDisabledError as exc:
            return JSONResponse({"ok": False, "code": exc.error_code, "message": "反馈迭代已关闭", "details": {}}, status_code=409)
        except FeedbackProcessingClaimError as exc:
            return JSONResponse({"ok": False, "code": exc.error_code, "message": "反馈已被其他处理批次占用", "details": {}}, status_code=409)
        except FeedbackProcessingBatchError as exc:
            return JSONResponse({"ok": False, "code": "feedback_batch_conflict", "message": str(exc), "details": {}}, status_code=409)
        store = store_factory()
        if task_id or turn_id:
            for item in claimed:
                store.associate_feedback_processing_turn(
                    item.feedback_key,
                    expected_batch_id=cleaned_batch_id,
                    workbench_task_id=(task_id or "").strip(),
                    workbench_turn_id=(turn_id or "").strip(),
                )
        imports = [item for item in store.list_feedback_import_items(limit=10000, offset=0) if item.feedback_key in keys]
        imports.sort(key=lambda item: keys.index(item.feedback_key))
        refreshed_batch = store.get_feedback_processing_batch(cleaned_batch_id)
        item = {
            "batch_id": cleaned_batch_id,
            "status": refreshed_batch.status if refreshed_batch else "processing",
            "requested_count": len(keys),
            "feedback_keys": keys,
            "items": _feedback_items_for_batch(store, cleaned_batch_id),
            "start_message": build_feedback_start_message(
                cleaned_batch_id, imports, runtime_context=_feedback_iteration_runtime_context(store),
            ),
        }
        return command_result(item=item, message="反馈批次已领取")

    @app.get("/api/console/feedback/batches/{batch_id}")
    def console_feedback_batch_detail(batch_id: str):
        store = store_factory()
        batch = store.get_feedback_processing_batch(batch_id)
        if batch is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback batch not found", "details": {}}, status_code=404)
        return item_envelope({"batch_id": batch.batch_id, "status": batch.status, "requested_count": batch.requested_count, "created_at": batch.created_at, "updated_at": batch.updated_at, "resolved_at": batch.resolved_at, "items": _feedback_items_for_batch(store, batch.batch_id), "decisions": [json_safe(item) for item in store.list_feedback_iteration_decisions(batch.batch_id)]})

    @app.post("/api/console/feedback/batches/{batch_id}/decisions", status_code=201)
    async def console_feedback_iteration_decision(batch_id: str, request: Request):
        payload = await json_object(request)
        raw_decision = payload.get("decision")
        task_id = payload.get("workbench_task_id", "")
        turn_id = payload.get("workbench_turn_id", "")
        if (
            not isinstance(task_id, str)
            or not isinstance(turn_id, str)
            or not task_id.strip()
            or not turn_id.strip()
        ):
            return JSONResponse({"ok": False, "code": "validation_error", "message": "workbench_task_id and workbench_turn_id must be non-empty strings", "details": {}}, status_code=422)
        task_id = _validate_workbench_public_reference(task_id.strip(), field="workbench_task_id")
        turn_id = _validate_workbench_public_reference(turn_id.strip(), field="workbench_turn_id")
        try:
            decision = FeedbackIterationDecision.model_validate(raw_decision)
            record = store_factory().record_feedback_iteration_decision(
                batch_id,
                decision,
                workbench_task_id=task_id,
                workbench_turn_id=turn_id,
            )
        except FeedbackIterationAssociationMismatchError as exc:
            return JSONResponse({"ok": False, "code": exc.error_code, "message": "反馈决策必须绑定当前处理轮", "details": {}}, status_code=409)
        except (ValueError, TypeError) as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": str(exc), "details": {}}, status_code=422)
        return json_safe(record)

    @app.patch("/api/console/feedback/batches/{batch_id}")
    async def console_feedback_batch_association(batch_id: str, request: Request):
        payload = await json_object(request)
        task_id = payload.get("workbench_task_id", payload.get("task_id", ""))
        turn_id = payload.get("workbench_turn_id", payload.get("turn_id", ""))
        if not isinstance(task_id, str) or not isinstance(turn_id, str) or not task_id.strip() or not turn_id.strip():
            raise HTTPException(status_code=400, detail="workbench_task_id and workbench_turn_id are required")
        task_id = _validate_workbench_public_reference(task_id.strip(), field="workbench_task_id")
        turn_id = _validate_workbench_public_reference(turn_id.strip(), field="workbench_turn_id")
        store = store_factory()
        batch = store.get_feedback_processing_batch(batch_id)
        if batch is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback batch not found", "details": {}}, status_code=404)
        if batch.status != "processing":
            return JSONResponse({"ok": False, "code": "feedback_batch_conflict", "message": "Only the current processing batch may be associated", "details": {}}, status_code=409)
        try:
            for item in _feedback_items_for_batch(store, batch.batch_id):
                store.associate_feedback_processing_turn(
                    item["feedback_key"],
                    expected_batch_id=batch.batch_id,
                    workbench_task_id=task_id.strip(),
                    workbench_turn_id=turn_id.strip(),
                )
        except ValueError:
            return JSONResponse({"ok": False, "code": "feedback_batch_conflict", "message": "Only the current processing batch may be associated", "details": {}}, status_code=409)
        refreshed = store.get_feedback_processing_batch(batch.batch_id)
        return command_result(item={"batch_id": batch.batch_id, "status": refreshed.status if refreshed else batch.status, "requested_count": refreshed.requested_count if refreshed else batch.requested_count, "items": _feedback_items_for_batch(store, batch.batch_id), "workbench_task_id": task_id.strip(), "workbench_turn_id": turn_id.strip()}, message="反馈批次关联已保存")

    @app.patch("/api/console/feedback/items/{feedback_id}")
    async def console_feedback_item_patch(feedback_id: str, request: Request):
        payload = await json_object(request)
        allowed = {"test_evidence", "tests", "restart_evidence", "restart", "health_evidence", "health", "commit_sha", "note", "status", "workbench_task_id", "task_id", "workbench_turn_id", "turn_id", "attempt_id", "agent_run_id", "associations"}
        unknown = set(payload) - allowed
        if unknown:
            raise HTTPException(status_code=400, detail="unsupported feedback evidence field")
        kwargs = {
            "test_evidence": payload.get("test_evidence", payload.get("tests")),
            "restart_evidence": payload.get("restart_evidence", payload.get("restart")),
            "health_evidence": payload.get("health_evidence", payload.get("health")),
            "commit_sha": payload.get("commit_sha"), "note": payload.get("note"), "status": payload.get("status"),
        }
        if kwargs["status"] == "resolved":
            return JSONResponse({"ok": False, "code": "feedback_evidence_invalid", "message": "only batch resolution may mark feedback resolved", "details": {}}, status_code=409)
        if kwargs["status"] is not None and kwargs["status"] not in {"pending", "processing"}:
            return JSONResponse({"ok": False, "code": "feedback_evidence_invalid", "message": "unsupported feedback processing status", "details": {}}, status_code=409)
        for name in ("test_evidence", "restart_evidence", "health_evidence"):
            if kwargs[name] is not None and (not isinstance(kwargs[name], dict) or isinstance(kwargs[name], list)):
                raise HTTPException(status_code=400, detail=f"{name} must be a JSON object")
        for name in ("commit_sha", "note", "status"):
            if kwargs[name] is not None and not isinstance(kwargs[name], str):
                raise HTTPException(status_code=400, detail=f"{name} must be a string")
        store = store_factory()
        current = store.get_feedback_processing_item(feedback_id)
        if current is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback item not found", "details": {}}, status_code=404)
        if kwargs["status"] == "processing" or (kwargs["status"] == "pending" and current.status != "pending"):
            return JSONResponse({"ok": False, "code": "feedback_evidence_invalid", "message": "only atomic batch claim may mark feedback processing", "details": {}}, status_code=409)
        associations = payload.get("associations", {})
        if not isinstance(associations, dict):
            raise HTTPException(status_code=400, detail="associations must be a JSON object")
        task_id = payload.get("workbench_task_id", payload.get("task_id", associations.get("workbench_task_id", associations.get("task_id", current.workbench_task_id))))
        turn_id = payload.get("workbench_turn_id", payload.get("turn_id", associations.get("workbench_turn_id", associations.get("turn_id", current.workbench_turn_id))))
        attempt_id = payload.get("attempt_id", associations.get("attempt_id", current.attempt_id))
        agent_run_id = payload.get("agent_run_id", associations.get("agent_run_id", current.agent_run_id))
        if not isinstance(task_id, str) or not isinstance(turn_id, str) or not isinstance(attempt_id, int) or isinstance(attempt_id, bool) or not isinstance(agent_run_id, int) or isinstance(agent_run_id, bool):
            raise HTTPException(status_code=400, detail="feedback associations have invalid types")
        if "associations" in payload or any(name in payload for name in ("workbench_task_id", "task_id", "workbench_turn_id", "turn_id", "attempt_id", "agent_run_id")):
            task_id = task_id.strip()
            turn_id = turn_id.strip()
            if task_id:
                task_id = _validate_workbench_public_reference(task_id, field="workbench_task_id")
            if turn_id:
                turn_id = _validate_workbench_public_reference(turn_id, field="workbench_turn_id")
            try:
                store.associate_feedback_processing_turn(
                    feedback_id,
                    expected_batch_id=current.batch_id,
                    workbench_task_id=task_id.strip(),
                    workbench_turn_id=turn_id.strip(),
                    attempt_id=attempt_id,
                    agent_run_id=agent_run_id,
                )
            except ValueError as exc:
                return JSONResponse({"ok": False, "code": "feedback_evidence_invalid", "message": str(exc), "details": {}}, status_code=409)
        try:
            item = store.patch_feedback_processing_item_evidence(feedback_id, **kwargs)
        except (TypeError, ValueError) as exc:
            return JSONResponse({"ok": False, "code": "feedback_evidence_invalid", "message": str(exc), "details": {}}, status_code=409)
        if item is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback item not found", "details": {}}, status_code=404)
        return command_result(item=item, message="反馈证据已保存")

    @app.post("/api/console/feedback/items/{feedback_id}/reopen")
    async def console_feedback_item_reopen(feedback_id: str, request: Request):
        try:
            payload = await json_object(request)
        except HTTPException:
            payload = {}
        reason = payload.get("reason")
        if (
            set(payload) != {"reason"}
            or not isinstance(reason, str)
            or not reason.strip()
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "code": "feedback_reopen_invalid",
                    "message": "Feedback reopen requires exactly one non-blank reason",
                    "details": {},
                },
                status_code=422,
            )
        store = store_factory()
        try:
            reopened = store.reopen_feedback_processing_item(
                feedback_id,
                reason=reason,
            )
        except FeedbackProcessingReopenError as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "code": exc.error_code,
                    "message": str(exc),
                    "details": {},
                },
                status_code=409,
            )
        if reopened is None:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "not_found",
                    "message": "Feedback item not found",
                    "details": {},
                },
                status_code=404,
            )
        refreshed = _feedback_processing_state(store, reopened.feedback_key)
        return command_result(item=refreshed, message="反馈已重新打开")

    @app.post("/api/console/feedback/batches/{batch_id}/resolve")
    async def console_feedback_batch_resolve(batch_id: str, request: Request):
        payload = await json_object(request) if await request.body() else {}
        # Keep queue snapshots server-owned; derive receipt fields from the contract.
        allowed = (set(ResolutionEvidence.model_fields) - {"backlog_evidence"}) | {
            "tests", "restart", "health", "feedback_ids",
        }
        if set(payload) - allowed:
            return JSONResponse(
                {"ok": False, "code": "feedback_resolution_invalid",
                 "message": "unsupported feedback resolution field", "details": {}},
                status_code=409,
            )
        feedback_ids = payload.get("feedback_ids")
        if feedback_ids is not None and (
            not isinstance(feedback_ids, list)
            or not feedback_ids
            or any(not isinstance(key, str) or not key.strip() for key in feedback_ids)
            or len({key.strip() for key in feedback_ids if isinstance(key, str)})
            != len(feedback_ids)
        ):
            return JSONResponse(
                {
                    "ok": False,
                    "code": "feedback_resolution_invalid",
                    "message": "feedback_ids must be a non-empty list of unique feedback keys",
                    "details": {},
                },
                status_code=409,
            )
        try:
            evidence = ResolutionEvidence.model_validate(
                {key: value for key, value in payload.items() if key != "feedback_ids"}
            )
        except Exception as exc:
            return JSONResponse({"ok": False, "code": "feedback_resolution_invalid", "message": str(exc), "details": {}}, status_code=409)
        try:
            from app.config import repo_root
            commit_sha = evidence.commit_sha.strip()
            commit_is_ancestor = False
            if commit_sha:
                if len(commit_sha) != 40 or any(
                    character not in "0123456789abcdefABCDEF" for character in commit_sha
                ):
                    raise ValueError("resolution requires a 40-character commit SHA")
                commit_check = subprocess.run(
                    ["git", "cat-file", "-e", f"{commit_sha}^{{commit}}"],
                    cwd=repo_root(),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if commit_check.returncode != 0:
                    raise ValueError("resolution commit does not exist")
                ancestor_check = subprocess.run(
                    ["git", "merge-base", "--is-ancestor", commit_sha, "main"],
                    cwd=repo_root(),
                    capture_output=True,
                    text=True,
                    check=False,
                    timeout=5,
                )
                if ancestor_check.returncode != 0:
                    raise ValueError("resolution commit is not an ancestor of local main")
                commit_is_ancestor = True
            resolved = store_factory().resolve_feedback_processing_batch(
                batch_id,
                evidence,
                commit_is_ancestor=commit_is_ancestor,
                feedback_keys=feedback_ids,
            )
        except (ValueError, subprocess.SubprocessError, OSError) as exc:
            return JSONResponse({"ok": False, "code": "feedback_resolution_incomplete", "message": str(exc), "details": {}}, status_code=409)
        if not resolved:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback batch not found", "details": {}}, status_code=404)
        current_batch = store_factory().get_feedback_processing_batch(batch_id)
        status = current_batch.status if current_batch is not None else "processing"
        return command_result(
            item={"batch_id": batch_id, "status": status},
            message=(
                "反馈批次已解决"
                if status == "resolved"
                else "已结案所选反馈项，批次仍有未结项"
            ),
        )

    @app.get("/api/console/feedback/{feedback_id}")
    def console_feedback_detail(feedback_id: str):
        store = store_factory()
        row = next((candidate for candidate in store.list_user_feedback_items(limit=10000, offset=0) if candidate.key == feedback_id.strip()), None)
        if row is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Feedback not found", "details": {}}, status_code=404)
        processing = store.get_feedback_processing_item(row.key)
        processing_state = (
            _feedback_processing_state(store, row.key) if processing else None
        )
        return item_envelope({
            "id": row.key, "feedback_key": row.key, "feedback_token": row.feedback_token,
            "rating": row.rating_label or row.rating, "comment": row.comment,
            "source": row.source, "received_at": row.received_at,
            "attempt_id": str(row.attempt_id) if row.attempt_id else "", "agent_run_id": row.agent_run_id,
            "conversation_title": row.conversation_title, "trigger_sender": row.trigger_sender,
            "trigger_text": row.trigger_text, "summary": persisted_feedback_summary(row),
            "references": detail_references(row),
            "status": project_feedback_status(row, processing),
            "batch_id": processing.batch_id if processing else "",
            "processing_task_id": processing.workbench_task_id if processing else "",
            "processing": json_safe(processing) if processing else None,
            "repair": _feedback_repair(store, processing),
            "current_processing": (
                processing_state["current_processing"] if processing_state else None
            ),
            "processing_history": (
                processing_state["processing_history"] if processing_state else []
            ),
        })

    @app.post("/api/console/feedback/{feedback_id}/resolve")
    def console_feedback_resolve(feedback_id: str):
        return JSONResponse({"ok": False, "code": "feedback_batch_required", "message": "Feedback must be resolved through a processing batch", "details": {"feedback_id": feedback_id}}, status_code=409)

    @app.post("/api/console/feedback/sync")
    def console_feedback_sync():
        from app.audit_web import handle_user_feedback_sync_post
        status, _headers, _body = handle_user_feedback_sync_post(store_factory())
        if status >= 400:
            return JSONResponse({"ok": False, "code": "sync_failed", "message": "同步反馈失败", "details": {}}, status_code=status)
        return command_result(message="已同步最新反馈")

    def _skill_error_response(exc: SkillFileValidationError) -> JSONResponse:
        message = str(exc)
        if message.startswith("unknown Skill:"):
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Skill not found", "details": {}},
                status_code=404,
            )
        return JSONResponse(
            {"ok": False, "code": "validation_error", "message": "Skill 校验失败", "details": {"reason": message}},
            status_code=422,
        )

    def _skill_payload(document: Any, registry: FeatureRegistry) -> dict[str, Any]:
        return {
            "name": document.name,
            "description": document.description,
            "managed_by": document.managed_by,
            "path": str(document.path),
            "content": document.content,
            "sha256": document.sha256,
            "referenced_by": _skill_references(registry, document.name),
        }

    def _skill_references(registry: FeatureRegistry, name: str) -> list[str] | None:
        try:
            return list(registry.features_for_skill(name))
        except ValueError:
            # Discovery is intentionally broader than registry-name validation:
            # expose malformed project directories as invalid rows instead of
            # allowing one bad directory to break the complete catalog.
            return None

    def _available_skill_names(service: SkillFileService) -> set[str]:
        available: set[str] = set()
        for project_skill in service.list_skills():
            try:
                document = service.get_skill(project_skill.name)
            except SkillFileValidationError:
                continue
            available.add(document.name)
        return available

    def _managed_skill_payload(skill: Any) -> dict[str, Any]:
        return {
            "id": skill.id,
            "name": skill.name,
            "display_name": skill.display_name,
            "created_at": skill.created_at,
        }

    def managed_store() -> Any:
        """Open the Settings control plane with its baseline safely reconciled."""
        store = store_factory()
        import_repository_managed_skills(store)
        return store

    register_skill_installation_routes(
        app,
        discovery_factory=skill_discovery_factory or SkillDiscoveryService,
        installation_factory=skill_installation_factory or (lambda: SkillInstallationService(store=managed_store())),
    )

    def _managed_revision_payload(store: Any, revision: Any) -> dict[str, Any]:
        receipt = store.latest_managed_skill_export_receipt(revision.id)
        export = {
            "status": "exported" if receipt is not None else "not_exported",
            "receipt": (
                {
                    "id": receipt.id,
                    "revision_id": receipt.revision_id,
                    "sha256": receipt.sha256,
                    "path": receipt.path,
                    "created_at": receipt.created_at,
                }
                if receipt is not None
                else None
            ),
        }
        return {
            "id": revision.id,
            "skill_id": revision.skill_id,
            "revision_number": revision.revision_number,
            "content": revision.content,
            "sha256": revision.sha256,
            "parent_revision_id": revision.parent_revision_id,
            "source": revision.source,
            "created_at": revision.created_at,
            "export": export,
        }

    def _runtime_config_payload(store: Any, config: Any) -> dict[str, Any]:
        return {
            "id": config.id,
            "parent_id": config.parent_id,
            "status": config.status,
            "created_at": config.created_at,
            "bindings": [
                {
                    "skill_id": binding.skill_id,
                    "revision_id": binding.revision_id,
                    "enabled": binding.enabled,
                    "load_order": binding.load_order,
                    "purpose": binding.purpose,
                }
                for binding in store.list_runtime_skill_bindings(config.id)
            ],
        }

    @app.get("/api/console/settings/managed-skills")
    def console_managed_skills():
        return {"items": [_managed_skill_payload(skill) for skill in managed_store().list_managed_skills()]}

    @app.post("/api/console/settings/managed-skills", status_code=201)
    async def console_create_managed_skill(request: Request):
        payload = await json_object(request)
        try:
            name = validate_managed_skill_name(payload.get("name"))
            skill = managed_store().create_managed_skill(
                name, payload.get("display_name")
            )
        except ValueError as exc:
            status = 409 if "already exists" in str(exc) else 422
            return JSONResponse(
                {"ok": False, "code": "conflict" if status == 409 else "validation_error", "message": str(exc), "details": {}},
                status_code=status,
            )
        return _managed_skill_payload(skill)

    @app.get("/api/console/settings/managed-skills/{skill_id}/revisions")
    def console_managed_skill_revisions(skill_id: int):
        store = managed_store()
        if store.get_managed_skill(skill_id) is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Managed Skill not found", "details": {}}, status_code=404)
        return {"items": [_managed_revision_payload(store, revision) for revision in store.list_managed_skill_revisions(skill_id)]}

    @app.post("/api/console/settings/managed-skills/{skill_id}/revisions", status_code=201)
    async def console_create_managed_skill_revision(skill_id: int, request: Request):
        payload = await json_object(request)
        if set(payload) - {"content", "parent_revision_id"}:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "unsupported managed revision fields", "details": {}}, status_code=422)
        try:
            store = managed_store()
            skill = store.get_managed_skill(skill_id)
            revision = store.create_managed_skill_revision(
                skill_id,
                payload.get("content"),
                source="settings",
                parent_revision_id=payload.get("parent_revision_id"),
                require_managed_marker=skill is None or skill.name not in repository_installed_skill_names(store),
            )
        except ManagedSkillValidationError as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": str(exc), "details": {}}, status_code=422)
        except ValueError as exc:
            message = str(exc)
            status = 404 if "does not exist" in message else 409 if "already exists" in message else 422
            return JSONResponse({"ok": False, "code": "not_found" if status == 404 else "conflict" if status == 409 else "validation_error", "message": message, "details": {}}, status_code=status)
        return _managed_revision_payload(managed_store(), revision)

    @app.get("/api/console/settings/managed-skill-revisions/{revision_id}")
    def console_managed_skill_revision(revision_id: int):
        revision = managed_store().get_managed_skill_revision(revision_id)
        if revision is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Managed Skill revision not found", "details": {}}, status_code=404)
        return _managed_revision_payload(managed_store(), revision)

    @app.post("/api/console/settings/managed-skill-revisions/{revision_id}/export")
    def console_export_managed_skill_revision(revision_id: int):
        store = managed_store()
        try:
            exported = export_managed_skill_revision(store, revision_id)
        except ManagedSkillValidationError as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": str(exc), "details": {}}, status_code=422)
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "not_found", "message": str(exc), "details": {}}, status_code=404)
        receipt = exported.receipt
        return {
            "name": exported.name,
            "revision_id": exported.revision_id,
            "sha256": exported.sha256,
            "path": str(exported.path),
            "export": {
                "status": "exported",
                "receipt": {
                    "id": receipt.id,
                    "revision_id": receipt.revision_id,
                    "sha256": receipt.sha256,
                    "path": receipt.path,
                    "created_at": receipt.created_at,
                },
            },
        }

    @app.post("/api/console/settings/runtime-skill-configs", status_code=201)
    async def console_create_runtime_skill_config(request: Request):
        payload = await json_object(request)
        if set(payload) != {"expected_parent_id", "bindings"}:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "expected_parent_id and bindings are required", "details": {}}, status_code=422)
        try:
            store = managed_store()
            config = store.create_runtime_skill_config(
                payload["bindings"], expected_parent_id=payload["expected_parent_id"]
            )
        except ValueError as exc:
            message = str(exc)
            status = 409 if "parent conflict" in message else 422
            return JSONResponse({"ok": False, "code": "conflict" if status == 409 else "validation_error", "message": message, "details": {}}, status_code=status)
        return _runtime_config_payload(store, config)

    @app.get("/api/console/settings/runtime-skill-configs/current")
    def console_current_runtime_skill_config():
        store = managed_store()
        selected = store.get_pending_or_active_runtime_skill_config()
        active = store.get_active_runtime_skill_config()
        return {
            "pending_or_active": _runtime_config_payload(store, selected) if selected else None,
            "active": _runtime_config_payload(store, active) if active else None,
        }

    @app.get("/api/console/settings/feedback-iteration")
    def console_feedback_iteration_capability():
        store = managed_store()
        selected = store.get_pending_or_active_runtime_skill_config()
        active = store.get_active_runtime_skill_config()
        return {
            "enabled": store.feedback_iteration_enabled(),
            "config_id": selected.id if selected is not None else None,
            "status": selected.status if selected is not None else "unconfigured",
            "active": (
                {"enabled": store.feedback_iteration_enabled(active.id), "config_id": active.id, "status": active.status}
                if active is not None else None
            ),
        }

    @app.post("/api/console/settings/feedback-iteration")
    async def console_set_feedback_iteration_capability(request: Request):
        payload = await json_object(request)
        if set(payload) != {"enabled"} or type(payload.get("enabled")) is not bool:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "enabled must be a boolean", "details": {}}, status_code=422)
        try:
            store = managed_store()
            config = store.set_feedback_iteration_enabled(payload["enabled"])
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "conflict", "message": str(exc), "details": {}}, status_code=409)
        active = store.get_active_runtime_skill_config()
        return {"enabled": store.feedback_iteration_enabled(config.id), "config_id": config.id, "status": config.status,
                "active": ({"enabled": store.feedback_iteration_enabled(active.id), "config_id": active.id, "status": active.status} if active is not None else None)}

    @app.get("/api/console/settings/runtime-skill-configs/{config_id}/load-receipts")
    def console_runtime_skill_load_receipts(config_id: int):
        store = managed_store()
        if store.get_runtime_skill_config(config_id) is None:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Runtime Skill configuration not found", "details": {}}, status_code=404)
        return {"items": [
            {"id": receipt.id, "config_id": receipt.config_id, "pid": receipt.pid,
             "loaded_json": receipt.loaded_json, "error": receipt.error,
             "created_at": receipt.created_at}
            for receipt in store.list_runtime_skill_load_receipts(config_id)
        ]}

    @app.get("/api/console/settings/skills")
    def console_settings_skills():
        registry = feature_registry_factory()
        service = skill_file_service_factory()
        documents: dict[str, Any] = {}
        skills: list[dict[str, Any]] = []
        for project_skill in service.list_skills():
            references = _skill_references(registry, project_skill.name)
            if references is None:
                skills.append(
                    {
                        "name": project_skill.name,
                        "description": "",
                        "managed_by": "",
                        "path": str(project_skill.path),
                        "content": "",
                        "sha256": "",
                        "referenced_by": [],
                        "status": "invalid",
                        "error": f"invalid Skill name: {project_skill.name!r}",
                    }
                )
                continue
            try:
                document = service.get_skill(project_skill.name)
            except SkillFileValidationError as exc:
                skills.append(
                    {
                        "name": project_skill.name,
                        "description": "",
                        "managed_by": "",
                        "path": str(project_skill.path),
                        "content": "",
                        "sha256": "",
                        "referenced_by": references,
                        "status": "invalid",
                        "error": str(exc),
                    }
                )
                continue
            documents[document.name] = document
            skills.append({**_skill_payload(document, registry), "status": "ready"})
        available_skills = set(documents)
        features = [
            {
                "feature_id": definition.feature_id,
                "name": definition.name,
                "description": definition.description,
                "skills": list(definition.skills),
                "enabled": registry.is_enabled(definition.feature_id),
                "status": registry.feature_status(definition.feature_id, available_skills),
            }
            for definition in registry.list_features()
        ]
        return {"features": features, "skills": skills}

    @app.post("/api/console/settings/skills/{feature_id}/toggle")
    async def console_settings_skill_toggle(feature_id: str, request: Request):
        payload = await json_object(request)
        enabled = payload.get("enabled")
        if type(enabled) is not bool:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": "enabled must be a boolean", "details": {}},
                status_code=422,
            )
        registry = feature_registry_factory()
        try:
            state = registry.set_enabled(feature_id, enabled)
        except KeyError:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Feature not found", "details": {}},
                status_code=404,
            )
        except ValueError as exc:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": str(exc), "details": {}},
                status_code=422,
            )
        except (OSError, IOError):
            return JSONResponse(
                {"ok": False, "code": "persistence_failed", "message": "功能状态保存失败", "details": {}},
                status_code=500,
            )
        except Exception as exc:
            return JSONResponse(
                {"ok": False, "code": "persistence_failed", "message": "功能状态保存失败", "details": {"reason": normalize_display_value(exc)}},
                status_code=500,
            )
        return {
            "feature_id": state.feature_id,
            "enabled": state.enabled,
            "status": registry.feature_status(
                state.feature_id,
                _available_skill_names(skill_file_service_factory()),
            ),
        }

    @app.get("/api/console/settings/skills/{skill_name}")
    def console_settings_skill_detail(skill_name: str):
        registry = feature_registry_factory()
        if _skill_references(registry, skill_name) is None:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": "invalid Skill name", "details": {}},
                status_code=422,
            )
        try:
            document = skill_file_service_factory().get_skill(skill_name)
        except SkillFileValidationError as exc:
            return _skill_error_response(exc)
        return _skill_payload(document, registry)

    @app.put("/api/console/settings/skills/{skill_name}")
    async def console_settings_skill_update(skill_name: str, request: Request):
        await json_object(request)
        return JSONResponse(
            {
                "ok": False,
                "code": "managed_skill_migration_required",
                "message": "Create an immutable managed Skill revision instead.",
                "details": {"managed_revisions_path": "/api/console/settings/managed-skills"},
            },
            status_code=410,
        )

    def mcp_settings_payload() -> dict[str, Any]:
        from app.codex_mcp_inventory import (
            CodexMcpInventoryError,
            list_codex_mcp_servers,
        )
        from app.service_codex_config import (
            read_service_mcp_manifest_document,
            service_mcp_config_path,
        )

        document = read_service_mcp_manifest_document()
        disabled = set(document["disabled_servers"])
        codex_servers: list[dict[str, Any]] = []
        inventory_error = ""
        try:
            inventory = list_codex_mcp_servers()
        except CodexMcpInventoryError as exc:
            inventory = ()
            inventory_error = str(exc)
        for server in inventory:
            codex_servers.append(
                {
                    "name": server.name,
                    "transport_type": server.transport_type,
                    "location": server.location,
                    "enabled": server.enabled,
                    "auth_status": server.auth_status,
                    "agent_enabled": server.enabled and server.name not in disabled,
                }
            )
        return {
            "manifest_path": str(service_mcp_config_path()),
            "servers": document["servers"],
            "disabled_servers": document["disabled_servers"],
            "codex_servers": codex_servers,
            "codex_inventory_error": inventory_error,
        }

    @app.get("/api/console/settings/mcp")
    def console_settings_mcp():
        from app.service_codex_config import ServiceMcpConfigError

        try:
            return item_envelope(mcp_settings_payload())
        except ServiceMcpConfigError as exc:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": exc.reason, "details": {}},
                status_code=500,
            )

    @app.post("/api/console/settings/mcp")
    async def console_settings_mcp_command(request: Request):
        from app.service_codex_config import (
            ServiceMcpConfigError,
            write_service_mcp_manifest,
        )

        payload = await json_object(request)
        try:
            write_service_mcp_manifest(
                {
                    "servers": payload.get("servers", {}),
                    "disabled_servers": payload.get("disabled_servers", []),
                }
            )
        except ServiceMcpConfigError as exc:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": exc.reason, "details": {}},
                status_code=400,
            )
        return command_result(item=mcp_settings_payload(), message="MCP 清单已保存")

    @app.get("/api/console/settings/prompt-preview")
    def console_prompt_preview(
        role: str | None = None, route_name: str = "",
        task_id: int | None = Query(default=None, gt=0),
        run_id: int | None = Query(default=None, gt=0),
        runtime_attempt_id: int | None = Query(default=None, gt=0),
    ):
        import os
        from app.agent_runtime_config import load_runtime_config
        from app.prompt_preview import current_prompt_preview, historical_prompt_preview

        if role is not None and role not in ("consumer", "audit"):
            raise HTTPException(status_code=422, detail="角色必须为 Consumer 或 Audit")
        try:
            if run_id is not None:
                payload = historical_prompt_preview(store_factory(), run_id=run_id, runtime_attempt_id=runtime_attempt_id)
                if role is not None and payload["role"] != role:
                    raise ValueError("所选角色与历史 run 不匹配")
                if task_id is not None and payload["task_id"] != task_id:
                    raise ValueError("所选任务与历史 run 不匹配")
                if route_name and payload["route_name"] != route_name:
                    raise ValueError("所选路线与历史 run 不匹配")
                if payload["route_name"]:
                    payload["routes"] = [{"name": payload["route_name"], "runtime_kind": payload["runtime_kind"], "model": payload["model"]}]
            else:
                if runtime_attempt_id is not None:
                    raise ValueError("运行尝试必须与历史 run 一起选择")
                payload = current_prompt_preview(store_factory(), role=role or "consumer",
                    config=load_runtime_config(os.environ), route_name=route_name, task_id=task_id)
        except LookupError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        return item_envelope(payload)

    @app.get("/api/console/settings/{section}")
    def console_settings(section: str):
        payload: Any = None
        allowed = {"status", "info", "configuration", "agent-runtime", "prompts", "connectors", "audit-rules", "attention"}
        if section not in allowed:
            return JSONResponse({"ok": False, "code": "not_found", "message": "Unknown settings section", "details": {}}, status_code=404)
        if section == "status":
            payload = json_safe(status_payload_factory())
        elif section == "attention":
            payload = {"items": [json_safe(item) for item in group_attention_rows(attention_rows_factory())]}
        elif section == "connectors":
            # Only the connector block is wanted. Building the whole status
            # payload for it made this tab as slow as the status page on a cold
            # start (queue counts, worker state, Attention), and it spun there.
            payload = json_safe(
                connector_status_factory()
                if connector_status_factory is not None
                else status_payload_factory().get("connectors", {})
            )
        else:
            from app import config as app_config
            if section == "info":
                fields = {"principal": app_config.principal_display_name(), "workspace": str(app_config.workspace_path()), "repository": str(app_config.repo_root())}
                payload = {"fields": fields, **info_payload()}
            elif section == "configuration":
                from app.audit_web import (
                    _configuration_compatibility_entries,
                    _configuration_entries,
                )
                groups = []
                for name, rows in _configuration_entries().items():
                    groups.append(
                        {
                            "name": name,
                            "items": [
                                {
                                    "key": key,
                                    "value": value,
                                    "description": description,
                                    "editable": editable,
                                }
                                for key, value, description, editable in rows
                            ],
                        }
                    )
                fields = {
                    item["key"]: item["value"]
                    for group in groups
                    for item in group["items"]
                }
                payload = {
                    "section": section,
                    "fields": fields,
                    "groups": groups,
                    "compatibility": [
                        {
                            "key": key,
                            "value": value,
                            "description": description,
                            "editable": editable,
                        }
                        for key, value, description, editable in _configuration_compatibility_entries()
                    ],
                }
            elif section == "prompts":
                from app.developer_prompt import DeveloperPromptTemplateError, render_developer_prompt_template
                from app.prompt import work_profile_instruction
                from app.prompt_composition import example_consumer_task, read_prompt_configuration_raw

                raw = read_prompt_configuration_raw(create_missing=False)
                preview_errors: dict[str, str] = {}
                try:
                    developer_preview = render_developer_prompt_template(raw.developer_template)
                except Exception as exc:
                    # A saved code/file tag can stop rendering after its module
                    # or dependency changes. Keep the raw text editable here;
                    # invocation still receives the original exception.
                    developer_preview = ""
                    preview_errors["developer"] = str(exc) or type(exc).__name__
                try:
                    user_preview = example_consumer_task(raw)
                except DeveloperPromptTemplateError as exc:
                    user_preview = ""
                    preview_errors["user"] = str(exc)
                fields = {
                    "developer_template": raw.developer_template,
                    "user_template": raw.user_template,
                    "profile": raw.work_profile_text,
                }
                payload = {
                    "section": section,
                    "fields": fields,
                    "preview_kind": "example",
                    "preview_errors": preview_errors,
                    "consumers": {"developer": ["consumer", "audit"], "user": ["consumer"], "profile": ["consumer", "audit"]},
                    "preview": {
                        "developer": developer_preview,
                        "user": user_preview,
                        "profile": work_profile_instruction(profile_text=raw.work_profile_text),
                    },
                }
            elif section == "audit-rules":
                from app.audit_rules import (
                    AgentRole,
                    _render_audit_variables,
                    read_audit_rules_template,
                    render_audit_rules,
                )
                template = read_audit_rules_template()
                fields = {"template": template}
                payload = {
                    "section": section,
                    "fields": fields,
                    "preview": {
                        "template": _render_audit_variables(template),
                        "audit": render_audit_rules(AgentRole.AUDIT),
                    },
                }
            else:
                env = app_config.read_env_file()
                fields = {key: env.get(key, "") for key in (
                    "CEO_CODEX_MODEL_REASONING_EFFORT",
                    "CEO_AGENT_RUNTIME_ROUTES", "CEO_AGENT_RUNTIME_HIDDEN_ROUTES",
                    "CEO_CLAUDE_MODEL", "CEO_CLAUDE_MODEL_REASONING_EFFORT",
                    "CEO_FRIDAY_RUNTIME_BASE_URL", "CEO_FRIDAY_RUNTIME_PROJECT_ID",
                    "CEO_FRIDAY_RUNTIME_PROVIDER_BASE_URL",
                    "CEO_FRIDAY_RUNTIME_PROVIDER_MODEL",
                    "CEO_FRIDAY_RUNTIME_PROVIDER_API_KEY",
                    "CEO_FRIDAY_RUNTIME_AUTH_DISABLED",
                    "CEO_FRIDAY_RUNTIME_TICKET", "CEO_FRIDAY_SESSION_TOKEN",
                )}
                fields["CEO_CODEX_MODEL"] = env.get(
                    "CEO_CODEX_MODEL", app_config.DEFAULT_CEO_CODEX_MODEL
                )
                # An added route describes itself, so the console reads and
                # writes its settings under the route's own name.
                from app.agent_runtime_config import (
                    ADDED_ROUTE_SETTING_SUFFIXES,
                    SUPPORTED_RUNTIME_ROUTES,
                    added_route_settings_prefix,
                )

                added_secrets = []
                for name in (
                    route.strip()
                    for route in fields["CEO_AGENT_RUNTIME_ROUTES"].split(",")
                ):
                    if not name or name in SUPPORTED_RUNTIME_ROUTES:
                        continue
                    prefix = added_route_settings_prefix(name)
                    for suffix in ADDED_ROUTE_SETTING_SUFFIXES:
                        fields[f"{prefix}{suffix}"] = env.get(f"{prefix}{suffix}", "")
                    added_secrets.append(f"{prefix}API_KEY")
                from app.friday_runtime_adapter import bundled_friday_cli

                friday_cli = bundled_friday_cli()
            if payload is None:
                payload = {"section": section, "fields": fields}
            if section == "agent-runtime":
                # Friday ships its CLI with the desktop app; without it the
                # console has no Friday to offer.
                payload["friday_cli"] = {
                    "available": bool(friday_cli),
                    "path": friday_cli,
                }
            if section == "agent-runtime":
                from app.web_api.agent_runtime_settings import masked_settings

                # The console never receives a stored token: it gets a partial
                # mask, and saving that mask back leaves the token unchanged.
                payload["fields"] = masked_settings(payload["fields"])
            payload["secrets"] = ["CEO_FRIDAY_RUNTIME_TICKET", "CEO_FRIDAY_SESSION_TOKEN", "CEO_FRIDAY_RUNTIME_PROVIDER_API_KEY", *added_secrets] if section == "agent-runtime" else []
        return item_envelope(payload)

    @app.get("/api/console/tutorial")
    def console_tutorial():
        from app.audit_web import build_wizard_status
        return item_envelope(json_safe(build_wizard_status(store_factory())))

    @app.post("/api/console/connectors/{connector}/login")
    def console_connector_login(connector: str):
        from app.channel_gate import start_connector_auth_login
        try:
            command, process = start_connector_auth_login(connector)
        except ValueError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return command_result(
            item={"connector": connector, "command": command, "pid": process.pid, "started": True},
            message="登录窗口已启动，请完成网页授权后刷新状态。",
        )

    @app.post("/api/console/tutorial/check/{step_id}")
    async def console_tutorial_check(step_id: str, request: Request):
        from app.audit_web import _require_available_setup_action, _repo_root, check_setup_step, get_step_definition
        store = store_factory()
        try:
            step = get_step_definition(step_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Unknown setup step") from exc
        _require_available_setup_action(store, f"check_{step.id}", kind="check")
        result = check_setup_step(step_id, repo_root=_repo_root(), store=store)
        store.upsert_setup_wizard_step(step_id=result.step_id, status=result.status, summary=result.summary)
        return command_result(item=json_safe(result), message=result.summary)

    @app.post("/api/console/tutorial/run/{action_id}")
    def console_tutorial_run(action_id: str, request: Request):
        from app.audit_web import _require_available_setup_action, _repo_root, run_setup_action
        store = store_factory()
        _require_available_setup_action(store, action_id, kind="run")
        event = run_setup_action(action_id, repo_root=_repo_root(), env=dict(__import__("os").environ))
        store.record_setup_wizard_event(step_id=event.step_id, action_id=event.action_id, status=event.status, summary=event.summary, evidence_json=json.dumps(event.evidence, ensure_ascii=False), stdout_excerpt=event.stdout_excerpt, stderr_excerpt=event.stderr_excerpt)
        if event.step_id != "unknown":
            store.upsert_setup_wizard_step(
                step_id=event.step_id,
                status=event.next_step_status
                or ("done" if event.status == "done" else "failed"),
                summary=event.summary,
            )
        return command_result(item=json_safe(event), message=event.summary, ok=event.status == "done")

    @app.post("/api/console/tutorial/confirm/{step_id}")
    async def console_tutorial_confirm(step_id: str, request: Request):
        payload = await json_object(request)
        from app.audit_web import _require_available_setup_action, confirm_setup_step
        store = store_factory()
        _require_available_setup_action(store, f"confirm_{step_id}", kind="confirm")
        event = confirm_setup_step(step_id, store=store, confirmed_by=str(payload.get("confirmed_by") or "local-user"), evidence={str(k): str(v) for k, v in (payload.get("evidence") or {}).items()})
        store.record_setup_wizard_event(step_id=event.step_id, action_id=event.action_id, status=event.status, summary=event.summary, evidence_json=json.dumps(event.evidence, ensure_ascii=False), stdout_excerpt=event.stdout_excerpt, stderr_excerpt=event.stderr_excerpt)
        return command_result(item=json_safe(event), message=event.summary)

    @app.get("/api/console/notifications")
    def console_notifications():
        rows = [{"id": row["id"], "category": row["category"], "summary": row["summary"], "updated_at": row["updated_at"]} for row in attention_rows_factory()]
        return list_envelope(rows, page=1, page_size=max(20, len(rows)), total=len(rows))

    @app.get("/api/console/codex/sessions")
    def console_codex_sessions():
        rows = []
        for conversation in store_factory().list_codex_conversations():
            rows.append({"id": conversation.session_id or conversation.conversation_id,
                         "title": conversation.title, "type": "single" if conversation.single_chat else "group",
                         "detail_url": f"/codex/{conversation.session_id}" if conversation.session_id else ""})
        return list_envelope(rows, page=1, page_size=max(20, len(rows)), total=len(rows))

    _CODEX_ROLE_LABELS = {"consumer": "处理 Agent", "audit": "审计 Agent"}

    @app.get("/api/console/codex/sessions/{session_id}")
    def console_codex_session(session_id: str):
        from app.codex_history import render_local_codex_session
        rendered = render_local_codex_session(session_id)
        store = store_factory()
        # An Attempt row stores one session id, the last role that ran, so
        # matching on it alone left a Consumer transcript with no business
        # record at all and never said which role a transcript was.
        related = [
            {
                "id": int(item["id"]),
                "status": str(item["status"]),
                "role": str(item["role"]),
                "role_label": _CODEX_ROLE_LABELS.get(str(item["role"]), ""),
            }
            for item in store.list_codex_session_attempt_roles(session_id)
        ]
        seen = {row["id"] for row in related}
        related.extend(
            {"id": item.id, "status": item.send_status, "role": "", "role_label": ""}
            for item in store.list_reply_attempts_for_codex_session(session_id)
            if item.id not in seen
        )
        return item_envelope({"session_id": session_id, "available": not rendered.missing,
                              "events": [json_safe(event.__dict__) for event in rendered.events] if not rendered.missing else [],
                              "related_attempts": related,
                              "message": "本机执行记录不可用" if rendered.missing else ""})

    @app.get("/api/console/channels/{channel}/reply-drafts")
    def console_channel_reply_drafts(channel: str):
        from app.channels import channel_draft_queue

        queue = channel_draft_queue(store_factory(), channel)
        if queue is None:
            raise HTTPException(status_code=404, detail=f"unknown chat channel: {channel}")
        return item_envelope(queue)

    @app.put("/api/console/channels/{channel}/reply-drafts/settings")
    async def console_channel_reply_draft_settings(channel: str, request: Request):
        from app.channels import channel_draft_queue, channel_draft_reminder_key

        reminder_key = channel_draft_reminder_key(channel)
        if reminder_key is None:
            raise HTTPException(status_code=404, detail=f"unknown chat channel: {channel}")
        payload = await json_object(request)
        if set(payload) != {"enabled"} or type(payload["enabled"]) is not bool:
            raise HTTPException(status_code=422, detail="enabled must be a boolean")
        store = store_factory()
        store.set_service_state(reminder_key, "1" if payload["enabled"] else "0")
        return item_envelope(channel_draft_queue(store, channel))

    @app.get("/api/console/wechat/review")
    def console_wechat_review():
        store = store_factory()
        rows = []
        for status in ("ready_to_send", "sending", "sent", "send_unknown", "failed"):
            for delivery in store.list_wechat_deliveries_by_status(status):
                rows.append(json_safe(delivery))
        return list_envelope(rows, page=1, page_size=max(20, len(rows)), total=len(rows))

    @app.get("/api/console/wechat/deliveries")
    def console_wechat_deliveries():
        return console_wechat_review()

    @app.get("/api/console/wechat/conversations")
    def console_wechat_conversations():
        store = store_factory()
        rows = []
        for state in store.list_wechat_read_states():
            account_id = str(state.get("account_id") or "")
            rows.extend(json_safe(scope) for scope in store.list_wechat_reply_scopes(account_id))
        return list_envelope(rows, page=1, page_size=max(20, len(rows)), total=len(rows))

    @app.get("/api/console/wechat/targets")
    def console_wechat_targets(
        query: str = "", kind: str = "all", limit: int = 50, offset: int = 0,
    ):
        if kind not in {"all", "direct", "group"} or not 1 <= limit <= 100 or offset < 0:
            return JSONResponse(
                {"ok": False, "code": "validation_error", "message": "目标查询参数无效", "details": {}},
                status_code=422,
            )
        store = store_factory()
        from app.wechat import service as wechat_service

        state = wechat_service.ready_account_state(store)
        if state is None:
            response = list_envelope([], page=1, page_size=limit, total=0)
            response["account_id"] = ""
            return response
        try:
            setup = wechat_service.build_setup_service(store)
            kinds = (kind,) if kind != "all" else ("direct", "group")
            candidates = [
                item
                for target_kind in kinds
                for item in setup.list_targets(
                    query=query, kind=target_kind, limit=100, offset=0,
                )
            ]
        except Exception as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "wechat_targets_unavailable",
                    "message": "暂时无法读取微信联系人，请确认 WeChat Reader 已连接。",
                    "details": {"reason": normalize_display_value(exc)},
                },
                status_code=409,
            )
        candidates.sort(
            key=lambda item: (
                str(item.get("display_name", "")).casefold(),
                str(item.get("target_type", "")),
                str(item.get("target_id", "")),
            )
        )
        total = len(candidates)
        page_items = candidates[offset:offset + limit]
        response = list_envelope(
            page_items,
            page=offset // limit + 1,
            page_size=limit,
            total=total,
        )
        response["account_id"] = str(state.get("account_id") or "")
        return response

    @app.get("/api/console/wechat/memory-review")
    def console_wechat_memory_review():
        rows = store_factory().list_wechat_memory_candidates()
        return list_envelope(rows, page=1, page_size=max(20, len(rows)), total=len(rows))

    @app.post("/api/console/wechat/memory-review/{candidate_id}/{action}")
    async def console_wechat_memory_action(candidate_id: int, action: str, request: Request):
        payload = await json_object(request)
        if action not in {"approve", "reject", "revoke"}:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "不支持的审核动作", "details": {}}, status_code=422)
        try:
            result = store_factory().review_wechat_memory_candidate(candidate_id, action, reviewer=str(payload.get("reviewer") or "local-user"), final_statement=str(payload.get("final_statement") or ""))
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "Memory 候选审核失败", "details": {"reason": normalize_display_value(exc)}}, status_code=422)
        return command_result(item=result, message="审核状态已更新")

    @app.post("/api/console/wechat/memory-review/{candidate_id}/resolve-unknown")
    async def console_wechat_memory_resolve_unknown(candidate_id: int, request: Request):
        payload = await json_object(request)
        try:
            result = store_factory().resolve_wechat_memory_candidate_write_unknown(candidate_id, reviewer=str(payload.get("reviewer") or "local-user"), confirm=bool(payload.get("confirm")))
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "无法解决 unknown 写入", "details": {"reason": normalize_display_value(exc)}}, status_code=422)
        return command_result(item=result, message="已记录 unknown 处理结果")

    @app.post("/api/console/wechat/deliveries/{delivery_id}/approve")
    @app.post("/api/console/wechat/deliveries/{delivery_id}/retry")
    @app.post("/api/console/wechat/deliveries/{delivery_id}/reject")
    def retired_wechat_delivery_action(delivery_id: int):
        raise HTTPException(status_code=410, detail="历史投递可查看，请在微信中本人发送。")

    @app.post("/api/console/wechat/reply-scope")
    async def console_wechat_reply_scope(request: Request):
        payload = await json_object(request)
        try:
            from app.wechat.audit_web import WechatReplyScopeRequest
            from app.wechat.models import WechatReplyScope

            parsed = WechatReplyScopeRequest.model_validate(payload)
            scopes = [
                WechatReplyScope(
                    account_id=parsed.account_id,
                    target_type=target.target_type,
                    target_id=target.target_id,
                    conversation_id=target.conversation_id or target.target_id,
                    display_name=target.display_name,
                    trigger_mode=target.trigger_mode,
                )
                for target in parsed.targets
            ]
            store_factory().replace_wechat_reply_scopes(parsed.account_id, scopes)
            result = {"account_id": parsed.account_id, "saved": len(scopes)}
        except Exception as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": "回复范围保存失败", "details": {"reason": normalize_display_value(exc)}}, status_code=422)
        return command_result(item=result, message="回复范围已保存")

    @app.post("/api/console/settings/agent-runtime/routes/{name}/rename")
    async def console_agent_runtime_route_rename(name: str, request: Request):
        from app.web_api.agent_runtime_settings import (
            AgentRuntimeSettingsError,
            rename_agent_runtime_route,
        )

        payload = await json_object(request)
        try:
            renamed = rename_agent_runtime_route(
                store_factory(), name, str(payload.get("new_name") or "")
            )
        except AgentRuntimeSettingsError as exc:
            return JSONResponse({"ok": False, "code": "validation_error", "message": str(exc), "details": {}}, status_code=400)
        return command_result(item=renamed, message="已改名，重启主服务后生效")

    @app.post("/api/console/settings/{section}")
    async def console_settings_command(section: str, request: Request):
        payload = await json_object(request)
        fields = payload.get("fields") if isinstance(payload.get("fields"), dict) else payload
        if section == "configuration":
            encoded: dict[str, Any] = {"config_key": list(fields), "config_value": [str(value) for value in fields.values()]}
        elif section in {"prompts", "audit-rules"}:
            encoded = {"prompt": str(payload.get("prompt") or "developer"), "template": str(payload.get("template") or fields.get("template") or "")}
        elif section == "agent-runtime":
            from app.web_api.agent_runtime_settings import (
                AgentRuntimeSettingsError,
                save_agent_runtime_settings,
            )

            try:
                save_agent_runtime_settings(fields)
            except AgentRuntimeSettingsError as exc:
                return JSONResponse({"ok": False, "code": "validation_error", "message": str(exc), "details": {}}, status_code=400)
            return command_result(message="已保存")
        else:
            encoded = {str(k): str(v) for k, v in fields.items()}
        body = urlencode(encoded, doseq=True).encode()
        if section == "prompts" and encoded["prompt"] == "profile":
            from app.prompt import write_work_profile

            try:
                write_work_profile(encoded["template"])
            except (OSError, ValueError) as exc:
                return JSONResponse({"ok": False, "code": "validation_error", "message": normalize_display_value(str(exc)), "details": {}}, status_code=400)
            return command_result(message="已保存")
        from app.audit_web import handle_configuration_post, handle_settings_audit_rules_post, handle_settings_prompt_post
        handlers = {"configuration": handle_configuration_post, "prompts": handle_settings_prompt_post, "audit-rules": handle_settings_audit_rules_post}
        handler = handlers.get(section)
        if handler is None:
            return JSONResponse({"ok": False, "code": "unsupported", "message": "此 Settings 区域不支持写入", "details": {}}, status_code=400)
        status, _headers, body_text = handler(body)
        if status >= 400:
            return JSONResponse({"ok": False, "code": "validation_error", "message": _legacy_settings_error_message(body_text), "details": {}}, status_code=status)
        return command_result(message="已保存")
