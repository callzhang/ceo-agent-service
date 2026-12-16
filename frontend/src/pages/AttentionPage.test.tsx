import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const listAttention = vi.hoisted(() => vi.fn());

vi.mock("../api/console", () => ({
  listAttention,
  displayValue: (value: unknown) => typeof value === "string" ? value : JSON.stringify(value) || "未提供",
}));

import { AttentionPage } from "./AttentionPage";

describe("AttentionPage", () => {
  beforeEach(() => {
    listAttention.mockResolvedValue({
      items: [
        { id: "runtime:provider_timeout:worker", category: "Service error", root_cause: "provider_timeout", context: "worker", severity: "error", count: 3, summary: "Provider timeout", error: "retryable", updated_at: "2026-08-29 16:20:00", links: [{ label: "查看 Attempt", href: "/attempts/1" }] },
        { id: "task:owner_missing:Sales", category: "Work item", root_cause: "owner_missing", context: "Sales", severity: "warning", count: 1, summary: "需要补充负责人", error: "owner_missing", updated_at: "2026-08-29 16:18:00", links: [] },
        { id: "scheduled:runtime:42", category: "Scheduled task", root_cause: "scheduled_task_runtime_unavailable", context: "scheduled-task:42", severity: "error", count: 1, summary: "Runtime unavailable", error: "runtime unavailable", updated_at: "2026-08-29 16:17:00", links: [{ label: "查看详情", href: "/scheduled-tasks?id=42" }] },
      ],
      meta: { page: 1, page_size: 20, total: 2, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T16:20:00Z" },
    });
  });

  it("expands the affected replies inside one component incident", async () => {
    listAttention.mockResolvedValueOnce({
      items: [{
        id: "dispatcher", category: "组件故障", root_cause: "任务派发组件不可用",
        context: "agent-cron-dispatcher", severity: "error", count: 1,
        summary: "100 个已到期的回复任务等待派发。", updated_at: "2026-12-11", links: [],
        affectedTasks: Array.from({ length: 100 }, (_, index) => ({
          id: index + 1, title: `回复任务 ${index + 1}`, href: `/history/tasks/${index + 1}`,
        })),
      }],
      meta: { total: 1, snapshot_at: "2026-12-11T00:00:00Z" },
    });
    render(<MemoryRouter><AttentionPage /></MemoryRouter>);
    const card = await screen.findByRole("listitem");
    expect(within(card).queryByRole("list", { name: "受影响的回复任务" })).not.toBeInTheDocument();
    fireEvent.click(within(card).getByRole("button", { name: "查看详情" }));
    const tasks = within(card).getByRole("list", { name: "受影响的回复任务" });
    expect(within(tasks).getAllByRole("link")).toHaveLength(100);
    expect(within(tasks).getByRole("link", { name: "回复任务 100 · #100" })).toHaveAttribute("href", "/history/tasks/100");
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("shows a red unresolved-count badge and compact expandable issue cards", async () => {
    render(<MemoryRouter initialEntries={["/attention"]}><Routes><Route path="/attention" element={<AttentionPage />} /></Routes></MemoryRouter>);

    expect(await screen.findByLabelText("5 个未解决问题")).toHaveClass("attention-count-badge");
    expect(screen.getByText("5")).toBeInTheDocument();
    expect(screen.getByRole("list", { name: "待处理问题" })).toBeInTheDocument();
    expect(screen.queryByRole("table", { name: "待处理问题" })).not.toBeInTheDocument();
    expect(screen.getByText("Provider timeout")).toBeInTheDocument();

    fireEvent.click(screen.getAllByRole("button", { name: "查看详情" })[0]);
    expect(screen.getByText("retryable")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "查看 Attempt" })).toHaveAttribute("href", "/attempts/1");
    const scheduledCard = screen.getByText("Runtime unavailable").closest("article");
    expect(scheduledCard).not.toBeNull();
    fireEvent.click(within(scheduledCard as HTMLElement).getByRole("button", { name: "查看详情" }));
    expect(within(scheduledCard as HTMLElement).getByRole("link", { name: "查看详情" })).toHaveAttribute("href", "/scheduled-tasks?id=42");
  });

  it("opens the persisted Attempt directly from a collapsed Failed card", async () => {
    render(<MemoryRouter initialEntries={["/attention"]}><Routes>
      <Route path="/attention" element={<AttentionPage />} />
      <Route path="/attempts/:id" element={<p>Attempt detail opened</p>} />
    </Routes></MemoryRouter>);
    const link = await screen.findByRole("link", { name: "查看 Attempt" });
    expect(link).toBeVisible();
    expect(screen.queryByText("retryable")).not.toBeVisible();
    fireEvent.click(link);
    expect(screen.getByText("Attempt detail opened")).toBeInTheDocument();
  });

  it("refreshes the current attention snapshot automatically", async () => {
    vi.useFakeTimers();
    listAttention
      .mockResolvedValueOnce({ items: [{ id: "first", category: "Service error", root_cause: "first", context: "worker", severity: "error", count: 1, summary: "First error", error: "first", updated_at: "2026-08-29 16:20:00", links: [] }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T16:20:00Z" } })
      .mockResolvedValueOnce({ items: [], meta: { page: 1, page_size: 20, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T16:20:10Z" } });

    render(<MemoryRouter initialEntries={["/attention"]}><Routes><Route path="/attention" element={<AttentionPage />} /></Routes></MemoryRouter>);
    await vi.waitFor(() => expect(screen.getByText("First error")).toBeInTheDocument());

    await vi.advanceTimersByTimeAsync(10_000);

    await vi.waitFor(() => expect(screen.getByText("当前没有待处理问题")).toBeInTheDocument());
    expect(listAttention.mock.calls.length).toBeGreaterThanOrEqual(2);
  });
});
