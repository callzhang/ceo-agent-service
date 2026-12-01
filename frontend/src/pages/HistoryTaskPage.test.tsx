import { render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getResource = vi.hoisted(() => vi.fn());
vi.mock("../api/console", () => ({
  getResource,
  displayValue: (value: unknown) => typeof value === "string" ? value : JSON.stringify(value),
}));

import { HistoryTaskPage } from "./HistoryTaskPage";

function renderHistoryTask() {
  return render(<MemoryRouter initialEntries={["/history/tasks/7"]}><Routes><Route path="/history/tasks/:taskId" element={<HistoryTaskPage />} /></Routes></MemoryRouter>);
}

describe("HistoryTaskPage", () => {
  beforeEach(() => {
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
});
