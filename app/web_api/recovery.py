"""Current recovery choices and their original action bindings."""

from dataclasses import asdict
from typing import Any, Literal

from fastapi import FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.dws_client import DwsError
from app.oa_reconciliation import OAReturnBinding, preview_oa_return_binding, reconcile_oa_return_attempt
from app.store import AutoReplyStore, ReplyAttempt
from app.web_api.common import snapshot_at


def recovery_error(
    code: str, message: str, *, status: int = 409, current: dict[str, Any] | None = None,
) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "code": code, "message": message, "details": {"current": current} if current else {}},
        status_code=status,
    )


class OAReturnRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["check_oa_return"]
    execution_generation: str = Field(min_length=1)
    candidate_id: int = Field(gt=0)
    review_id: int = Field(gt=0)
    action_attempt_id: int = Field(gt=0)

    def action_binding(self) -> OAReturnBinding:
        return OAReturnBinding(
            self.execution_generation, self.candidate_id, self.review_id, self.action_attempt_id,
        )


def _reply_attempt_recovery_state(
    store: AutoReplyStore, attempt: ReplyAttempt, binding: OAReturnBinding | None,
) -> dict[str, Any]:
    run = store.get_agent_run(attempt.agent_run_id, load_events=False) if attempt.agent_run_id else None
    task = store.get_reply_task(run.reply_task_id) if run and run.reply_task_id else None
    current_task = task if task and run.execution_generation == task.execution_generation else None
    operations = []
    if binding is not None:
        action = asdict(binding)
        del action["execution_generation"]
        operations.append({
            "operation": "check_oa_return",
            "label": "核对原审批退回",
            "effect": "查询钉钉的原审批记录，只有查证原退回后才会补记结果。",
            **action,
        })
    return {
        "object_type": "reply_attempt",
        "object_id": attempt.id,
        "status": current_task.status if current_task else attempt.send_status,
        "execution_generation": current_task.execution_generation if current_task else "",
        "reason": "" if operations else "当前没有可核对的审批退回。",
        "operations": operations,
    }


def register_reply_attempt_recovery_routes(app: FastAPI, store_factory: Any, *, dws_factory: Any) -> None:
    @app.get("/api/console/recovery/reply-attempt/{attempt_id}")
    def list_reply_attempt_recovery(attempt_id: int):
        store = store_factory()
        attempt = store.get_reply_attempt(attempt_id)
        if attempt is None:
            return recovery_error("not_found", "处理记录不存在。", status=404)
        with store.read_snapshot():
            binding = preview_oa_return_binding(store, attempt_id)
            current = _reply_attempt_recovery_state(store, attempt, binding)
        return {"item": current, "meta": {"snapshot_at": snapshot_at()}}

    @app.post("/api/console/recovery/reply-attempt/{attempt_id}")
    def apply_reply_attempt_recovery(attempt_id: int, request: OAReturnRecoveryInput):
        store = store_factory()
        attempt = store.get_reply_attempt(attempt_id)
        if attempt is None:
            return recovery_error("not_found", "处理记录不存在。", status=404)
        with store.read_snapshot():
            binding = preview_oa_return_binding(store, attempt_id)
            current = _reply_attempt_recovery_state(store, attempt, binding)
        if binding is None or binding != request.action_binding():
            return recovery_error("recovery_changed", "原审批或处理进度已变化。", current=current)
        if dws_factory is None:
            return recovery_error("dingtalk_readback_unavailable", "暂时无法读取钉钉审批。", status=503)
        try:
            result = reconcile_oa_return_attempt(
                store, dws_factory(), attempt_id=attempt_id, candidate_id=binding.candidate_id,
                review_id=binding.review_id, expected=binding,
            )
        except (KeyError, ValueError):
            return recovery_error("oa_reconciliation_invalid", "原审批记录无法核对。", current=current)
        except DwsError:
            return recovery_error("dingtalk_readback_unavailable", "暂时无法读取钉钉审批。", status=502)
        with store.read_snapshot():
            current = _reply_attempt_recovery_state(store, attempt, preview_oa_return_binding(store, attempt_id))
        if result.outcome != "executed":
            return recovery_error(result.error.code, "原审批退回仍待核实。", current=current)
        return {
            "ok": True,
            "message": "已核对原审批退回并补记结果。",
            "item": {"operation": request.operation, "action_attempt_id": binding.action_attempt_id, "current": current},
            "meta": {"snapshot_at": snapshot_at()},
        }
