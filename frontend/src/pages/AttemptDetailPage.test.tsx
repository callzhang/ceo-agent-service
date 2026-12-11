import { act, fireEvent, render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const getAttemptDetail = vi.hoisted(() => vi.fn());
const getAttemptTrigger = vi.hoisted(() => vi.fn());
const command = vi.hoisted(() => vi.fn());
const getResource = vi.hoisted(() => vi.fn());

vi.mock("../api/attempts", () => ({ getAttemptDetail, getAttemptTrigger }));
vi.mock("../api/console", () => ({
  command,
  getResource,
  displayValue: (value: unknown) => typeof value === "string" ? value || "未提供" : JSON.stringify(value),
  ConsoleApiError: class ConsoleApiError extends Error {
    constructor(readonly status: number, readonly code: string, message: string) {
      super(message);
    }
  },
}));

import { AttemptDetailPage } from "./AttemptDetailPage";
import { ConsoleApiError } from "../api/console";

const detail = {
  id: 8448,
  title: "吴柯欣",
  type: "reply",
  conversation: { label: "群名", title: "吴柯欣", trigger_sender: "Derek" },
  status: { raw: "completed", subject: "请跟进", message: "这条事项已完成，无需你操作。", requires_decision: false, attention: { kind: "", reason: "", external_effect: "", retry_at: "" } },
  metadata: [
    { label: "trigger message id", value: "msg-1" },
    { label: "action", value: "reply" },
  ],
  trigger: { title: "Trigger", text: "Derek: 请跟进" },
  audit_explanation: { title: "审计说明", text: "已核验背景" },
  generated_reply: { title: "生成回复", text: "已完成跟进" },
  feedback: {
    reviewer_feedback: "需要更具体",
    corrected_reply: "建议回复",
    feedback_url: "/api/console/history/8448/feedback",
    events: [{ rating: "useful", rating_label: "很有用", rating_stars: "★★★★☆ · 4/5", comment: "回复已经解决问题", source: "dingtalk", received_at: "2026-09-08T10:01:00Z" }],
  },
  decision_options: [],
  audit_summary: "审计摘要",
  draft_reply: "原始草稿",
  failure_reason: "",
  recovery_state: "",
  action_pills: [{ label: "💬 Completed", status: "completed" }],
  quality_warnings: [],
  context_only_info: "",
  references: [{ title: "岗位画像", source: "面试/岗位画像.md · document", relevance: "判断岗位要求" }],
  agent_execution_record: true,
  revision_count: 0,
  oa: { process_instance_id: "", task_id: "", url: "", action: "", remark: "", result: {} },
  calendar: { event_id: "", response_status: "", result: {} },
  actions: {
    can_rerun: false,
    rerun_block_reason: "",
    can_recall: false,
    can_submit_feedback: true,
    rerun_url: "/api/console/history/8448/rerun",
    rerun_label: "重新处理",
    rerun_confirmation: "确认重新处理这条 Attempt？",
    recall_url: "/api/console/history/8448/recall",
    feedback_url: "/api/console/history/8448/feedback",
    consumer_url: "/attempts/8448/execution/consumer",
    audit_url: "/attempts/8448/execution/audit",
    agent_url: "/codex/session-8448",
    dingtalk_url: "",
    terminal: true,
    action_label: "无需操作",
  },
  tool_uses: [],
  email: null,
  agent_sessions: [
    { role: "consumer", label: "处理过程", session_id: "session-consumer", url: "/codex/session-consumer" },
    { role: "audit", label: "审计过程", session_id: "session-8448", url: "/codex/session-8448" },
  ],
  runtime_attempts: [{ role: "consumer", session_url: "/codex/session-consumer", proposal_revision: 0, turn_attempt: 0, route: "consumer", runtime: "codex", credential_mode: "configured", model: "qwen", session_available: true, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 1, transcript_end: 2, effect_started_at: "" }],
  created_at: "2026-08-29T10:00:00Z",
  updated_at: "2026-08-29T10:01:00Z",
};

type ConsumerResultFixture = {
  confidence: string;
  information_completeness: string;
  rule_coverage: string;
  risk: string;
  error_reason: string;
  current_run: { id: number | null; status: "pending" | "running" } | null;
};

function withConsumerResult(consumer_result: ConsumerResultFixture) {
  return { ...detail, consumer_result } as typeof detail & { consumer_result: ConsumerResultFixture };
}

function renderPage(path = "/attempts/8448") {
  return render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route path="/attempts/:attemptId" element={<AttemptDetailPage />} />
        <Route path="/attempts/:attemptId/execution/:role" element={<AttemptDetailPage />} />
      </Routes>
    </MemoryRouter>,
  );
}

describe("AttemptDetailPage", () => {
  afterEach(() => { vi.useRealTimers(); });
  beforeEach(() => {
    getResource.mockReset();
    getAttemptDetail.mockReset();
    getAttemptTrigger.mockReset();
    command.mockReset();
    getAttemptDetail.mockResolvedValue({ item: detail, meta: { snapshot_at: "2026-08-29T10:01:00Z" } });
    command.mockResolvedValue({ ok: true, message: "反馈已保存", meta: { updated_at: "" } });
  });

  it("checks the bound OA return through the same recovery control", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        status: { ...detail.status, raw: "uncertain" },
        oa: { ...detail.oa, process_instance_id: "oa-process" },
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    getResource.mockResolvedValue({ item: {
      execution_generation: "original-generation",
      reason: "",
      operations: [{
        operation: "check_oa_return", label: "核对原审批退回", effect: "查询钉钉的原审批记录。",
        candidate_id: 11, review_id: 12, action_attempt_id: 13,
      }],
    } });
    command.mockResolvedValue({ ok: true, message: "已核对原审批退回并补记结果。" });
    const user = userEvent.setup();

    renderPage();

    await user.click(await screen.findByRole("button", { name: "查看恢复选项" }));
    expect(command).not.toHaveBeenCalled();
    await user.click(await screen.findByRole("button", { name: "核对原审批退回" }));
    expect(command).toHaveBeenCalledWith("/api/console/recovery/reply-attempt/8448", {
      operation: "check_oa_return", execution_generation: "original-generation",
      candidate_id: 11, review_id: 12, action_attempt_id: 13,
    });
    expect(await screen.findByText("已核对原审批退回并补记结果。")).toBeVisible();
  });

  it("refreshes an open failed Attempt after its Task has recovered without reprocessing", async () => {
    vi.useFakeTimers();
    const failed = { ...detail, status: { ...detail.status, raw: "failed", message: "旧失败待处理" }, failure_reason: "旧的字段校验错误" };
    const recovered = { ...detail, status: { ...detail.status, raw: "skipped", message: "已核实无需重复回复" }, audit_explanation: { title: "审计说明", text: "本人已处理，审核通过" } };
    getAttemptDetail.mockResolvedValueOnce({ item: failed, meta: { snapshot_at: "2026-11-08T07:38:09Z" } })
      .mockResolvedValue({ item: recovered, meta: { snapshot_at: "2026-11-08T10:16:25Z" } });
    renderPage();
    await act(async () => {});
    expect(screen.getByText("旧的字段校验错误")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.getByText("已核实无需重复回复")).toBeInTheDocument();
    expect(screen.getByText("本人已处理，审核通过")).toBeInTheDocument();
    expect(screen.queryByText("旧的字段校验错误")).not.toBeInTheDocument();
    expect(command).not.toHaveBeenCalled();
  });

  it("lets a slow detail read finish and aborts it when leaving the page", async () => {
    vi.useFakeTimers();
    let resolve!: (value: unknown) => void;
    getAttemptDetail.mockImplementationOnce(() => new Promise((done) => { resolve = done; }));
    const page = renderPage();
    await act(async () => {});
    const signal = getAttemptDetail.mock.calls[0][1] as AbortSignal;
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(getAttemptDetail).toHaveBeenCalledTimes(1);
    expect(signal.aborted).toBe(false);
    await act(async () => { resolve({ item: detail, meta: { snapshot_at: "2026-11-08T10:16:25Z" } }); });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(getAttemptDetail).toHaveBeenCalledTimes(2);
    const nextSignal = getAttemptDetail.mock.calls[1][1] as AbortSignal;
    page.unmount();
    expect(nextSignal.aborted).toBe(true);
    await act(async () => { await vi.advanceTimersByTimeAsync(30_000); });
    expect(getAttemptDetail).toHaveBeenCalledTimes(2);
  });

  it("resumes read-only refresh after a transient detail error", async () => {
    vi.useFakeTimers();
    getAttemptDetail.mockRejectedValueOnce(new Error("详情暂时不可用"));
    renderPage();
    await act(async () => {});
    expect(screen.getByRole("alert")).toHaveTextContent("详情暂时不可用");
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    expect(screen.getByText("已完成跟进")).toBeInTheDocument();
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(command).not.toHaveBeenCalled();
  });

  it("does not let an older poll overwrite an action readback or unsaved feedback", async () => {
    vi.useFakeTimers();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    const failed = { ...detail, status: { ...detail.status, raw: "failed", message: "仍待恢复" }, actions: { ...detail.actions, can_rerun: true, terminal: false } };
    let resolvePoll!: (value: unknown) => void;
    getAttemptDetail.mockResolvedValueOnce({ item: failed, meta: { snapshot_at: "old" } })
      .mockImplementationOnce(() => new Promise((done) => { resolvePoll = done; }))
      .mockResolvedValue({ item: detail, meta: { snapshot_at: "current" } });
    renderPage();
    await act(async () => {});
    const feedback = screen.getByDisplayValue("需要更具体");
    fireEvent.change(feedback, { target: { value: "尚未提交的意见" } });
    await act(async () => { await vi.advanceTimersByTimeAsync(10_000); });
    const pollSignal = getAttemptDetail.mock.calls[1][1] as AbortSignal;
    fireEvent.click(screen.getByRole("button", { name: "重新处理" }));
    await act(async () => {});
    expect(pollSignal.aborted).toBe(true);
    expect(screen.getByText("这条事项已完成，无需你操作。")).toBeInTheDocument();
    await act(async () => { resolvePoll({ item: failed, meta: { snapshot_at: "old" } }); });
    expect(screen.queryByText("仍待恢复")).not.toBeInTheDocument();
    expect(feedback).toHaveValue("尚未提交的意见");
    expect(command).toHaveBeenCalledTimes(1);
    confirm.mockRestore();
  });

  it("does not reread an unchanged provider Trigger on every status refresh", async () => {
    vi.useFakeTimers();
    getAttemptDetail.mockImplementation(async () => ({ item: { ...detail, trigger: { title: "Trigger", text: "正在读取原消息", source_url: "/api/console/history/8448/trigger" } }, meta: { snapshot_at: "current" } }));
    getAttemptTrigger.mockResolvedValue({ item: { title: "Trigger", text: "原消息已读回" } });
    renderPage();
    await act(async () => {});
    expect(screen.getByText("原消息已读回")).toBeInTheDocument();
    await act(async () => { await vi.advanceTimersByTimeAsync(20_000); });
    expect(getAttemptDetail).toHaveBeenCalledTimes(3);
    expect(getAttemptTrigger).toHaveBeenCalledTimes(1);
  });

  it("loads compacted trigger content independently of the Attempt result", async () => {
    getAttemptDetail.mockResolvedValue({ item: {
      ...detail, trigger: { title: "Trigger", text: "正在读取原消息", source_url: "/api/console/history/8448/trigger" },
    }, meta: { snapshot_at: "2026-11-06T10:01:00Z" } });
    getAttemptTrigger.mockResolvedValue({ item: { title: "Trigger · 钉钉原消息（当前内容）", text: "Lily: 请修复重复回复" } });
    renderPage();
    expect(await screen.findByText("Lily: 请修复重复回复")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Trigger · 钉钉原消息（当前内容）" })).toBeInTheDocument();
    expect(getAttemptTrigger).toHaveBeenCalledWith("8448", expect.any(AbortSignal));
  });

  it("keeps the Attempt readable when fetching its trigger fails", async () => {
    getAttemptDetail.mockResolvedValue({ item: {
      ...detail, trigger: { title: "Trigger", text: "正在读取原消息", source_url: "/api/console/history/8448/trigger" },
    }, meta: { snapshot_at: "2026-11-06T10:01:00Z" } });
    getAttemptTrigger.mockRejectedValue(new Error("provider unavailable"));
    renderPage();
    expect(await screen.findByText("原消息读取失败，请稍后刷新重试。")).toBeInTheDocument();
    expect(screen.getByText("已完成跟进")).toBeInTheDocument();
  });

  it("shows the approval decision and keeps a superseded failure in history", async () => {
    getAttemptDetail.mockResolvedValue({ item: {
      ...detail,
      oa: { ...detail.oa, process_instance_id: "process-current", decision: {
        label: "同意", operation: "approve", status: "verified",
        reason: "已核实病假证明与交接安排。", remark: "同意一天病假。",
        receipt: { external_action_key: "receipt-1", provider_result: { readback: { taskResult: "AGREE" } } },
      } },
      historical_attempt: { run_id: 1, status: "skipped", error: "operation_unavailable", resolution: { delivery: "unverified; no delivery conclusion" }, session_url: "/codex/original" },
    }, meta: { snapshot_at: "2026-10-26T06:00:00Z" } });
    renderPage();
    const decision = await screen.findByRole("region", { name: "审批决定" });
    expect(within(decision).getByText("同意")).toBeInTheDocument();
    expect(within(decision).getByText("已核验完成")).toBeInTheDocument();
    expect(within(decision).getByText("已核实病假证明与交接安排。")).toBeInTheDocument();
    expect(within(decision).getByText("同意一天病假。")).toBeInTheDocument();
    expect(screen.getByText("原始处理记录（历史）")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看原始 Agent 记录" })).toHaveAttribute("href", "/codex/original");
  });

  it.each([["pending", ""], ["failed", "当前轮仍然失败"]])(
    "distinguishes a saved diagnostic from the current %s result",
    async (status, failureReason) => {
      const repairSummary = "早先自动修复诊断：当前状态为失败。";
      getAttemptDetail.mockResolvedValue({ item: {
        ...detail,
        status: { ...detail.status, raw: status, message: failureReason || "待本人处理，请在邮件中回复。" },
        failure_reason: failureReason,
        repair: {
          status: "no_code_change", summary: repairSummary,
          conversation_url: "/?task=100", pr_url: "", turn_count: 1,
        },
      }, meta: { snapshot_at: "2026-12-02T12:23:22Z" } });
      renderPage();
      if (status === "pending") {
        const currentResult = await screen.findByText("待本人处理，请在邮件中回复。");
        const disclosure = screen.getByText("查看此前的自动修复诊断").closest("details");
        expect(disclosure).not.toHaveAttribute("open");
        expect(currentResult.compareDocumentPosition(disclosure!)).toBe(Node.DOCUMENT_POSITION_FOLLOWING);
        expect(within(disclosure!).getByText(repairSummary)).toBeInTheDocument();
      } else {
        const activeRepair = await screen.findByRole("region", { name: "自动修复" });
        expect(within(activeRepair).getByText(repairSummary)).toBeVisible();
        expect(screen.queryByText("查看此前的自动修复诊断")).not.toBeInTheDocument();
      }
    },
  );

  it("shows saved OA facts and the decision table before execution details", async () => {
    getAttemptDetail.mockResolvedValue({ item: {
      ...detail,
      approval_review: {
        summary: ["申请休息日加班 4.5 小时，HRBP 已复审同意。"],
        scores: { information_completeness: "100%", risk: "medium", rule_coverage: "90%", confidence: "—" },
        decision: null,
        status_message: "等待核验",
      },
    }, meta: { snapshot_at: "2026-11-22T22:00:00Z" } });
    renderPage();
    expect(await screen.findByRole("heading", { name: "审批内容摘要" })).toBeInTheDocument();
    expect(screen.getByText("申请休息日加班 4.5 小时，HRBP 已复审同意。")).toBeInTheDocument();
    const table = screen.getByRole("table", { name: "决策表" });
    for (const [dimension, value] of [["信息完整度", "100%"], ["风险", "中"], ["规则覆盖率", "90%"], ["判断置信度", "未记录"], ["执行结果", "等待核验"]]) {
      const row = within(table).getByRole("row", { name: new RegExp(dimension) });
      expect(within(row).getByRole("cell", { name: value })).toBeInTheDocument();
    }
  });

  it("renders one generated reply section and hides internal session identifiers", async () => {
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "Trigger" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "审计说明" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "生成回复" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "反馈迭代" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "内部反馈/建议修改" })).not.toBeInTheDocument();
    expect(screen.getByLabelText("内部反馈意见")).toHaveAttribute("rows", "1");
    expect(screen.getByLabelText("建议回复")).toHaveAttribute("rows", "1");
    expect(screen.getByText("对方反馈（1-5星）")).toBeInTheDocument();
    expect(screen.getByText("★★★★☆ · 4/5")).toBeInTheDocument();
    expect(screen.getByText("对方反馈内容")).toBeInTheDocument();
    expect(screen.getByText("回复已经解决问题")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Audit summary" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "参考资料" })).toBeInTheDocument();
    expect(screen.getByText("岗位画像")).toBeInTheDocument();
    expect(screen.getByText("判断岗位要求")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Tool uses" })).not.toBeInTheDocument();
    expect(screen.getByTestId("attempt-conversation-summary")).toHaveTextContent("群名：吴柯欣");
    expect(screen.getByTestId("attempt-title-row")).not.toContainElement(screen.getByRole("link", { name: "查看 Agent session" }));
    expect(screen.getByTestId("attempt-conversation-actions")).toContainElement(screen.getByRole("link", { name: "查看 Agent session" }));
    expect(screen.getByRole("link", { name: "查看 Agent session" })).toHaveAttribute("href", "/codex/session-8448");
    expect(screen.queryByRole("heading", { name: "Draft reply (raw Codex reply)" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "处理历史" })).toBeInTheDocument();
    expect(screen.getByText("一个处理批次包含方案生成和方案审核；只有审核要求修改，才会进入下一轮。")).toBeInTheDocument();
    expect(screen.getByText("方案生成 · 第 1 轮")).toBeInTheDocument();
    expect(document.querySelector(".attempt-review-grid")).toBeInTheDocument();
    expect(document.querySelector(".attempt-review-side")).toBeInTheDocument();
    expect(document.querySelector(".attempt-review-main .attempt-review-block + .attempt-review-block")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "当前状态" })).not.toBeInTheDocument();
    expect(screen.queryByText("session-8448")).not.toBeInTheDocument();
  });

  it("shows Action receipt identity and explicitly labels missing source facts", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        delivery: {
          action_id: 9201,
          conversation_id: "conversation-source-1",
          trigger_message_id: "trigger-source-1",
          body: "Action owned message body",
          receipt_id: 9202,
          operation: null,
          target: null,
          sent_at: "2026-10-20T10:00:00+00:00",
          source_available: false,
          source_label: "来源事实未提供",
          provider_message_id: "provider-message-1",
          provider_receipt: { id: 9203, available: true, body: "{\"message_id\":\"provider-message-1\"}", result_digest: null },
          recall_status: "",
          recalled_at: null,
        },
      },
      meta: { snapshot_at: "2026-10-20T10:00:00+00:00" },
    });

    renderPage();

    const receipt = await screen.findByLabelText("Action 投递回执");
    expect(receipt).toHaveTextContent("#9201");
    expect(receipt).toHaveTextContent("#9203");
    expect(receipt).toHaveTextContent("provider-message-1");
    expect(receipt).toHaveTextContent("来源事实未提供");
    expect(receipt).toHaveTextContent("操作未提供");
    expect(receipt).toHaveTextContent("目标未提供");
  });

  it("labels the human decision in plain language", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: { ...detail.status, raw: "needs_human", requires_decision: true },
        human_decision: {
          candidate_id: 31, candidate_digest: "reviewed-digest", review_id: 41,
          reason: "现有规则没说清这类项目资料未齐时谁能决定继续推进。请选一条今后适用的授权规则；这不代表让你批准本项目。",
          requested_input: "", basis: { verified_facts: [], rule_evidence: [], quality_explanation: "", no_external_action_evidence: [], conclusion: "" },
          authorization_plan: null, selection: null,
        },
      },
      meta: { snapshot_at: "2026-09-08T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "这次要你决定什么" })).toBeInTheDocument();
  });

  it("refreshes the Attempt after a stale supplemental decision is rejected", async () => {
    const activeDecision = {
      ...detail,
      status: { ...detail.status, raw: "needs_human", requires_decision: true },
      human_decision: {
        candidate_id: 31, candidate_digest: "reviewed-digest", review_id: 41,
        reason: "当前审核候选需要补充信息。", requested_input: "补充本案的新事实",
        basis: { verified_facts: [], rule_evidence: [], quality_explanation: "", no_external_action_evidence: [], conclusion: "" },
        authorization_plan: null, selection: null,
      },
    };
    getAttemptDetail
      .mockResolvedValueOnce({ item: activeDecision, meta: { snapshot_at: "2026-10-01T10:00:00Z" } })
      .mockResolvedValueOnce({ item: detail, meta: { snapshot_at: "2026-10-01T10:00:01Z" } });
    command.mockRejectedValueOnce(new ConsoleApiError(409, "decision_failed", "无法提交人工决策"));
    const user = userEvent.setup();
    renderPage();

    await user.type(await screen.findByLabelText("补充本案的新事实"), "申请人已补齐资料");
    await user.click(screen.getByRole("button", { name: "提交补充信息" }));

    expect(await screen.findByText("这次提交未被接受，页面已刷新；请查看当前状态后再继续。"))
      .toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "本次处理方式" })).not.toBeInTheDocument();
    expect(getAttemptDetail).toHaveBeenCalledTimes(2);
  });

  it("hides an unresolved historical decision candidate when the current Attempt no longer needs a decision", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: { ...detail.status, raw: "running", requires_decision: false },
        human_decision: {
          candidate_id: 1077, candidate_digest: "old-candidate", review_id: 1067,
          reason: "旧候选：选择谁可以决定继续推进", requested_input: "",
          basis: { verified_facts: [], rule_evidence: [], quality_explanation: "", no_external_action_evidence: [], conclusion: "" },
          authorization_plan: null, selection: null,
        },
      },
      meta: { snapshot_at: "2026-10-20T23:50:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "这次要你决定什么" })).not.toBeInTheDocument();
    expect(screen.queryByText("旧候选：选择谁可以决定继续推进")).not.toBeInTheDocument();
  });

  it("keeps a selected historical decision visible after the Attempt leaves needs_human", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: { ...detail.status, raw: "running", requires_decision: false },
        human_decision: {
          candidate_id: 1077, candidate_digest: "selected-candidate", review_id: 1067,
          reason: "已选择的历史方案", requested_input: "",
          basis: { verified_facts: [], rule_evidence: [], quality_explanation: "", no_external_action_evidence: [], conclusion: "" },
          authorization_plan: null, selection: { option_key: "continue", status: "selected" },
        },
      },
      meta: { snapshot_at: "2026-10-20T23:50:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "这次要你决定什么" })).toBeInTheDocument();
    expect(screen.getByText("已选择的历史方案")).toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "已选择方案" })).toBeInTheDocument();
    expect(screen.getByText(/continue · selected/)).toBeInTheDocument();
  });

  it("groups runtime retries into collapsed processing batches", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        runtime_attempts: [
          { role: "consumer", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "failed", run_status: "failed", failure_code: "service_restart_before_effect", failover_permitted: true, transcript_start: 0, transcript_end: 0, effect_started_at: "", run_id: 1, execution_generation: "generation-old", attempt_number: 1, created_at: "2026-08-24 04:11:51", finished_at: "2026-08-24 04:12:31" },
          { role: "audit", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "failed", run_status: "failed", failure_code: "runtime_capability_missing", failover_permitted: true, transcript_start: 0, transcript_end: 0, effect_started_at: "", run_id: 2, execution_generation: "generation-old", attempt_number: 2, created_at: "2026-08-24 04:14:58", finished_at: "2026-08-24 04:15:02" },
          { role: "consumer", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 0, transcript_end: 4, effect_started_at: "", run_id: 3, execution_generation: "generation-new", attempt_number: 1, created_at: "2026-08-25 18:26:05", finished_at: "2026-08-25 18:27:42" },
          { role: "audit", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 0, transcript_end: 4, effect_started_at: "", run_id: 4, execution_generation: "generation-new", attempt_number: 1, created_at: "2026-08-25 18:27:51", finished_at: "2026-08-27 06:34:48" },
          { role: "consumer", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 0, transcript_end: 4, effect_started_at: "", run_id: 5, execution_generation: "generation-newest", attempt_number: 1, created_at: "2026-09-08 02:17:28", finished_at: "2026-09-08 02:18:12" },
        ],
      },
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "处理历史" })).toBeInTheDocument();
    expect(screen.getByText("3 个处理批次")).toBeInTheDocument();
    expect(screen.getByText(/5 个内部运行记录/)).toBeInTheDocument();
    expect(document.querySelector(".attempt-process-count")).toHaveTextContent(
      "历史重试不会等同于重复发送",
    );
    const batches = document.querySelectorAll<HTMLDetailsElement>(".attempt-process-batch");
    expect(batches).toHaveLength(3);
    expect(batches[0].open).toBe(false);
    expect(batches[1].open).toBe(false);
    expect(batches[2].open).toBe(true);
  });

  it("opens a readable Claude range through the native trajectory entry", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        runtime_attempts: [{
          ...detail.runtime_attempts[0],
          runtime: "claude_cli", session_available: true, session_url: "/runtime-attempts/72/trajectory", native_reason: "",
        }],
      },
      meta: { snapshot_at: "2026-10-10T00:00:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("link", { name: "查看这一步的 Agent 记录" })).toHaveAttribute("href", "/runtime-attempts/72/trajectory");
  });

  it("identifies a Claude provider error and links to its full native diagnostic", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        runtime_attempts: [{
          ...detail.runtime_attempts[0],
          runtime: "claude_cli",
          session_available: true,
          session_url: "/runtime-attempts/73/trajectory",
          failure_code: "claude_provider_error",
        }],
      },
      meta: { snapshot_at: "2026-11-21T00:00:00Z" },
    });
    renderPage();

    expect(await screen.findByText("Claude 提供方返回了错误；打开原生运行记录可查看完整诊断。")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看这一步的 Agent 记录" })).toHaveAttribute("href", "/runtime-attempts/73/trajectory");
  });

  it("explains that Consumer and Audit are the two steps of one processing batch", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        runtime_attempts: [
          { role: "consumer", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 0, transcript_end: 4, effect_started_at: "", run_id: 1, execution_generation: "same-batch", attempt_number: 1, created_at: "2026-09-16 08:43:08", finished_at: "2026-09-16 08:43:53" },
          { role: "audit", session_url: "", proposal_revision: 0, turn_attempt: 0, route: "codex_oauth", runtime: "codex_cli", credential_mode: "local_oauth", model: "gpt-5.6-sol", session_available: false, status: "completed", run_status: "completed", failure_code: "", failover_permitted: false, transcript_start: 0, transcript_end: 4, effect_started_at: "", run_id: 2, execution_generation: "same-batch", attempt_number: 1, created_at: "2026-09-16 08:43:59", finished_at: "2026-09-16 08:47:17" },
        ],
      },
      meta: { snapshot_at: "2026-09-16T08:47:17Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "处理历史" })).toBeInTheDocument();
    expect(screen.getByText("一个处理批次包含方案生成和方案审核；只有审核要求修改，才会进入下一轮。"))
      .toBeInTheDocument();
    expect(screen.getByText("方案生成 · 第 1 轮")).toBeInTheDocument();
    expect(screen.getByText("方案审核 · 第 1 轮")).toBeInTheDocument();
  });

  it.each(["/attempts/8448", "/attempts/8448/execution/audit"])(
    "keeps a returned runtime call distinct from a failed Audit result at %s",
    async (path) => {
      getAttemptDetail.mockResolvedValue({
        item: {
          ...detail,
          status: { ...detail.status, raw: "failed" },
          runtime_attempts: [{
            ...detail.runtime_attempts[0],
            role: "audit",
            run_status: "failed",
            status: "completed",
          }],
        },
        meta: { snapshot_at: "2026-10-04T19:39:00Z" },
      });
      renderPage(path);

      const title = await screen.findByText("方案审核 · 第 1 轮");
      const entry = title.closest("article")!;
      const result = within(entry).getByLabelText("业务运行状态");
      const runtime = within(entry).getByLabelText("运行时调用状态");
      expect(result).toHaveTextContent("失败");
      expect(result).not.toHaveTextContent("已完成");
      expect(runtime).toHaveTextContent("已完成");
    },
  );

  it("turns internal audit labels into a readable explanation", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        status: { ...detail.status, raw: "done", message: "当前事项已完成，无需你操作。" },
        audit_explanation: {
          title: "审计说明",
          text: "Reviewer feedback: Human decision for source attempt #7178: 确认硅谷行程不推迟。\n\nOriginal ambiguity summary:\n当时无法确认是否推迟行程。\nSuggested response:\nreviewed_message_reply",
        },
      },
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "审计说明" })).toBeInTheDocument();
    expect(screen.getByText("审计结论")).toBeInTheDocument();
    expect(screen.getByText("人工决定")).toBeInTheDocument();
    expect(screen.getByText("原始疑点")).toBeInTheDocument();
    expect(screen.getByText("确认硅谷行程不推迟。")).toBeInTheDocument();
    expect(screen.getByText("当时无法确认是否推迟行程。")).toBeInTheDocument();
    expect(screen.queryByText("Reviewer feedback:")).not.toBeInTheDocument();
    expect(screen.queryByText("Original ambiguity summary:")).not.toBeInTheDocument();
    expect(screen.queryByText("Suggested response:")).not.toBeInTheDocument();
    expect(screen.queryByText("reviewed_message_reply")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "当前状态" })).not.toBeInTheDocument();
  });

  it("shows a recorded delivery receipt in the terminal audit conclusion", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        status: {
          ...detail.status,
          raw: "done",
          message: "已向 王宝桐 发送回复，并已记录投递回执。",
        },
      },
      meta: { snapshot_at: "2026-09-16T08:47:17Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "审计说明" })).toBeInTheDocument();
    expect(screen.getByText("已向 王宝桐 发送回复，并已记录投递回执。")).toBeInTheDocument();
    expect(screen.queryByText("当前没有新的外部动作需要执行，事项已收口。")).not.toBeInTheDocument();
  });

  it("shows the linked Consumer result group with its scores and risk", async () => {
    getAttemptDetail.mockResolvedValue({
      item: withConsumerResult({
        confidence: "82%",
        information_completeness: "75%",
        rule_coverage: "100%",
        risk: "medium",
        error_reason: "",
        current_run: null,
      }),
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "Attempt #8448" });
    expect(screen.queryByRole("heading", { name: "Consumer 执行结果" })).not.toBeInTheDocument();
    expect(screen.getByText("trigger message id").closest(".attempt-review-side")).toBeInTheDocument();
    expect(screen.getByText("confidence")).toBeInTheDocument();
    expect(screen.getByText("82%")).toBeInTheDocument();
    expect(screen.getByText("information_completeness")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("rule_coverage")).toBeInTheDocument();
    expect(screen.getByText("100%")).toBeInTheDocument();
    expect(screen.getByText("risk")).toBeInTheDocument();
    expect(screen.getByText("medium")).toBeInTheDocument();
    expect(screen.getByText("82%").closest(".attempt-consumer-metric")).toHaveClass("attempt-consumer-metric-good");
    expect(screen.getByText("75%").closest(".attempt-consumer-metric")).toHaveClass("attempt-consumer-metric-warning");
    expect(screen.getByText("100%").closest(".attempt-consumer-metric")).toHaveClass("attempt-consumer-metric-good");
    expect(screen.getByText("medium").closest(".attempt-consumer-metric")).toHaveClass("attempt-consumer-metric-warning");
    const side = document.querySelector(".attempt-review-side");
    expect(side).toContainElement(screen.getByText("confidence"));
    expect(side).toContainElement(screen.getByText("medium"));
    expect(document.querySelector(".attempt-detail-main .attempt-consumer-metrics-card")).not.toBeInTheDocument();
    expect(side).toContainElement(screen.getByText("trigger message id"));
    expect(side).toContainElement(screen.getByText("msg-1"));
    expect(side).toContainElement(screen.getByText("action"));
    expect(side).toContainElement(screen.getByText("reply"));
    expect(document.querySelector(".attempt-detail-main .attempt-metadata-card")).not.toBeInTheDocument();
    expect(screen.queryByText("Consumer error")).not.toBeInTheDocument();
    expect(document.querySelectorAll(".attempt-metadata-grid")).toHaveLength(1);
  });

  it("keeps all Consumer metrics visible as unavailable with the safe error reason", async () => {
    getAttemptDetail.mockResolvedValue({
      item: withConsumerResult({
        confidence: "—",
        information_completeness: "—",
        rule_coverage: "—",
        risk: "—",
        error_reason: "Consumer 结果不符合当前契约",
        current_run: null,
      }),
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "Attempt #8448" });
    expect(screen.queryByRole("heading", { name: "Consumer 执行结果" })).not.toBeInTheDocument();
    expect(screen.getByText("confidence")).toBeInTheDocument();
    expect(screen.getByText("information_completeness")).toBeInTheDocument();
    expect(screen.getByText("rule_coverage")).toBeInTheDocument();
    expect(screen.getByText("risk")).toBeInTheDocument();
    expect(screen.getAllByText("—")).toHaveLength(4);
    expect(document.querySelectorAll(".attempt-consumer-metric-neutral")).toHaveLength(4);
    expect(screen.getByText("Consumer error")).toBeInTheDocument();
    expect(screen.getByText("Consumer 结果不符合当前契约")).toBeInTheDocument();
  });

  it.each([
    { id: 912, apiStatus: "pending" as const, displayStatus: "等待中" },
    { id: 913, apiStatus: "running" as const, displayStatus: "运行中" },
  ])("shows the newer Consumer run #$id as $displayStatus without replacing the linked metrics", async ({ id, apiStatus, displayStatus }) => {
    getAttemptDetail.mockResolvedValue({
      item: withConsumerResult({
        confidence: "82%",
        information_completeness: "75%",
        rule_coverage: "100%",
        risk: "medium",
        error_reason: "",
        current_run: { id, status: apiStatus },
      }),
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "Attempt #8448" });
    expect(screen.queryByRole("heading", { name: "Consumer 执行结果" })).not.toBeInTheDocument();
    expect(screen.getByText(`新 Consumer run #${id}`)).toBeInTheDocument();
    expect(screen.getByText(displayStatus)).toBeInTheDocument();
    expect(screen.getByText("82%")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("100%")).toBeInTheDocument();
    expect(screen.getByText("medium")).toBeInTheDocument();
  });

  it("shows a queued new Consumer run without rendering a null run id", async () => {
    getAttemptDetail.mockResolvedValue({
      item: withConsumerResult({
        confidence: "82%",
        information_completeness: "75%",
        rule_coverage: "100%",
        risk: "medium",
        error_reason: "",
        current_run: { id: null, status: "pending" },
      }),
      meta: { snapshot_at: "2026-09-14T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "Attempt #8448" });
    expect(screen.queryByRole("heading", { name: "Consumer 执行结果" })).not.toBeInTheDocument();
    expect(screen.getByText("新 Consumer run")).toBeInTheDocument();
    expect(screen.getByText("等待中")).toBeInTheDocument();
    expect(screen.queryByText("#null")).not.toBeInTheDocument();
    expect(screen.getByText("82%")).toBeInTheDocument();
    expect(screen.getByText("75%")).toBeInTheDocument();
    expect(screen.getByText("100%")).toBeInTheDocument();
    expect(screen.getByText("medium")).toBeInTheDocument();
  });

  it("opens the requested Consumer execution instead of silently rendering the generic Attempt page", async () => {
    renderPage("/attempts/8448/execution/consumer");

    expect(await screen.findByRole("heading", { name: "处理过程 · Consumer" })).toBeInTheDocument();
    expect(screen.getByText("这里只展示处理 Agent 形成方案的记录。")).toBeInTheDocument();
    expect(screen.getByText("方案生成 · 第 1 轮")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "返回 Attempt" })).toHaveAttribute("href", "/attempts/8448");
    expect(screen.queryByRole("heading", { name: "生成回复" })).not.toBeInTheDocument();
  });

  it("reaches both roles' Agent records rather than repeating their calls", async () => {
    renderPage();

    expect(await screen.findByRole("link", { name: "查看处理过程" })).toHaveAttribute("href", "/attempts/8448/execution/consumer");
    expect(screen.getByRole("link", { name: "查看审计过程" })).toHaveAttribute("href", "/attempts/8448/execution/audit");
    // The overview keeps a single merged processing section; role-specific
    // Agent records remain available through the action bar.
    expect(screen.getByRole("heading", { name: "处理历史" })).toBeInTheDocument();
  });

  it("puts the Consumer execution page's Agent-record link in the page actions, not a separate card", async () => {
    renderPage("/attempts/8448/execution/consumer");

    await screen.findByRole("heading", { name: "处理过程 · Consumer" });
    // This used to be its own "调用记录" card whose entire content was this
    // one link (or, once the session rotated off disk, one sentence saying
    // so) - strictly less than what the Attempt page banner already offered
    // one click earlier. It carries no record of its own.
    expect(screen.queryByRole("heading", { name: "调用记录" })).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看 Agent 记录" })).toHaveAttribute("href", "/codex/session-consumer");
  });

  it("says the Agent record is gone inline instead of a dead card, when the session has rotated off disk", async () => {
    getAttemptDetail.mockResolvedValue({
      item: { ...detail, agent_sessions: [] },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage("/attempts/8448/execution/consumer");

    await screen.findByRole("heading", { name: "处理过程 · Consumer" });
    expect(screen.queryByRole("link", { name: "查看 Agent 记录" })).not.toBeInTheDocument();
    expect(screen.getByText("本次执行的原生 Agent 过程不可用；详情请查看各运行步骤。")).toBeInTheDocument();
  });

  it("shows the email an email Attempt acted on and the receipt it earned", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        conversation: { label: "邮件", title: "Email unsubscribe", trigger_sender: "noreply@email.openai.com" },
        email: {
          classification_id: "6811963115514558557",
          classification_url: "/email?tab=list&selected=6811963115514558557",
          account_id: "dingtalk_primary",
          action_type: "unsubscribe",
          category: "junk",
          action_plan_id: "email-action-plan:dd0fff87",
          stable_message_identity: "dingtalk_primary:message-id:<msg@host>",
          subject: "有 4 种新图像风格等你尝试",
          sender: "noreply@email.openai.com",
          folder: "已删除邮件",
          received_at: "Sat, 12 Sep 2026 06:18:39 +0000",
          rfc_message_id: "<msg@host>",
          candidate_source: "body_html_https",
          unsubscribe: {
            outcome: "skipped_no_reliable_entry",
            evidence: "page-not-operable",
            result_text: "host='r.openai.com' control_count=0",
            receipt_id: "unsubscribe-receipt:5fd912d9",
            entry_reference: "unsubscribe-entry:870a914f",
            entry_url: "https://r.openai.com/asm/unsubscribe?token=private-token",
            started_at: "2026-09-12T06:21:29+00:00",
            completed_at: "2026-09-12T06:21:29+00:00",
            steps: [{ sequence: 1, operation: "open_entry", state: "skipped_no_reliable_entry" }],
          },
        },
      },
      meta: { snapshot_at: "2026-09-12T06:21:40Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "关联邮件" })).toBeInTheDocument();
    expect(screen.getByText("有 4 种新图像风格等你尝试")).toBeInTheDocument();
    expect(screen.getByText("已删除邮件")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "打开这封邮件" })).toHaveAttribute("href", "/email?tab=list&selected=6811963115514558557");
    expect(screen.getByTestId("attempt-conversation-actions")).toContainElement(screen.getByRole("link", { name: "打开这封邮件" }));
    expect(screen.getByRole("heading", { name: "本次退订运行结果" })).toBeInTheDocument();
    expect(screen.getAllByText("skipped_no_reliable_entry").length).toBeGreaterThan(0);
    expect(screen.getByText("page-not-operable")).toBeInTheDocument();
    expect(screen.getByText("host='r.openai.com' control_count=0")).toBeInTheDocument();
    expect(screen.getByText("open_entry")).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "https://r.openai.com/asm/unsubscribe?token=private-token" })).not.toBeInTheDocument();
    expect(screen.queryByText("退订入口（打开会真实执行退订）")).not.toBeInTheDocument();
  });

  it.each([false, true])("distinguishes missing page evidence from a reused receipt (%s)", async (reused) => {
    getAttemptDetail.mockResolvedValueOnce({
      item: { ...detail, email: {
        classification_id: "email-1", classification_url: "", account_id: "primary",
        action_type: "unsubscribe", category: "subscription", action_plan_id: "plan-1",
        stable_message_identity: "message-1", subject: "Email", sender: "sender@example.com",
        folder: "Inbox", received_at: "", rfc_message_id: "", candidate_source: "header",
        unsubscribe: { outcome: reused ? "done" : "failed_browser", evidence: "",
          result_text: "", receipt_id: reused ? "existing-receipt" : "", entry_reference: "",
          started_at: "", completed_at: "", steps: [], reused_receipt: reused,
          error_code: reused ? "" : "email_unsubscribe_browser_timeout", operation: reused ? "" : "submit_form" },
      } }, meta: { snapshot_at: "2026-10-31T00:00:00Z" },
    });
    renderPage();
    await screen.findByRole("heading", { name: "本次退订运行结果" });
    expect(screen.getByText(reused ? "本次复用既有终态回执，未重新读取页面。" : "本次运行未记录页面文本。")).toBeInTheDocument();
    if (!reused) {
      expect(screen.getByText("email_unsubscribe_browser_timeout")).toBeInTheDocument();
      expect(screen.getByText("submit_form")).toBeInTheDocument();
    }
  });

  it("does not expand an empty counterparty feedback section", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: { ...detail, feedback: { ...detail.feedback, events: [] } },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "反馈迭代" })).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "对方反馈" })).not.toBeInTheDocument();
    expect(screen.queryByText("对方反馈（1-5星）")).not.toBeInTheDocument();
  });

  it("keeps unsubscribe attempts focused on the email receipt instead of duplicate context/process cards", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        context_only_info: "重复的审计上下文",
        email: {
          classification_id: "email-1",
          classification_url: "/email?tab=list&selected=email-1",
          account_id: "primary",
          action_type: "unsubscribe",
          category: "subscription",
          action_plan_id: "plan-1",
          stable_message_identity: "message-1",
          subject: "退订测试",
          sender: "sender@example.com",
          folder: "收件箱",
          received_at: "2026-09-12T00:00:00Z",
          rfc_message_id: "<message-1>",
          candidate_source: "header",
          unsubscribe: null,
        },
      },
      meta: { snapshot_at: "2026-09-12T00:00:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "关联邮件" })).toBeInTheDocument();
    expect(screen.getByText("本次运行未记录页面文本。")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Audit context" })).not.toBeInTheDocument();
    expect(screen.getByRole("heading", { name: "处理历史" })).toBeInTheDocument();
    expect(screen.getByText("重复的审计上下文")).toBeInTheDocument();
    expect(document.querySelector(".attempt-detail-layout + .attempt-process-card")).not.toBeInTheDocument();
  });

  it("keeps the process visible for an Attempt whose transcripts are gone", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [{ title: "exec_command", tool: "exec_command", call_id: "call-9", relevance: "", source: "", args: { command: "rg 岗位" }, format: "", output: "2 个匹配" }],
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "处理历史" })).toBeInTheDocument();
    expect(screen.getByText("exec_command")).toBeInTheDocument();
    expect(screen.getByText("2 个匹配")).toBeInTheDocument();
  });

  it("collapses a plain file-view command to the one line that matters: which file, which lines", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: `/bin/zsh -lc "sed -n '1,240p' /Users/derek/.agents/skills/ceo-mail-review/SKILL.md"`,
            tool: "command_execution",
            call_id: "call-read",
            relevance: "",
            source: "command_execution · sed",
            args: { command: `/bin/zsh -lc "sed -n '1,240p' /Users/derek/.agents/skills/ceo-mail-review/SKILL.md"` },
            format: "terminal",
            output: "--- name: ceo-mail-review\ndescription: ...\n(the entire 240-line skill file)",
          },
        ],
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    expect(screen.getByText("/Users/derek/.agents/skills/ceo-mail-review/SKILL.md")).toBeInTheDocument();
    expect(screen.getByText("第 1-240 行")).toBeInTheDocument();
    // The point is not showing the wrapper command, the raw args, or the
    // file content it read back.
    expect(screen.queryByText(/bin\/zsh/)).not.toBeInTheDocument();
    expect(screen.queryByText(/entire 240-line skill file/)).not.toBeInTheDocument();
  });

  it("leaves a command that isn't a plain file view fully detailed", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: `/bin/zsh -lc "rg 岗位 file.md | head -5"`,
            tool: "command_execution",
            call_id: "call-search",
            relevance: "",
            source: "command_execution · rg",
            args: { command: `/bin/zsh -lc "rg 岗位 file.md | head -5"` },
            format: "terminal",
            output: "3 处匹配",
          },
        ],
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    // Piped into something else, so it did more than view a file - keep the
    // full command/args/output rendering rather than guessing a summary.
    expect(screen.getAllByText(/rg 岗位 file\.md \| head -5/).length).toBeGreaterThan(0);
    expect(screen.getByText("3 处匹配")).toBeInTheDocument();
  });

  it("unwraps a double-encoded MCP tool result instead of showing raw \\n and \\\" escapes", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: "upload_interview_result",
            tool: "upload_interview_result",
            call_id: "call-upload",
            relevance: "",
            source: "hr_mcp · upload_interview_result",
            args: { interview_id: "int-97c2d24b", feedback_summary: "技术强，售前弱" },
            format: "json",
            // What app/codex_history.py actually persists: a pre-stringified
            // envelope whose "text" field is itself JSON-encoded again.
            output: JSON.stringify({
              content: [{ type: "text", text: JSON.stringify({ status: "error", error_code: "INVALID_INPUT", message: "review_basis 不能为空" }) }],
            }, null, 2),
          },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    expect(screen.getByText(/"error_code": "INVALID_INPUT"/)).toBeInTheDocument();
    expect(screen.getByText(/"message": "review_basis 不能为空"/)).toBeInTheDocument();
    // The envelope wrapper and the escaped duplicate are gone, not just
    // reformatted alongside the readable version.
    expect(screen.queryByText(/"content":/)).not.toBeInTheDocument();
    expect(screen.queryByText(/\\n/)).not.toBeInTheDocument();
  });

  it("prefers structured_content over re-parsing the text field when both are present", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: "get_interview_context",
            tool: "get_interview_context",
            call_id: "call-context",
            relevance: "",
            source: "hr_mcp · get_interview_context",
            args: { interview_id: "int-97c2d24b" },
            format: "json",
            output: JSON.stringify({
              // Deliberately a different shape from structured_content below -
              // if the fix ever regresses to re-parsing this field instead,
              // this marker (not the real one) is what would show up.
              content: [{ type: "text", text: JSON.stringify({ candidate_name: "STALE-DO-NOT-SHOW" }) }],
              structured_content: { status: "ok", candidate_name: "周敏" },
            }, null, 2),
          },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    expect(screen.getByText(/"candidate_name": "周敏"/)).toBeInTheDocument();
    expect(screen.queryByText(/STALE-DO-NOT-SHOW/)).not.toBeInTheDocument();
  });

  it("keeps plain-text output (not JSON at all) exactly as returned", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: `/bin/zsh -lc 'ls -la /Users/derek/.codex/skills/dingtalk-chat/'`,
            tool: "command_execution",
            call_id: "call-ls",
            relevance: "",
            source: "command_execution · ls",
            args: { command: `/bin/zsh -lc 'ls -la /Users/derek/.codex/skills/dingtalk-chat/'` },
            format: "terminal",
            output: "ls: /Users/derek/.codex/skills/dingtalk-chat/: No such file or directory\n",
          },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    expect(screen.getByText(/No such file or directory/)).toBeInTheDocument();
  });

  it("shows a multi-line code argument with real line breaks, not escaped \\n", async () => {
    const code = 'const result = {\n  outcome: "no_action",\n  summary: "test"\n};\nconsole.log(JSON.stringify(result, null, 2));';
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: "js",
            tool: "js",
            call_id: "call-repl",
            relevance: "",
            source: "node_repl · js",
            args: { code },
            format: "json",
            output: JSON.stringify({ outcome: "no_action", summary: "test" }, null, 2),
          },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    // JSON.stringify would have shown this whole script as one line with
    // literal \n between statements - the point is real line breaks instead.
    const block = screen.getByText(/const result = \{/);
    expect(block.textContent).toContain("const result = {\n");
    expect(block.textContent).toContain('outcome: "no_action",\n');
    expect(block.textContent).not.toContain("\\n");
  });

  it("splits 调用记录 into 信息查询 and 动作 instead of one undifferentiated list", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          { title: "get_interview_context", tool: "get_interview_context", call_id: "call-1", relevance: "", source: "xiaoqing_interview", args: {}, format: "json", output: "{}" },
          { title: "list_candidate_interviews", tool: "list_candidate_interviews", call_id: "call-2", relevance: "", source: "xiaoqing_interview", args: {}, format: "json", output: "{}" },
          { title: "upload_interview_result", tool: "upload_interview_result", call_id: "call-3", relevance: "", source: "xiaoqing_interview", args: {}, format: "json", output: "{}" },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    const queryGroup = screen.getByRole("heading", { name: "信息查询2" }).closest(".attempt-tool-use-group") as HTMLElement;
    const actionGroup = screen.getByRole("heading", { name: "动作1" }).closest(".attempt-tool-use-group") as HTMLElement;
    expect(within(queryGroup).getByText("get_interview_context")).toBeInTheDocument();
    expect(within(queryGroup).getByText("list_candidate_interviews")).toBeInTheDocument();
    expect(within(queryGroup).queryByText("upload_interview_result")).not.toBeInTheDocument();
    expect(within(actionGroup).getByText("upload_interview_result")).toBeInTheDocument();
  });

  it("treats a recognized file view as 信息查询 and an unrecognized shell command as 动作", async () => {
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          { title: `/bin/zsh -lc "sed -n '1,10p' a.md"`, tool: "command_execution", call_id: "call-read", relevance: "", source: "", args: { command: `/bin/zsh -lc "sed -n '1,10p' a.md"` }, format: "terminal", output: "content" },
          { title: `/bin/zsh -lc "mkdir /tmp/x"`, tool: "command_execution", call_id: "call-mkdir", relevance: "", source: "", args: { command: `/bin/zsh -lc "mkdir /tmp/x"` }, format: "terminal", output: "" },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    const queryGroup = screen.getByRole("heading", { name: "信息查询1" }).closest(".attempt-tool-use-group") as HTMLElement;
    const actionGroup = screen.getByRole("heading", { name: "动作1" }).closest(".attempt-tool-use-group") as HTMLElement;
    expect(within(queryGroup).getByText("a.md")).toBeInTheDocument();
    // A shell command this console cannot read the shape of never gets
    // called safe - it lands in 动作 rather than being assumed harmless.
    expect(within(actionGroup).getAllByText(/mkdir \/tmp\/x/).length).toBeGreaterThan(0);
  });

  it("shows a command once, not the same string as title/source/args, and renders JSON stdout as JSON", async () => {
    const command = `/bin/zsh -lc 'dws oa approval tasks --instance-id abc --format json'`;
    getAttemptDetail.mockResolvedValue({
      item: {
        ...detail,
        agent_sessions: [],
        tool_uses: [
          {
            title: command,
            tool: "command_execution",
            call_id: "call-dws",
            relevance: "",
            source: `command_execution · ${command}`,
            args: { command },
            format: "terminal/json",
            output: '{\n  "errorCode": 0,\n  "success": true\n}\n',
          },
        ],
      },
      meta: { snapshot_at: "2026-09-16T00:00:00Z" },
    });
    renderPage();

    await screen.findByRole("heading", { name: "处理历史" });
    // The exact same shell string used to show up three times: as the
    // header title, the header source, and again wrapped as {"command": ...}
    // JSON args. It should now show up exactly once.
    expect(screen.getAllByText(/dws oa approval tasks/).length).toBe(1);
    expect(screen.queryByText("参数")).not.toBeInTheDocument();
    expect(screen.queryByText(/"command":/)).not.toBeInTheDocument();
    // The command's JSON stdout is real JSON, not command-line text - it
    // still renders parsed and indented under 结果.
    expect(screen.getByText("结果")).toBeInTheDocument();
    expect(screen.getByText(/"errorCode": 0/)).toBeInTheDocument();
  });

  it("keeps every post-header section inside the main and sidebar columns", async () => {
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    const layout = document.querySelector(".attempt-detail-layout");
    expect(layout).toBeInTheDocument();
    expect(layout?.querySelector(".attempt-detail-main")).toContainElement(screen.getByRole("heading", { name: "Trigger" }));
    expect(layout?.querySelector(".attempt-detail-main")).toContainElement(screen.getByRole("heading", { name: "处理历史" }));
    expect(layout?.querySelector(".attempt-review-side")).toContainElement(screen.getByRole("heading", { name: "反馈迭代" }));
    expect(screen.queryByRole("heading", { name: "Audit context" })).not.toBeInTheDocument();
    expect(document.querySelector(".attempt-detail-layout + *")).toBeNull();
  });

  it("submits the inline feedback form with the edited values", async () => {
    const user = userEvent.setup();
    renderPage();

    const feedback = await screen.findByLabelText("内部反馈意见");
    await user.clear(feedback);
    await user.type(feedback, "补充来源");
    await user.click(screen.getByRole("button", { name: "保存反馈" }));

    expect(command).toHaveBeenCalledWith(
      "/api/console/history/8448/feedback",
      { feedback: "补充来源", corrected_reply: "建议回复" },
    );
    expect(await screen.findByText("反馈已保存")).toBeInTheDocument();
  });

  it("requires confirmation before rerunning a failed Attempt", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    getAttemptDetail.mockResolvedValueOnce({
      item: { ...detail, status: { ...detail.status, raw: "failed" }, actions: { ...detail.actions, can_rerun: true, terminal: false, action_label: "需要处理" } },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    await user.click(await screen.findByRole("button", { name: "重新处理" }));
    expect(window.confirm).toHaveBeenCalledWith("确认重新处理这条 Attempt？");
    expect(command).toHaveBeenCalledWith("/api/console/history/8448/rerun");
    vi.restoreAllMocks();
  });

  it("allows eligible WeChat history to prepare another draft through the generic rerun action", async () => {
    const user = userEvent.setup();
    const confirm = vi.spyOn(window, "confirm").mockReturnValue(true);
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        channel: "wechat",
        actions: { ...detail.actions, can_rerun: true, can_resend_wechat: true },
      },
      meta: { snapshot_at: "2026-09-26T21:19:35Z" },
    });
    renderPage();

    await user.click(await screen.findByRole("button", { name: "重新起草" }));
    expect(confirm).toHaveBeenCalledWith("确认重新起草这条微信回复？");
    expect(command).toHaveBeenCalledExactlyOnceWith("/api/console/history/8448/rerun");
    expect(screen.queryByRole("button", { name: "再次发送" })).not.toBeInTheDocument();
    vi.restoreAllMocks();
  });

  it("uses server-owned reevaluation wording only when the backend permits rerun", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: {
          ...detail.status,
          raw: "failed",
          message: "重新评估候选，不重放历史被拒执行",
        },
        actions: {
          ...detail.actions,
          can_rerun: true,
          terminal: false,
          rerun_label: "重新评估候选",
          rerun_confirmation: "确认重新评估候选？不会重放历史被拒执行。",
        },
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByText("重新评估候选，不重放历史被拒执行")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "重新评估候选" }));
    expect(window.confirm).toHaveBeenCalledWith("确认重新评估候选？不会重放历史被拒执行。");
    expect(command).toHaveBeenCalledWith("/api/console/history/8448/rerun");
    vi.restoreAllMocks();
  });

  it("does not offer rerun for an explicit runtime risk refusal", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: {
          ...detail.status,
          raw: "failed",
          message: "运行时已拒绝当前动作，历史候选不能直接重放。",
        },
        failure_reason: "需要提交实质不同的方案或明确授权。",
        actions: {
          ...detail.actions,
          can_rerun: false,
          rerun_block_reason: "运行时已拒绝当前动作，历史候选不能直接重放。",
          terminal: false,
          action_label: "需要处理",
        },
      },
      meta: { snapshot_at: "2026-08-29T10:01:00Z" },
    });
    renderPage();

    expect(await screen.findByRole("heading", { name: "Attempt #8448" })).toBeInTheDocument();
    expect(
      await within(screen.getByTestId("attempt-conversation-actions")).findByRole("status"),
    ).toHaveTextContent(/历史候选不能直接重放/);
    expect(screen.queryByRole("button", { name: "重新处理" })).not.toBeInTheDocument();
  });

  it("refreshes the Attempt after submitting a custom human decision", async () => {
    const user = userEvent.setup();
    vi.spyOn(window, "confirm").mockReturnValue(true);
    const decisionDetail = {
      ...detail,
      status: { ...detail.status, raw: "needs_human", requires_decision: true },
      human_decision: {
        candidate_id: 31, candidate_digest: "reviewed-digest", review_id: 41,
        reason: "需要选定已审核的处理方式", requested_input: "补充新事实或处理要求",
        basis: { verified_facts: [], rule_evidence: [], quality_explanation: "", no_external_action_evidence: [], conclusion: "" },
        authorization_plan: null, selection: null,
      },
      decision_options: [{
        key: "notify_applicant",
        label: "授权通知申请人",
        consequence: "会向实际申请人发送一条钉钉消息。",
        plan: { actions: [{ description: "向申请人发送审核结论" }] },
        url: "/api/console/history/8448/human-decision",
      }],
    };
    getAttemptDetail.mockResolvedValueOnce({ item: decisionDetail, meta: { snapshot_at: "2026-09-08T10:01:00Z" } });
    getAttemptDetail.mockResolvedValueOnce({ item: detail, meta: { snapshot_at: "2026-09-08T10:02:00Z" } });
    command.mockResolvedValueOnce({ ok: true, message: "人工决策已提交", meta: { updated_at: "" } });
    renderPage();

    const instruction = await screen.findByLabelText("补充新事实或处理要求");
    expect(screen.getByRole("button", { name: "提交补充信息" })).toBeDisabled();
    await user.type(instruction, "保留审批已执行事实，不向申请人发送额外通知。");
    await user.click(screen.getByRole("button", { name: "提交补充信息" }));

    expect(command).toHaveBeenCalledWith(
      "/api/console/history/8448/human-decision",
      { kind: "supplement", candidate_id: 31, candidate_digest: "reviewed-digest", review_id: 41, instruction: "保留审批已执行事实，不向申请人发送额外通知。" },
    );
    expect(await screen.findByText("人工决策已提交")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "可选处理方式" })).not.toBeInTheDocument();
    expect(getAttemptDetail).toHaveBeenCalledTimes(2);
    vi.restoreAllMocks();
  });

  it("separates a selected plan's partial execution from verified receipts", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: { ...detail.status, raw: "failed", message: "审核方案没有全部核验完成。" },
        system_execution: {
          candidate_id: 31, review_id: 41, stage_index: 1, is_current: true,
          execution_id: 51, status: "uncertain", summary: "通知尚未核验",
          error: { code: "external_action_uncertain" }, verified_actions: 1, total_actions: 2,
          actions: [
            { action_index: 0, action_identity: "oa", description: "通过审批", operation: "approve",
              status: "verified", result: {}, receipt: { external_action_key: "oa-receipt", provider_result: { task_id: "original-oa-node" } } },
            { action_index: 1, action_identity: "notify", description: "通知申请人", operation: "send_direct_message",
              status: "uncertain", result: { reason: "provider_exception", source_code: "TIMEOUT" }, receipt: null },
          ],
        },
      },
      meta: { snapshot_at: "2026-10-04T10:02:00Z" },
    });
    renderPage();
    const progress = await screen.findByRole("region", { name: "系统执行进度" });
    expect(within(progress).getByText("已核验 1 / 2 项动作")).toBeInTheDocument();
    expect(within(progress).getByText("外部结果待核验")).toBeInTheDocument();
    expect(within(progress).getByText("通过审批")).toBeInTheDocument();
    expect(within(progress).getByText("通知申请人")).toBeInTheDocument();
    expect(within(progress).getByText("oa-receipt")).toBeInTheDocument();
    expect(within(progress).getByText(/original-oa-node/)).toBeInTheDocument();
    expect(within(progress).getByText(/TIMEOUT/)).toBeInTheDocument();
    expect(within(progress).getAllByText("已核验回执")).toHaveLength(1);
  });

  it("shows the verified WeChat delivery above the earlier failed execution", async () => {
    const user = userEvent.setup();
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        status: { ...detail.status, raw: "done", message: "已通过微信读回确认这条回复已发送。" },
        audit_explanation: { title: "审计说明", text: "未能确认（原因：target_open_failed）" },
        system_execution: {
          candidate_id: 31, review_id: 41, stage_index: 0, is_current: true,
          execution_id: 51, status: "failed", summary: "target_open_failed",
          error: { code: "external_action_failed" }, verified_actions: 0, total_actions: 1,
          verified_wechat_delivery: { message_id: "wx-outbound", sent_at: "2026-11-14T05:54:48Z" },
          actions: [{ action_index: 0, action_identity: "wechat", description: "微信回复",
            operation: "send_message", status: "failed", result: {}, receipt: null }],
        },
      },
      meta: { snapshot_at: "2026-11-14T05:55:04Z" },
    });
    renderPage();

    const progress = await screen.findByRole("region", { name: "系统执行进度" });
    expect(within(progress).getByText("微信回复已发送并核验")).toBeVisible();
    expect(within(progress).getByText("wx-outbound")).toBeVisible();
    const history = within(progress).getByText("原始系统执行记录");
    expect(within(progress).getByText(/^原始方案.*执行失败/)).not.toBeVisible();
    expect(screen.getByText("原始审计摘要")).toBeInTheDocument();
    await user.click(history);
    expect(within(progress).getByText(/^原始方案.*执行失败/)).toBeVisible();
    expect(within(progress).getByText("target_open_failed")).toBeVisible();
  });

  it("does not describe an empty execution error as a problem after verified completion", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: { ...detail, system_execution: {
        candidate_id: 31, review_id: 41, stage_index: 0, is_current: false,
        execution_id: 51, status: "done", summary: "All actions verified",
        error: { code: "", retryable: false, authorization_required: false },
        verified_actions: 1, total_actions: 1,
        actions: [{ action_index: 0, action_identity: "notify", description: "通知申请人",
          operation: "send_direct_message", status: "verified", result: {},
          receipt: { external_action_key: "send-receipt", provider_result: { message_id: "original-message" } } }],
      } }, meta: { snapshot_at: "2026-10-04T10:02:00Z" },
    });
    renderPage();
    const progress = await screen.findByRole("region", { name: "系统执行进度" });
    expect(within(progress).getByText(/历史方案/)).toBeInTheDocument();
    expect(within(progress).getByText(/全部动作已核验完成/)).toBeInTheDocument();
    expect(within(progress).queryByText("执行问题详情")).not.toBeInTheDocument();
  });

  it("shows a pending WeChat draft without legacy delivery actions", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        channel: "wechat",
        manual_wechat_reply: { id: 11, status: "pending", reply_text: "准备好的回复", message_id: "", sent_at: "" },
        actions: {
          ...detail.actions,
          terminal: true,
          can_recall: true,
          can_resend_wechat: true,
          delivery_action_label: "重试发送",
          delivery_action_url: "/api/console/wechat/deliveries/101/retry",
          wechat_open_url: "/api/console/history/8448/open-wechat-message",
        },
      },
      meta: { snapshot_at: "2026-09-08T22:39:47Z" },
    });
    renderPage();

    expect(await screen.findByText("待本人发送")).toBeVisible();
    expect(screen.getByText("准备好的回复")).toBeVisible();
    expect(screen.getByRole("button", { name: "复制回复" })).toBeVisible();
    expect(screen.queryByRole("button", { name: /重试发送|再次发送|撤回发送|查看微信消息/ })).not.toBeInTheDocument();
    expect(screen.queryByText("无需操作")).not.toBeInTheDocument();
    expect(screen.queryByText("微信消息 ID")).not.toBeInTheDocument();
    expect(command).not.toHaveBeenCalled();
  });

  it("shows the sender readback separately from local preparation and keeps History navigation", async () => {
    getAttemptDetail.mockResolvedValueOnce({
      item: {
        ...detail,
        channel: "wechat",
        manual_wechat_reply: { id: 11, status: "sent", reply_text: "准备好的回复", message_id: "wx-sent", sent_at: "2026-09-08T22:40:01Z" },
      },
      meta: { snapshot_at: "2026-09-08T22:41:00Z" },
    });
    renderPage();

    expect(await screen.findByText("发送已核验")).toBeVisible();
    expect(screen.getByText("wx-sent")).toBeVisible();
    expect(screen.getByText("发送时间")).toBeVisible();
    expect(screen.queryByRole("button", { name: "复制回复" })).not.toBeInTheDocument();
    expect(screen.getByTestId("attempt-title-row")).toContainElement(screen.getByRole("link", { name: "返回 History" }));
  });
});
