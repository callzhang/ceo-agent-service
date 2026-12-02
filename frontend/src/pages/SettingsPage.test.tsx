import { act, fireEvent, render, screen, waitFor, within } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { beforeEach, describe, expect, it, vi } from "vitest";

const getPromptPreview = vi.hoisted(() => vi.fn());
vi.mock("../api/promptPreview", () => ({ getPromptPreview }));

const getWechatReplyDrafts = vi.hoisted(() => vi.fn());
const saveWechatReplyDraftSettings = vi.hoisted(() => vi.fn());
const getSettings = vi.hoisted(() => vi.fn());
const saveSettings = vi.hoisted(() => vi.fn());
const getStatus = vi.hoisted(() => vi.fn());
const listAttention = vi.hoisted(() => vi.fn());
const listWechat = vi.hoisted(() => vi.fn());
const listWechatTargets = vi.hoisted(() => vi.fn());
const saveWechatReplyScope = vi.hoisted(() => vi.fn());
const listEmailAccounts = vi.hoisted(() => vi.fn());
const createEmailAccount = vi.hoisted(() => vi.fn());
const updateEmailAccount = vi.hoisted(() => vi.fn());
const testEmailAccount = vi.hoisted(() => vi.fn());
const getSkillFeatures = vi.hoisted(() => vi.fn());
const toggleSkillFeature = vi.hoisted(() => vi.fn());
const listManagedSkills = vi.hoisted(() => vi.fn());
const listManagedSkillRevisions = vi.hoisted(() => vi.fn());
const createManagedSkillRevision = vi.hoisted(() => vi.fn());
const getCurrentRuntimeSkillConfig = vi.hoisted(() => vi.fn());
const createRuntimeSkillConfig = vi.hoisted(() => vi.fn());
const listRuntimeSkillLoadReceipts = vi.hoisted(() => vi.fn());
const createManagedSkill = vi.hoisted(() => vi.fn());
const getFeedbackIterationCapability = vi.hoisted(() => vi.fn());
const setFeedbackIterationCapability = vi.hoisted(() => vi.fn());
const exportManagedSkillRevision = vi.hoisted(() => vi.fn());
const startConnectorLogin = vi.hoisted(() => vi.fn());
const getMcpSettings = vi.hoisted(() => vi.fn());
const saveMcpSettings = vi.hoisted(() => vi.fn());
const renameRuntimeRoute = vi.hoisted(() => vi.fn());

vi.mock("../api/console", () => ({ getWechatReplyDrafts, saveWechatReplyDraftSettings, getMcpSettings, saveMcpSettings, getSettings, saveSettings, renameRuntimeRoute, getStatus, listAttention, listWechat, listWechatTargets, saveWechatReplyScope, listEmailAccounts, createEmailAccount, updateEmailAccount, testEmailAccount, getSkillFeatures, toggleSkillFeature, startConnectorLogin, displayValue: (value: unknown) => typeof value === "string" ? value || "未提供" : JSON.stringify(value) || "未提供" }));
vi.mock("../api/skills", () => ({ listManagedSkills, createManagedSkill, listManagedSkillRevisions, createManagedSkillRevision, getCurrentRuntimeSkillConfig, createRuntimeSkillConfig, listRuntimeSkillLoadReceipts, getFeedbackIterationCapability, setFeedbackIterationCapability, exportManagedSkillRevision }));

import { SettingsPage } from "./SettingsPage";

function renderSettings(path: string) {
  return render(<MemoryRouter initialEntries={[path]}><Routes><Route path="/settings" element={<SettingsPage />} /></Routes></MemoryRouter>);
}

describe("SettingsPage", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    getWechatReplyDrafts.mockResolvedValue({ item: { enabled: false, drafts: [] }, meta: { snapshot_at: "" } });
    getSkillFeatures.mockResolvedValue({ features: [{ feature_id: "wechat_auto_reply", name: "WeChat Auto Reply", description: "", skills: ["ceo-wechat"], enabled: true, status: "ready" }], skills: [] });
    listAttention.mockResolvedValue({ items: [], meta: { page: 1, page_size: 20, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValue({ items: [], meta: { page: 1, page_size: 20, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechatTargets.mockResolvedValue({ items: [], account_id: "", meta: { page: 1, page_size: 50, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listEmailAccounts.mockResolvedValue({ items: [], meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    getFeedbackIterationCapability.mockResolvedValue({ enabled: true, config_id: 1, status: "pending_restart", active: { enabled: false, config_id: 0, status: "active" } });
    getSettings.mockResolvedValue({
      item: {
        section: "configuration",
        fields: { USER_ALIAS: "磊哥" },
        notes: ["Producer 负责发现候选消息，Consumer 负责执行 reply task。"],
        sections: [{ title: "快路径", items: [{ label: "入口", description: "扫描未读会话并进入队列。" }] }],
        groups: [{ name: "Runtime & Identity", items: [{ key: "USER_ALIAS", value: "磊哥", description: "用户别名", editable: true }] }],
        compatibility: [],
      },
      meta: { snapshot_at: "2026-08-29T00:00:00Z" },
    });
  });

  it("shows a red unresolved Attention badge in the Settings navigation", async () => {
    listAttention.mockResolvedValueOnce({
      items: [
        { count: 4 },
        { count: 1 },
      ],
      meta: { page: 1, page_size: 20, total: 2, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" },
    });

    renderSettings("/settings?tab=configuration");

    const badge = await screen.findByLabelText("5 个未解决问题");
    expect(badge).toHaveClass("settings-nav-badge");
    expect(badge).toHaveTextContent("5");
  });

  it("ends a settings request the server never answers with a message, not a spinner", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    try {
      getSettings.mockImplementationOnce((_section: string, signal?: AbortSignal) => new Promise((_resolve, reject) => {
        signal?.addEventListener("abort", () => reject(new DOMException("aborted", "AbortError")));
      }));

      renderSettings("/settings?tab=connectors");
      expect(await screen.findByText("正在加载…")).toBeInTheDocument();

      await vi.advanceTimersByTimeAsync(31_000);

      expect(await screen.findByRole("alert")).toHaveTextContent("加载超过 30 秒没有返回");
      expect(screen.queryByText("正在加载…")).not.toBeInTheDocument();
    } finally {
      vi.useRealTimers();
    }
  });

  it("restores the explanatory producer routing sections on Info", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "info", fields: { principal: "磊哥" }, notes: ["Producer 负责发现候选消息，Consumer 负责执行 reply task。"], sections: [{ title: "快路径", items: [{ label: "入口", description: "扫描未读会话并进入队列。" }] }] }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=info");

    expect(await screen.findByRole("heading", { name: "快路径" })).toBeInTheDocument();
    expect(screen.getByText("扫描未读会话并进入队列。")).toBeInTheDocument();
    expect(screen.getByText("Producer 负责发现候选消息，Consumer 负责执行 reply task。")).toBeInTheDocument();
  });

  it("renders configuration groups instead of flattening the settings DTO", async () => {
    renderSettings("/settings?tab=configuration");

    expect(await screen.findByRole("heading", { name: "Runtime & Identity" })).toBeInTheDocument();
    expect(screen.getByLabelText("USER_ALIAS")).toHaveValue("磊哥");
    expect(screen.getByText("用户别名")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Configuration" })).toHaveClass("active");
    expect(screen.getByRole("link", { name: "Status" })).not.toHaveClass("active");
  });

  const runtimeDto = (fields: Record<string, string>, extra: Record<string, unknown> = {}) => ({
    item: { section: "agent-runtime", fields, friday_cli: { available: true, path: "/Applications/Friday.app/Contents/MacOS/friday-cli" }, ...extra },
    meta: { snapshot_at: "2026-08-29T00:00:00Z" },
  });

  const enterEditMode = async (user: ReturnType<typeof userEvent.setup>) => {
    await user.click(await screen.findByRole("button", { name: "编辑线路" }));
  };

  it("prefills saved Agent Runtime credentials from the settings DTO", async () => {
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,codex_api",
      CEO_RUNTIME_CODEX_API_KIND: "codex_api",
      CEO_RUNTIME_CODEX_API_API_KEY: "codex-token",
    }));
    renderSettings("/settings?tab=agent-runtime");

    expect(await screen.findByLabelText("codex_api API Token")).toHaveValue("codex-token");
    // Nothing is editable until the page is put into edit mode.
    expect(screen.getByLabelText("codex_api API Token")).toBeDisabled();
    expect(screen.getByRole("switch", { name: "启用 codex_api" })).toBeDisabled();
  });

  it("gives only the three built-in routes a fixed name; every other route can be renamed", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,codex_api,claude_oauth,claude_api,friday_runtime,qwen_gpu4",
      CEO_RUNTIME_CODEX_API_KIND: "codex_api",
      CEO_RUNTIME_CODEX_API_MODEL: "MiniMax-M3",
      CEO_RUNTIME_CLAUDE_API_KIND: "claude_api",
      CEO_RUNTIME_CLAUDE_API_MODEL: "claude-opus-5",
      CEO_RUNTIME_QWEN_GPU4_KIND: "codex_api",
      CEO_RUNTIME_QWEN_GPU4_MODEL: "qwen3.8-27b",
      CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT: "medium",
    }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    for (const builtIn of ["Codex OAuth", "Claude OAuth", "Friday Runtime"]) {
      expect(screen.getByRole("heading", { name: builtIn })).toBeInTheDocument();
      expect(screen.queryByLabelText(`${builtIn} 名称`)).toBeNull();
    }
    // The former built-in API routes are ordinary added cards now.
    for (const added of ["codex_api", "claude_api", "qwen_gpu4"]) {
      expect(screen.getByLabelText(`${added} 名称`)).toHaveValue(added);
    }
    expect(screen.queryByRole("heading", { name: "Codex API" })).toBeNull();
    expect(screen.queryByRole("heading", { name: "Claude API" })).toBeNull();
    // An added route's model is free text.
    expect(screen.getByLabelText("codex_api 模型")).toHaveValue("MiniMax-M3");
    expect(screen.getByLabelText("claude_api 模型")).toHaveValue("claude-opus-5");
    expect(screen.getByLabelText("qwen_gpu4 Thinking strength")).toHaveValue("medium");
  });

  it("numbers the cards in failover order and marks the ones switched off", async () => {
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,claude_oauth",
    }));
    renderSettings("/settings?tab=agent-runtime");

    const steps = (await screen.findAllByRole("listitem")).map((item) => item.textContent ?? "");
    expect(steps[0]).toContain("1");
    expect(steps[0]).toContain("Codex OAuth");
    expect(steps[1]).toContain("2");
    expect(steps[1]).toContain("Claude OAuth");
    // A built-in route that is off keeps its card, without a position in the order.
    expect(steps.some((text) => text.includes("–") && text.includes("Friday Runtime"))).toBe(true);
    expect(steps).toHaveLength(3);
  });

  it("edits only after 编辑, and turns a route on into its canonical place", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,friday_runtime",
    }));
    renderSettings("/settings?tab=agent-runtime");

    expect(await screen.findByRole("switch", { name: "启用 Claude OAuth" })).toBeDisabled();
    await enterEditMode(user);
    await user.click(screen.getByRole("switch", { name: "启用 Claude OAuth" }));

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,claude_oauth,friday_runtime",
    }), {});
  });

  it("reorders the failover by dragging one card onto another", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,claude_oauth,friday_runtime",
    }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    const items = screen.getAllByRole("listitem");
    fireEvent.dragStart(items[0]);
    fireEvent.dragOver(items[1]);
    fireEvent.drop(items[1]);

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "claude_oauth,codex_oauth,friday_runtime",
    }), {});
  });

  it("adds a runtime from the header, which only edit mode offers", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({ CEO_AGENT_RUNTIME_ROUTES: "codex_oauth" }));
    renderSettings("/settings?tab=agent-runtime");

    expect(screen.queryByRole("button", { name: /新增 runtime/ })).toBeNull();
    await enterEditMode(user);
    await user.click(screen.getByRole("button", { name: /新增 runtime/ }));

    await user.type(screen.getByLabelText("新增 runtime 名称"), "qwen_gpu4");
    await user.type(screen.getByLabelText("新增 runtime API Base URL"), "http://100.93.145.69:8900/v1");
    await user.type(screen.getByLabelText("新增 runtime 模型"), "qwen3.8-27b");
    await user.type(screen.getByLabelText("新增 runtime API Token"), "gateway-key");
    await user.click(screen.getByRole("button", { name: "添加" }));
    await user.selectOptions(screen.getByLabelText("qwen_gpu4 Thinking strength"), "medium");

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,qwen_gpu4",
      CEO_RUNTIME_QWEN_GPU4_KIND: "codex_api",
      CEO_RUNTIME_QWEN_GPU4_MODEL: "qwen3.8-27b",
      CEO_RUNTIME_QWEN_GPU4_REASONING_EFFORT: "medium",
    }), {});
  });

  it("adds a local-login runtime, which carries a model and no token", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({ CEO_AGENT_RUNTIME_ROUTES: "codex_oauth" }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    await user.click(screen.getByRole("button", { name: /新增 runtime/ }));
    await user.selectOptions(screen.getByLabelText("类型"), "codex_oauth");
    expect(screen.queryByLabelText("新增 runtime API Base URL")).toBeNull();
    expect(screen.queryByLabelText("新增 runtime API Token")).toBeNull();
    await user.type(screen.getByLabelText("新增 runtime 名称"), "codex_sol");
    await user.type(screen.getByLabelText("新增 runtime 模型"), "gpt-5.6-sol");
    await user.click(screen.getByRole("button", { name: "添加" }));

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,codex_sol",
      CEO_RUNTIME_CODEX_SOL_KIND: "codex_oauth",
      CEO_RUNTIME_CODEX_SOL_API_KEY: "",
    }), {});
  });

  it("refuses an added runtime name the service would reject", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({ CEO_AGENT_RUNTIME_ROUTES: "codex_oauth" }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    await user.click(screen.getByRole("button", { name: /新增 runtime/ }));
    await user.type(screen.getByLabelText("新增 runtime 名称"), "Qwen GPU4");
    await user.click(screen.getByRole("button", { name: "添加" }));

    expect(screen.getByRole("alert")).toHaveTextContent("小写字母");
  });

  it("renames an added runtime on the service, which carries every reference", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,codex_api",
      CEO_RUNTIME_CODEX_API_KIND: "codex_api",
      CEO_RUNTIME_CODEX_API_BASE_URL: "https://api.kksj.org/v1",
      CEO_RUNTIME_CODEX_API_MODEL: "MiniMax-M3",
      CEO_RUNTIME_CODEX_API_REASONING_EFFORT: "medium",
      CEO_RUNTIME_CODEX_API_API_KEY: "gateway-key",
    }));
    renameRuntimeRoute.mockResolvedValueOnce({ ok: true, message: "已改名，重启主服务后生效", meta: { updated_at: "2026-09-24T00:00:00Z" } });
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    const name = screen.getByLabelText("codex_api 名称");
    await user.clear(name);
    await user.type(name, "kksj");
    await user.tab();

    expect(renameRuntimeRoute).toHaveBeenCalledWith("codex_api", "kksj");
    expect(await screen.findByLabelText("kksj 名称")).toHaveValue("kksj");
    // The draft follows the service, so a later save keeps the new name.
    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    const [, fields] = saveSettings.mock.calls[0];
    expect(fields).toEqual(expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,kksj",
      CEO_RUNTIME_KKSJ_MODEL: "MiniMax-M3",
      CEO_RUNTIME_KKSJ_REASONING_EFFORT: "medium",
      CEO_RUNTIME_KKSJ_API_KEY: "gateway-key",
    }));
    expect(fields).not.toHaveProperty("CEO_RUNTIME_CODEX_API_MODEL");
    expect(fields).not.toHaveProperty("CEO_RUNTIME_CODEX_API_REASONING_EFFORT");
  });

  it("keeps the old name when the service refuses a rename", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,qwen_gpu4",
      CEO_RUNTIME_QWEN_GPU4_KIND: "codex_oauth",
      CEO_RUNTIME_QWEN_GPU4_MODEL: "gpt-5.5",
    }));
    renameRuntimeRoute.mockRejectedValueOnce(new Error("线路 qwen_local 已经存在。"));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    const name = screen.getByLabelText("qwen_gpu4 名称");
    await user.clear(name);
    await user.type(name, "qwen_local");
    await user.tab();

    expect(await screen.findByRole("alert")).toHaveTextContent("已经存在");
    expect(screen.getByLabelText("qwen_gpu4 名称")).toHaveValue("qwen_gpu4");
  });

  it("does not ask the service to rename to a built-in or malformed name", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,qwen_gpu4",
      CEO_RUNTIME_QWEN_GPU4_KIND: "codex_oauth",
      CEO_RUNTIME_QWEN_GPU4_MODEL: "gpt-5.5",
    }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    const name = screen.getByLabelText("qwen_gpu4 名称");
    await user.clear(name);
    await user.type(name, "friday_runtime");
    await user.tab();

    expect(screen.getByRole("alert")).toHaveTextContent("已经用过");
    expect(renameRuntimeRoute).not.toHaveBeenCalled();
    expect(screen.getByLabelText("qwen_gpu4 名称")).toHaveValue("qwen_gpu4");
  });

  it("picks the Claude login's settings from lists, and an API route types its own model", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,claude_oauth,claude_api",
      CEO_CLAUDE_MODEL: "sonnet",
      CEO_CLAUDE_MODEL_REASONING_EFFORT: "medium",
      CEO_RUNTIME_CLAUDE_API_KIND: "claude_api",
      CEO_RUNTIME_CLAUDE_API_MODEL: "claude-sonnet-5",
      CEO_RUNTIME_CLAUDE_API_API_KEY: "claude-token",
    }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    // The login's effort is a select because the service refuses anything
    // outside that set; an added route's model is whatever its provider serves.
    await user.selectOptions(screen.getByLabelText("Thinking strength", { selector: "#claude-effort" }), "high");
    const apiModel = screen.getByLabelText("claude_api 模型");
    await user.clear(apiModel);
    await user.type(apiModel, "claude-opus-5");

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_CLAUDE_MODEL: "sonnet",
      CEO_CLAUDE_MODEL_REASONING_EFFORT: "high",
      CEO_RUNTIME_CLAUDE_API_MODEL: "claude-opus-5",
    }), {});
  });

  it("deletes a built-in card and offers it back, which switching off does not", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,claude_oauth",
      CEO_CLAUDE_MODEL: "sonnet",
    }));
    renderSettings("/settings?tab=agent-runtime");

    await enterEditMode(user);
    await user.click(screen.getByRole("switch", { name: "启用 Claude OAuth" }));
    expect(screen.getByRole("heading", { name: "Claude OAuth" })).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "删除 Claude OAuth" }));
    expect(screen.queryByRole("heading", { name: "Claude OAuth" })).toBeNull();

    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("agent-runtime", expect.objectContaining({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth",
      CEO_AGENT_RUNTIME_HIDDEN_ROUTES: "claude_oauth",
    }), {});

    await user.click(screen.getByRole("button", { name: /新增 runtime/ }));
    await user.click(screen.getByRole("button", { name: "恢复 Claude OAuth" }));
    expect(screen.getByRole("heading", { name: "Claude OAuth" })).toBeInTheDocument();
  });

  it("shows no Friday fields at all, because its CLI owns every setting", async () => {
    getSettings.mockResolvedValueOnce(runtimeDto({
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth,friday_runtime",
    }));
    renderSettings("/settings?tab=agent-runtime");

    expect(await screen.findByRole("switch", { name: "启用 Friday Runtime" })).toBeChecked();
    expect(screen.queryByLabelText("Friday 服务地址")).toBeNull();
    expect(screen.queryByLabelText("模型服务地址")).toBeNull();
  });

  it("greys out Friday when the desktop app that ships its CLI is missing", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "agent-runtime", fields: {
      CEO_AGENT_RUNTIME_ROUTES: "codex_oauth",
    }, friday_cli: { available: false, path: "" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=agent-runtime");

    expect(await screen.findByRole("switch", { name: "启用 Friday Runtime" })).toBeDisabled();
    expect(screen.getByText(/未检测到 Friday 桌面版/)).toBeInTheDocument();
  });

  it("keeps prompt and audit editor values visible while highlighting template tokens", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "hello {{principal}}" }, preview: { developer: "hello 磊哥" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=prompts&prompt=developer");

    expect(await screen.findByRole("textbox", { name: "Template" })).toHaveValue("hello {{principal}}");
    expect(screen.getByText("{{principal}}", { selector: "mark" })).toBeInTheDocument();
  });

  it.each([
    ["developer", "template", "Developer Prompt · 模板"],
    ["developer", "preview", "Developer Prompt · 渲染结果"],
    ["user", "template", "User Prompt · 模板"],
    ["user", "preview", "User Prompt · 渲染结果"],
  ])("labels %s %s with the current view", async (kind, view, title) => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Developer", user_template: "User" }, preview: { developer: "Developer", user: "User" } }, meta: {} });
    renderSettings(`/settings?tab=prompts&prompt=${kind}&view=${view}`);
    expect(await screen.findByText(title, { exact: true })).toBeInTheDocument();
    expect(screen.queryByText(/完整指令/)).not.toBeInTheDocument();
  });

  it.each(["developer", "runtime"])("explains prompt purposes and assembly before the %s tabs", async (kind) => {
    getPromptPreview.mockReturnValueOnce(new Promise(() => {}));
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Developer" }, preview: { developer: "Developer" } }, meta: {} });
    renderSettings(`/settings?tab=prompts&prompt=${kind}`);
    const overview = await screen.findByRole("region", { name: "提示词作用与上下文顺序" });
    expect(overview).toHaveTextContent("Consumer 与 Audit");
    expect(overview).toHaveTextContent("实际顺序以“运行输入”的分段回执为准");
    expect(overview).toHaveTextContent("Audit Rules");
    expect(overview).toHaveTextContent("Runtime Context");
    expect(within(overview).getByText("Developer Prompt（可配置）").closest("tr")).toHaveTextContent("Consumer 与 Audit");
    expect(within(overview).getByText("User Prompt（可配置）").closest("tr")).toHaveTextContent("{{task_context}}");
    expect(within(overview).getByRole("row", { name: /角色指令与契约/ })).toHaveTextContent("由代码定义");
    expect(overview).toHaveTextContent("Workbench、WeChat 独立流程、纯服务命令与 Email 退订");
    expect(overview).toHaveTextContent("CLI 自带的系统提示、工具定义和会话历史不包含在此预览中");
    expect(overview).not.toHaveTextContent("对话模板入口");
    expect(overview).not.toHaveTextContent("不直接套用这里的 Developer/User 模板");
    expect(overview.compareDocumentPosition(screen.getByRole("tablist", { name: "Prompt sections" })) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy();
  });

  it("explains the mandatory complete Consumer task slot before saving a User template", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { user_template: "Task:\n{{task_context}}" }, preview: { user: "Task:\nSynthetic task" }, preview_kind: "example", consumers: { user: ["consumer"] } }, meta: {} });
    renderSettings("/settings?tab=prompts&prompt=user&view=template");
    expect(await screen.findByRole("textbox", { name: "Template" })).toHaveValue("Task:\n{{task_context}}");
    const panel = screen.getByRole("tabpanel", { name: "Template" });
    expect(panel).toHaveTextContent("{{task_context}}");
    expect(panel).toHaveTextContent("恰好一次");
    expect(panel).toHaveTextContent("材料、阶段、历史回执、审核反馈与续接内容");
    expect(panel).not.toHaveTextContent("{{conversation}}");
    expect(panel).not.toHaveTextContent("{{principal}}");
  });

  it("documents the supported Developer template variable syntax", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Developer" }, preview: { developer: "Developer" } }, meta: {} });
    renderSettings("/settings?tab=prompts&prompt=developer&view=template");

    const panel = await screen.findByRole("tabpanel", { name: "Template" });
    expect(panel).toHaveTextContent("<var: principal>");
    expect(panel).not.toHaveTextContent("{{principal}}");
  });

  it("labels the paired User rendering as a synthetic complete task example", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { user_template: "Task:\n{{task_context}}" }, preview: { user: "Task:\nSynthetic complete task" }, preview_kind: "example", consumers: { user: ["consumer"] } }, meta: {} });
    renderSettings("/settings?tab=prompts&prompt=user&view=preview");
    const panel = await screen.findByRole("tabpanel", { name: "Rendered preview" });
    expect(panel).toHaveTextContent("合成的完整任务示例");
    expect(panel).toHaveTextContent("不是实际运行输入");
    expect(panel).toHaveTextContent("未保存的改动不会进入预览");
    expect(panel).toHaveTextContent("Synthetic complete task");
    expect(screen.getByText("Synthetic complete task", { selector: "mark" })).toBeInTheDocument();
    expect(getPromptPreview).not.toHaveBeenCalled();
  });

  it("distinguishes configurable templates from complete Developer and Task inputs", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Principles" }, preview: { developer: "Principles" } }, meta: {} });
    renderSettings("/settings?tab=prompts&prompt=developer&view=template");
    const overview = await screen.findByRole("region", { name: "提示词作用与上下文顺序" });
    expect(overview).toHaveTextContent("Developer Prompt（可配置）");
    expect(overview).toHaveTextContent("完整 Developer 输入");
    expect(overview).toHaveTextContent("User Prompt（可配置）");
    expect(overview).toHaveTextContent("Task 输入");
    expect(overview).toHaveTextContent("Work Profile");
    expect(overview).toHaveTextContent("角色指令");
    expect(within(overview).getByText("Skill").closest("tr")).toHaveTextContent("只在 Task 中列名称、用途和读取入口");
    expect(within(overview).getByText("完整 Developer 输入").closest("tr")).not.toHaveTextContent("Skill 入口");
    expect(within(overview).getByText("Task 输入").closest("tr")).toHaveTextContent("已有 session 也会收到");
    expect(overview).toHaveTextContent("共同内容与任务专属来源");
    expect(overview).toHaveTextContent("实际顺序以“运行输入”的分段回执为准");
  });

  it.each(["template", "preview"])("keeps an invalid saved User template editable and explains its render error in %s", async (view) => {
    const legacy = "Reply to {{current_message}}";
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { user_template: legacy }, preview: { user: "" }, preview_errors: { user: "must contain exactly one {{task_context}}" } }, meta: {} });
    renderSettings(`/settings?tab=prompts&prompt=user&view=${view}`);
    const alert = await screen.findByRole("alert");
    expect(alert).toHaveTextContent("must contain exactly one {{task_context}}");
    expect(alert).toHaveTextContent("Template");
    if (view === "template") {
      expect(screen.getByRole("textbox", { name: "Template" })).toHaveValue(legacy);
      expect(screen.getByRole("button", { name: "保存" })).toBeEnabled();
    } else {
      expect(document.querySelector(".prompt-preview")).not.toBeInTheDocument();
    }
  });

  it("shows complete runtime input only on its separate tab", async () => {
    getPromptPreview.mockResolvedValueOnce({ item: { mode: "current", status: "available", role: "consumer", runtime_kind: "codex_cli", route_name: "primary", model: "model-a", rendered_at: "2026-10-05T18:00:00Z", task_id: null, run_id: null, attempts: [], runtime_attempt_id: null, execution_generation: null, proposal_revision: null, stage_index: null, submission_state: "preview", developer_instructions: "Complete developer input", task_prompt: "Reply to 磊哥 in Friday. Complete task input.", submitted_input: "", runtime_context: "Runtime tools and timezone", reason: "", scope: "unbound", routes: [{ name: "primary", runtime_kind: "codex_cli", model: "model-a" }] }, meta: { snapshot_at: "2026-10-05T18:00:00Z" } });
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { user_template: "Reply to {{principal}} in {{conversation}}." }, preview: { user: "Reply to 磊哥 in Friday." } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=prompts&prompt=runtime");

    expect(await screen.findByText("Reply to 磊哥 in Friday. Complete task input.")).toBeInTheDocument();
    expect(screen.getByText("Complete developer input")).toBeInTheDocument();
    expect(screen.getByText("Runtime tools and timezone")).toBeInTheDocument();
    expect(saveSettings).not.toHaveBeenCalled();
    expect(screen.queryByRole("tablist", { name: "Prompt view" })).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: "保存" })).not.toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "运行输入" })).toHaveAttribute("aria-selected", "true");
  });

  it.each(["developer", "user"])("renders the selected %s template rather than another runtime input", async (kind) => {
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Developer {{principal}}", user_template: "User {{principal}}" }, preview: { developer: "Developer 磊哥", user: "User 磊哥" } }, meta: { snapshot_at: "now" } });
    renderSettings(`/settings?tab=prompts&prompt=${kind}&view=preview`);
    expect(await screen.findByRole("tabpanel", { name: "Rendered preview" })).toHaveTextContent(`${kind === "developer" ? "Developer" : "User"} 磊哥`);
    expect(screen.getByText("磊哥", { selector: "mark" })).toBeInTheDocument();
    expect(getPromptPreview).not.toHaveBeenCalled();
    expect(screen.queryByRole("region", { name: "完整运行输入预览" })).not.toBeInTheDocument();
  });

  it("refreshes saved template rendering after save before switching to preview", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Old {{principal}}" }, preview: { developer: "Old 磊哥" } }, meta: { snapshot_at: "before" } });
    renderSettings("/settings?tab=prompts&prompt=developer&view=template");
    const editor = await screen.findByRole("textbox", { name: "Template" });
    await user.clear(editor); await user.type(editor, "New {{principal}}");
    saveSettings.mockResolvedValueOnce({ ok: true });
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "New {{principal}}" }, preview: { developer: "New 磊哥" } }, meta: { snapshot_at: "after" } });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    await waitFor(() => expect(getSettings).toHaveBeenCalledTimes(2));
    await user.click(screen.getByRole("tab", { name: "Rendered preview" }));
    expect(await screen.findByRole("tabpanel", { name: "Rendered preview" })).toHaveTextContent("New 磊哥");
    expect(screen.queryByText("Old 磊哥")).not.toBeInTheDocument();
  });

  it("ignores a delayed save refresh after changing Settings sections", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { developer_template: "Old" }, preview: { developer: "Old" } }, meta: {} });
    renderSettings("/settings?tab=prompts&prompt=developer&view=template");
    await screen.findByRole("textbox", { name: "Template" });
    let resolveRefresh!: (value: any) => void;
    saveSettings.mockResolvedValueOnce({ ok: true });
    getSettings.mockImplementationOnce(() => new Promise((resolve) => { resolveRefresh = resolve; }));
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    await waitFor(() => expect(getSettings).toHaveBeenCalledTimes(2));
    getSettings.mockResolvedValueOnce({ item: { section: "audit-rules", fields: { template: "Audit rules" }, preview: { audit: "Audit rules" } }, meta: {} });
    await user.click(screen.getByRole("link", { name: "Audit Rules" }));
    await user.click(screen.getByRole("tab", { name: "Audit" }));
    await user.click(screen.getByRole("tab", { name: "Rendered preview" }));
    expect(await screen.findByRole("tabpanel", { name: "Audit rendered preview" })).toHaveTextContent("Audit rules");
    await act(async () => { resolveRefresh({ item: { section: "prompts", fields: { developer_template: "New" }, preview: { developer: "New" } }, meta: {} }); });
    await waitFor(() => expect(screen.getByRole("tabpanel", { name: "Audit rendered preview" })).toHaveTextContent("Audit rules"));
  });

  it("edits the distilled work profile from Prompts and shows its runtime injection", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { profile: "Prefer concrete evidence." }, preview: { profile: "Alex 工作人格 Profile:\nPrefer concrete evidence." } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=prompts&prompt=profile&view=template");

    expect(await screen.findByRole("heading", { name: "Prompts" })).toBeInTheDocument();
    expect(screen.queryByRole("link", { name: "Work Profile" })).not.toBeInTheDocument();
    const editor = screen.getByRole("textbox", { name: "Template" });
    expect(editor).toHaveValue("Prefer concrete evidence.");
    expect(screen.getByRole("tab", { name: "Distilled work profile" })).toHaveAttribute("aria-selected", "true");
    await user.clear(editor);
    await user.type(editor, "Prefer explicit ownership.");
    saveSettings.mockResolvedValueOnce({ ok: true, message: "已保存" });
    fireEvent.submit(screen.getByRole("button", { name: "保存" }).closest("form")!);
    expect(saveSettings).toHaveBeenCalledWith("prompts", { template: "Prefer explicit ownership." }, { prompt: "profile" });

    getSettings.mockResolvedValueOnce({ item: { section: "prompts", fields: { profile: "Prefer explicit ownership." }, preview: { profile: "Alex 工作人格 Profile:\nPrefer explicit ownership." } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    renderSettings("/settings?tab=prompts&prompt=profile&view=preview");
    const injectionPanel = await screen.findByRole("tabpanel", { name: "Rendered preview" });
    expect(injectionPanel).toHaveTextContent("Alex 工作人格 Profile:");
    expect(injectionPanel).toHaveTextContent("Prefer explicit ownership.");
  });

  it("highlights template substitutions inside audit wrapper previews", async () => {
    getSettings.mockResolvedValueOnce({
      item: {
        section: "audit-rules",
        fields: { template: "Escalate to {{principal}} only when needed." },
        preview: {
          audit: "Audit wrapper\n\nEscalate to Alex only when needed.\n\nAudit footer",
        },
      },
      meta: { snapshot_at: "2026-08-29T00:00:00Z" },
    });
    renderSettings("/settings?tab=audit-rules&rule=audit&view=preview");

    expect(await screen.findByText("Alex", { selector: "mark" })).toBeInTheDocument();
    expect(screen.getByRole("tabpanel", { name: "Audit rendered preview" })).toHaveTextContent("Audit wrapper");
    expect(screen.getByRole("tabpanel", { name: "Audit rendered preview" })).toHaveTextContent("Audit footer");
  });

  it("keeps audit rule selection independent from the template or preview view", async () => {
    getSettings.mockResolvedValueOnce({
      item: {
        section: "audit-rules",
        fields: { template: "Escalate to {{principal}} only when needed." },
        preview: {
          template: "Escalate to Alex only when needed.",
          audit: "Escalate to Alex only when needed.\n\nAudit wrapper",
        },
      },
      meta: { snapshot_at: "2026-08-29T00:00:00Z" },
    });
    const firstRender = renderSettings("/settings?tab=audit-rules&rule=template&view=preview");

    expect(await screen.findByText("Alex", { selector: "mark" })).toBeInTheDocument();
    expect(screen.getByRole("tabpanel", { name: "Template rendered preview" })).toHaveTextContent("Escalate to Alex only when needed.");
    const ruleTabs = within(screen.getByRole("tablist", { name: "Audit Rule sections" }));
    const viewTabs = within(screen.getByRole("tablist", { name: "Audit Rule view" }));
    expect(screen.getByText("规则类型")).toBeInTheDocument();
    expect(screen.getByText("查看方式")).toBeInTheDocument();
    expect(ruleTabs.getByRole("tab", { name: /^Template$/ })).toHaveAttribute("aria-selected", "true");
    expect(viewTabs.getByRole("tab", { name: /^Template$/ })).toHaveAttribute("aria-selected", "false");
    expect(viewTabs.getByRole("tab", { name: "Rendered preview" })).toHaveAttribute("aria-selected", "true");
    expect(ruleTabs.queryByRole("tab", { name: /^Consumer$/ })).not.toBeInTheDocument();
    expect(ruleTabs.getByRole("tab", { name: /^Audit$/ })).toHaveAttribute("href", "/settings?tab=audit-rules&rule=audit&view=preview");
    expect(screen.getByText(/规则仅用于 Audit/)).toBeInTheDocument();

    firstRender.unmount();
    getSettings.mockResolvedValueOnce({
      item: {
        section: "audit-rules",
        fields: { template: "Escalate to {{principal}} only when needed." },
        preview: { template: "Escalate to Alex only when needed." },
      },
      meta: { snapshot_at: "2026-08-29T00:00:00Z" },
    });
    renderSettings("/settings?tab=audit-rules&rule=audit&view=template");

    expect(await screen.findByText("Escalate to {{principal}} only when needed.", { selector: "pre" })).toBeInTheDocument();
    expect(screen.getByText("当前 tab 使用同一份 Audit Rules template；切换到 Template tab 编辑。")).toBeInTheDocument();
    const auditRuleTabs = within(screen.getByRole("tablist", { name: "Audit Rule sections" }));
    const auditViewTabs = within(screen.getByRole("tablist", { name: "Audit Rule view" }));
    expect(auditRuleTabs.getByRole("tab", { name: /^Audit$/ })).toHaveAttribute("aria-selected", "true");
    expect(auditViewTabs.getByRole("tab", { name: /^Template$/ })).toHaveAttribute("aria-selected", "true");
    expect(auditViewTabs.getByRole("tab", { name: "Rendered preview" })).toHaveAttribute("aria-selected", "false");
  });

  it("shows the WeChat reply scope editor inline instead of linking away", async () => {
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "wechat_auto_reply", name: "WeChat Auto Reply", description: "", skills: ["ceo-wechat"], enabled: true, status: "ready" }], skills: [] });
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");

    expect(await screen.findByRole("heading", { name: "微信回复草稿范围" })).toBeInTheDocument();
    expect(await screen.findAllByText("Morgan")).toHaveLength(1);
    expect(screen.getByRole("button", { name: "保存回复范围" })).toBeDisabled();
    expect(screen.queryByRole("link", { name: "打开回复范围" })).not.toBeInTheDocument();
    expect(screen.queryByText("unknown")).not.toBeInTheDocument();
  });

  it("renders Fxiaoke CLI as a Connector with its local login status", async () => {
    getSettings.mockResolvedValueOnce({
      item: {
        section: "connectors",
        fxiaoke: {
          channel: "fxiaoke",
          state: "ready",
          reason_code: "ready",
          detail: "已登录纷享销客：章磊；CLI 1.1.12",
          commands: [["sharecrm", "auth", "status"]],
        },
      },
      meta: { snapshot_at: "2026-09-08T00:00:00Z" },
    });

    renderSettings("/settings?tab=connectors&connector=fxiaoke");

    expect(await screen.findByRole("tab", { name: "纷享销客 CLI" })).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("heading", { name: "纷享销客 CLI" })).toBeInTheDocument();
    expect(screen.getByText("已登录纷享销客：章磊；CLI 1.1.12")).toBeInTheDocument();
    expect(screen.getByText("sharecrm auth status")).toBeInTheDocument();
  });

  it("offers one-click login when a CLI Connector is not ready", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fxiaoke: { state: "needs_login", reason_code: "status_auth_invalid", commands: [["sharecrm", "auth", "status"]] } }, meta: { snapshot_at: "2026-09-08T00:00:00Z" } });
    startConnectorLogin.mockResolvedValueOnce({ ok: true, item: { connector: "fxiaoke", command: ["sharecrm", "auth", "login"], pid: 123, started: true }, message: "登录窗口已启动，请完成网页授权后刷新状态。" });
    const user = userEvent.setup();
    renderSettings("/settings?tab=connectors&connector=fxiaoke");
    const button = await screen.findByRole("button", { name: "一键登录 / 启动" });
    await user.click(button);
    expect(await screen.findByRole("button", { name: "已启动，完成授权后刷新" })).toBeInTheDocument();
    expect(startConnectorLogin).toHaveBeenCalledWith("fxiaoke");
  });

  it("keeps WeChat reading separate from the automatic-reply switch", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [], meta: { page: 1, page_size: 20, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    toggleSkillFeature.mockResolvedValueOnce({ feature_id: "wechat_auto_reply", enabled: false, status: "ready" });

    renderSettings("/settings?tab=connectors&connector=wechat");

    const toggle = await screen.findByRole("switch", { name: "启用微信回复草稿" });
    await waitFor(() => expect(toggle).toBeChecked());
    expect(screen.getByText(/关闭后仍会保留微信读取和已选对象/)).toBeInTheDocument();
    expect(screen.getByText(/已生成的草稿仍可在工作台查看/)).toBeInTheDocument();
    await user.click(toggle);
    expect(toggleSkillFeature).toHaveBeenCalledWith("wechat_auto_reply", false);
    expect(await screen.findByRole("switch", { name: "启用微信回复草稿" })).not.toBeChecked();
  });

  it("reads the idle reminder setting and saves it independently of draft generation", async () => {
    const user = userEvent.setup();
    saveWechatReplyDraftSettings.mockResolvedValueOnce({ item: { enabled: true, drafts: [] }, meta: { snapshot_at: "" } });
    renderSettings("/settings?tab=connectors&connector=wechat");

    const reminder = await screen.findByRole("switch", { name: "微信前台时显示草稿" });
    await waitFor(() => expect(reminder).toBeEnabled());
    expect(reminder).not.toBeChecked();
    await user.click(reminder);
    await waitFor(() => expect(reminder).toBeChecked());
    expect(saveWechatReplyDraftSettings).toHaveBeenCalledWith(true);
    expect(toggleSkillFeature).not.toHaveBeenCalled();
  });

  it("renders Email as an explicit Connector and lists multiple accounts without secrets", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    listEmailAccounts.mockResolvedValueOnce({
      items: [
        { account_id: "work_mail", display_name: "工作邮箱", email_address: "work@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "work@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, created_at: "", updated_at: "" },
        { account_id: "private_mail", display_name: "私人邮箱", email_address: "private@example.test", imap_host: "mail.example.test", imap_port: 993, imap_tls: true, imap_username: "private@example.test", enabled: false, scan_folders: ["INBOX", "Receipts"], imap_secret_configured: false, created_at: "", updated_at: "" },
      ],
      meta: { snapshot_at: "2026-09-05T00:00:00Z" },
    });

    renderSettings("/settings?tab=connectors&connector=email");

    expect(await screen.findByRole("heading", { name: "邮箱账户" })).toBeInTheDocument();
    expect(screen.getByRole("tab", { name: "Email" })).toHaveAttribute("aria-selected", "true");
    expect(await screen.findByText("工作邮箱")).toBeInTheDocument();
    expect(screen.getByText("私人邮箱")).toBeInTheDocument();
    expect(screen.getByText("已保存密码")).toBeInTheDocument();
    expect(screen.getByText("尚未设置密码")).toBeInTheDocument();
    expect(screen.queryByText(/秒扫描/)).not.toBeInTheDocument();
    expect(screen.queryByLabelText("扫描间隔（秒）")).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "Lark connector" })).not.toBeInTheDocument();
    expect(document.body.textContent).not.toContain("known-imap-secret");
  });

  it("explains which categories a mailbox paused because its folders are unverified", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    listEmailAccounts.mockResolvedValueOnce({
      items: [
        { account_id: "private_mail", display_name: "私人邮箱", email_address: "private@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "private@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, unverified_categories: ["junk", "work"], created_at: "", updated_at: "" },
      ],
      meta: { snapshot_at: "2026-09-05T00:00:00Z" },
    });

    renderSettings("/settings?tab=connectors&connector=email");

    expect(await screen.findByText(/这些分类在本邮箱里没有验证到文件夹/)).toHaveTextContent("junk、work");
  });

  it("saves independent Agent and model lookback windows", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    const savedAccount = { account_id: "big_example_test", display_name: "大邮箱", email_address: "big@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "big@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, agent_lookback_days: 90, model_lookback_days: 730, scan_read_state: "all" as const, created_at: "", updated_at: "" };
    createEmailAccount.mockResolvedValueOnce({ ok: true, item: savedAccount, restart_required: true, message: "Email account configuration saved" });

    renderSettings("/settings?tab=connectors&connector=email");
    await user.click(await screen.findByRole("button", { name: "添加邮箱" }));
    expect(screen.getByRole("slider", { name: "Agent 回溯天数" })).toHaveValue("30");
    expect(screen.getByRole("slider", { name: "模型回溯天数" })).toHaveValue("365");
    expect(screen.getByRole("radio", { name: "等我标注" })).toBeChecked();
    await user.type(screen.getByRole("textbox", { name: "邮箱名称" }), "大邮箱");
    await user.type(screen.getByRole("textbox", { name: "邮箱地址" }), "big@example.test");
    await user.type(screen.getByRole("textbox", { name: "IMAP 服务器" }), "imap.example.test");
    await user.type(screen.getByLabelText("IMAP 密码"), "known-imap-secret");
    fireEvent.change(screen.getByRole("slider", { name: "Agent 回溯天数" }), { target: { value: "90" } });
    fireEvent.change(screen.getByRole("slider", { name: "模型回溯天数" }), { target: { value: "730" } });
    await user.click(screen.getByRole("radio", { name: "先问 Agent" }));
    expect(screen.getByText("Agent 也拿不准，才等你标注。")).toBeInTheDocument();
    expect(screen.getByText(/尚无上线模型时/)).toBeInTheDocument();
    expect(screen.getByText(/模型上线后优先处理/)).toBeInTheDocument();
    expect(screen.getByText(/不确定的结果进入“待确认”/)).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "保存邮箱" }));

    expect(createEmailAccount).toHaveBeenCalledWith(expect.objectContaining({
      agent_lookback_days: 90,
      model_lookback_days: 730,
      scan_read_state: "all",
    }));
    expect(await screen.findByText(/Agent 90 天 · 模型 730 天$/)).toBeInTheDocument();
    expect(within(screen.getByRole("radiogroup", { name: "模型拿不准的已读邮件（大邮箱）" })).getByRole("radio", { name: "先问 Agent" })).toBeChecked();
  });

  it("adds and edits an IMAP account while leaving a saved secret undisclosed", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    const savedAccount = { account_id: "work_example_test", display_name: "工作邮箱", email_address: "work@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "work@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, agent_lookback_days: 30, model_lookback_days: 365, scan_read_state: "unread" as const, created_at: "", updated_at: "" };
    createEmailAccount.mockResolvedValueOnce({ ok: true, item: savedAccount, restart_required: true, message: "Email account configuration saved" });
    updateEmailAccount.mockResolvedValueOnce({ ok: true, item: { ...savedAccount, scan_folders: ["INBOX", "Receipts"] }, restart_required: true, message: "Email account configuration saved" });

    renderSettings("/settings?tab=connectors&connector=email");
    await user.click(await screen.findByRole("button", { name: "添加邮箱" }));
    await user.type(screen.getByRole("textbox", { name: "邮箱名称" }), "工作邮箱");
    await user.type(screen.getByRole("textbox", { name: "邮箱地址" }), "work@example.test");
    await user.type(screen.getByRole("textbox", { name: "IMAP 服务器" }), "imap.example.test");
    expect(screen.getByRole("textbox", { name: "IMAP 用户名" })).toHaveValue("work@example.test");
    await user.type(screen.getByLabelText("IMAP 密码"), "known-imap-secret");
    await user.click(screen.getByRole("button", { name: "保存邮箱" }));

    expect(createEmailAccount).toHaveBeenCalledWith(expect.objectContaining({
      account_id: "work_example_test",
      display_name: "工作邮箱",
      email_address: "work@example.test",
      imap_host: "imap.example.test",
      imap_port: 993,
      imap_tls: true,
      imap_username: "work@example.test",
      imap_secret: "known-imap-secret",
      scan_folders: ["INBOX"],
      enabled: true,
    }));
    expect(createEmailAccount.mock.calls[0][0]).not.toHaveProperty("scan_interval_seconds");
    expect(await screen.findByText("配置已保存，请重启服务使其生效。" )).toBeInTheDocument();
    expect(screen.queryByDisplayValue("known-imap-secret")).not.toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "编辑工作邮箱" }));
    expect(screen.getByLabelText("IMAP 密码")).toHaveValue("");
    expect(screen.getByText("密码已保存；留空不会修改。" )).toBeInTheDocument();
    const folders = screen.getByRole("textbox", { name: "扫描文件夹" });
    await user.clear(folders);
    await user.type(folders, "INBOX, Receipts");
    await user.click(screen.getByRole("button", { name: "保存邮箱" }));

    expect(updateEmailAccount).toHaveBeenCalledWith("work_example_test", expect.objectContaining({
      scan_folders: ["INBOX", "Receipts"],
    }));
    expect(updateEmailAccount.mock.calls[0][1]).not.toHaveProperty("scan_interval_seconds");
    expect(updateEmailAccount.mock.calls[0][1]).not.toHaveProperty("imap_secret");
  });

  it("chooses who judges the read mail the model is unsure about, from the account card", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    const account = { account_id: "work_mail", display_name: "工作邮箱", email_address: "work@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "work@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, agent_lookback_days: 30, model_lookback_days: 365, scan_read_state: "unread" as const, created_at: "", updated_at: "" };
    listEmailAccounts.mockResolvedValueOnce({ items: [account], meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    updateEmailAccount.mockResolvedValueOnce({ ok: true, item: { ...account, scan_read_state: "all" }, restart_required: false, message: "Email account configuration saved" });

    renderSettings("/settings?tab=connectors&connector=email");
    const group = await screen.findByRole("radiogroup", { name: "模型拿不准的已读邮件（工作邮箱）" });
    expect(within(group).getByRole("radio", { name: "等我标注" })).toBeChecked();
    expect(screen.getByText("不经过 Agent，直接等你标注。")).toBeInTheDocument();

    await user.click(within(group).getByRole("radio", { name: "先问 Agent" }));

    expect(updateEmailAccount).toHaveBeenCalledWith("work_mail", expect.objectContaining({ scan_read_state: "all", enabled: true }));
    expect(await screen.findByText("Agent 也拿不准，才等你标注。")).toBeInTheDocument();
    expect(within(screen.getByRole("radiogroup", { name: "模型拿不准的已读邮件（工作邮箱）" })).getByRole("radio", { name: "先问 Agent" })).toBeChecked();
  });

  it("toggles an account, tests IMAP only, and shows restart-required state", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {} }, meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    const account = { account_id: "work_mail", display_name: "工作邮箱", email_address: "work@example.test", imap_host: "imap.example.test", imap_port: 993, imap_tls: true, imap_username: "work@example.test", enabled: true, scan_folders: ["INBOX"], imap_secret_configured: true, agent_lookback_days: 30, model_lookback_days: 365, scan_read_state: "unread" as const, created_at: "", updated_at: "" };
    listEmailAccounts.mockResolvedValueOnce({ items: [account], meta: { snapshot_at: "2026-09-05T00:00:00Z" } });
    updateEmailAccount.mockResolvedValueOnce({ ok: true, item: { ...account, enabled: false }, restart_required: true, message: "Email account configuration saved" });
    testEmailAccount.mockResolvedValueOnce({ ok: true, account_id: "work_mail", diagnostics: { imap: { ok: true, code: "connected" }, smtp: { enabled: false, tested: false, code: "disabled" } } });

    renderSettings("/settings?tab=connectors&connector=email");
    const enabled = await screen.findByRole("switch", { name: "启用工作邮箱" });
    await user.click(enabled);
    expect(updateEmailAccount).toHaveBeenCalledWith("work_mail", expect.objectContaining({ enabled: false }));
    expect(await screen.findByText("配置已保存，请重启服务使其生效。" )).toBeInTheDocument();

    await user.click(screen.getByRole("button", { name: "测试工作邮箱连接" }));
    expect(testEmailAccount).toHaveBeenCalledWith("work_mail");
    expect(await screen.findByText("IMAP 连接成功")).toBeInTheDocument();
    expect(screen.getByText(/SMTP 与邮件回复保持禁用/)).toBeInTheDocument();
  });

  it("brings the active Settings section into view on narrow navigation", async () => {
    const original = Object.getOwnPropertyDescriptor(HTMLElement.prototype, "scrollIntoView");
    const scrollIntoView = vi.fn();
    Object.defineProperty(HTMLElement.prototype, "scrollIntoView", { configurable: true, value: scrollIntoView });
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });

    try {
      renderSettings("/settings?tab=connectors&connector=wechat");

      expect(await screen.findByRole("heading", { name: "微信回复草稿范围" })).toBeInTheDocument();
      expect(scrollIntoView).toHaveBeenCalledWith({ behavior: "auto", block: "nearest", inline: "center" });
    } finally {
      if (original) Object.defineProperty(HTMLElement.prototype, "scrollIntoView", original);
      else delete (HTMLElement.prototype as { scrollIntoView?: unknown }).scrollIntoView;
    }
  });

  it("shows idle guidance before any WeChat target search", async () => {
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");

    expect(await screen.findByText("输入名称或 ID 后搜索；留空可浏览全部对象。")).toBeInTheDocument();
    expect(screen.queryByText("搜索结果中的对象已在当前回复范围。")).not.toBeInTheDocument();
  });

  it("submits a WeChat target search with Enter and reports visible results", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechatTargets.mockResolvedValueOnce({ items: [
      { account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true },
      { account_id: "wx-account", target_type: "direct", target_id: "alex", conversation_id: "alex", display_name: "Alex", trigger_mode: "every_inbound_text", enabled: false },
    ], account_id: "wx-account", meta: { page: 1, page_size: 50, total: 2, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");
    const searchbox = await screen.findByRole("searchbox", { name: "搜索好友或群聊" });
    await user.type(searchbox, "{Enter}");

    expect(listWechatTargets).toHaveBeenCalledWith({ query: "", kind: "all", limit: 50 });
    expect(saveSettings).not.toHaveBeenCalled();
    expect(await screen.findByText("共匹配 2 个，当前显示 1 个可添加对象。")).toBeInTheDocument();
    expect(screen.getByText("Alex")).toBeInTheDocument();
  });

  it("does not repeat selected WeChat targets in search results", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechatTargets.mockResolvedValueOnce({ items: [
      { account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true },
      { account_id: "wx-account", target_type: "direct", target_id: "alex", conversation_id: "alex", display_name: "Alex", trigger_mode: "every_inbound_text", enabled: false },
    ], account_id: "wx-account", meta: { page: 1, page_size: 50, total: 2, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");
    expect(await screen.findByRole("heading", { name: "微信回复草稿范围" })).toBeInTheDocument();
    await user.click(await screen.findByRole("button", { name: "搜索" }));

    expect(await screen.findByText("Alex")).toBeInTheDocument();
    expect(screen.getAllByText("Morgan")).toHaveLength(1);
  });

  it("recovers from an inline WeChat reply scope load failure", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat
      .mockRejectedValueOnce(new Error("回复范围暂时不可用"))
      .mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");

    expect(await screen.findByRole("alert")).toHaveTextContent("回复范围暂时不可用");
    expect(screen.getByRole("status", { name: "回复范围同步状态" })).toHaveTextContent("加载失败");
    await user.click(screen.getByRole("button", { name: "重试加载回复范围" }));

    expect(await screen.findByText("Morgan")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "回复范围同步状态" })).toHaveTextContent("已同步");
    expect(listWechat).toHaveBeenCalledTimes(2);
  });

  it("keeps selected WeChat targets while searching and reports a successful save", async () => {
    const user = userEvent.setup();
    getSettings.mockResolvedValueOnce({ item: { section: "connectors", fields: {}, wechat: { state: "ready" } }, meta: { snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechat.mockResolvedValueOnce({ items: [{ account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true }], meta: { page: 1, page_size: 20, total: 1, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    listWechatTargets.mockResolvedValueOnce({ items: [
      { account_id: "wx-account", target_type: "direct", target_id: "melody115", conversation_id: "melody115", display_name: "Morgan", trigger_mode: "every_inbound_text", enabled: true },
      { account_id: "wx-account", target_type: "direct", target_id: "alex", conversation_id: "alex", display_name: "Alex", trigger_mode: "every_inbound_text", enabled: false },
    ], account_id: "wx-account", meta: { page: 1, page_size: 50, total: 2, next_cursor: "", has_more: false, snapshot_at: "2026-08-29T00:00:00Z" } });
    saveWechatReplyScope.mockResolvedValueOnce({ ok: true, message: "已保存", meta: { updated_at: "2026-08-29T00:00:00Z" } });

    renderSettings("/settings?tab=connectors&connector=wechat");
    await user.click(await screen.findByRole("button", { name: "搜索" }));
    await user.click(await screen.findByRole("checkbox", { name: /Alex/ }));
    await user.click(screen.getByRole("button", { name: "保存回复范围" }));

    expect(saveWechatReplyScope).toHaveBeenCalledWith("wx-account", expect.arrayContaining([
      expect.objectContaining({ target_id: "melody115" }),
      expect.objectContaining({ target_id: "alex" }),
    ]));
    expect(await screen.findByText("回复范围已保存")).toBeInTheDocument();
    expect(screen.getByRole("status", { name: "回复范围同步状态" })).toHaveTextContent("已保存");
  });

  it("saves a candidate revision and activates it for the next start", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({
      features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理普通业务消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" }],
    });
    listManagedSkills.mockResolvedValueOnce({ items: [{ id: 1, name: "ceo-message-triage", display_name: "Message Triage", created_at: "2026-09-05T00:00:00Z" }] });
    listManagedSkillRevisions.mockResolvedValueOnce({ items: [{ id: 11, skill_id: 1, revision_number: 1, content: "---\nname: ceo-message-triage\nmetadata:\n  managed_by: ceo-agent-service\n---\n# revision 1", sha256: "a".repeat(64), parent_revision_id: null, source: "import", created_at: "2026-09-05T00:00:00Z" }] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: { id: 3, parent_id: null, status: "active", created_at: "2026-09-05T00:00:00Z", bindings: [{ skill_id: 1, revision_id: 11, enabled: true, load_order: 0, purpose: "business" }] }, active: { id: 3, parent_id: null, status: "active", created_at: "2026-09-05T00:00:00Z", bindings: [{ skill_id: 1, revision_id: 11, enabled: true, load_order: 0, purpose: "business" }] } });
    listRuntimeSkillLoadReceipts.mockResolvedValueOnce({ items: [{ id: 9, config_id: 3, pid: 123, loaded_json: JSON.stringify({ "1": "a".repeat(64) }), error: "", created_at: "2026-09-05T00:00:00Z" }] });
    createManagedSkillRevision.mockResolvedValueOnce({ id: 12, skill_id: 1, revision_number: 2, content: "---\nname: ceo-message-triage\nmetadata:\n  managed_by: ceo-agent-service\n---\n# revision 2", sha256: "b".repeat(64), parent_revision_id: 11, source: "settings", created_at: "2026-09-05T00:01:00Z" });
    createRuntimeSkillConfig.mockResolvedValueOnce({ id: 4, parent_id: 3, status: "pending_restart", created_at: "2026-09-05T00:01:00Z", bindings: [{ skill_id: 1, revision_id: 12, enabled: true, load_order: 0, purpose: "business" }] });
    renderSettings("/settings?tab=skills");

    await user.click(await screen.findByRole("button", { name: "选择 Message Triage" }));
    await user.click(screen.getByRole("button", { name: "编辑 Skill" }));
    await user.type(screen.getByLabelText("Skill 正文"), "\n更新内容");
    await user.click(screen.getByRole("button", { name: "保存 Skill" }));

    expect(createManagedSkillRevision).toHaveBeenCalledWith(1, expect.stringContaining("更新内容"), 11);
    expect(await screen.findByText("已保存 revision 2")).toBeInTheDocument();
  });

  it("labels a business switch as new-task routing rather than Skill loading", async () => {
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    renderSettings("/settings?tab=skills");

    expect(await screen.findByText("选择一个功能以查看它关联的 Skills")).toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "系统能力" })).not.toBeInTheDocument();
    expect(screen.queryByRole("heading", { name: "启动加载回执" })).not.toBeInTheDocument();
  });

  it.skip("shows active and next-start revisions separately and reads exported state from the export receipt", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [{ id: 1, name: "ceo-message-triage", display_name: "Message Triage", created_at: "2026-09-05T00:00:00Z" }] });
    listManagedSkillRevisions.mockResolvedValueOnce({ items: [
      { id: 11, skill_id: 1, revision_number: 1, content: "# active", sha256: "a".repeat(64), parent_revision_id: null, source: "import", created_at: "2026-09-05T00:00:00Z", export: { status: "exported", receipt: { id: 7, revision_id: 11, sha256: "a".repeat(64), path: "/repo/skills/ceo-message-triage/SKILL.md", created_at: "2026-09-05T00:00:00Z" } } },
      { id: 12, skill_id: 1, revision_number: 2, content: "# candidate", sha256: "b".repeat(64), parent_revision_id: 11, source: "settings", created_at: "2026-09-05T00:01:00Z", export: { status: "not_exported", receipt: null } },
    ] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: { id: 4, parent_id: 3, status: "pending_restart", created_at: "2026-09-05T00:01:00Z", bindings: [{ skill_id: 1, revision_id: 12, enabled: true, load_order: 0, purpose: "business" }] }, active: { id: 3, parent_id: null, status: "active", created_at: "2026-09-05T00:00:00Z", bindings: [{ skill_id: 1, revision_id: 11, enabled: true, load_order: 0, purpose: "business" }] } });
    listRuntimeSkillLoadReceipts.mockResolvedValueOnce({ items: [] }).mockResolvedValueOnce({ items: [{ id: 9, config_id: 3, pid: 123, loaded_json: JSON.stringify({ "1": "a".repeat(64) }), error: "", created_at: "2026-09-05T00:00:00Z" }] });
    exportManagedSkillRevision.mockResolvedValueOnce({ name: "ceo-message-triage", revision_id: 12, sha256: "b".repeat(64), path: "/repo/skills/ceo-message-triage/SKILL.md", export: { status: "exported", receipt: { id: 8, revision_id: 12, sha256: "b".repeat(64), path: "/repo/skills/ceo-message-triage/SKILL.md", created_at: "2026-09-05T00:02:00Z" } } });
    renderSettings("/settings?tab=skills");

    expect(await screen.findByRole("heading", { name: "业务 Skills" })).toBeInTheDocument();
    expect(screen.getByText("活动 revision 1 · 已由加载回执 #9 确认")).toBeInTheDocument();
    expect(screen.getByText("下次启动 revision 2 · pending_restart")).toBeInTheDocument();
    expect(screen.getByText("导出状态：未导出")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "导出 revision 2 到仓库" }));
    expect(exportManagedSkillRevision).toHaveBeenCalledWith(12);
    expect(await screen.findByText(/导出状态：已导出 · 导出回执 #8/)).toBeInTheDocument();
  });

  it.skip("creates a local Skill before its first immutable revision", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({ features: [] });
    listManagedSkills.mockResolvedValueOnce({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    createManagedSkill.mockResolvedValueOnce({ id: 9, name: "ceo-local", display_name: "Local Skill", created_at: "2026-09-05T00:00:00Z" });
    createManagedSkillRevision.mockResolvedValueOnce({ id: 10, skill_id: 9, revision_number: 1, content: "---\nname: ceo-local\ndescription: Local Skill\nmetadata:\n  managed_by: ceo-agent-service\n---", sha256: "c".repeat(64), parent_revision_id: null, source: "settings", created_at: "2026-09-05T00:00:00Z" });
    renderSettings("/settings?tab=skills");

    await user.click(await screen.findByRole("button", { name: "新建本地 Skill" }));
    await user.type(screen.getByLabelText("Skill 名称"), "ceo-local");
    await user.type(screen.getByLabelText("显示名称"), "Local Skill");
    await user.click(screen.getByRole("button", { name: "创建本地 Skill" }));
    await user.click(await screen.findByRole("button", { name: "保存修订" }));

    expect(createManagedSkill).toHaveBeenCalledWith("ceo-local", "Local Skill");
    expect(createManagedSkillRevision).toHaveBeenCalledWith(9, expect.stringContaining("name: ceo-local"), null);
  });

  it("submits one immutable revision when save is clicked rapidly", async () => {
    const user = userEvent.setup();
    let resolveRevision: ((value: unknown) => void) | undefined;
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [{ id: 1, name: "ceo-message-triage", display_name: "Message Triage", created_at: "2026-09-05T00:00:00Z" }] });
    listManagedSkillRevisions.mockResolvedValueOnce({ items: [{ id: 11, skill_id: 1, revision_number: 1, content: "# first", sha256: "a".repeat(64), parent_revision_id: null, source: "import", created_at: "2026-09-05T00:00:00Z" }] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    createManagedSkillRevision.mockImplementationOnce(() => new Promise((resolve) => { resolveRevision = resolve; }));
    renderSettings("/settings?tab=skills");

    await user.click(await screen.findByRole("button", { name: "选择 Message Triage" }));
    await user.click(screen.getByRole("button", { name: "编辑 Skill" }));
    const save = screen.getByRole("button", { name: "保存 Skill" });
    await user.click(save); await user.click(save);
    expect(createManagedSkillRevision).toHaveBeenCalledTimes(1);
    expect(screen.getByRole("button", { name: "编辑 Skill" })).toBeDisabled();
    expect(screen.getByRole("button", { name: "取消" })).toBeDisabled();
    resolveRevision?.({ id: 12, skill_id: 1, revision_number: 2, content: "# second", sha256: "b".repeat(64), parent_revision_id: 11, source: "settings", created_at: "2026-09-05T00:01:00Z" });
    expect(await screen.findByText("已保存 revision 2")).toBeInTheDocument();
    expect(screen.getByText(/当前版本 revision 2/)).toBeInTheDocument();
  });

  it("disables activation without a next-start configuration and restores complete preview tab semantics", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [{ id: 1, name: "ceo-message-triage", display_name: "Message Triage", created_at: "2026-09-05T00:00:00Z" }] });
    listManagedSkillRevisions.mockResolvedValueOnce({ items: [{ id: 11, skill_id: 1, revision_number: 1, content: "# first", sha256: "a".repeat(64), parent_revision_id: null, source: "import", created_at: "2026-09-05T00:00:00Z" }] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    renderSettings("/settings?tab=skills");

    await user.click(await screen.findByRole("button", { name: "选择 Message Triage" }));
    await user.click(screen.getByRole("button", { name: "编辑 Skill" }));
    await user.click(screen.getByRole("tab", { name: "预览" }));
    const tabs = within(screen.getByRole("tablist", { name: "Skill detail view" }));
    const preview = tabs.getByRole("tab", { name: "预览" });
    const edit = tabs.getByRole("tab", { name: "编辑" });
    expect(preview).toHaveAttribute("id", "managed-skill-preview-tab");
    expect(preview).toHaveAttribute("aria-controls", "managed-skill-preview-panel");
    expect(edit).toHaveAttribute("tabindex", "-1");
    await user.keyboard("{ArrowRight}");
    expect(edit).toHaveAttribute("aria-selected", "true");
    expect(screen.getByRole("tabpanel", { name: "编辑" })).toHaveAttribute("aria-labelledby", "managed-skill-edit-tab");
  });

  it("serializes a business toggle and clears its prior error before the next response", async () => {
    const user = userEvent.setup();
    let resolveToggle: ((value: unknown) => void) | undefined;
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: [], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    toggleSkillFeature.mockRejectedValueOnce(new Error("第一次失败")).mockImplementationOnce(() => new Promise((resolve) => { resolveToggle = resolve; }));
    renderSettings("/settings?tab=skills");

    const toggle = await screen.findByRole("switch", { name: "Message Triage" });
    await user.click(toggle);
    expect(await screen.findByRole("alert")).toHaveTextContent("第一次失败");
    await user.click(toggle);
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(toggleSkillFeature).toHaveBeenCalledTimes(2);
    expect(toggle).toBeDisabled();
    resolveToggle?.({ feature_id: "message_triage", enabled: false, status: "ready" });
    expect(await screen.findByText("新任务创建开关已保存")).toBeInTheDocument();
  });

  it("keeps the business toggle track separate from its accessible label", async () => {
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: [], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    renderSettings("/settings?tab=skills");

    const toggle = await screen.findByRole("switch", { name: "Message Triage" });
    const label = toggle.closest("label");
    expect(label?.querySelector(".skills-toggle-track")).toBeInTheDocument();
    expect(label?.querySelector(".sr-only")).not.toHaveClass("skills-toggle-track");
  });

  it("shows only the Skills associated with the selected feature tile", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({ features: [
      { feature_id: "message_triage", name: "Message Triage", description: "处理消息", skills: ["ceo-message-triage"], enabled: true, status: "ready" },
      { feature_id: "meeting_summary", name: "Meeting Summary", description: "处理会议", skills: ["ceo-meeting-work"], enabled: true, status: "ready" },
    ] });
    listManagedSkills.mockResolvedValueOnce({ items: [
      { id: 1, name: "ceo-message-triage", display_name: "Message Triage Skill", created_at: "2026-09-05T00:00:00Z" },
      { id: 2, name: "ceo-meeting-work", display_name: "Meeting Work Skill", created_at: "2026-09-05T00:00:00Z" },
    ] });
    listManagedSkillRevisions.mockResolvedValue({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    renderSettings("/settings?tab=skills");

    expect(await screen.findByText("选择一个功能以查看它关联的 Skills")).toBeInTheDocument();
    expect(screen.getByText("Message Triage Skill")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "选择 Message Triage" }));
    expect((await screen.findAllByText("Message Triage Skill")).length).toBeGreaterThan(0);
    expect(screen.queryByText("Meeting Work Skill")).not.toBeInTheDocument();
    expect(screen.getByRole("button", { name: "选择 Message Triage" })).toHaveAttribute("aria-pressed", "true");
    await user.click(screen.getByRole("button", { name: "全部已安装" }));
    expect(screen.getByText("Meeting Work Skill")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "选择 Message Triage" })).toHaveAttribute("aria-pressed", "false");
  });

  it("shows the WeChat automatic-reply configuration inside its Skill", async () => {
    const user = userEvent.setup();
    getSkillFeatures.mockResolvedValueOnce({ features: [{ feature_id: "wechat_auto_reply", name: "WeChat Auto Reply", description: "微信自动回复", skills: ["ceo-wechat"], enabled: true, status: "ready" }] });
    listManagedSkills.mockResolvedValueOnce({ items: [{ id: 9, name: "ceo-wechat", display_name: "ceo-wechat", created_at: "2026-09-08T00:00:00Z" }] });
    listManagedSkillRevisions.mockResolvedValueOnce({ items: [] });
    getCurrentRuntimeSkillConfig.mockResolvedValueOnce({ pending_or_active: null, active: null });
    renderSettings("/settings?tab=skills");

    await user.click(await screen.findByRole("button", { name: "选择 WeChat Auto Reply" }));
    const configuration = (await screen.findByRole("heading", { name: "回复草稿配置" })).closest("section");
    expect(configuration).not.toBeNull();
    expect(within(configuration!).getByRole("switch", { name: "启用微信回复草稿" })).toBeChecked();
    expect(within(configuration!).getByRole("link", { name: "管理草稿生成范围" })).toHaveAttribute("href", "/settings?tab=connectors&connector=wechat");
  });
});

describe("SettingsPage MCP", () => {
  beforeEach(() => {
    vi.resetAllMocks();
    listAttention.mockResolvedValue({ items: [], meta: { page: 1, page_size: 20, total: 0, next_cursor: "", has_more: false, snapshot_at: "2026-09-09T00:00:00Z" } });
  });

  it("lists Codex servers and disables one for background agents", async () => {
    const item = {
      manifest_path: "data/config/service-mcp.json",
      servers: { exa: { url: "https://mcp.exa.ai/mcp" } },
      disabled_servers: [],
      codex_servers: [
        { name: "cua_repl", transport_type: "stdio", location: "/Applications/ChatGPT.app/node", enabled: true, auth_status: "unsupported", agent_enabled: true },
        { name: "brightdata", transport_type: "streamable_http", location: "https://mcp.brightdata.com/mcp", enabled: true, auth_status: "unknown", agent_enabled: true },
      ],
      codex_inventory_error: "",
    };
    getMcpSettings.mockResolvedValueOnce({ item, meta: { snapshot_at: "2026-09-09T00:00:00Z" } });
    saveMcpSettings.mockResolvedValueOnce({ ok: true, message: "MCP 清单已保存", item: { ...item, disabled_servers: ["cua_repl"], codex_servers: item.codex_servers.map((server) => ({ ...server, agent_enabled: server.name !== "cua_repl" })) } });

    renderSettings("/settings?tab=mcp");

    const toggle = await screen.findByLabelText("cua_repl 后台 Agent 可用");
    expect((toggle as HTMLInputElement).checked).toBe(true);
    expect(screen.getByText("exa")).toBeInTheDocument();
    await userEvent.click(toggle);

    await waitFor(() => expect(saveMcpSettings).toHaveBeenCalledWith({ exa: { url: "https://mcp.exa.ai/mcp" } }, ["cua_repl"]));
    await waitFor(() => expect((screen.getByLabelText("cua_repl 后台 Agent 可用") as HTMLInputElement).checked).toBe(false));
    expect(getSettings).not.toHaveBeenCalled();
  });
});

it("shows an installed unassigned Skill without choosing a feature", async () => {
  listAttention.mockResolvedValue({items: []});
  getFeedbackIterationCapability.mockResolvedValue({enabled: false, config_id: null});
  getSkillFeatures.mockResolvedValueOnce({features: []});
  listManagedSkills.mockResolvedValueOnce({items: [{id: 9, name: "installed-example", display_name: "Installed Example", created_at: "2026-01-01T00:00:00Z"}]});
  listManagedSkillRevisions.mockResolvedValueOnce({items: []});
  getCurrentRuntimeSkillConfig.mockResolvedValueOnce({pending_or_active: null, active: null});
  renderSettings("/settings?tab=skills");
  expect(await screen.findByRole("heading", {name: "已安装 · Skills"})).toBeInTheDocument();
  expect(screen.getByText("Installed Example")).toBeInTheDocument();
});
