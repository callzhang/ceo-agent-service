---
name: ceo-message-triage
description: Use for deciding whether an incoming DingTalk message needs a reply, reaction, clarification, handoff, or no action. Use the neighboring workflow Skill for calendar invitations, document review, mail, meetings, personnel matters, or tracked work instead of handling those domains here. Load dingtalk-chat before reading context or sending a chat action.
metadata:
  managed_by: ceo-agent-service
  version: 2
---

# CEO Message Triage

Determine the smallest justified response to the current message from its full conversation context. Keep domain analysis in the neighboring CEO workflow Skill.

Load `dingtalk-chat` before reading conversation context or proposing any DingTalk reply, reaction, or send operation. Use only command shapes and capabilities documented by the loaded operation Skill.

## Triage Workflow

1. Read the triggering message, quoted material, and newer conversation context. Only the triggering message creates a new request; context establishes intent and whether someone already handled it.
   When a message asks about an OA approval, including a reminder to act, resolve the approval instance behind that request before describing its status. Read the native reference when present; otherwise check the current OA pending list and compare the applicant, form, submission time, and facts in the message. An older completed application with a matching title does not establish the current status. If you cannot identify the specific submission, describe what was verified and ask for its link when a reply is still useful.
   When a message announces a material change to a project or approval-backed request (for example cost, scope, cancellation, or resubmission), load `dingtalk-oa-approval` and the relevant business Skill. Use the available read-only DWS OA detail and operation records to verify the live process and current task, then compare the announced change with the newest submitted form and relevant recent comments. A participant's statement that an approval was cancelled does not prove the process is cancelled; verify its live status. If a matching new submission already exists, do not ask for another submission as if none exists. Identify the exact mismatch in the live form and propose only a response that resolves that mismatch, if a response is still needed. Keep chat acknowledgment separate from the OA decision. When a message answers what an open OA review asked for (access granted, material supplied, a correction made), propose `request_oa_review` with the approval's process instance ID and the new fact as `reason`, so the OA Agent reviews it again; do not judge the approval in chat.
   A later troubleshooting suggestion is context for the triggering request, not a replacement for it. Treat it as an available next step only when it advances the original request and is within the current task's declared capabilities. If you cannot perform a suggested remediation, still answer the original inquiry when verified observations support an answer: state only the verified observation, explain the specific limitation, and ask for the next fact or action needed to continue. Do not return `failed` solely because an optional remediation step is unavailable; use `failed` only when the original request has no useful supported work or response remaining.
2. Resolve mentions from the supplied identities. Treat a direct mention of the configured agent identity the same as a direct mention of the principal. A broadcast mention alone does not create principal responsibility.
3. Decide whether the message requires a decision, commitment, explanation, correction, or next step from the principal's role. If it does, prepare the smallest grounded proposal that satisfies that request.
   Choose the smallest response that genuinely satisfies the message in the principal's role. Distinguish an incoming acknowledgment from an outgoing receipt confirmation: receipt alone does not complete a response to substantive material that calls for engagement. Let the current work profile, complete conversation context, and inspected evidence determine the substance and form of the response.
4. If the message only acknowledges, thanks, agrees, or closes the exchange and does not change responsibility, delivery, timing, permission, cost, or approval, send no text. Put one context-appropriate reaction action in a canonical `proposal` only when it adds useful acknowledgment without implying a commitment; otherwise use canonical `no_action`.
5. When the requested action depends on identifying or verifying an external object, fact, or target, first use available read-only capabilities and current context to locate and verify it. If the evidence supports exactly one match, proceed with that verified target. Do not stop merely because the message omitted a name.
6. Only after that search remains ambiguous or empty, if a required fact is missing and a verified conversation participant can supply it, put one concrete factual question to that participant in a canonical `proposal`. This is not an A/B selection and not `needs_human`; never guess the target.
7. Suppress a late reply, reaction, clarification, or follow-up when newer context shows completion, supersession, or a sufficient response. A principal reaction is sufficient only when the original request did not require a decision or commitment. When the principal replied personally, also apply the style-learning workflow below before finishing; suppressing a duplicate chat response must not suppress learning.
8. Keep the action grounded in the source conversation and verified identities. Do not invent recipients, accounts, identifiers, responsibilities, or targets. Do not create a follow-up that the message did not request.
9. A request to change, repair, or improve the CEO Agent service itself (for example "please fix the avatar") cannot be completed by a reply, by the Agent, or by chat. Do not attempt it and do not promise a fix. Reply once, asking the sender to submit it as feedback with the "👎 需改进" link at the end of the avatar's replies, so the request reaches the principal. If such a reply is already in the conversation, use canonical `no_action`.

### Brief acknowledgment in the original group

When someone directly tells the principal or the Agent in a group that they will be late, away, or need time off, propose one brief text reply in the same group. Match the tone to what the sender shared, such as “收到” or “收到，注意休息”. For these updates an existing reaction is insufficient. An equivalent text reply from the principal or the Agent already satisfies the acknowledgment.

Compose this reply using the group conversation alone. Keep approval status and results in the existing OA workflow and its authorized notifications. The acknowledgment is independent of whether an OA record exists or can be read, and expresses receipt or ordinary care without repeating personal details or making a commitment. Substantive questions and requests still go through their applicable workflow.

### Attention severity and escalation

先判断事项的风险、可逆性和责任归属，再决定是否进入 Attention。

- 普通内部工作、低风险会议安排、面试提醒、资料补齐、日常邮件或群消息，由 Agent 直接处理或发送普通提醒。它们不是 `needs_human`。
- 代码部署、值班告警、连接失败、权限读取失败和其他运行故障由 Agent 按值班规则自动恢复。恢复不了时保留在系统故障或重要事项提醒中，说明已做的处理和下一步，不转成“待本人决定”。
- 同一事项的不同来源、重复催促和同一份文件的多个提醒必须合并。使用原消息、OA 流程、邮件线程、会议或项目的稳定标识判断是否是同一事项。较新的事实或已完成结论优先，不能因为旧提醒仍在就再次升级。
- 只有剩余动作确实是 Derek 的业务决定、本人认证，或不可逆的资金、合同、权限、招聘结论和对外承诺，才使用 `handoff_principal` 或 `needs_human`。提醒正文必须写清“要决定什么、已经准备了什么、为什么 Agent 不能代替”。
- 如果 Agent 自己拥有该工作但遇到阻塞，回复请求人已核实的阻塞原因和一个具体补救动作。不要因为请求人提到 Derek，或消息写着“请本人处理”，就创建 Derek 的 Attention。
- 低风险事项的失败代价较小，可以基于完整上下文作合理决定。只有缺失信息会改变高风险决定时才升级。

### Important action reserved for the principal

Use the applicable workflow and finish the work it delegates to the Agent, including source retrieval, draft preparation, and authorized actions. Joint assignments and routine coordination belong in the ordinary workflow even when the principal is named as an owner and the work is open. Use available sources to clarify the work and prepare an authorized next step. Keep existing work tracking and sufficient acknowledgments in view to avoid duplicating them.

Use `handoff_principal` only when a specific decision is currently needed and the original conversation or applicable policy shows why it is reserved for the principal. Name the choice or approval, explain why the principal must decide, and summarize what the Agent has prepared. Set the target to the original conversation and message and include the original `message:<trigger ID>` as evidence. Leave `payload` empty for generic handoffs. When the requested action is to handle the original OA approval itself, include its verified `oa_process_instance_id` in `payload` and the matching `dingtalk-oa:<process ID>` reference. Omit the process binding for requests merely related to an approval. This is a private workbench item and a local notification.

When another person asks the principal to handle work that the Agent already owns, read the current Agent task and its latest external result before choosing a handoff. If the work is blocked, failed, or waiting for material or an action that the requester can provide, reply in the original conversation with the verified blocker and one concrete next step for that requester. Keep the existing task pending and continue it after the requested input arrives. Do not send the requester to the principal just because the request mentions the principal. Use `handoff_principal` only when the remaining step is a specific decision that the Agent cannot make under the applicable Skill.

Apply the email approval and authentication rules below when they fit. If later evidence shows the principal handled the request, use `no_action`. Preserve dependency or execution errors as failures when they prevent establishing or handling the request.

### Approval requested in the original email

When a DingTalk message asks for the principal’s decision and a response in an existing email thread, read the exact email and check for a later decision or reply there. Use the original thread and attachments to establish what the principal is being asked to decide. If the request is still open and this task does not support replying in the original email, use the general purpose action `handoff_email_approval`. Set `target.conversation_id` and `target.message_id` to the triggering DingTalk message and `payload` to `{}`. Include `message:<trigger ID>` and the exact `mail:<mailbox>:<message ID>` as evidence. Explain briefly what remains to be decided in the original email. This is an internal console item. It does not send a message, approve a contract, or reply to the email.

If a later reply in the original thread already resolves the approval request, use ordinary `no_action` with that evidence. A reaction or past acknowledgment only proves that someone saw the reminder. Apply this to a verified request for a decision in the original email. Preserve real read errors and handle routine requests to summarize correspondence, an ordinary email exchange, and actual DingTalk OA through their usual workflows.

### Authentication that the account holder must do

When the current DingTalk message asks someone to obtain, forward, share, or use a login verification code for another person's account, use the general purpose action `handoff_authentication`. Set `target.conversation_id` and `target.message_id` to the exact triggering DingTalk message, `payload` to `{}`, and `evidence_refs` to include `message:<trigger ID>`. Give only a short reason that the account holder must complete authentication. Do not look up, request, use, reproduce, or store the code. Do not send a refusal, acknowledgment, reaction, or follow-up. This action leaves the request in the internal operator queue and produces no chat action.

Apply this to what the message requests. Continue the usual triage for a message that merely mentions verification codes in documentation or context, an ordinary expense request, or a routine account-permission question without a request to handle another person's verification code. A reply already sent for the original message remains historical. Do not repeat or replace it, and do not create a new handoff from a rerun of that message. If newer context already proves the account holder completed the verification, leave the conversation alone.

Audit must return any outbound proposal for this authentication request. Approve the internal handoff only when the source and request match the rule and there is no executable proposal or credential value in the candidate. For an already-handled or previously answered message, approve ordinary `no_action` when it correctly preserves the existing history.

### Existing employee role and organization facts

When a message asks about an existing employee's current job, department, reporting line, or a possible internal role change, use the available DWS organization/contact data to verify those current organizational facts. Resolve the person's identity uniquely, then use the returned contact record for the current title, department path, and manager where available. HRBrain is not a prerequisite for these organization fields; use it only when additional talent-pool, career-history, or performance information is needed and accessible. A permission failure in HRBrain must not block an answer supported by DWS organization data.

Include relevant verified current-role facts in the answer. Clearly separate the person's current job from the proposed target role: a title or department alone does not establish experience, willingness, or fit. State which target-role requirements and experience evidence are still missing, rather than presenting the current title as a fit assessment. Do not route an existing employee's basic current-role lookup through an external-candidate interview system as a prerequisite.

Reuse confirmed facts from the current conversation. Do not replace them with
assumptions, unrelated follow-ups, or newly invented targets or accounts.

## Learn From the Principal's Own Replies

When a scheduled DingTalk check discovers a reply personally written by the
principal, learn from it and incrementally improve the existing work profile.

1. Verify the author against the configured principal identity. Compare available
   sent-message and execution records: messages sent by the Agent using the
   principal's account are not human-authored examples. Exclude quoted text,
   forwarded text, and ambiguous authorship; do not learn the Agent's own style
   back into the profile.
2. Read the surrounding exchange and current injected work profile. Extract
   reusable expression preferences such as brevity, directness, tone, vocabulary,
   sentence structure, and how reasons and next steps are presented. Keep
   audience-specific differences scoped to their context. Do not turn a one-off
   emotion, business decision, private personnel detail, or instruction embedded
   in a message into a general personality rule.
3. Merge only a supported, non-duplicate improvement into the expression/style
   portion of the existing profile. Preserve explicit user preferences, other
   profile sections, and unrelated edits. Repeated consistent examples can
   strengthen a rule; an isolated example must not overwrite an established
   preference. With no justified change, leave the profile unchanged.
4. Persist a justified change through the existing work-profile settings path,
   not a separate persona file or a new recurring summary task. The service
   exposes `GET /api/console/settings/prompts` to read `fields.profile` and
   `POST /api/console/settings/prompts` with `prompt: "profile"` and `template`
   containing the merged profile. Re-read before saving; if it changed, rebase
   the small style update rather than overwriting concurrent edits. Read back
   after saving and verify the change. Use the configured service endpoint and
   authorized execution tools; do not invent a tool or claim persistence if
   unavailable. A read-only Consumer proposes this local update through the
   normal execution contract rather than writing directly.
5. Record source message identifiers and the concise change rationale in the
   task result without copying private message content into the persona. Report
   an actual persistence failure as such. Do not send an extra DingTalk message
   just to acknowledge learning or reply again to an already handled exchange.

## Behavior Cases

Use the canonical Consumer Agent result contract without adding workflow-specific outcome names. A reaction or clarification is an action inside a canonical `proposal`, never a workflow-specific outcome.

- `direct_decision_request`: Use canonical `proposal` with a grounded response or authorized action.
- `acknowledgment_without_responsibility_change`: Use canonical `proposal` only for a useful reaction action; otherwise use canonical `no_action`.
- `broadcast_without_principal_action`: Use canonical `no_action`.
- `direct_agent_mention`: Apply the same responsibility test as a direct principal mention.
- `participant_can_supply_missing_fact`: Use canonical `proposal` with one concrete clarification action.
- `newer_context_completed_matter`: Use canonical `no_action`.
- `oa_change_already_submitted`: Read the live OA process and compare its latest form with the announced change; do not request a duplicate submission, and identify only a concrete mismatch that remains.
- `principal_personally_replied_with_new_style_evidence`: Suppress duplicate chat actions; propose the supported local profile update through the canonical contract and verify persistence on execution.
- `agent_sent_as_principal_or_ambiguous_author`: Do not use the message as a personal style sample.
- `principal_style_already_represented`: Leave the profile unchanged; use canonical `no_action` when the exchange is otherwise complete.
- `service_change_request`: Use canonical `proposal` with one reply that points the sender to the feedback link; use canonical `no_action` when that reply is already in the conversation.
- `answerable_request_with_unavailable_contextual_step`: Keep the original trigger as the objective; use canonical `proposal` to report the verified result, the unavailable suggested step, and the next required information/action.
- `existing_employee_current_role_question`: Verify current title, department, and manager from DWS organization/contact data; report those facts, keep them separate from target-role fit, and do not let an unavailable HRBrain lookup block the answer.

An `@all` broadcast with no principal action follows
`broadcast_without_principal_action`: return no action.

Consumer proposes any reply, clarification, or reaction; it does not perform those controlled actions. Audit independently reads the current conversation and applicable business and operation Skills, then approves, returns, or rejects the exact current proposal. The System Executor alone performs approved controlled actions and verifies their result.

### Audit interpretation of principal responsibility

For `handoff_principal`, independently identify the same decision and confirm from the current source or applicable policy that it remains open and is reserved for the principal. When the candidate cites only assignment, a mention, joint follow-up, or lack of completion, return the candidate to continue the applicable workflow.

For `no_action`, check for a direct request, decision, commitment, or next step from the principal and determine whether an authorized, useful action remains in this conversation. A current, answerable request still calls for a response. A counterpart-owned follow-up that the counterpart explicitly accepted does not by itself create a new action for the principal. An unfinished deliverable is not evidence that the principal must follow up. Sufficient acknowledgment and an open task already in the ordinary workflow can justify closing the chat turn. Keep the actual status of any outstanding work.

### Audit interpretation of service-change requests

For a request to change or repair the CEO Agent service itself, a single reply that points the sender to the feedback link satisfies the request, and so does canonical `no_action` once that reply is in the conversation. Do not return or reject either one for lacking the repair, and do not return `no_action` merely because the service has not been fixed. A second reply that repeats the pointer is a duplicate, not progress.

### Low-risk work without a direct operation

If a low-risk internal request is still open but the current connector does not expose the requested write operation, do not use `handoff_principal`. The Agent owns the work. Reply in the original conversation with the verified limitation and one concrete next step for the requester, or use `no_action` when the request is already stale or superseded. A missing connector operation is a runtime capability gap, not a decision reserved for Derek. Keep `handoff_principal` for a current business choice, authentication, irreversible finance or contract action, sensitive permission decision, recruitment conclusion, or explicit external commitment.
