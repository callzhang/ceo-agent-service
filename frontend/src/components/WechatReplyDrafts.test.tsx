import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, expect, it, vi } from "vitest";

import { WechatReplyDrafts } from "./WechatReplyDrafts";

afterEach(() => vi.unstubAllGlobals());

it("lists drafts with reminders disabled and copies the exact reply on an explicit click", async () => {
  const reply = "好的，我来处理。\n\n第二行  ";
  const fetch = vi.fn(async () => Response.json({
    item: {
      enabled: false,
      drafts: [{
        id: 1, task_id: 9, conversation_title: "测试会话", conversation_type: "group",
        trigger_at: "2026-11-30T22:00:00Z", trigger_text: "收到请回复", reply_text: reply,
      }],
    },
    meta: { snapshot_at: "" },
  }));
  const writeText = vi.fn(async () => undefined);
  vi.stubGlobal("fetch", fetch);
  vi.stubGlobal("navigator", { clipboard: { writeText } });

  render(<WechatReplyDrafts />);
  expect(await screen.findByText("测试会话")).toBeVisible();
  expect(screen.getByText("收到请回复")).toBeVisible();
  expect(writeText).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "复制回复" }));
  await waitFor(() => expect(writeText).toHaveBeenCalledExactlyOnceWith(reply));
  expect(await screen.findByText("已复制，请在微信中粘贴发送。")).toBeVisible();
  expect(fetch.mock.calls).toHaveLength(1);
  expect(fetch).toHaveBeenCalledWith("/api/console/channels/wechat/reply-drafts", expect.objectContaining({ signal: expect.any(AbortSignal) }));
  expect(screen.getByText("测试会话")).toBeVisible();
});
