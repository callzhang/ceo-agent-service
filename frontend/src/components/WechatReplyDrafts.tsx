import { useEffect, useState } from "react";

import { getWechatReplyDrafts, type WechatReplyDraft } from "../api/console";
import { formatWorkbenchDateTime } from "../presentation";

export function CopyWechatReply({ text }: { text: string }) {
  const [copyState, setCopyState] = useState<"idle" | "copied" | "error">("idle");
  async function copy() {
    try {
      await navigator.clipboard.writeText(text);
      setCopyState("copied");
    } catch {
      setCopyState("error");
    }
  }
  return <div className="wechat-copy-actions">
    <button type="button" className="secondary-button" onClick={() => void copy()}>复制回复</button>
    {copyState === "copied" && <span role="status">已复制，请在微信中粘贴发送。</span>}
    {copyState === "error" && <span role="alert">复制失败，可以手动选中回复文字。</span>}
  </div>;
}

function DraftRow({ draft }: { draft: WechatReplyDraft }) {
  const triggerTime = formatWorkbenchDateTime(draft.trigger_at);
  return <li className="wechat-reply-draft">
    <strong>{draft.conversation_title}</strong>
    <small>{draft.conversation_type === "group" ? "群聊" : "好友"}{draft.trigger_at && <> · <time dateTime={triggerTime?.dateTime || draft.trigger_at}>{triggerTime?.label || draft.trigger_at}</time></>}</small>
    <dl>
      {draft.trigger_text && <><dt>触发消息</dt><dd>{draft.trigger_text}</dd></>}
      <dt>回复草稿</dt><dd>{draft.reply_text}</dd>
    </dl>
    <CopyWechatReply key={draft.reply_text} text={draft.reply_text} />
  </li>;
}

export function WechatReplyDrafts() {
  const [drafts, setDrafts] = useState<WechatReplyDraft[] | null>(null);
  const [error, setError] = useState("");

  useEffect(() => {
    const controller = new AbortController();
    let loading = false;
    async function load() {
      if (loading) return;
      loading = true;
      try {
        const { item } = await getWechatReplyDrafts(controller.signal);
        if (controller.signal.aborted) return;
        setDrafts(item.drafts);
        setError("");
      } catch (reason) {
        if (controller.signal.aborted) return;
        setError(reason instanceof Error ? reason.message : "读取微信回复草稿失败");
      } finally {
        loading = false;
      }
    }
    function refreshVisible() {
      if (document.visibilityState === "visible") void load();
    }
    void load();
    window.addEventListener("focus", refreshVisible);
    const timer = window.setInterval(refreshVisible, 30_000);
    return () => {
      controller.abort();
      window.removeEventListener("focus", refreshVisible);
      window.clearInterval(timer);
    };
  }, []);

  return <section id="wechat-reply-drafts" className="wechat-reply-drafts" aria-labelledby="wechat-reply-drafts-title">
    <h2 id="wechat-reply-drafts-title">微信回复草稿{!error && drafts?.length ? ` · ${drafts.length}` : ""}</h2>
    {error ? <p role="alert">{error}</p> : !drafts ? <p role="status">正在读取草稿…</p> : drafts.length
      ? <ul>{drafts.map((draft) => <DraftRow key={draft.id} draft={draft} />)}</ul>
      : <p>暂无待本人发送的回复</p>}
  </section>;
}
