"""Calendar invitation follow-up from persisted, verified clarification sends."""
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json


@dataclass(frozen=True)
class Clarification:
    key: str
    receipt: int
    sent: datetime
    question: str
    replied: bool


def calendar_history(db):
    active = {row[0] for row in db.execute("""
        SELECT i.conversation_id FROM task_inputs i JOIN tasks t ON t.current_input_id=i.id
        WHERE i.channel='dingtalk' AND i.conversation_id GLOB 'calendar:*' AND t.status IN ('pending','processing')
    """)}
    messages = []
    for key, receipt, stamp, target, candidate, idx in db.execute("""
        WITH verified AS MATERIALIZED (
            SELECT id,created_at,target,agent_run_id,action_id,operation FROM action_receipts
            WHERE status='verified' AND operation IN ('send_direct_message','send_message','respond_calendar_event')
        )
        SELECT i.conversation_id, r.id, r.created_at, r.target, d.candidate_json, a.action_index
        FROM task_inputs i JOIN tasks t ON t.current_input_id=i.id
        JOIN runs u ON u.task_id=t.id
        JOIN verified r ON r.agent_run_id=u.id
        JOIN action_receipts a ON a.action_id=r.action_id AND a.action_index IS NOT NULL
        JOIN run_adopted_results d ON d.consumer_run_id=u.id
        WHERE i.channel='dingtalk' AND i.conversation_id GLOB 'calendar:*'
          AND r.operation IN ('send_direct_message','send_message')
          AND NOT EXISTS (SELECT 1 FROM verified response
              WHERE response.agent_run_id=u.id AND response.operation='respond_calendar_event'
               )
        ORDER BY r.id DESC
    """):
        actions = (json.loads(candidate).get("proposal") or {}).get("actions", [])
        if not 0 <= idx < len(actions):
            continue
        question = actions[idx]["payload"].get("content", "").split("\n反馈：")[0].strip()
        cid = json.loads(target).get("conversation_id")
        replied = bool(cid and db.execute("""
            SELECT 1 FROM task_inputs WHERE channel='dingtalk' AND conversation_id=?
              AND single_chat=1 AND created_at>? LIMIT 1
        """, (cid, stamp)).fetchone())
        sent = datetime.fromisoformat(stamp)
        if sent.tzinfo is None:
            sent = sent.replace(tzinfo=timezone.utc)
        messages.append(Clarification(key, receipt, sent, question[:500], replied))
    return active, messages


def followup_text(key, series, messages, now, start):
    """Return a stable revision per verified question, or None while waiting."""
    own = next((m for m in messages if m.key == key), None)
    context = []
    if own:
        imminent = start is not None and start <= now + timedelta(hours=2)
        if not own.replied and not imminent and now < own.sent + timedelta(hours=1):
            return None
        context.append(f"跟进本场已发询问 #{own.receipt}：{own.question}")
        if own.replied:
            context.append("会话已有后续消息，核实是否答复了本场问题。")
        context.append("核对邀请人的最新回复并作出本场参会决定。不要重复询问。")
    if series:
        related = [m for m in messages if m.key != key and m.key.startswith(f"calendar:{series}_")]
        context.append("这是重复日程，仅处理本场。复用系列已有沟通，不重复询问同一问题。")
        context.extend(f"同系列已发询问：{m.question}" for m in related[:3])
    return "\n".join(context)
