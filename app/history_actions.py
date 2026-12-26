import json
from dataclasses import dataclass

from app.agent_contracts import DecisionOption
from app.history import HistoryItem
from app.meeting_alignment import DEFAULT_MEETING_MAX_ATTEMPTS, meeting_calendar_receipt
from app.meeting_alignment_models import MeetingAlignmentJob, MeetingAlignmentRun
from app.store import ReplyAttempt, ReplyTask
from app.worker import MAX_REPLY_TASK_ATTEMPTS
from app.consumer_purpose_retry import RETRY_EXHAUSTED


_READABLE_FAILURE_REASONS = {
    "external_action_uncertain": "外部动作或投递结果仍未确认；已保存原始回执，尚不能认定外部动作完成。",
    "external_action_failed": "外部动作执行或投递失败；原始回执和已完成动作的记录仍保留。",
    "consumer_retry_exhausted": (
        "Agent 生成回复连续重试后仍未得到可验证结果，已达到本轮重试上限。"
    ),
    "provider_read_failed": "业务数据读取失败；请查看来源和 provider 原始错误。",
    "delivery_failed": "外部投递失败；请查看投递阶段和 provider 原始错误。",
    "audit_retry_exhausted": (
        "Agent 执行审计连续重试后仍未得到可验证结果，已达到本轮重试上限。"
    ),
    "codex_process_failed": "Agent 执行进程未成功完成，因此本轮没有得到可验证结果。",
    "codex_provider_overloaded": "Agent 模型暂时过载；运行时已切换到备用路由并延期重试。",
    "codex_result_invalid": "Agent 已返回结果，但结果不符合当前校验契约。",
    "codex_result_missing": "Agent 运行结束，但没有输出可验证结果。",
    "execution_failed": "Agent 执行失败；请查看关联 run 的具体阶段和原始错误码。",
    "agent_read_only_violation": "Agent 在只读阶段尝试执行外部动作，系统已安全阻止。",
}


@dataclass(frozen=True)
class HistoryAction:
    key: str
    label: str
    instruction: str = ""
    consequence: str = ""


@dataclass(frozen=True)
class HistoryAttention:
    kind: str
    reason: str
    external_effect: str
    retry_attempt: int = 0
    retry_limit: int = 0
    retry_at: str = ""
    actions: tuple[HistoryAction, ...] = ()


def reply_history_attention(
    attempt: ReplyAttempt,
    *,
    task: ReplyTask | None,
    decision_options: tuple[DecisionOption, ...],
) -> HistoryAttention | None:
    """Render history actions from the current task projection.

    Historical effect fields are display-only. Failed runs follow the normal
    retry/feedback path and the next Agent turn decides from current state.
    """
    status = attempt.send_status.strip().lower()
    reason = (attempt.audit_summary.strip() or attempt.send_error.strip()
              or attempt.codex_reason or "处理未完成").strip()
    if task is not None and task.status == "failed" and task.error in {"external_action_uncertain", "external_action_failed"}:
        reason = task.error
    reason = _readable_failure_reason(reason)
    external_effect = "外部动作是否完成由当前结果和业务系统状态决定"
    if (task is not None and task.status in {"pending", "processing"}
        and (status == "failed" or task.manual_rerun_attempt_id == attempt.id)):
        retry_reason = (
            "正在重新读取当前审批；下一次普通 Agent turn 会依据当前业务 Skill 处理。"
            if task.manual_rerun_attempt_id == attempt.id and attempt.oa_process_instance_id.strip()
            else reason
        )
        return HistoryAttention(kind="automatic_recovery", reason=retry_reason,
            external_effect=external_effect, retry_attempt=task.attempts,
            retry_limit=MAX_REPLY_TASK_ATTEMPTS, retry_at=task.available_at,
            actions=(HistoryAction("details", "技术详情"),))
    if status == "failed" and attempt.action.strip().lower() == "direct_unsubscribe":
        # Every failed unsubscribe remains visible in History without creating
        # manager Attention, including internal reconciliation-fence failures.
        return None
    if status == "needs_human":
        choices = tuple(HistoryAction(o.key, o.label, o.instruction, o.consequence) for o in decision_options)
        return HistoryAttention(kind="needs_manager", reason=reason, external_effect=external_effect,
            actions=choices + _management_tail(include_retry=False))
    if status == "blocked" and attempt.send_error == RETRY_EXHAUSTED:
        return HistoryAttention(
            kind="permission_wait",
            reason=(
                "权限申请后的 3 次自动重读已用完；审批仍待处理。"
                "确认权限已开通后，可手动重新读取并审核。"
            ),
            external_effect="没有执行 OA 同意、拒绝或退回",
            actions=(
                HistoryAction("retry", "权限开通后重新读取"),
                HistoryAction("details", "技术详情"),
            ),
        )
    if status == "failed":
        return HistoryAttention(
            kind="failed",
            reason=reason,
            external_effect=external_effect,
            actions=(
                HistoryAction("retry", "重试当前任务"),
                HistoryAction("details", "技术详情"),
            ),
        )
    return None


def can_reopen_skipped_oa_review(attempt, task) -> bool:
    """Whether explicit reviewer feedback may start a fresh OA review turn.

    This does not reopen business actions. It only permits the Agent to
    re-evaluate a skipped review when the same DingTalk OA task is still
    pending and the prior turn recorded no OA effect.
    """
    if attempt is None or task is None:
        return False
    if (
        str(getattr(attempt, "resolved_at", "") or "").strip()
        and str(getattr(attempt, "resolution", "") or "").strip()
    ):
        return False
    process_id = str(getattr(attempt, "oa_process_instance_id", "") or "").strip()
    oa_task_id = str(getattr(attempt, "oa_task_id", "") or "").strip()
    return bool(
        str(getattr(attempt, "send_status", "") or "").strip().lower() == "skipped"
        and str(getattr(attempt, "reviewer_feedback", "") or "").strip()
        and str(getattr(attempt, "action", "") or "").strip() == "agent_run"
        and str(getattr(attempt, "oa_action", "") or "").strip() == "review"
        and str(getattr(attempt, "oa_action_result_json", "") or "").strip()
        in {"", "{}", "null"}
        and process_id and oa_task_id
        and str(getattr(task, "channel", "") or "").strip() == "dingtalk"
        and str(getattr(task, "conversation_id", "") or "").strip()
        == f"oa_pending_scan:{process_id}"
        and str(getattr(task, "business_object_key", "") or "").strip()
        == f"oa:{process_id}:{oa_task_id}"
        and str(getattr(task, "status", "") or "").strip().lower() in {"done", "skipped"}
    )


def can_reopen_skipped_handoff(attempt, task) -> bool:
    """Permit a legacy, effect-free handoff to be re-evaluated."""
    if attempt is None or task is None:
        return False
    return bool(
        str(getattr(attempt, "send_status", "") or "").strip().lower() == "skipped"
        and str(getattr(attempt, "action", "") or "").strip() in {
            "handoff_principal", "handoff_authentication", "handoff_email_approval",
        }
        and not str(getattr(attempt, "reviewer_feedback", "") or "").strip()
        and not str(getattr(attempt, "resolved_at", "") or "").strip()
        and not str(getattr(attempt, "send_error", "") or "").strip()
        and str(getattr(task, "status", "") or "").strip().lower() in {"done", "skipped"}
        and str(getattr(task, "channel", "") or "").strip() in {"dingtalk", "scheduled"}
    )


def can_reassess_current_oa_needs_human(attempt, task) -> bool:
    """Allow a fresh reviewed generation only for the exact open OA review.

    This is a re-evaluation of the current candidate, never a replay of a
    previous approval action. The existing rerun handler refreshes the
    selected OA Skills and still sends the new result through Consumer, Audit,
    and the normal System action gates.
    """
    if attempt is None or task is None:
        return False
    process_id = str(getattr(attempt, "oa_process_instance_id", "") or "").strip()
    oa_task_id = str(getattr(attempt, "oa_task_id", "") or "").strip()
    return bool(
        str(getattr(attempt, "send_status", "") or "").strip().lower() == "needs_human"
        and not str(getattr(attempt, "resolved_at", "") or "").strip()
        and not str(getattr(attempt, "resolution", "") or "").strip()
        and str(getattr(attempt, "action", "") or "").strip() == "agent_run"
        and str(getattr(attempt, "oa_action", "") or "").strip() == "review"
        and str(getattr(attempt, "oa_action_result_json", "") or "").strip() in {"", "{}", "null"}
        and process_id and oa_task_id
        and str(getattr(task, "channel", "") or "").strip() == "dingtalk"
        and str(getattr(task, "conversation_id", "") or "").strip()
        == f"oa_pending_scan:{process_id}"
        and str(getattr(task, "business_object_key", "") or "").strip()
        == f"oa:{process_id}:{oa_task_id}"
        and str(getattr(task, "status", "") or "").strip().lower() == "needs_human"
        and int(getattr(task, "manual_rerun_attempt_id", 0) or 0) != int(attempt.id)
    )


def _management_tail(
    *,
    include_retry: bool,
    include_defer: bool = True,
) -> tuple[HistoryAction, ...]:
    actions: list[HistoryAction] = []
    if include_retry:
        actions.append(HistoryAction("retry", "重试当前任务"))
    if include_defer:
        actions.append(
            HistoryAction(
                "defer",
                "暂不处理",
                (
                    "暂不处理当前事项。审批类事项必须通知实际申请人仍待处理、"
                    "缺少的材料或事实，以及下一步需要做什么。"
                ),
            )
        )
    actions.extend(
        (
            HistoryAction("manual", "人工处理"),
            HistoryAction("details", "技术详情"),
        )
    )
    return tuple(actions)


def _meeting_json_object(raw: str) -> dict:
    try:
        value = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return value if isinstance(value, dict) else {}


def meeting_run_display_status(
    run_status: str, job_status: str, *, has_later_run: bool = False,
) -> str:
    if run_status == "no_action":
        return "skipped"
    if run_status in {"retry", "ready_to_send"} and job_status == "retry" and not has_later_run:
        return "pending"
    if run_status == "retry":
        return "failed"
    if run_status == "ready_to_send":
        if job_status == "sent":
            return "sent"
        if job_status == "failed" and not has_later_run:
            return "failed"
    return run_status


def meeting_delivery_summary(job: MeetingAlignmentJob) -> str:
    delivery = _meeting_json_object(getattr(job, "send_result_json", ""))
    if delivery.get("status") == "sent" and isinstance(delivery.get("send_result"), dict) and delivery["send_result"]:
        if job.status == "failed" and job.calendar_summary_status == "failed":
            return "消息已发送，日历更新失败"
        if job.status != "sent" and job.calendar_summary_status in {"not_started", "failed"}:
            return "消息已发送，日历待更新"
        if job.calendar_summary_status == "updated":
            return "消息已发送，日历已更新"
        return "会议对齐消息已发送"
    if job.status == "ready_to_send":
        return "已审核，待发送会议对齐消息"
    return "未确认发送会议对齐消息"


def meeting_history_attention(
    run: MeetingAlignmentRun,
    job: MeetingAlignmentJob,
) -> HistoryAttention | None:
    failure = _meeting_json_object(job.error)
    operator_instructions = {
        "source_login_required": "请重新登录钉钉，再继续读取会议来源。",
        "source_authorization_required": "请恢复钉钉来源读取权限，再继续处理会议。",
    }
    reason = _readable_failure_reason((
        operator_instructions.get(str(failure.get("recovery_reason") or ""))
        or (failure.get("message") if isinstance(failure.get("message"), str) else "")
        or job.error
        or run.error
        or run.audit_summary
        or "会议任务未完成"
    ).strip())
    effect = meeting_delivery_summary(job)
    calendar_retry = (
        job.status == "ready_to_send" and job.calendar_summary_status == "failed" and job.available_at
    )
    if job.status == "retry" or calendar_retry:
        calendar_receipt = meeting_calendar_receipt(job.calendar_summary_result_json) if calendar_retry else {}
        retry_attempt = calendar_receipt.get("failure_count")
        retry_limit = calendar_receipt.get("retry_limit")
        return HistoryAttention(
            kind="automatic_recovery",
            reason=reason,
            external_effect=effect,
            retry_attempt=retry_attempt if type(retry_attempt) is int else job.attempts,
            retry_limit=retry_limit if type(retry_limit) is int else DEFAULT_MEETING_MAX_ATTEMPTS,
            retry_at=job.available_at,
            actions=(HistoryAction("details", "技术详情"),),
        )
    if job.status in {"failed", "quarantined", "needs_human"}:
        return HistoryAttention(
            kind="needs_manager",
            reason=reason,
            external_effect=effect,
            actions=(
                HistoryAction("manual", "人工处理"),
                HistoryAction("details", "技术详情"),
            ),
        )
    return None


def task_history_attention(item: HistoryItem) -> HistoryAttention | None:
    if item.status.strip().lower() != "failed":
        return None
    if item.action.strip().lower().startswith("follow_up_"):
        attention = follow_up_history_attention(
            status=item.status,
            output_text=item.output_text,
        )
        if attention is not None:
            return attention
    return HistoryAttention(
        kind="needs_manager",
        reason=_readable_failure_reason(item.output_text.strip() or "任务动作未完成"),
        external_effect="任务记录未确认完成",
        actions=(
            HistoryAction("manual", "人工处理"),
            HistoryAction("details", "技术详情"),
        ),
    )


def follow_up_history_attention(
    *,
    status: str,
    output_text: str,
) -> HistoryAttention | None:
    if status.strip().lower() != "failed":
        return None
    payload = _json_dict(output_text)
    confirmed_not_sent = (
        str(payload.get("delivery_state") or "").strip().lower()
        in {"not_sent", "failed"}
        or str(payload.get("external_side_effect") or "").strip().lower()
        == "none"
    )
    if not confirmed_not_sent:
        return None
    return HistoryAttention(
        kind="needs_manager",
        reason=_readable_failure_reason(
            str(payload.get("error") or output_text or "发送失败")
        ),
        external_effect="已确认未发送跟进消息",
        # Legacy follow-ups are history only (Derek 2026-09-25: follow-ups are
        # sent only by his click), so a failed one offers no repair or cancel.
        actions=(HistoryAction("details", "技术详情"),),
    )


def _json_dict(value: str) -> dict[str, object]:
    try:
        parsed = json.loads(value or "{}")
    except json.JSONDecodeError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _readable_failure_reason(reason: str) -> str:
    normalized = reason.strip()
    readable = _READABLE_FAILURE_REASONS.get(normalized)
    if readable is not None:
        return readable
    # Retry exhaustion now keeps the source error code in the summary.
    # Render that code with the same human-readable explanation as a direct
    # failure while retaining the detailed suffix for unknown codes.
    source_code = normalized.split(";", 1)[0].strip()
    return _READABLE_FAILURE_REASONS.get(source_code, normalized)
