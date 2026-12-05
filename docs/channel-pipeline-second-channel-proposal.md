# Chat-Channel Pipeline — Remaining Generalization for a Second Channel

Status: **deferred proposal**. Derek, 2026-12-04: do the remaining part only when a
second chat channel actually exists, as its own separately-proposed change. Nothing
here is implemented. This is the starting point for that work.

## What is already channel-agnostic

Step 2 of the WeChat plugin-channel refactor (branch `claude/gallant-newton-9e5651`)
made these parts channel-agnostic. WeChat's behaviour did not change.

| Part | Where | WeChat binding |
| --- | --- | --- |
| Reply producer (settle window, candidate filter, watermark) | `app/channel_producer.py` (`ChannelReplyProducer`, `ChannelPolicy`) | `app/wechat/producer.py` (`WechatChannelPolicy`) |
| Reply-draft projection over the audited run/receipt chain (no draft table) | `app/channel_reply_drafts.py` (`ChannelDraftSpec`, `draft_queue`, `drafts_for_tasks`, `record_manual_send`) | `app/wechat/reply_drafts.py` (`WECHAT_DRAFT_SPEC`) |
| Channel registry + console endpoints | `app/channels.py`; `GET /api/console/channels/{channel}/reply-drafts`, `PUT …/reply-drafts/settings` | `CHANNELS["wechat"]` |
| Send-review binding | `app/wechat/standard_review.py` `approved_send_action(…, capability=, operation=)` | the store's WeChat delivery gate passes `capability="wechat"` |
| Consumer reply-draft contract | `app/consumer_agent.py` `_prepare_outgoing_wechat_messages` reads the capability from the task's declared `required_proposal_action` and keys the action identity and outbound postfix by `context.channel` | `app/wechat/standard_context.py` declares `wechat / prepare_reply` |

## What is still WeChat-bound, and why it was not changed

With WeChat as the only chat channel, the remaining `"wechat"` literals are both
the channel name and the capability name. There is no second value to replace
them with, so changing them now would only move the literal. Two of them would
also change a safety gate's judgement or how it derives its target. Under
AGENTS.md ("Explicit approval for audit and safety behavior") that needs its own
scoped proposal and confirmation.

1. **Channel guard in the Consumer contract.**
   `app/consumer_agent.py` `_prepare_outgoing_wechat_messages` still starts with
   `if context.channel != "wechat": return result`. Gating on the declared
   contract (`required_proposal_action.operation == "prepare_reply"`) instead
   changes documented behaviour:
   `tests/wechat/test_standard_pipeline_adapter.py::test_other_channels_are_left_alone`
   pins "a non-WeChat channel is left alone even if its context carries the
   WeChat contract".

2. **Draft dispatch handler and its registration.**
   `app/system_action_handlers.py` `WechatPrepareReplyHandler` is registered as
   `handlers[("wechat", "prepare_reply")]`. Inside, it checks `task.channel`,
   derives the only allowed target from `wechat_reply_target(task, account_id)`
   (the account comes from the stored WeChat trigger), reads the prepared body
   with `get_outbound_postfix("wechat", …)` and writes a receipt with
   `kind="wechat_reply_draft"`. Making it generic means changing how the
   safety-critical target is derived.

3. **WeChat context builder.**
   `app/wechat/standard_context.py` (`build_wechat_task_context`, the only
   builder of WeChat contexts, called from `app/worker.py` when
   `task.channel == "wechat"`) declares `capability: "wechat"`. Replacing it with
   `task.channel` would change nothing. The real change is the registry below.

4. **`app/agent_contracts.py` `capability == "wechat"` target/payload validation.**
   This is a per-capability validator, like the `dingtalk-oa` and `dingtalk-chat`
   branches next to it, and has no task or channel in scope. It does not need
   changing. A second channel adds its own capability branch, or the branch is
   keyed by the registry's set of reply-draft capabilities.

## Proposed design (when a second channel arrives)

Add a **reply-draft channel registry**, extending `ChannelPlugin` in
`app/channels.py`. Each chat channel declares:

- `capability`: the capability its `prepare_reply` action uses (today `"wechat"`);
- `reply_target(task, trigger) -> dict`: the only target a reply to this task may
  have (today `wechat_reply_target`);
- `stored_trigger(task)`: how to recover the account and conversation from the
  persisted trigger (today `stored_wechat_trigger`);
- `postfix_channel` and the receipt `draft_kind` (already in `ChannelDraftSpec`).

Then:

- the Consumer guard becomes "the task's channel is a registered reply-draft
  channel" (selection stays keyed on the channel, which keeps the
  `test_other_channels_are_left_alone` property);
- one generic `ChannelPrepareReplyHandler` is registered once per reply-draft
  channel as `(plugin.capability, "prepare_reply")`. It derives the target only
  through `plugin.reply_target` and refuses any other target;
- each channel's context builder builds `required_proposal_action` from the
  same registry entry, so the Consumer contract, the handler and the context
  cannot disagree.

## Constraints for that change

- Land it as its own commit, separate from adding the second channel's reader
  or producer. Get Derek's confirmation before implementing it.
- The safety invariant must hold unchanged for every channel: **a draft target
  equals the task's own (channel, conversation) and is never relaxed to another
  channel or conversation.** Add invariant tests that run per registered channel:
  a mismatched target, account, capability or operation is refused at Consumer
  preparation and again at dispatch.
- WeChat's behaviour must stay byte-identical. Keep the existing tests in
  `tests/wechat/test_standard_pipeline_adapter.py`,
  `tests/wechat/test_standard_review_gate.py` and
  `tests/wechat/test_reply_drafts.py` green without editing them.
- No runtime-route branching (AGENTS.md). Never add a `discard` action or a
  `discarded` status.
- Update `docs/architecture.md` and `docs/runtime-mechanism.md` in the same commit.
