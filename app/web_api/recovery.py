"""Current recovery choices and their original action bindings."""

from dataclasses import asdict
from datetime import datetime, timezone
from typing import Annotated, Any, Literal

from fastapi import Body, FastAPI
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

from app.dws_client import DwsError
from app.email_store import EmailActionPlanConflict, EmailStore
from app.native_reply_recovery import (
    NativeReplyRecoveryBinding, preview_native_reply_preflight, reconcile_native_reply_preflight,
)
from app.oa_reconciliation import OAReturnBinding, preview_oa_return_binding, reconcile_oa_return_attempt
from app.store import AutoReplyStore, ReplyAttempt
from app.web_api.common import snapshot_at
from app.wechat_reconciliation import (
    WechatDeliveryRecoveryBinding, preview_wechat_delivery_recovery, reconcile_failed_wechat_attempt,
)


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


class WechatDeliveryRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["check_wechat_delivery"]
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    delivery_id: int = Field(gt=0)

    def action_binding(self) -> WechatDeliveryRecoveryBinding:
        return WechatDeliveryRecoveryBinding(self.delivery_id, self.version)


class NativeReplyRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["check_dingtalk_reply"]
    execution_generation: str = Field(min_length=1)
    action_attempt_id: int = Field(gt=0)

    def action_binding(self) -> NativeReplyRecoveryBinding:
        return NativeReplyRecoveryBinding(self.execution_generation, self.action_attempt_id)


ReplyAttemptBinding = OAReturnBinding | WechatDeliveryRecoveryBinding | NativeReplyRecoveryBinding

ReplyAttemptRecoveryInput = Annotated[
    OAReturnRecoveryInput | WechatDeliveryRecoveryInput | NativeReplyRecoveryInput,
    Body(discriminator="operation"),
]


def _reply_attempt_recovery_state(
    store: AutoReplyStore, attempt: ReplyAttempt, binding: ReplyAttemptBinding | None,
) -> dict[str, Any]:
    run = store.get_agent_run(attempt.agent_run_id, load_events=False) if attempt.agent_run_id else None
    task = store.get_reply_task(run.reply_task_id) if run and run.reply_task_id else None
    current_task = task if task and run.execution_generation == task.execution_generation else None
    operations = []
    if isinstance(binding, WechatDeliveryRecoveryBinding):
        operations.append({
            "operation": "check_wechat_delivery",
            "label": "核对原微信投递",
            "effect": "读取原会话，按已审核的投递和实际读回记录补记处理结果。",
            "delivery_id": binding.delivery_id,
        })
    elif isinstance(binding, NativeReplyRecoveryBinding):
        operations.append({
            "operation": "check_dingtalk_reply",
            "label": "核对原钉钉回复",
            "effect": "读取原会话，核对原回复是否发出并补记可证实的结果。",
            "action_attempt_id": binding.action_attempt_id,
        })
    elif binding is not None:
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
        "execution_generation": (
            binding.execution_generation if isinstance(binding, (OAReturnBinding, NativeReplyRecoveryBinding))
            else current_task.execution_generation if current_task else ""
        ),
        "reason": "" if operations else (
            "当前没有可核对的微信投递。" if attempt.channel == "wechat" else "当前没有可核对的原操作。"
        ),
        "operations": operations,
        **({"version": binding.version} if isinstance(binding, WechatDeliveryRecoveryBinding) else {}),
    }


def _reply_attempt_binding(store: AutoReplyStore, attempt: ReplyAttempt) -> ReplyAttemptBinding | None:
    if attempt.channel == "wechat":
        return preview_wechat_delivery_recovery(store, attempt.id)
    return preview_oa_return_binding(store, attempt.id) or preview_native_reply_preflight(store, attempt)


def register_reply_attempt_recovery_routes(app: FastAPI, store_factory: Any, *, dws_factory: Any) -> None:
    @app.get("/api/console/recovery/reply-attempt/{attempt_id}")
    def list_reply_attempt_recovery(attempt_id: int):
        store = store_factory()
        attempt = store.get_reply_attempt(attempt_id)
        if attempt is None:
            return recovery_error("not_found", "处理记录不存在。", status=404)
        with store.read_snapshot():
            binding = _reply_attempt_binding(store, attempt)
            current = _reply_attempt_recovery_state(store, attempt, binding)
        return {"item": current, "meta": {"snapshot_at": snapshot_at()}}

    @app.post("/api/console/recovery/reply-attempt/{attempt_id}")
    def apply_reply_attempt_recovery(attempt_id: int, request: ReplyAttemptRecoveryInput):
        store = store_factory()
        attempt = store.get_reply_attempt(attempt_id)
        if attempt is None:
            return recovery_error("not_found", "处理记录不存在。", status=404)
        with store.read_snapshot():
            binding = _reply_attempt_binding(store, attempt)
            current = _reply_attempt_recovery_state(store, attempt, binding)
        if binding is None or binding != request.action_binding():
            return recovery_error("recovery_changed", "原操作或处理进度已变化。", current=current)
        if isinstance(binding, WechatDeliveryRecoveryBinding):
            try:
                settled = reconcile_failed_wechat_attempt(store, attempt_id, expected=binding)
            except ValueError:
                settled = {}
            with store.read_snapshot():
                latest = _reply_attempt_binding(store, attempt)
                current = _reply_attempt_recovery_state(store, attempt, latest)
            if settled.get("outcome") not in {"done", "skipped"}:
                if latest != binding:
                    return recovery_error("recovery_changed", "原微信投递或处理进度已变化。", current=current)
                return recovery_error("retry_unresolved", "原微信投递仍待核实。", current=current)
            return {
                "ok": True,
                "message": "已核对原微信投递并补记结果。",
                "item": {"operation": request.operation, "delivery_id": binding.delivery_id, "current": current},
                "meta": {"snapshot_at": snapshot_at()},
            }
        if isinstance(binding, NativeReplyRecoveryBinding):
            try:
                result = reconcile_native_reply_preflight(
                    store, attempt, action_attempt_id=binding.action_attempt_id,
                    execution_generation=binding.execution_generation,
                )
            except (ValueError, DwsError):
                result = {}
            with store.read_snapshot():
                current = _reply_attempt_recovery_state(store, attempt, _reply_attempt_binding(store, attempt))
            if result.get("outcome") != "reconciled":
                return recovery_error("retry_unresolved", "原钉钉回复仍待核实。", current=current)
            return {
                "ok": True,
                "message": "已确认原钉钉回复未发出并补记结果。",
                "item": {"operation": request.operation, "action_attempt_id": binding.action_attempt_id, "current": current},
                "meta": {"snapshot_at": snapshot_at()},
            }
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


class MeetingReceiptRecoveryInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["check_meeting_delivery", "continue_meeting_calendar"]
    version: str = Field(min_length=1)
    delivery_key: str = Field(min_length=1)


def _meeting_recovery_state(store: AutoReplyStore, run_id: int):
    from app.meeting_alignment import meeting_receipt_for_readback

    run = store.get_meeting_alignment_run(run_id)
    if run is None:
        return None, None
    snapshot = None
    job = store.get_meeting_alignment_job(run.task_id) if run.task_id is not None else None
    if job is not None and not store.has_later_meeting_alignment_run(job.id, run.id):
        try:
            snapshot = meeting_receipt_for_readback(store, job.id)
        except ValueError:
            pass
    current = {
        "object_type": "meeting_attempt",
        "object_id": run.id,
        "status": job.status if job else run.status,
        "version": snapshot.version if snapshot else "",
        "reason": "" if snapshot else "当前没有可核对的原会议投递回执。",
        "operations": [],
    }
    if snapshot:
        current["operations"].append({
            "operation": "check_meeting_delivery",
            "label": "核对原会议消息",
            "effect": "只查询原消息在钉钉中的投递结果。",
            "delivery_key": snapshot.delivery_key,
        })
        if snapshot.has_original_calendar_event():
            current["operations"].append({
                "operation": "continue_meeting_calendar",
                "label": "继续更新原日历",
                "effect": "先核实原会议消息，确认送达后补记回执并将原日历更新交回队列。",
                "delivery_key": snapshot.delivery_key,
            })
    return current, snapshot


def register_meeting_recovery_routes(app: FastAPI, store_factory: Any, *, dws_factory: Any) -> None:
    @app.get("/api/console/recovery/meeting-attempt/{run_id}")
    def list_meeting_recovery(run_id: int):
        store = store_factory()
        with store.read_snapshot():
            current, _ = _meeting_recovery_state(store, run_id)
        if current is None:
            return recovery_error("not_found", "会议处理记录不存在。", status=404)
        return {"item": current, "meta": {"snapshot_at": snapshot_at()}}

    @app.post("/api/console/recovery/meeting-attempt/{run_id}")
    def read_meeting_delivery(run_id: int, request: MeetingReceiptRecoveryInput):
        store = store_factory()
        with store.read_snapshot():
            current, snapshot = _meeting_recovery_state(store, run_id)
        if current is None:
            return recovery_error("not_found", "会议处理记录不存在。", status=404)
        if (
            snapshot is None or snapshot.version != request.version
            or snapshot.delivery_key != request.delivery_key
            or (request.operation == "continue_meeting_calendar" and not snapshot.has_original_calendar_event())
        ):
            return recovery_error("recovery_changed", "原会议投递或处理进度已变化。", current=current)
        if dws_factory is None:
            return recovery_error("dingtalk_readback_unavailable", "暂时无法查询钉钉投递。", status=503)
        try:
            verified = snapshot.verified_by(dws_factory())
        except DwsError:
            return recovery_error("dingtalk_readback_unavailable", "暂时无法查询钉钉投递。", status=502)
        with store.read_snapshot():
            current, latest = _meeting_recovery_state(store, run_id)
        if latest is None or latest.version != snapshot.version:
            return recovery_error("recovery_changed", "原会议投递或处理进度已变化。", current=current)
        if not verified:
            return recovery_error("retry_unresolved", "原会议消息的投递结果仍待核实。", current=current)
        if request.operation == "continue_meeting_calendar":
            applied = latest.restore(store)
            with store.read_snapshot():
                current, _ = _meeting_recovery_state(store, run_id)
            if not applied:
                return recovery_error("recovery_changed", "原会议投递或处理进度已变化。", current=current)
            return {
                "ok": True,
                "message": "已补记原会议投递，日历更新已交回队列。",
                "item": {"operation": request.operation, "delivery_confirmed": True, "current": current},
                "meta": {"snapshot_at": snapshot_at()},
            }
        return {
            "ok": True,
            "message": "已在钉钉确认原会议消息送达。",
            "item": {"operation": request.operation, "delivery_confirmed": True, "current": current},
            "meta": {"snapshot_at": snapshot_at()},
        }


class EmailMoveContinuationInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    operation: Literal["continue_email_after_move"]
    version: str = Field(pattern=r"^[a-f0-9]{64}$")
    move_action_id: str = Field(pattern=r"^[1-9][0-9]*$")


def _email_recovery_state(store: EmailStore, classification_id: int) -> dict[str, Any] | None:
    status, binding = store.preview_email_move_continuation(classification_id)
    if status is None:
        return None
    operations = []
    if binding is not None:
        operations.append({
            "operation": "continue_email_after_move",
            "label": "继续剩余邮件动作",
            "effect": "原移动已核对。将原计划中未完成的标重要或标已读交回邮件队列。",
            "move_action_id": binding.move_action_id,
        })
    return {
        "object_type": "email_classification",
        "object_id": classification_id,
        "status": status,
        "version": binding.version if binding else "",
        "reason": "" if operations else "当前没有可继续的邮件动作。",
        "operations": operations,
    }


def register_email_recovery_routes(app: FastAPI, store_factory: Any) -> None:
    @app.get("/api/console/recovery/email-classification/{classification_id}")
    def list_email_recovery(classification_id: int):
        current = _email_recovery_state(store_factory(), classification_id)
        if current is None:
            return recovery_error("not_found", "邮件处理记录不存在。", status=404)
        return {"item": current, "meta": {"snapshot_at": snapshot_at()}}

    @app.post("/api/console/recovery/email-classification/{classification_id}")
    def apply_email_recovery(classification_id: int, request: EmailMoveContinuationInput):
        store = store_factory()
        try:
            result = store.continue_actions_after_reconciled_move(
                classification_id,
                move_action_id=request.move_action_id,
                resumed_at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                expected_version=request.version,
            )
        except EmailActionPlanConflict:
            current = _email_recovery_state(store, classification_id)
            return recovery_error("recovery_changed", "邮件处理已有变化，请刷新恢复选项。", current=current)
        if result is None:
            return recovery_error("not_found", "邮件处理记录不存在。", status=404)
        return {
            "ok": True,
            "message": "剩余邮件动作已交回队列。",
            "item": {"operation": request.operation, "action_plan_id": result["current_action_plan_id"]},
            "meta": {"snapshot_at": snapshot_at()},
        }
