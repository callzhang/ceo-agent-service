import { render, screen, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const { command, getResource } = vi.hoisted(() => ({ command: vi.fn(), getResource: vi.fn() }));
vi.mock("../api/console", () => ({
  command,
  getResource,
  displayValue: (value: unknown) => typeof value === "string" ? value : JSON.stringify(value),
}));

import { HistoryTaskPage } from "./HistoryTaskPage";

function renderHistoryTask() {
  return render(<MemoryRouter initialEntries={["/history/tasks/7"]}><Routes><Route path="/history/tasks/:taskId" element={<HistoryTaskPage />} /></Routes></MemoryRouter>);
}

describe("HistoryTaskPage", () => {
  beforeEach(() => {
    command.mockReset();
    getResource.mockReset();
    getResource.mockResolvedValue({
      item: {
        task: { id: 7, title: "采购审批", channel: "dingtalk", sender: "Avery", trigger_text: "请审批", status: "done", error: "", execution_generation: "g2", created_at: "2026-08-29T00:00:00Z", updated_at: "2026-08-29T01:00:00Z" },
        runs: [
          { id: 1, execution_generation: "g1", current: false, role: "consumer", proposal_revision: 0, turn_attempt: 0, status: "completed", started_at: "2026-08-29T00:00:00Z", completed_at: "" },
          { id: 2, execution_generation: "g2", current: true, role: "audit", proposal_revision: 1, turn_attempt: 0, status: "completed", started_at: "2026-08-29T01:00:00Z", completed_at: "" },
        ],
        attempts: [{ id: 11, action: "send_reply", status: "sent", updated_at: "2026-08-29T01:00:00Z", summary: "已回复", detail_url: "/attempts/11" }],
      },
      meta: { snapshot_at: "2026-08-29T01:00:00Z" },
    });
  });

  it("distinguishes a verified response from a previous clarification", async () => {
    const { item, meta } = await getResource();
    getResource.mockResolvedValueOnce({ item: { ...item, verified_actions: [
      { operation: "send_direct_message", receipt_id: 50, current: false, response: "", verified_at: "2026-12-22 23:15:35" },
      { operation: "respond_calendar_event", receipt_id: 51, current: true, response: "accepted", verified_at: "2026-12-22 23:35:31" },
    ] }, meta });
    renderHistoryTask();
    const results = await screen.findByRole("region", { name: "已核验动作" });
    expect(results).toHaveTextContent("日历邀请 · 已接受");
    expect(results).toHaveTextContent("回执 #51");
    expect(results).toHaveTextContent("历史回执 #50");
    expect(results).toHaveTextContent("发送私聊");
    expect(results.querySelector("time")).toHaveAttribute("datetime", "2026-12-22T23:35:31.000Z");
  });

  it("shows the current WeChat draft alongside local completion and keeps past attempts distinct", async () => {
    const { item, meta } = await getResource();
    getResource.mockResolvedValueOnce({
      item: {
        ...item,
        task: { ...item.task, title: "微信草稿", channel: "wechat", error: "old_delivery_error", manual_wechat_reply: { status: "pending" } },
        attempts: [
          { ...item.attempts[0], status: "failed", summary: "原始投递失败" },
          { ...item.attempts[0], id: 12, action: "prepare_wechat_reply", status: "done", detail_url: "/attempts/12", summary: "已准备草稿", manual_wechat_reply: { status: "pending" } },
        ],
      },
      meta,
    });

    renderHistoryTask();

    const overview = (await screen.findByRole("heading", { name: "微信草稿" })).closest("section")!;
    expect(within(overview).getByText("已完成")).toBeVisible();
    expect(within(overview).getByText("待本人发送")).toBeVisible();
    expect(within(overview).queryByText("old_delivery_error")).not.toBeInTheDocument();
    const previousAttempt = screen.getByRole("link", { name: /原始投递失败/ });
    expect(within(previousAttempt).getByText("失败")).toBeVisible();
    const currentAttempt = screen.getByRole("link", { name: /已准备草稿/ });
    expect(within(currentAttempt).getByText("待本人发送")).toBeVisible();
    expect(currentAttempt).toHaveAttribute("href", "/attempts/12");
  });

  it("lists the task's attempts and runs, each attempt opening its detail page", async () => {
    renderHistoryTask();

    expect(await screen.findByRole("heading", { name: "采购审批" })).toBeInTheDocument();
    expect(getResource).toHaveBeenCalledWith("/api/console/history/tasks/7", expect.anything());
    expect(screen.getByRole("link", { name: /send_reply/ })).toHaveAttribute("href", "/attempts/11");
    expect(screen.getByRole("region", { name: "执行过程" })).toHaveTextContent("Consumer");
    expect(screen.getByRole("region", { name: "执行过程" })).toHaveTextContent("Audit");
    expect(screen.getByRole("region", { name: "执行过程" })).toHaveTextContent("当前代");
  });
  it.each([
    ["failed", "retry_current_input", "用当前输入重新处理", "已使用当前输入重新提交。"],
    ["processing", "resume_stalled", "恢复中断任务", "中断的任务已交回队列。"],
  ])("applies a displayed recovery operation to a %s task without an Attempt", async (status, operation, label, message) => {
    const { item, meta } = await getResource();
    const taskHistory = { ...item, task: { ...item.task, status }, attempts: [] };
    getResource
      .mockResolvedValueOnce({ item: taskHistory, meta })
      .mockResolvedValueOnce({
        item: {
          execution_generation: "g2",
          reason: "原读取失败",
          operations: [{ operation, label, effect: "现有记录保留。", run_id: 2 }],
        },
        meta,
      })
      .mockResolvedValueOnce({ item: { ...taskHistory, task: { ...taskHistory.task, status: "pending" } }, meta });
    command.mockResolvedValue({ ok: true, message });
    const user = userEvent.setup();

    renderHistoryTask();

    await user.click(await screen.findByRole("button", { name: "查看恢复选项" }));
    expect(await screen.findByText("现有记录保留。")).toBeVisible();
    expect(command).not.toHaveBeenCalled();
    await user.click(screen.getByRole("button", { name: label }));
    expect(command).toHaveBeenCalledWith("/api/console/recovery/reply-task/7", {
      operation,
      execution_generation: "g2",
      run_id: 2,
    });
    expect(await screen.findByText(message)).toBeVisible();
  });
});
