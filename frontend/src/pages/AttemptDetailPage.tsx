import { ApprovalOverview, executionStatusLabels } from "../components/approval/ApprovalOverview";
import { AutomaticRepairCard } from "../components/repair/AutomaticRepairCard";
import { useCallback, useEffect, useRef, useState, type FormEvent } from "react";
import { Link, useParams } from "react-router-dom";

import { checkOperatorReminder, closeOperatorReminder, command, ConsoleApiError, displayValue, undoOperatorReminder } from "../api/console";
import { getAttemptDetail, getAttemptTrigger, type AttemptConsumerResult, type AttemptDetail, type AttemptEmail, type AttemptMetadata, type AttemptRuntimeEntry, type AttemptToolUse } from "../api/attempts";
import { SummaryText } from "../components/data/SummaryText";
import { ConsolePageLayout } from "../components/layout/ConsolePageLayout";
import { SnapshotBadge } from "../components/status/SnapshotBadge";
import { StatusBadge } from "../components/status/StatusBadge";
import { RecoveryPanel } from "../components/RecoveryPanel";
import { CopyWechatReply } from "../components/WechatReplyDrafts";
import { formatWorkbenchDateTime } from "../presentation";

function DetailSection({ title, value, className = "" }: { title: string; value: unknown; className?: string }) {
  return <section className={`console-card attempt-detail-section ${className}`}><h2>{title}</h2><SummaryText value={displayValue(value)} lines={5} /></section>;
}

function ReviewBlock({ title, value, className = "", lines = 5 }: { title: string; value: unknown; className?: string; lines?: number }) {
  return <section className={`attempt-review-block ${className}`}><h2>{title}</h2><SummaryText value={displayValue(value)} lines={lines} /></section>;
}

function TriggerBlock({ detail }: { detail: AttemptDetail }) {
  const [trigger, setTrigger] = useState(detail.trigger);
  useEffect(() => {
    setTrigger(detail.trigger);
    if (!detail.trigger.source_url) return;
    const controller = new AbortController();
    getAttemptTrigger(String(detail.id), controller.signal).then(({ item }) => {
      if (!controller.signal.aborted) setTrigger(item);
    }).catch(() => {
      if (!controller.signal.aborted) setTrigger({ title: "Trigger", text: "原消息读取失败，请稍后刷新重试。" });
    });
    return () => controller.abort();
  }, [detail.id, detail.trigger.source_url, detail.trigger.title, detail.trigger.text]);
  return <ReviewBlock title={trigger.title} value={trigger.text} />;
}

function ManualWechatReply({ reply }: { reply: NonNullable<AttemptDetail["manual_wechat_reply"]> }) {
  const sentTime = formatWorkbenchDateTime(reply.sent_at);
  return <section className="attempt-review-block wechat-manual-reply" aria-labelledby="wechat-manual-reply-title">
    <h2 id="wechat-manual-reply-title">微信回复草稿</h2>
    <StatusBadge value={`wechat_draft_${reply.status}`} />
    <p className="wechat-reply-text">{reply.reply_text}</p>
    {reply.status === "pending" && <CopyWechatReply key={reply.id} text={reply.reply_text} />}
    {reply.status === "sent" && <dl className="attempt-email-grid">
      <div><dt>微信消息 ID</dt><dd>{reply.message_id}</dd></div>
      <div><dt>发送时间</dt><dd><time dateTime={sentTime?.dateTime || reply.sent_at}>{sentTime?.label || reply.sent_at}</time></dd></div>
    </dl>}
  </section>;
}

function SystemExecutionProgress({ detail }: { detail: AttemptDetail }) {
  const execution = detail.system_execution;
  if (!execution) return null;
  const delivery = execution.verified_wechat_delivery;
  const planLabel = delivery ? "原始方案" : execution.is_current ? "当前方案" : "历史方案";
  const executionRecord = <>
    <p>{planLabel} · 第 {execution.stage_index + 1} 阶段 · {executionStatusLabels[execution.status] || execution.status}</p>
    <p>已核验 {execution.verified_actions} / {execution.total_actions} 项动作</p>
    {execution.summary && <p>{execution.summary}</p>}
    {Boolean(execution.error.code || execution.error.source_code) && <details><summary>执行问题详情</summary><pre>{JSON.stringify(execution.error, null, 2)}</pre></details>}
    <ol>{execution.actions.map((action) => <li key={action.action_index}>
      <strong>{action.description || action.operation}</strong>
      <p>{executionStatusLabels[action.status] || action.status}</p>
      {Object.keys(action.result).length > 0 && !action.receipt && <details><summary>动作核验详情</summary><pre>{JSON.stringify(action.result, null, 2)}</pre></details>}
      {action.receipt && <details><summary>已核验回执</summary><p>{action.receipt.external_action_key}</p><pre>{JSON.stringify(action.receipt.provider_result, null, 2)}</pre></details>}
    </li>)}</ol>
  </>;
  return <section className="console-card attempt-detail-section" aria-label="系统执行进度">
    <h2>系统执行进度</h2>
    {delivery ? <>
      <p><strong>微信回复已发送并核验</strong></p>
      <dl>
        <div><dt>微信消息 ID</dt><dd>{delivery.message_id}</dd></div>
        <div><dt>发送时间</dt><dd><time dateTime={delivery.sent_at}>{delivery.sent_at}</time></dd></div>
      </dl>
      <details><summary>原始系统执行记录</summary>{executionRecord}</details>
    </> : executionRecord}
  </section>;
}

function HistoricalAttempt({ detail }: { detail: AttemptDetail }) {
  const original = detail.historical_attempt;
  if (!original) return null;
  return <section className="console-card attempt-detail-section">
    <details><summary>原始处理记录（历史）</summary>
      <p>当前结果来自后续处理。以下保留最初这次处理的状态和问题。</p>
      <p>原始状态：<StatusBadge value={original.status} /></p>
      {original.error && <p>原始问题：{original.error}</p>}
      {original.session_url && <Link to={original.session_url}>查看原始 Agent 记录</Link>}
      {Boolean(original.resolution) && <details><summary>原始收口证据</summary><pre>{typeof original.resolution === "string" ? original.resolution : JSON.stringify(original.resolution, null, 2)}</pre></details>}
    </details>
  </section>;
}

type AuditParts = {
  reviewerFeedback: string;
  originalAmbiguity: string;
  summary: string;
};

function parseAuditExplanation(text: string): AuditParts {
  const source = String(text || "").trim();
  if (!source) return { reviewerFeedback: "", originalAmbiguity: "", summary: "" };
  const sections = new Map<string, string>();
  const heading = /(?:^|\n)\s*(Reviewer feedback|Original ambiguity summary|Suggested response):\s*/gi;
  let match: RegExpExecArray | null;
  let previousEnd = 0;
  let previousKey = "";
  while ((match = heading.exec(source)) !== null) {
    if (previousKey) sections.set(previousKey, source.slice(previousEnd, match.index).trim());
    previousKey = match[1].toLowerCase();
    previousEnd = heading.lastIndex;
  }
  if (previousKey) sections.set(previousKey, source.slice(previousEnd).trim());

  const rawFeedback = sections.get("reviewer feedback") || "";
  const reviewerFeedback = rawFeedback
    .replace(/^Human decision for source attempt #\d+:\s*/i, "")
    .trim();
  const originalAmbiguity = sections.get("original ambiguity summary") || "";
  const suggestedResponse = sections.get("suggested response") || "";
  const summary = !sections.size
    ? source
    : [suggestedResponse && !/^reviewed_message_reply$/i.test(suggestedResponse) ? suggestedResponse : ""]
      .filter(Boolean)
      .join("\n");
  return { reviewerFeedback, originalAmbiguity, summary };
}

function AuditExplanation({ detail }: { detail: AttemptDetail }) {
  const parts = parseAuditExplanation(detail.audit_explanation.text);
  const conclusion = detail.status.message || "当前没有新的外部动作需要执行，事项已收口。";
  return <section className="attempt-review-block attempt-audit-section attempt-audit-readable">
    <h2>{detail.audit_explanation.title || "审计说明"}</h2>
    <dl>
      <div><dt>审计结论</dt><dd>{conclusion}</dd></div>
      {parts.reviewerFeedback && <div><dt>人工决定</dt><dd>{parts.reviewerFeedback}</dd></div>}
      {parts.originalAmbiguity && <div><dt>原始疑点</dt><dd>{parts.originalAmbiguity}</dd></div>}
      {parts.summary && <div>
        <dt>{detail.system_execution?.verified_wechat_delivery ? "原始审计摘要" : "审计摘要"}</dt>
        <dd>{parts.summary}</dd>
      </div>}
    </dl>
  </section>;
}

type ConsumerMetricName = "confidence" | "information_completeness" | "rule_coverage" | "risk";
type ConsumerMetricTone = "good" | "warning" | "bad" | "neutral";

function consumerMetricTone(name: ConsumerMetricName, value: string): ConsumerMetricTone {
  const normalized = String(value || "").trim().toLowerCase();
  if (!normalized || normalized === "—" || normalized === "未提供") return "neutral";

  if (name === "risk") {
    if (normalized === "low" || normalized === "低") return "good";
    if (normalized === "medium" || normalized === "中" || normalized === "moderate") return "warning";
    if (normalized === "high" || normalized === "高") return "bad";
    return "neutral";
  }

  const percent = Number.parseFloat(normalized.replace("%", ""));
  if (!Number.isFinite(percent)) return "neutral";
  if (percent >= 80) return "good";
  if (percent >= 50) return "warning";
  return "bad";
}

function ConsumerMetric({ name, value }: { name: ConsumerMetricName; value: string }) {
  return <div className={`attempt-metadata-item attempt-consumer-metric attempt-consumer-metric-${consumerMetricTone(name, value)}`}>
    <span>{name}</span>
    <strong>{value}</strong>
  </div>;
}

function ConsumerResult({ result, showScores }: { result: AttemptConsumerResult; showScores: boolean }) {
  const currentRun = result.current_run;
  const currentLabel = currentRun
    ? `新 Consumer run${currentRun.id === null ? "" : ` #${currentRun.id}`}`
    : "";
  const currentStatus = currentRun?.status === "running" ? "运行中" : "等待中";
  return <>
    {showScores && <>
    <ConsumerMetric name="confidence" value={result.confidence} />
    <ConsumerMetric name="information_completeness" value={result.information_completeness} />
    <ConsumerMetric name="rule_coverage" value={result.rule_coverage} />
    <ConsumerMetric name="risk" value={result.risk} />
    </>}
    {result.error_reason && <div className="attempt-metadata-item"><span>Consumer error</span><strong>{result.error_reason}</strong></div>}
    {currentRun && <div className="attempt-metadata-item"><span>{currentLabel}</span><strong>{currentStatus}</strong></div>}
  </>;
}

function HumanDecisionBasis({ detail }: { detail: AttemptDetail }) {
  const decision = detail.human_decision;
  if (!decision) return null;
  const basis = decision.basis;
  const factList = (items: Array<{ assertion: string; references: string[] }>) => items.map((item) => <li key={`${item.assertion}-${item.references.join(",")}`}>{item.assertion}{item.references.length > 0 && <small>依据：{item.references.join("、")}</small>}</li>);
  return <section className="console-card attempt-decision-basis" aria-label="人工判断依据">
    <h2>这次要你决定什么</h2>
    <p>{decision.reason}</p>
    <h3>已核验事实</h3><ul>{factList(basis.verified_facts)}</ul>
    <h3>适用规则</h3><ul>{factList(basis.rule_evidence)}</ul>
    <h3>风险与规则覆盖</h3><p>{basis.quality_explanation}</p>
    <h3>外部操作状态</h3><ul>{factList(basis.no_external_action_evidence)}</ul>
    <h3>结论</h3><p>{basis.conclusion}</p>
    {decision.authorization_plan && <><h3>本次授权范围</h3><p>{decision.authorization_plan.summary}</p><h4>可能影响</h4><ul>{decision.authorization_plan.side_effects.map((item) => <li key={item}>{item}</li>)}</ul><h4>不会执行</h4><ul>{decision.authorization_plan.will_not_do.map((item) => <li key={item}>{item}</li>)}</ul><h4>执行后核验</h4><ul>{decision.authorization_plan.readback.map((item) => <li key={item}>{item}</li>)}</ul></>}
  </section>;
}

function OperatorReminderPanel({ detail, refresh }: { detail: AttemptDetail; refresh: () => Promise<void> }) {
  const [note, setNote] = useState("");
  const [minutesUrl, setMinutesUrl] = useState("");
  const [working, setWorking] = useState(false);
  const [result, setResult] = useState("");
  const [failed, setFailed] = useState(false);
  const reminder = detail.operator_reminder;
  if (!reminder) return null;
  const id = String(detail.id);
  const token = reminder.events.at(-1)?.token;

  async function update(action: "close" | "undo" | "check") {
    setWorking(true);
    setResult("");
    setFailed(false);
    try {
      if (action === "check") {
        const status = await checkOperatorReminder(id, minutesUrl);
        setResult(status.closed ? "已根据原系统证据关闭提醒。" : "原系统暂未确认办结，提醒继续保留。");
      } else if (action === "close") {
        await closeOperatorReminder(id, note);
        setNote("");
        setResult("已关闭提醒。");
      } else if (token) {
        await undoOperatorReminder(id, token);
        setResult("提醒已恢复。");
      }
      await refresh();
    } catch (error) {
      setFailed(true);
      setResult(error instanceof Error ? error.message : "提醒更新失败");
    } finally {
      setWorking(false);
    }
  }

  return <section className="console-card attempt-decision-card" aria-label="待本人处理提醒">
    <h2>{reminder.open ? "待本人处理" : "提醒记录"}</h2>
    {reminder.open && <>
      <label htmlFor="operator-reminder-note">关闭备注（可选）</label>
      <textarea id="operator-reminder-note" maxLength={500} value={note} onChange={(event) => setNote(event.target.value)} />
      {reminder.accepts_minutes && <details>
        <summary>提供相关会议纪要</summary>
        <label htmlFor="operator-reminder-minutes">钉钉听记链接</label>
        <input id="operator-reminder-minutes" type="url" maxLength={512} value={minutesUrl} onChange={(event) => setMinutesUrl(event.target.value)} />
      </details>}
      <div className="attention-links">
        <button type="button" className="secondary-button" disabled={working} onClick={() => void update("close")}>关闭提醒</button>
        {reminder.checkable && <button type="button" className="secondary-button" disabled={working} onClick={() => void update("check")}>核对处理结果</button>}
      </div>
    </>}
    {reminder.can_undo && token && <button type="button" className="secondary-button" disabled={working} onClick={() => void update("undo")}>撤销关闭</button>}
    {result && <p role={failed ? "alert" : "status"}>{result}</p>}
    {reminder.events.length > 0 && <ol aria-label="提醒处理历史">
      {reminder.events.map((event, index) => <li key={`${index}-${event.at}`}>
        {event.at} · {event.action === "reopen" ? "本人撤销关闭" : event.method === "manual" ? "本人关闭" : `${event.source}核对后关闭`}
        {event.message && <p>{event.message}</p>}
        {event.url && <a href={event.url}>查看处理依据</a>}
      </li>)}
    </ol>}
  </section>;
}

function MetadataGrid({ rows, consumerResult, showScores = true }: { rows: AttemptMetadata[]; consumerResult?: AttemptConsumerResult; showScores?: boolean }) {
  return <section className="console-card attempt-metadata-card" aria-label="指标">
    <div className="attempt-metadata-grid">
      {rows.map((row) => <div className="attempt-metadata-item" key={row.label}><span>{row.label}</span><strong>{row.value || "未记录"}</strong></div>)}
      {consumerResult && <ConsumerResult result={consumerResult} showScores={showScores} />}
    </div>
  </section>;
}

type FileReadSummary = { path: string; range: string };

// A command_execution call is a raw shell invocation, usually wrapped in
// `/bin/zsh -lc "..."`. When that command only viewed a file (sed/cat/head/
// tail, no pipe or redirection into something else), showing the wrapper,
// the full JSON args and the entire file content back is exactly what
// Derek asked to stop seeing: the one fact worth keeping is which file, and
// which lines. Best-effort only - anything that does not match a known
// read shape keeps the full command/args/output rendering below.
function unwrapShellInvocation(command: string): string {
  const wrapped = command.match(/^\/bin\/(?:zsh|bash|sh)\s+-\S*c\s+(["'])([\s\S]*)\1$/);
  return wrapped ? wrapped[2] : command;
}

function parseFileReadCommand(command: string): FileReadSummary | null {
  const inner = unwrapShellInvocation(command).trim();
  if (/[|;&><]/.test(inner)) return null; // piped or redirected: not a plain read

  let match = inner.match(/^sed\s+-n\s+(["'])(\d+)(?:,(\d+|\$))?p\1\s+(\S+)$/);
  if (match) return { path: match[4], range: match[3] ? `${match[2]}-${match[3]}` : match[2] };

  match = inner.match(/^cat\s+(\S+)$/);
  if (match) return { path: match[1], range: "全文" };

  match = inner.match(/^head\s+(?:-n\s*)?-?(\d+)\s+(\S+)$/);
  if (match) return { path: match[2], range: `1-${match[1]}` };

  match = inner.match(/^tail\s+(?:-n\s*)?-?(\d+)\s+(\S+)$/);
  if (match) return { path: match[2], range: `末 ${match[1]} 行` };

  return null;
}

function isPlainObject(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

// An MCP tool result is `{content: [{type: "text", text: "<json-or-plain>"}], ...}`
// - the actual return value only ever reaches the page JSON-encoded a second
// time, inside that text field. Some servers also attach `structured_content`
// (or `structuredContent`), the same value already decoded once. Rendering
// the envelope as-is is what turned "结果" into a wall of \n and \" escapes;
// unwrapping it to the one value a person would actually want to read is the
// whole fix.
function unwrapToolResultEnvelope(value: unknown): unknown {
  if (!isPlainObject(value)) return value;
  const structured = value.structured_content ?? value.structuredContent;
  if (structured !== undefined) return structured;
  const content = value.content;
  if (Array.isArray(content)) {
    const texts = content
      .filter((item): item is { text: string } => isPlainObject(item) && typeof item.text === "string")
      .map((item) => item.text);
    if (texts.length > 0) {
      const joined = texts.join("\n");
      try {
        return JSON.parse(joined);
      } catch {
        return joined;
      }
    }
  }
  return value;
}

// Args/output arrive as either an already-parsed object (args, usually) or a
// JSON string the backend pre-serialized with indentation baked in (output,
// always - see app/codex_history.py). Either way the goal is the same: one
// readable, indented value, or the original text untouched when it was never
// JSON to begin with (plain command stdout, a truncated string cut mid-JSON).
function formatToolPayload(raw: unknown, { unwrapResult = false }: { unwrapResult?: boolean } = {}): string {
  let parsed = raw;
  if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return "未提供";
    try {
      parsed = JSON.parse(trimmed);
    } catch {
      return raw; // not JSON (plain text output, or truncated mid-string) - show as-is
    }
  }
  if (unwrapResult) parsed = unwrapToolResultEnvelope(parsed);
  if (typeof parsed === "string") return parsed || "未提供";
  if (parsed === null || parsed === undefined) return "未提供";
  try {
    return prettyPrintPreservingNewlines(parsed);
  } catch {
    return displayValue(parsed);
  }
}

// JSON.stringify escapes a real newline inside a string value as the two
// characters \n - correct JSON, unreadable when that string is a multi-line
// script or a long paragraph (a "code" argument to a REPL tool, for one).
// This mirrors JSON.stringify(value, null, 2) except a string containing a
// newline is written with its real line breaks instead of escaped - no
// longer strictly valid JSON, but nothing here is fed back into a parser;
// it only has to be read.
function prettyPrintPreservingNewlines(value: unknown, indent = 0): string {
  const pad = "  ".repeat(indent);
  const childPad = "  ".repeat(indent + 1);
  if (typeof value === "string") {
    if (!value.includes("\n")) return JSON.stringify(value);
    return value.split("\n").map((line) => childPad + line).join("\n");
  }
  if (value === null || typeof value !== "object") return JSON.stringify(value);
  if (Array.isArray(value)) {
    if (value.length === 0) return "[]";
    const items = value.map((item) => childPad + prettyPrintPreservingNewlines(item, indent + 1));
    return `[\n${items.join(",\n")}\n${pad}]`;
  }
  const keys = Object.keys(value as Record<string, unknown>);
  if (keys.length === 0) return "{}";
  const items = keys.map((key) => {
    const rendered = prettyPrintPreservingNewlines((value as Record<string, unknown>)[key], indent + 1);
    // Only a multi-line string breaks onto its own line (it starts with
    // childPad, having no quote/brace/bracket of its own); a nested object
    // or array keeps the usual `"key": {` on one line.
    const isMultilineString = rendered.startsWith(childPad);
    return `${childPad}${JSON.stringify(key)}:${isMultilineString ? "\n" : " "}${rendered}`;
  });
  return `{\n${items.join(",\n")}\n${pad}}`;
}

// Tool names in every call this console has seen follow the same RPC verb
// convention their own authors use - `get_x`/`list_x`/`user_get` versus
// `upload_x`/`unsubscribe_x`/`send_x` - so splitting on that verb is reading
// a name the tool's own author chose, not inventing a business rule. Nothing
// here can know for certain a given MCP server's tool had no side effect;
// a name this doesn't recognize (an eval/REPL tool, for one - it could do
// anything) defaults to 动作 rather than being called safe. A recognized
// file view (see parseFileReadCommand) is always 信息查询.
const QUERY_VERBS = new Set(["get", "list", "search", "read", "find", "fetch", "check", "view", "query", "describe"]);
const ACTION_VERBS = new Set(["upload", "create", "update", "delete", "remove", "send", "unsubscribe", "execute", "mark", "submit", "write", "set", "cancel", "confirm", "reject", "approve", "publish", "post", "run"]);

function isQueryToolUse(use: AttemptToolUse, fileRead: FileReadSummary | null): boolean {
  if (fileRead) return true;
  if (use.tool === "command_execution") return false; // shell command we couldn't read structurally
  const tokens = use.tool.toLowerCase().split(/[_.-]/).filter(Boolean);
  if (tokens.some((token) => ACTION_VERBS.has(token))) return false;
  return tokens.some((token) => QUERY_VERBS.has(token));
}

function ToolUseItem({ use, fileRead }: { use: AttemptToolUse; fileRead: FileReadSummary | null }) {
  if (fileRead) return <p className="attempt-tool-use-read">读取 <code>{fileRead.path}</code>{fileRead.range !== "全文" && <span> 第 {fileRead.range} 行</span>}</p>;
  if (use.tool === "command_execution") {
    // title, source and args.command are the same shell string three times
    // over - args is never anything but {command, cwd?} for this tool, so
    // there is no separate "参数" worth a JSON block; show the command once.
    const args = isPlainObject(use.args) ? use.args : {};
    const command = typeof args.command === "string" ? args.command : (use.title || use.tool);
    const cwd = typeof args.cwd === "string" ? args.cwd : typeof args.path === "string" ? args.path : "";
    return <article className="attempt-tool-use attempt-tool-use-command"><pre className="attempt-command-line"><code>{command}</code></pre>{cwd && <p className="attempt-tool-use-cwd">工作目录：<code>{cwd}</code></p>}<dl><div><dt>结果</dt><dd><SummaryText value={formatToolPayload(use.output, { unwrapResult: true })} lines={6} /></dd></div></dl></article>;
  }
  return <article className="attempt-tool-use"><header><strong>{use.title || use.tool || "未命名调用"}</strong>{use.source && <small>{use.source}</small>}</header>{use.relevance && <p className="attempt-tool-use-relevance">{use.relevance}</p>}<dl><div><dt>参数</dt><dd><SummaryText value={formatToolPayload(use.args)} lines={4} /></dd></div><div><dt>结果</dt><dd><SummaryText value={formatToolPayload(use.output, { unwrapResult: true })} lines={6} /></dd></div></dl></article>;
}

function ToolUseList({ uses }: { uses: AttemptToolUse[] }) {
  if (!uses.length) return <p className="page-state">这一段没有留下可读的调用记录。</p>;
  const queries: Array<{ use: AttemptToolUse; index: number; fileRead: FileReadSummary | null }> = [];
  const actions: Array<{ use: AttemptToolUse; index: number; fileRead: FileReadSummary | null }> = [];
  uses.forEach((use, index) => {
    const fileRead = use.tool === "command_execution" ? parseFileReadCommand(use.title || "") : null;
    (isQueryToolUse(use, fileRead) ? queries : actions).push({ use, index, fileRead });
  });
  return <>
    {queries.length > 0 && <div className="attempt-tool-use-group"><h4>信息查询<span>{queries.length}</span></h4><ol className="attempt-tool-use-list">{queries.map(({ use, index, fileRead }) => <li key={`${use.call_id}-${index}`}><ToolUseItem use={use} fileRead={fileRead} /></li>)}</ol></div>}
    {actions.length > 0 && <div className="attempt-tool-use-group"><h4>动作<span>{actions.length}</span></h4><ol className="attempt-tool-use-list">{actions.map(({ use, index, fileRead }) => <li key={`${use.call_id}-${index}`}><ToolUseItem use={use} fileRead={fileRead} /></li>)}</ol></div>}
  </>;
}

type RuntimeBatch = {
  key: string;
  entries: AttemptRuntimeEntry[];
};

function groupRuntimeAttempts(entries: AttemptRuntimeEntry[]): RuntimeBatch[] {
  const batches: RuntimeBatch[] = [];
  const byKey = new Map<string, RuntimeBatch>();
  entries.forEach((entry, index) => {
    const key = entry.execution_generation || `legacy-${entry.proposal_revision}-${entry.role}-${index}`;
    let batch = byKey.get(key);
    if (!batch) {
      batch = { key, entries: [] };
      byKey.set(key, batch);
      batches.push(batch);
    }
    batch.entries.push(entry);
  });
  return batches;
}

function ProcessingPanel({ detail }: { detail: AttemptDetail }) {
  const recordedCalls = detail.agent_sessions.length ? [] : detail.tool_uses;
  const processCount = detail.runtime_attempts.length + recordedCalls.length;
  const runtimeBatches = groupRuntimeAttempts(detail.runtime_attempts);
  if (!processCount && !detail.context_only_info) return null;
  return <section className="console-card attempt-process-card" aria-label="处理过程">
    <div className="attempt-process-header"><div><h2>处理历史</h2><p>一个处理批次包含方案生成和方案审核；只有审核要求修改，才会进入下一轮。</p></div>{processCount > 0 && <span>{runtimeBatches.length || processCount} 个处理批次</span>}</div>
    {detail.runtime_attempts.length > 0 && <p className="attempt-process-count">{runtimeBatches.length} 个处理批次；{detail.runtime_attempts.length} 个内部运行记录；历史重试不会等同于重复发送。</p>}
    {detail.context_only_info && <div className="attempt-process-context"><span>上下文说明</span><SummaryText value={detail.context_only_info} lines={4} /></div>}
    {recordedCalls.length > 0 && <div className="attempt-process-subsection"><ToolUseList uses={recordedCalls} /></div>}
    {runtimeBatches.length > 0 && <div className="attempt-process-subsection"><div className="attempt-process-batches">{runtimeBatches.map((batch, index) => {
      const latest = index === runtimeBatches.length - 1;
      const roles = [...new Set(batch.entries.map((entry) => entry.role === "audit" ? "审计" : entry.role === "consumer" ? "Consumer" : "系统"))].join(" + ");
      return <details className="attempt-process-batch" key={batch.key} open={latest}>
        <summary><span>{latest ? "当前批次" : `历史批次 ${index + 1}`}</span><small>{roles} · {batch.entries.length} 次内部运行</small></summary>
        <div className="attempt-runtime-list">{batch.entries.map((entry, entryIndex) => <RuntimeEntry entry={entry} key={`${entry.run_id}-${entry.attempt_number}-${entry.role}-${entryIndex}`} />)}</div>
      </details>;
    })}</div></div>}
  </section>;
}

function EmailContext({ email }: { email: AttemptEmail | null }) {
  if (!email) return null;
  const receipt = email.unsubscribe;
  const rows = [
    ["主题", email.subject],
    ["发件人", email.sender],
    ["收件时间", email.received_at],
    ["所在文件夹", email.folder],
    ["邮箱账号", email.account_id],
    ["Message-ID", email.rfc_message_id],
    ["动作", email.action_type],
    ["分类", email.category],
    ["退订入口来源", email.candidate_source],
  ].filter(([, value]) => value);
  return <section className="console-card attempt-email-card"><div className="execution-detail-list-header"><div><h2>关联邮件</h2><p>这条 Attempt 处理的邮件，以及本次运行记录的页面证据。</p></div></div><dl className="attempt-email-grid">{rows.map(([label, value]) => <div key={label}><dt>{label}</dt><dd>{value}</dd></div>)}</dl>{email.action_type === "unsubscribe" && !receipt?.result_text && <p className="muted">{receipt?.reused_receipt ? "本次复用既有终态回执，未重新读取页面。" : "本次运行未记录页面文本。"}</p>}{receipt && <div className="attempt-email-receipt"><h3>本次退订运行结果</h3><dl className="attempt-email-grid"><div><dt>结果</dt><dd>{receipt.outcome}</dd></div><div><dt>依据</dt><dd>{receipt.evidence}</dd></div>{receipt.error_code && <div><dt>错误</dt><dd>{receipt.error_code}</dd></div>}{receipt.operation && <div><dt>操作</dt><dd>{receipt.operation}</dd></div>}<div><dt>开始</dt><dd>{receipt.started_at}</dd></div><div><dt>结束</dt><dd>{receipt.completed_at}</dd></div></dl>{receipt.result_text && <p className="attempt-email-observation">{receipt.result_text}</p>}{receipt.steps.length > 0 && <ol className="attempt-email-steps">{receipt.steps.map((step) => <li key={step.sequence}><strong>{step.operation}</strong><span>{step.state}</span></li>)}</ol>}</div>}</section>;
}

function RuntimeEntry({ entry }: { entry: AttemptRuntimeEntry }) {
  const isAudit = entry.role === "audit";
  const phase = isAudit ? "方案审核" : entry.role === "consumer" ? "方案生成" : "系统处理";
  const description = isAudit
    ? "审核同一批次中的候选方案、边界和对外动作；只有要求修改时才会形成下一轮。"
    : "根据当前消息和已知上下文形成候选方案，随后由 Audit 在同一批次中审核。";
  const retry = entry.turn_attempt > 0 ? ` · 第 ${entry.turn_attempt + 1} 次尝试` : "";
  const failureDescriptions: Record<string, string> = {
    service_restart_before_effect: "服务在产生外部动作前重启，之后可继续恢复。",
    runtime_capability_missing: "当前运行环境缺少所需能力，未执行外部动作。",
    runtime_route_unavailable: "当前运行路由不可用，系统等待后续恢复。",
    claude_provider_error: "Claude 提供方返回了错误；打开原生运行记录可查看完整诊断。",
    codex_result_missing: "Agent 没有返回可验证结果。",
    audit_recovery_candidate_invalid: "审计恢复结果无法验证，未执行外部动作。",
    runtime_unclassified: "运行环境没有返回可验证结果，系统进行了恢复或重试。",
  };
  const failureText = entry.failure_code ? (failureDescriptions[entry.failure_code] || entry.failure_code) : "";
  const unavailableText = entry.session_available && !entry.session_url
    ? "原生过程记录可读；当前页面暂不支持打开此 Runtime 的过程。"
    : entry.native_reason === "friday_artifact_remote"
    ? "Friday 原生 Artifact 位于远端，当前页面无法读取过程。"
    : entry.native_reason === "native_session_not_started"
      ? "这一步未建立原生会话。"
      : "原生过程记录不可用，无法确认这一步的工具调用。";
  return <article className="attempt-runtime-entry"><div className="attempt-runtime-heading"><div><strong>{phase} · 第 {entry.proposal_revision + 1} 轮{retry}</strong><p>{description}</p></div><span aria-label="业务运行状态">业务运行 <StatusBadge value={entry.run_status} /></span></div><dl className="attempt-runtime-grid"><div><dt>运行时调用</dt><dd aria-label="运行时调用状态"><StatusBadge value={entry.status} /></dd></div>{failureText && <div><dt>结果说明</dt><dd>{failureText}</dd></div>}{entry.effect_started_at && <div><dt>开始外部动作</dt><dd>{entry.effect_started_at}</dd></div>}</dl>{entry.session_url ? <Link className="agent-log-button" to={entry.session_url}>查看这一步的 Agent 记录</Link> : <p className="muted">{unavailableText}</p>}</article>;
}

function ExecutionDetail({ detail, role, snapshot }: { detail: AttemptDetail; role: "consumer" | "audit"; snapshot: string }) {
  const isAudit = role === "audit";
  const roleLabel = isAudit ? "Audit" : "Consumer";
  const title = isAudit ? "审计过程" : "处理过程";
  const explanation = isAudit
    ? "这里只展示审计 Agent 对方案、边界和对外动作的核验记录。"
    : "这里只展示处理 Agent 形成方案的记录。";
  const entries = detail.runtime_attempts.filter((entry) => entry.role === role);
  const session = detail.agent_sessions.find((item) => item.role === role);

  return <ConsolePageLayout title={`${title} · ${roleLabel}`} actions={<>{session && <Link className="agent-log-button" to={session.url}>查看 Agent 记录</Link>}<SnapshotBadge timestamp={snapshot} /><Link className="secondary-button" to={`/attempts/${detail.id}`}>返回 Attempt</Link></>}>
    <section className="console-card execution-detail-overview">
      <div><p className="eyebrow">ATTEMPT #{detail.id}</p><h2>执行概览</h2><p>{explanation}</p></div>
      <StatusBadge value={detail.status.raw} />
    </section>
    <section className="console-card execution-detail-context">
      <span>{detail.conversation.label}：<strong>{detail.conversation.title || "未记录"}</strong></span>
      <span>触发人：<strong>{detail.conversation.trigger_sender || "未提供"}</strong></span>
      {!session && <span className="muted">本次执行的原生 Agent 过程不可用；详情请查看各运行步骤。</span>}
    </section>
    <section className="console-card execution-detail-list" aria-label={`${roleLabel} 执行记录`}>
      <div className="execution-detail-list-header"><div><h2>执行步骤</h2><p>每一条代表一轮处理或一次重试；它们不会自动等同于重复发送。</p></div><span>{entries.length} 个步骤</span></div>
      {entries.length ? <div className="attempt-runtime-list">{entries.map((entry, index) => <RuntimeEntry entry={entry} key={`${entry.proposal_revision}-${entry.turn_attempt}-${index}`} />)}</div> : <p className="page-state">没有可展示的{roleLabel}执行记录。</p>}
    </section>
  </ConsolePageLayout>;
}

function References({ references }: { references: AttemptDetail["references"] }) {
  if (!references.length) return null;
  return <section className="console-card attempt-references-card"><h2>参考资料</h2><ul>{references.map((reference, index) => <li key={`${reference.title}-${reference.source}-${index}`}><strong>{reference.title || reference.source || "未命名资料"}</strong>{reference.source && reference.source !== reference.title && <span>{reference.source}</span>}{reference.relevance && <small>{reference.relevance}</small>}</li>)}</ul></section>;
}

function FeedbackEvents({ events }: { events: AttemptDetail["feedback"]["events"] }) {
  if (!events.length) return null;
  return <section className="feedback-iteration-section"><h3>对方反馈</h3><div className="attempt-feedback-event-list">{events.map((event, index) => <article key={`${event.received_at}-${index}`}><dl className="feedback-iteration-values"><div><dt>对方反馈（1-5星）</dt><dd>{event.rating_stars || event.rating_label || "未提供"}</dd></div><div><dt>对方反馈内容</dt><dd className="feedback-iteration-text">{event.comment || "未填写内容"}</dd></div></dl>{(event.source || event.received_at) && <div className="attempt-feedback-event-meta">{event.source && <span>来源：{event.source}</span>}{event.received_at && <time>{event.received_at}</time>}</div>}</article>)}</div></section>;
}

function FeedbackPanel({ detail, onSaved }: { detail: AttemptDetail; onSaved: (message: string) => void }) {
  const [feedback, setFeedback] = useState(detail.feedback.reviewer_feedback === "未提供" ? "" : detail.feedback.reviewer_feedback);
  const [correctedReply, setCorrectedReply] = useState(detail.feedback.corrected_reply === "未提供" ? "" : detail.feedback.corrected_reply);
  const [saving, setSaving] = useState(false);
  const submit = async (event: FormEvent) => {
    event.preventDefault();
    setSaving(true);
    try {
      const result = await command(detail.feedback.feedback_url, { feedback, corrected_reply: correctedReply });
      onSaved(result.message);
    } catch (error) {
      onSaved(error instanceof Error ? error.message : "反馈保存失败");
    } finally {
      setSaving(false);
    }
  };
  return <section className="console-card attempt-feedback-card"><h2>反馈迭代</h2><form onSubmit={submit}><section className="feedback-iteration-section"><h3>内部反馈</h3><label htmlFor="attempt-feedback">内部反馈意见</label><textarea id="attempt-feedback" className="feedback-iteration-input" rows={1} value={feedback} onChange={(event) => setFeedback(event.target.value)} placeholder="这条判断哪里不对、为什么不满意、以后应该遵守什么规则" /><label htmlFor="attempt-corrected-reply">建议回复</label><textarea id="attempt-corrected-reply" className="feedback-iteration-input" rows={1} value={correctedReply} onChange={(event) => setCorrectedReply(event.target.value)} placeholder="如果重写，这条消息应该怎么回复" /></section><FeedbackEvents events={detail.feedback.events} /><button type="submit" disabled={saving}>{saving ? "保存中…" : "保存反馈"}</button></form></section>;
}

export function AttemptDetailPage() {
  const { attemptId = "", role = "" } = useParams();
  return <AttemptDetailContent key={JSON.stringify([attemptId, role])} attemptId={attemptId} role={role} />;
}

function AttemptDetailContent({ attemptId, role }: { attemptId: string; role: string }) {
  const [detail, setDetail] = useState<AttemptDetail | null>(null);
  const [snapshot, setSnapshot] = useState("");
  const [state, setState] = useState<"loading" | "ready" | "error">("loading");
  const [message, setMessage] = useState("");
  const [customDecision, setCustomDecision] = useState("");
  const [decisionSubmitting, setDecisionSubmitting] = useState(false);

  const activeRead = useRef<{ controller: AbortController; pending: boolean } | null>(null);
  const refreshDetail = useCallback(async () => {
    activeRead.current?.controller.abort();
    const read = { controller: new AbortController(), pending: true };
    activeRead.current = read;
    try {
      const response = await getAttemptDetail(attemptId, read.controller.signal);
      if (read.controller.signal.aborted) return;
      setDetail(response.item);
      setSnapshot(response.meta.snapshot_at);
      setState("ready");
    } catch (error) {
      if (!read.controller.signal.aborted) throw error;
    } finally {
      read.pending = false;
    }
  }, [attemptId]);

  useEffect(() => {
    const refresh = () => {
      void refreshDetail().catch((error: unknown) => {
        setMessage(error instanceof Error ? error.message : "Attempt 加载失败");
        setState("error");
      });
    };
    refresh();
    const timer = window.setInterval(() => {
      if (document.visibilityState === "visible" && !activeRead.current?.pending) refresh();
    }, 10_000);
    return () => {
      window.clearInterval(timer);
      activeRead.current?.controller.abort();
    };
  }, [refreshDetail]);

  const runAction = async (url: string, success: string) => {
    setMessage("操作进行中…");
    try {
      const result = await command(url);
      await refreshDetail();
      setMessage(result.message || success);
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "操作失败");
    }
  };

  const runDecision = async (url: string, payload: Record<string, unknown>) => {
    setDecisionSubmitting(true);
    setMessage("正在提交人工决策…");
    let result: Awaited<ReturnType<typeof command>>;
    try {
      result = await command(url, payload);
    } catch (error) {
      if (error instanceof ConsoleApiError && error.status === 409) {
        try {
          await refreshDetail();
          setCustomDecision("");
          setMessage("这次提交未被接受，页面已刷新；请查看当前状态后再继续。");
        } catch {
          setMessage("这次提交未被接受；刷新页面后查看当前状态。");
        }
      } else {
        setMessage(error instanceof Error ? error.message : "人工决策提交失败");
      }
      setDecisionSubmitting(false);
      return;
    }

    try {
      await refreshDetail();
      setCustomDecision("");
      setMessage(result.message || "人工决策已提交");
    } catch (error) {
      setMessage(error instanceof Error
        ? `${result.message || "人工决策已提交"}，但页面刷新失败，请手动刷新确认当前状态。`
        : "人工决策已提交，但页面刷新失败，请手动刷新确认当前状态。");
    } finally {
      setDecisionSubmitting(false);
    }
  };

  const showRepairAsHistory = detail?.repair?.status === "no_code_change"
    && detail.status.raw !== "failed" && !detail.failure_reason;
  const manualReply = detail?.manual_wechat_reply;
  const isWechat = detail?.channel === "wechat" || Boolean(manualReply);
  const executionRole = role === "consumer" || role === "audit" ? role : null;
  if (detail && executionRole) return <ExecutionDetail detail={detail} role={executionRole} snapshot={snapshot} />;

  return <ConsolePageLayout title={detail ? `Attempt #${detail.id}` : "Attempt"} showHeader={false} suppressHiddenTitle>
    <header className="attempt-title-row" data-testid="attempt-title-row"><div className="attempt-title-leading"><Link className="secondary-button icon-button" to="/history" aria-label="返回 History" title="返回 History"><span aria-hidden="true">←</span></Link><div><p className="eyebrow">CEO AGENT CONSOLE</p><h1 id="console-page-title">{detail ? `Attempt #${detail.id}` : "Attempt"}</h1></div></div><div className="attempt-title-actions"><SnapshotBadge timestamp={snapshot} refreshing={state === "loading"} /></div></header>
    {state === "loading" && !detail && <section className="console-card page-state" role="status">正在加载…</section>}
    {state === "error" && <section className="console-card page-state page-state-error" role="alert">{message}</section>}
    {detail && <>
      {!showRepairAsHistory && <AutomaticRepairCard repair={detail.repair} />}
      <section className="console-card compact-card attempt-conversation-banner" aria-label="主题与操作">
        <div className="attempt-conversation-left" data-testid="attempt-conversation-summary">
          <div className="attempt-conversation-title"><span>{detail.conversation.label}：</span><strong>{detail.conversation.title}</strong></div>
          <div className="attempt-conversation-sub">触发人：{detail.conversation.trigger_sender || "未提供"}</div>
        </div>
        <div className="attempt-banner-actions" data-testid="attempt-conversation-actions">
          {detail.email?.classification_url && <Link className="agent-log-button" to={detail.email.classification_url}>打开这封邮件</Link>}
          {detail.actions.consumer_url && <Link className="agent-log-button" to={detail.actions.consumer_url} title="查看 Agent 如何形成这次处理方案">查看处理过程</Link>}
          {detail.actions.audit_url && <Link className="agent-log-button" to={detail.actions.audit_url} title="查看 Agent 如何核验方案、边界和实际结果">查看审计过程</Link>}
          {detail.actions.agent_url && <Link className="agent-log-button" to={detail.actions.agent_url} title="查看关联的 Agent 会话">查看 Agent session</Link>}
          {(detail.oa.process_instance_id || isWechat || detail.channel === "dingtalk") && <RecoveryPanel
            url={`/api/console/recovery/reply-attempt/${detail.id}`}
            enabled={["failed", "uncertain"].includes(detail.status.raw)}
            onChange={() => { void refreshDetail().catch(() => setMessage("页面刷新失败，请手动刷新当前处理结果。")); }}
          />}
          {detail.actions.can_rerun && <button type="button" className="danger-button" onClick={() => { if (window.confirm(isWechat ? "确认重新起草这条微信回复？" : detail.actions.rerun_confirmation)) void runAction(detail.actions.rerun_url, isWechat ? "重新起草已提交" : "重跑已提交"); }}>{isWechat ? "重新起草" : detail.actions.rerun_label}</button>}
          {!isWechat && detail.actions.can_recall && <button type="button" className="danger-button" onClick={() => { if (window.confirm("确认撤回已发送消息？")) void runAction(detail.actions.recall_url, "撤回已提交"); }}>撤回发送</button>}
          {!detail.agent_execution_record && <span className="muted">未记录 Agent 过程</span>}
          {detail.actions.terminal && !manualReply && <span className="disabled-action">无需操作</span>}
          {detail.actions.dingtalk_url && <a className="compact-button open-dingtalk-action" href={detail.actions.dingtalk_url} target="_blank" rel="noreferrer">{detail.oa.url ? "查看审批" : "查看钉钉消息"}</a>}
          {detail.actions.rerun_block_reason && <p className="attempt-rerun-blocked" role="status">{detail.actions.rerun_block_reason}</p>}
        </div>
      </section>
      <div className="attempt-detail-layout attempt-review-grid">
        <div className="attempt-detail-main">
          {detail.approval_review && <ApprovalOverview review={detail.approval_review} />}
          {!detail.approval_review && detail.oa.decision && <ApprovalOverview review={{
            summary: [],
            scores: detail.consumer_result,
            decision: detail.oa.decision,
            status_message: detail.status.message,
          }} />}
          <section className="console-card attempt-review-main"><div className="reply-meta" aria-label="处理状态">{detail.action_pills.map((pill) => <StatusBadge key={`${pill.label}-${pill.status}`} value={pill.status} />)}</div><TriggerBlock key={detail.id} detail={detail} /><AuditExplanation detail={detail} />{manualReply ? <ManualWechatReply reply={manualReply} /> : <ReviewBlock title={detail.generated_reply.title} value={detail.generated_reply.text} className="attempt-generated-reply" />}</section>
          {detail.delivery && <section className="console-card" aria-label="Action 投递回执"><h2>投递回执</h2><dl className="attempt-email-grid"><div><dt>Action</dt><dd>#{detail.delivery.action_id}</dd></div><div><dt>外部消息</dt><dd>{detail.delivery.provider_message_id || "未提供"}</dd></div><div><dt>发送时间</dt><dd>{detail.delivery.sent_at || "未提供"}</dd></div><div><dt>来源事实</dt><dd>{detail.delivery.source_label}</dd></div><div><dt>操作</dt><dd>{detail.delivery.operation || "未提供"}</dd></div><div><dt>目标</dt><dd>{detail.delivery.target || "未提供"}</dd></div><div><dt>回执</dt><dd>{detail.delivery.provider_receipt.available ? `#${detail.delivery.provider_receipt.id}` : "未记录"}</dd></div><div><dt>撤回状态</dt><dd>{detail.delivery.recall_status || "未撤回"}{detail.delivery.recalled_at ? ` · ${detail.delivery.recalled_at}` : ""}</dd></div></dl>{detail.delivery.provider_receipt.available && <details><summary>Provider 回执正文</summary><pre>{detail.delivery.provider_receipt.body}</pre></details>}</section>}
          <EmailContext email={detail.email} />
          <References references={detail.references} />
          {detail.failure_reason && <DetailSection title="失败原因" value={detail.failure_reason} />}
          {detail.recovery_state && <DetailSection title="后续路由恢复" value="关联任务已完成；原始失败记录仍保留，后续处理没有重写该审计事实。" />}
          {(detail.oa.process_instance_id || detail.oa.task_id || detail.oa.action || detail.oa.remark) && <DetailSection title="OA 信息" value={[detail.oa.process_instance_id, detail.oa.task_id, detail.oa.action, detail.oa.remark].filter(Boolean).join("\n")} />}
          {(detail.calendar.event_id || detail.calendar.response_status) && <DetailSection title="日历信息" value={[detail.calendar.event_id, detail.calendar.response_status, displayValue(detail.calendar.result)].filter(Boolean).join("\n")} />}
          <SystemExecutionProgress detail={detail} />
          <HistoricalAttempt detail={detail} />
          {showRepairAsHistory && <details className="console-card attempt-process-batch">
            <summary>查看此前的自动修复诊断</summary>
            <AutomaticRepairCard repair={detail.repair} />
          </details>}
          {detail.quality_warnings.length > 0 && <section className="console-card attempt-quality-warning"><h2>Audit quality warnings</h2><ul>{detail.quality_warnings.map((warning) => <li key={warning}>{warning}</li>)}</ul></section>}
          <ProcessingPanel detail={detail} />
        </div>
        <aside className="attempt-review-side" aria-label="反馈与人工处理">
          {detail.operator_reminder && <OperatorReminderPanel key={detail.id} detail={detail} refresh={refreshDetail} />}
          {(detail.status.requires_decision || detail.human_decision?.selection) && detail.human_decision && <HumanDecisionBasis detail={detail} />}
          {detail.human_decision?.selection && <section className="console-card attempt-decision-card"><h2>已选择方案</h2><p>{detail.human_decision.selection.option_key} · {detail.human_decision.selection.status}；执行结果以回执为准。</p></section>}
          {detail.status.requires_decision && detail.human_decision && <section className="console-card attempt-decision-card">
            <h2>本次处理方式</h2>
            <p>请选择已审核的当前事项方案。选定后系统会执行对应分支并核验结果。</p>
            {detail.decision_options.map((option, index) => <button className="attempt-decision-option" type="button" disabled={decisionSubmitting} key={option.key} onClick={() => void runDecision(option.url, { kind: "select", candidate_id: detail.human_decision?.candidate_id, candidate_digest: detail.human_decision?.candidate_digest, review_id: detail.human_decision?.review_id, option_key: option.key })}>
              <strong>{index + 1}. {option.label}</strong><span>{option.consequence}</span>
              {option.plan && <small>执行：{option.plan.actions.map((action) => action.description).join("；")}</small>}
              {option.terminal_outcome === "skipped" && <small>停止原因：{option.reason}</small>}
            </button>)}
            <label htmlFor="attempt-custom-decision">{detail.human_decision.requested_input || "补充新事实或处理要求"}</label>
            <textarea id="attempt-custom-decision" value={customDecision} placeholder="说明这次事项的新事实或要求" onChange={(event) => setCustomDecision(event.target.value)} />
            <button type="button" className="primary-button" disabled={!customDecision.trim() || decisionSubmitting} onClick={() => void runDecision(`/api/console/history/${detail.id}/human-decision`, { kind: "supplement", candidate_id: detail.human_decision?.candidate_id, candidate_digest: detail.human_decision?.candidate_digest, review_id: detail.human_decision?.review_id, instruction: customDecision.trim() })}>{decisionSubmitting ? "提交中…" : "提交补充信息"}</button>
          </section>}
          {(detail.handoff_options || []).length > 0 && <section className="console-card attempt-decision-card">
            <h2>请选择本次处理方式</h2>
            <p>这些选项只针对当前事项。选择后系统会带着你的选择重新处理，也可以填写自定义处理要求或反馈。</p>
            {(detail.handoff_options || []).map((option, index) => <button className="attempt-decision-option" type="button" disabled={decisionSubmitting} key={option.key} onClick={() => void runDecision(option.url, { kind: "handoff_select", option_key: option.key })}>
              <strong>{index + 1}. {option.label}</strong><span>{option.instruction}</span><small>结果：{option.consequence}</small>
            </button>)}
            <label htmlFor="attempt-custom-handoff">自定义处理方式或反馈</label>
            <textarea id="attempt-custom-handoff" value={customDecision} placeholder="填写你希望 Agent 采用的处理方式、补充事实或反馈" onChange={(event) => setCustomDecision(event.target.value)} />
            <button type="button" className="primary-button" disabled={!customDecision.trim() || decisionSubmitting} onClick={() => void runDecision(`/api/console/history/${detail.id}/human-decision`, { kind: "handoff_custom", instruction: customDecision.trim() })}>{decisionSubmitting ? "提交中…" : "提交自定义处理"}</button>
          </section>}
          <MetadataGrid rows={[...detail.metadata, ...(detail.revision_count ? [{ label: "revisions", value: `${detail.revision_count} revisions` }] : [])]} consumerResult={detail.consumer_result} showScores={!detail.approval_review} />
          <FeedbackPanel detail={detail} onSaved={setMessage} />
          {message && <p className="attempt-action-message" role="status" aria-live="polite">{message}</p>}
        </aside>
      </div>
    </>}
  </ConsolePageLayout>;
}
