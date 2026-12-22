"""History reads a reply task as one record; its runs and attempts hang off it.

Derek, 2026-10-23: History is organised by task, not by attempt.  A list row
names the task it belongs to and how many runs it has had, and opens a task
page that lists those runs and attempts. Recovery uses the same current Task
identity as the history projection.
"""

import json
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.action_storage import REPLY_ATTEMPT_COMMON_SQL
from app.agent_reported_error import (
    PROVIDER_RISK_REJECTION_RERUN_BLOCK_REASON,
    is_provider_risk_rejection,
)
from app.reply_task_recovery import (
    organizer_calendar_response_unavailable,
    preview_stalled_reply_task,
    recover_stalled_reply_task,
)
from app.store import AgentRole, AutoReplyStore, ReplyTask
from app.web_api.common import json_safe, normalize_display_value, snapshot_at
from app.web_api.recovery import recovery_error
from app.wechat.reply_drafts import reply_drafts_for_tasks

_CHUNK = 500


class DuplicateDingTalkRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    successor_task_id: int = Field(gt=0)


def _chunks(ids: list[int]):
    for start in range(0, len(ids), _CHUNK):
        yield ids[start:start + _CHUNK]


def annotate_task_identity(store: Any, items: list[dict[str, Any]]) -> None:
    """Add `task_id` and `run_count` to each reply row of one History page."""
    reply_items = {
        int(item["id"]): item
        for item in items
        if item.get("kind") == "reply" and str(item.get("id", "")).isdigit()
    }
    if not reply_items:
        return
    attempt_task: dict[int, int] = {}
    wechat_tasks: set[int] = set()
    run_counts: dict[int, int] = {}
    with store._connect() as db:
        for chunk in _chunks(list(reply_items)):
            marks = ",".join("?" for _ in chunk)
            # An attempt with no run link (most stored ones) belongs to the task
            # of the same message, as the Attempt detail page resolves it.
            for row in db.execute(
                f"""select attempts.id as attempt_id, attempts.channel,
                           coalesce(runs.task_id, (
                               select max(tasks.id)
                               from tasks
                               join task_inputs inputs on inputs.id=tasks.current_input_id
                                 and inputs.task_id=tasks.id
                               where tasks.kind='reply'
                                 and inputs.channel=attempts.channel
                                 and inputs.conversation_id=attempts.conversation_id
                                 and inputs.trigger_message_id=attempts.trigger_message_id
                           )) as task_id
                    from ({REPLY_ATTEMPT_COMMON_SQL}) as attempts
                    left join runs on runs.id=attempts.agent_run_id
                      and not exists (select 1 from run_provenance p where p.run_id=runs.id)
                    where attempts.id in ({marks})""",
                chunk,
            ).fetchall():
                if row["task_id"] is not None:
                    task_id = int(row["task_id"])
                    attempt_task[int(row["attempt_id"])] = task_id
                    if row["channel"] == "wechat":
                        wechat_tasks.add(task_id)
        for chunk in _chunks(sorted(set(attempt_task.values()))):
            marks = ",".join("?" for _ in chunk)
            for row in db.execute(
                f"""select task_id as reply_task_id, count(*) as run_count
                    from runs as agent_runs
                    where not exists (select 1 from run_provenance p where p.run_id=agent_runs.id)
                      and task_id in ({marks}) group by task_id""",
                chunk,
            ).fetchall():
                run_counts[int(row["reply_task_id"])] = int(row["run_count"])
    drafts = {}
    for draft in reply_drafts_for_tasks(store, wechat_tasks):
        if draft["current"]:
            drafts.setdefault(draft["task_id"], draft)
    for attempt_id, item in reply_items.items():
        task_id = attempt_task.get(attempt_id)
        if task_id is None:
            continue
        if task_id in drafts:
            item["manual_wechat_reply"] = {"status": drafts[task_id]["status"]}
        item["task_id"] = task_id
        item["run_count"] = run_counts.get(task_id, 0)
        item["detail_url"] = f"/history/tasks/{task_id}"


def _verified_actions(store: Any, task_id: int, current_generation: str) -> list[dict[str, Any]]:
    """Summarize existing verified effects without exposing provider payloads."""
    actions = []
    for row in store.list_verified_candidate_actions(task_id):
        if not row["provider_receipt_id"]:
            continue
        try:
            result = json.loads(row["provider_result_json"] or "{}")
        except (TypeError, ValueError):
            result = {}
        response = result.get("self_response_status") if isinstance(result, dict) else None
        actions.append({
            "operation": row["operation"],
            "receipt_id": row["provider_receipt_id"],
            "current": row["execution_generation"] == current_generation,
            "verified_at": row["updated_at"],
            "response": response if response in ("accepted", "declined", "tentative", "needsAction") else "",
        })
    return actions


def build_task_history(store: Any, task_id: int) -> dict[str, Any] | None:
    with store._connect() as db:
        task = db.execute(
                """select tasks.*, inputs.channel, inputs.conversation_id,
                          inputs.conversation_title, inputs.trigger_sender,
                          inputs.trigger_text, inputs.trigger_message_id
                     from tasks join task_inputs inputs
                       on inputs.id=tasks.current_input_id and inputs.task_id=tasks.id
                    where tasks.id=? and tasks.kind='reply'""",
            (task_id,),
        ).fetchone()
        if task is None:
            return None
        runs = db.execute(
            """select id, execution_generation, role, proposal_revision,
                       turn_attempt, status, started_at, completed_at, created_at
                from runs as agent_runs
                where not exists (select 1 from run_provenance p where p.run_id=agent_runs.id)
                  and task_id=? order by id""",
            (task_id,),
        ).fetchall()
        attempts = db.execute(
            f"""select id, agent_run_id, action, send_status, updated_at,
                       final_reply_text, audit_summary, send_error
                from ({REPLY_ATTEMPT_COMMON_SQL}) as attempts
                where channel=? and conversation_id=? and trigger_message_id=?""",
            (task["channel"], task["conversation_id"], task["trigger_message_id"]),
        ).fetchall()
        attempts += [
            row for row in db.execute(
                f"""select id, agent_run_id, action, send_status, updated_at,
                           final_reply_text, audit_summary, send_error
                    from ({REPLY_ATTEMPT_COMMON_SQL}) as attempts
                    where agent_run_id in (select id from runs where task_id=?
                      and not exists (select 1 from run_provenance p where p.run_id=runs.id))""",
                (task_id,),
            ).fetchall()
            if int(row["id"]) not in {int(a["id"]) for a in attempts}
        ]
    attempts.sort(key=lambda row: int(row["id"]))
    runtime_attempts = store.list_agent_runtime_attempts_for_runs([int(run["id"]) for run in runs])
    from app.web_api.native_trajectory import attempt_link
    current_generation = str(task["execution_generation"] or "")
    drafts = reply_drafts_for_tasks(store, [task_id]) if task["channel"] == "wechat" else []
    current = next((draft for draft in drafts if draft["current"]), None)
    attempt_drafts = {draft["audit_run_id"]: draft for draft in drafts}
    return {
        "task": {
            "id": int(task["id"]),
            "title": normalize_display_value(task["conversation_title"]),
            "channel": str(task["channel"] or ""),
            "sender": normalize_display_value(task["trigger_sender"]),
            "trigger_text": normalize_display_value(task["trigger_text"]),
            "status": str(task["status"] or ""),
            "error": normalize_display_value(task["error"]),
            "execution_generation": current_generation,
            "created_at": str(task["created_at"] or ""),
            "updated_at": str(task["updated_at"] or ""),
            **({"manual_wechat_reply": {"status": current["status"]}} if current else {}),
        },
        "runs": [
            {
                "id": int(run["id"]),
                "execution_generation": str(run["execution_generation"] or ""),
                "current": str(run["execution_generation"] or "") == current_generation,
                "role": str(run["role"] or ""),
                "proposal_revision": int(run["proposal_revision"] or 0),
                "turn_attempt": int(run["turn_attempt"] or 0),
                "status": str(run["status"] or ""),
                "started_at": str(run["started_at"] or run["created_at"] or ""),
                "completed_at": str(run["completed_at"] or ""),
                "runtime_attempts": [attempt_link(item) for item in runtime_attempts.get(int(run["id"]), [])],
            }
            for run in runs
        ],
        "verified_actions": _verified_actions(store, task_id, current_generation),
        "attempts": [
            {
                "id": int(attempt["id"]),
                "agent_run_id": int(attempt["agent_run_id"] or 0),
                "action": str(attempt["action"] or ""),
                "status": str(attempt["send_status"] or ""),
                "updated_at": str(attempt["updated_at"] or ""),
                "summary": normalize_display_value(
                    attempt["final_reply_text"] or attempt["audit_summary"]
                    or ("" if draft else attempt["send_error"])
                ),
                "detail_url": f"/attempts/{int(attempt['id'])}",
                **({"manual_wechat_reply": {"status": draft["status"]}} if draft else {}),
            }
            for attempt in attempts
            for draft in (attempt_drafts.get(attempt["agent_run_id"]),)
        ],
    }


class ReplyTaskRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["retry_current_input", "resume_stalled"]
    execution_generation: str = Field(min_length=1)
    run_id: int = Field(gt=0)


@dataclass(frozen=True)
class ReplyTaskRetry:
    reason: str
    run_id: int | None = None
    failure_code: str = ""
    error_code: str = "reply_task_retry_not_allowed"
    operation_type: Literal["retry_current_input", "resume_stalled"] = "retry_current_input"

    def operation(self) -> dict[str, Any] | None:
        if self.run_id is None:
            return None
        if self.operation_type == "resume_stalled":
            return {
                "operation": "resume_stalled",
                "label": "恢复中断任务",
                "effect": "原执行已中断且没有外部动作记录。将当前执行代交回队列。",
                "run_id": self.run_id,
            }
        return {
            "operation": "retry_current_input",
            "label": "用当前输入重新处理",
            "effect": "重新提交任务。新方案按原流程执行和审核，现有记录保留。",
            "run_id": self.run_id,
        }


def _reply_task_retry(store: AutoReplyStore, task: ReplyTask) -> ReplyTaskRetry:
    if task.status in {"pending", "processing"}:
        return ReplyTaskRetry("原任务仍在队列中或处理中。")
    if task.status != "failed" or task.channel == "email":
        return ReplyTaskRetry("")

    runs = store.list_agent_runs_for_task_generation(
        task.id, task.execution_generation, load_events=False
    )
    latest = runs[-1] if runs else None
    # A completed Audit may be followed by a failed System execution.
    execution_failed = (
        latest is not None and latest.role is AgentRole.AUDIT and latest.status == "completed"
    )
    if latest is None or (latest.status != "failed" and not execution_failed):
        return ReplyTaskRetry("当前执行代没有可重新处理的失败记录。")
    try:
        error = json.loads(latest.structured_error_json or "{}")
    except (TypeError, json.JSONDecodeError):
        error = {}
    code = str(error.get("code") or "").strip() if isinstance(error, dict) else ""
    if execution_failed:
        code, error = "system_execution_failed", {"retryable": True}
    if not code or (error.get("retryable") is not True and code != "dependency_read_unavailable"):
        return ReplyTaskRetry("原执行未标记为可重试。")
    if is_provider_risk_rejection(latest.structured_error_json, attempt_error=task.error):
        return ReplyTaskRetry(
            PROVIDER_RISK_REJECTION_RERUN_BLOCK_REASON, error_code="provider_risk_rejected"
        )
    return ReplyTaskRetry("该任务可以使用当前输入重新处理。", run_id=latest.id, failure_code=code)


def _retry_current_reply_input(
    store: AutoReplyStore, task: ReplyTask, choice: ReplyTaskRetry,
) -> ReplyTask:
    assert choice.run_id is not None
    return store.retry_failed_reply_task(
        task.id,
        choice.run_id,
        reason=f"task_retry:{choice.failure_code}",
        recovery_code=choice.failure_code,
        reset_runtime_sessions=choice.failure_code == "dependency_read_unavailable",
    )


def _reply_task_recovery_choice(store: AutoReplyStore, task: ReplyTask) -> ReplyTaskRetry:
    if task.status == "processing" and task.channel != "email":
        run_id = preview_stalled_reply_task(store, task.id, task.execution_generation)
        if run_id is not None:
            return ReplyTaskRetry("", run_id=run_id, operation_type="resume_stalled")
        return ReplyTaskRetry("原任务仍在处理，或当前缺少可恢复的证据。")
    choice = _reply_task_retry(store, task)
    if choice.run_id is None:
        return choice
    if not task.execution_generation:
        return ReplyTaskRetry("当前任务没有可绑定的执行代。")
    if choice.failure_code == "system_execution_failed" or task.error == "external_action_uncertain":
        return ReplyTaskRetry("请打开原处理结果核对外部动作。")
    return choice


def _reply_task_recovery_state(
    task: ReplyTask, choice: ReplyTaskRetry,
) -> dict[str, Any]:
    operation = choice.operation()
    return {
        "object_type": "reply_task",
        "object_id": task.id,
        "status": task.status,
        "execution_generation": task.execution_generation,
        "reason": choice.reason,
        "operations": [operation] if operation else [],
    }


def register_history_task_routes(app: FastAPI, store_factory: Any, *, dws_factory: Any = None) -> None:
    @app.get("/api/console/history/tasks/{task_id}")
    def console_history_task(task_id: int):
        payload = build_task_history(store_factory(), task_id)
        if payload is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Task not found", "details": {}},
                status_code=404,
            )
        return {"item": json_safe(payload), "meta": {"snapshot_at": snapshot_at()}}

    @app.get("/api/console/recovery/reply-task/{task_id}")
    def console_reply_task_recovery(task_id: int):
        store = store_factory()
        task = store.get_reply_task(task_id)
        if task is None:
            return recovery_error("not_found", "任务不存在。", status=404)
        choice = _reply_task_recovery_choice(store, task)
        if (
            task.status == "failed" and task.error == "external_action_uncertain" and dws_factory is not None
            and organizer_calendar_response_unavailable(store, task, dws_factory())
        ):
            choice = ReplyTaskRetry(
                "钉钉日程的组织者当前无法修改自己的出席状态。原操作结果仍未确认，已完成动作的回执已保留。"
            )
        return {
            "item": _reply_task_recovery_state(task, choice),
            "meta": {"snapshot_at": snapshot_at()},
        }

    @app.post("/api/console/recovery/reply-task/{task_id}")
    def console_recover_reply_task(task_id: int, binding: ReplyTaskRecoveryInput):
        store = store_factory()
        task = store.get_reply_task(task_id)
        if task is None:
            return recovery_error("not_found", "任务不存在。", status=404)
        choice = _reply_task_recovery_choice(store, task)
        current = _reply_task_recovery_state(task, choice)
        if (
            binding.execution_generation != task.execution_generation
            or binding.run_id != choice.run_id
            or binding.operation != choice.operation_type
        ):
            return recovery_error("recovery_changed", "任务进度已变化。", current=current)
        try:
            if binding.operation == "resume_stalled":
                retried = recover_stalled_reply_task(
                    store, task.id, expected_execution_generation=binding.execution_generation,
                    expected_run_id=binding.run_id,
                )
                message = "中断的任务已交回队列。"
            else:
                retried = _retry_current_reply_input(store, task, choice)
                message = "已使用当前输入重新提交。"
        except ValueError:
            task = store.get_reply_task(task_id)
            if task is None:
                return recovery_error("not_found", "任务不存在。", status=404)
            current = _reply_task_recovery_state(task, _reply_task_recovery_choice(store, task))
            return recovery_error("recovery_changed", "任务进度已变化。", current=current)
        return {
            "ok": True,
            "message": message,
            "item": {
                "operation": binding.operation,
                "source_run_id": binding.run_id,
                "previous_execution_generation": binding.execution_generation,
                "current": _reply_task_recovery_state(retried, _reply_task_recovery_choice(store, retried)),
            },
            "meta": {"snapshot_at": snapshot_at()},
        }

    @app.post("/api/console/history/tasks/{task_id}/reconcile-dingtalk-duplicate")
    def console_reconcile_dingtalk_duplicate(task_id: int, binding: DuplicateDingTalkRecoveryInput):
        from app.dingtalk_delivery_repair import reconcile_duplicate_dingtalk_task
        from app.dws_client import DwsError

        if dws_factory is None:
            return JSONResponse({"ok": False, "code": "dingtalk_readback_unavailable"}, status_code=503)
        try:
            reconcile_duplicate_dingtalk_task(store_factory(), dws_factory(), task_id, binding.successor_task_id)
        except ValueError as exc:
            return JSONResponse({"ok": False, "code": "duplicate_reconciliation_not_allowed",
                                 "message": str(exc)}, status_code=409)
        except DwsError:
            return JSONResponse({"ok": False, "code": "dingtalk_readback_unavailable"}, status_code=502)
        return {"item": {"task_id": task_id, "status": "done", "successor_task_id": binding.successor_task_id},
                "meta": {"snapshot_at": snapshot_at()}}

    @app.post("/api/console/history/tasks/{task_id}/retry")
    def console_history_task_retry(task_id: int):
        store = store_factory()
        task = store.get_reply_task(task_id)
        if task is None:
            return JSONResponse(
                {"ok": False, "code": "not_found", "message": "Task not found", "details": {}},
                status_code=404,
            )
        if task.status != "failed" and task.channel != "email":
            return JSONResponse(
                {
                    "ok": False,
                    "code": "reply_task_retry_not_allowed",
                    "message": "Only a failed Reply Task can be retried",
                    "details": {},
                },
                status_code=409,
            )
        if task.channel == "email":
            try:
                retried = store.retry_email_unsubscribe_task(
                    task.id,
                    expected_execution_generation=task.execution_generation,
                )
            except ValueError as exc:
                return JSONResponse(
                    {
                        "ok": False,
                        "code": "email_unsubscribe_retry_not_allowed",
                        "message": str(exc),
                        "details": {},
                    },
                    status_code=409,
                )
            return {
                "item": {
                    "task_id": retried.id,
                    "status": retried.status,
                    "execution_generation": retried.execution_generation,
                    "retried_generation": task.execution_generation,
                    "failure_code": retried.error.removeprefix("task_retry:"),
                },
                "meta": {"snapshot_at": snapshot_at()},
            }
        choice = _reply_task_retry(store, task)
        if choice.run_id is None:
            return recovery_error(choice.error_code, choice.reason)
        try:
            retried = _retry_current_reply_input(store, task, choice)
        except ValueError as exc:
            return JSONResponse(
                {
                    "ok": False,
                    "code": "reply_task_retry_not_allowed",
                    "message": str(exc),
                    "details": {},
                },
                status_code=409,
            )
        return {
            "item": {
                "task_id": retried.id,
                "status": retried.status,
                "execution_generation": retried.execution_generation,
                "retried_run_id": choice.run_id,
                "failure_code": choice.failure_code,
            },
            "meta": {"snapshot_at": snapshot_at()},
        }
