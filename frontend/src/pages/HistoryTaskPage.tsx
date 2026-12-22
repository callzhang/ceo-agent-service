import { useEffect, useState } from "react";
import { Link, useParams } from "react-router-dom";

import { displayValue, getResource, type ManualWechatReplyStatus } from "../api/console";
import { ConsolePageLayout } from "../components/layout/ConsolePageLayout";
import { RecoveryPanel } from "../components/RecoveryPanel";
import { SnapshotBadge } from "../components/status/SnapshotBadge";
import { StatusBadge } from "../components/status/StatusBadge";
import { formatWorkbenchDateTime, parseWorkbenchTimestamp } from "../presentation";
import { previewText } from "./HistoryPage";

interface TaskRun { id: number; execution_generation: string; current: boolean; role: string; proposal_revision: number; turn_attempt: number; status: string; started_at: string; completed_at: string; runtime_attempts?: Array<{ id: number; url: string; runtime: string; status: string }> }
interface WechatReplyOutcome { manual_wechat_reply?: { status: ManualWechatReplyStatus } | null }
interface TaskAttempt extends WechatReplyOutcome { id: number; action: string; status: string; updated_at: string; summary: string; detail_url: string }
interface VerifiedAction {
  receipt_id: number;
  operation: string;
  response: string;
  verified_at: string;
  current: boolean;
}
interface TaskHistory {
  verified_actions?: VerifiedAction[];
  task: WechatReplyOutcome & { id: number; title: string; channel: string; sender: string; trigger_text: string; status: string; error: string; execution_generation: string; created_at: string; updated_at: string };
  runs: TaskRun[];
  attempts: TaskAttempt[];
}

const roleLabels: Record<string, string> = { consumer: "Consumer", audit: "Audit" };

function shortTime(value: string) {
  if (!value) return "";
  const date = parseWorkbenchTimestamp(value);
  return !date ? value : date.toLocaleString(undefined, { month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit" });
}

const actionLabels: Record<string, string> = {
  respond_calendar_event: "日历邀请", reply_to_message: "回复消息", send_direct_message: "发送私聊",
  send_message: "发送消息", send_group_message: "发送群消息", add_message_emoji: "添加表情",
  approve: "同意审批", reject: "拒绝审批", comment: "添加评论", send_file: "发送文件",
  request_review: "请求复核", create_doc_comment: "添加文档评论", prepare_reply: "准备回复",
};
const responseLabels: Record<string, string> = {
  accepted: "已接受", declined: "已拒绝", tentative: "暂定参加", needsAction: "待响应",
};

function VerifiedActions({ actions }: { actions: VerifiedAction[] }) {
  if (!actions.length) return null;
  return <section className="console-card" aria-label="已核验动作">
    <h2>已核验动作</h2>
    <p className="muted">以下为执行时核验的结果，后续变更以原平台为准。</p>
    <dl className="detail-definition-list">
      {[...actions].reverse().map((action, index) => {
        const time = formatWorkbenchDateTime(action.verified_at);
        return <div key={index}>
          <dt>{action.current ? "回执" : "历史回执"} #{action.receipt_id}</dt>
          <dd><strong>{[actionLabels[action.operation] || action.operation, responseLabels[action.response]].filter(Boolean).join(" · ")}</strong>
            {time && <> · <time dateTime={time.dateTime}>{time.label}</time></>}</dd>
        </div>;
      })}
    </dl>
  </section>;
}

/** One History record is a task; its attempts and runs are what happened to it. */
export function HistoryTaskPage() {
  const { taskId = "" } = useParams();
  return <HistoryTaskContent key={taskId} taskId={taskId} />;
}

function HistoryTaskContent({ taskId }: { taskId: string }) {
  const [history, setHistory] = useState<TaskHistory | null>(null);
  const [snapshot, setSnapshot] = useState("");
  const [error, setError] = useState("");
  const [refresh, setRefresh] = useState(0);

  useEffect(() => {
    const controller = new AbortController();
    setError("");
    getResource(`/api/console/history/tasks/${encodeURIComponent(taskId)}`, controller.signal)
      .then((response) => { if (controller.signal.aborted) return; setHistory(response.item as unknown as TaskHistory); setSnapshot(response.meta.snapshot_at); })
      .catch((reason: unknown) => { if (!controller.signal.aborted) setError(reason instanceof Error ? reason.message : "加载失败"); });
    return () => controller.abort();
  }, [taskId, refresh]);

  const task = history?.task;
  return (
    <ConsolePageLayout title="Task 历史" actions={<><SnapshotBadge timestamp={snapshot} /><Link className="secondary-button" to="/history">返回 History</Link></>}>
      {error && <div className="page-state page-state-error" role="alert">{error}</div>}
      {!history && !error && <div className="page-state" role="status">正在加载…</div>}
      {history && task && <>
        <section className="console-card">
          <div className="task-overview-meta"><StatusBadge value={task.status} />{task.manual_wechat_reply && <StatusBadge value={`wechat_draft_${task.manual_wechat_reply.status}`} />}<span>{task.channel}</span><span>{task.sender || "未提供"}</span></div>
          <h2>{task.title || `Task #${task.id}`}</h2>
          <dl className="detail-definition-list">
            <div><dt>内容</dt><dd>{previewText(task.trigger_text) || "未提供"}</dd></div>
            {task.error && !task.manual_wechat_reply && <div><dt>错误</dt><dd>{displayValue(task.error)}</dd></div>}
            <div><dt>创建</dt><dd>{shortTime(task.created_at)}</dd></div>
            <div><dt>最近更新</dt><dd>{shortTime(task.updated_at)}</dd></div>
          </dl>
          {task.channel !== "email" && <RecoveryPanel key={task.id} url={`/api/console/recovery/reply-task/${task.id}`} enabled={task.status === "failed" || task.status === "processing"} onChange={() => setRefresh((value) => value + 1)} />}
        </section>
        <VerifiedActions actions={history.verified_actions ?? []} />
        <section className="console-card" aria-label="处理结果">
          <h2>处理结果 · {history.attempts.length}</h2>
          <div className="history-row-list">
            {history.attempts.map((attempt) => <Link key={attempt.id} className="history-dense-row" to={attempt.detail_url} title={`Attempt #${attempt.id}`}>
              <span className="history-type-badge">Attempt</span>
              <span className="history-row-status"><StatusBadge value={attempt.manual_wechat_reply ? `wechat_draft_${attempt.manual_wechat_reply.status}` : attempt.status} /></span>
              <span className="history-row-actor">#{attempt.id}</span>
              <span className="history-row-content"><strong>{attempt.action}</strong>{attempt.summary && <span className="history-row-preview">{previewText(attempt.summary)}</span>}</span>
              <time dateTime={attempt.updated_at}>{shortTime(attempt.updated_at)}</time>
            </Link>)}
            {!history.attempts.length && <div className="page-state">还没有产生 Attempt。</div>}
          </div>
        </section>
        <section className="console-card" aria-label="执行过程">
          <h2>执行过程 · {history.runs.length}</h2>
          <div className="history-row-list">
            {history.runs.map((run) => <div key={run.id} className="history-dense-row" title={`Run #${run.id}`}>
              <span className="history-type-badge">{roleLabels[run.role] || run.role}</span>
              <span className="history-row-status"><StatusBadge value={run.status} /></span>
              <span className="history-row-actor">{run.current ? "当前代" : "历史代"}</span>
              <span className="history-row-content"><strong>修订 {run.proposal_revision} · 第 {run.turn_attempt + 1} 轮</strong><span className="history-row-preview">{run.execution_generation}</span><span className="trajectory-attempt-links">{run.runtime_attempts?.map((entry) => <Link key={entry.id} to={entry.url}>查看 {entry.runtime} 原生轨迹 · #{entry.id}</Link>)}</span></span>
              <time dateTime={run.started_at}>{shortTime(run.started_at)}</time>
            </div>)}
          </div>
        </section>
      </>}
    </ConsolePageLayout>
  );
}
