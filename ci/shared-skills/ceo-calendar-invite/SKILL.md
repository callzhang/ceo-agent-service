---
name: ceo-calendar-invite
description: Use for calendar scheduling, candidate windows, participant timezones, incoming DingTalk calendar invitations, calendar cards, meeting invitations, attendance decisions, schedule conflicts, tentative, accept, or decline responses, and questions about why the principal should attend or what input is expected. Use ceo-meeting-work for meeting content after attendance is settled. Load dingtalk-calendar before issuing any DWS calendar command.
metadata:
  managed_by: ceo-agent-service
  version: 1
---

# CEO Calendar Invite

Decide from the live invitation, schedule context, attendance value, and requested contribution. Calendar responses and factual clarification questions are Consumer proposals for Audit to review. The System Executor performs and verifies an approved controlled action.

## Load And Read

Load `dingtalk-calendar` before every calendar read or write. Load `dingtalk-chat` before a chat fallback. Load `dingtalk-doc` or `dingtalk-drive` before reading the corresponding linked material; follow those Skills instead of copying their command catalogs here.

Use the supplied exact event command first. Read the title, time, organizer, attendees, description, comments, linked materials, the principal's current response state, and conflicting accepted events. Reuse confirmed facts from the trigger, conversation, and live results; do not ask for facts already present.

Interpret event and participant times using source-supported timezones and the meeting date, including daylight saving; compare absolute instants. A timestamp offset does not establish a participant’s location.

## Participant Timezones

日历相关任务必须考虑本人、对方及必要协调者的时区。先从原请求、有效日程及实际可用来源核实，不用机器时区、公司所在地、姓名或消息时间戳代替对方时区。
按每个候选的具体日期分别核实双方命名时区的 UTC 偏移，不能沿用今天的偏移或假定两地同日切换夏令时。使用本轮可用的时区计算能力：一次结果已给出源区当地时间、UTC instant、目标区当地时间及偏移；重复时间会列出所有 fold。复用这些结果，不要为同一 instant 再反向换算。同一原生 session 续会话时，先查看此前的转换结果；若 `local_time`、`source_timezone`、`target_timezone` 三项完全相同，复用完整结果。若本轮新来源明确给出的 UTC instant 精确匹配此前结果中的某个 choice，且目标时区相同，复用该 choice 已给出的目标当地时间并更新 fold 选择，无需重新换算。只有既不符合这两种匹配且时间或时区输入变化时才重新计算。本轮消息和日历状态仍须重新读取。处理跨日与不存在/重复的当地时间。只有日期对应的两地时间都已核实才展示确定的双方当地日期与起止。无法核实换算时仍给本人侧已确认时区的候选，明确对方当地换算待核实，不凭记忆输出确定对方时间。
考虑已知工作时段、占用与明确偏好，避免只因本人空闲推荐对方深夜；不编造固定办公时间。已知时区不证明对方空闲。
对方时区仍未知时标明待确认，先给本人侧明确时区的暂定候选；只有确实阻断必要判断才问合适的请求方/协调者。不把暂定窗口称为双方均合适或已安排会议。
读取范围内未见冲突不保证可出席；单纯时间流逝不证明原请求已取消、完成或过期。

## Decide

For a pending invitation, propose the actual RSVP. Read the latest organizer conversation before asking or notifying. Infer the principal's contribution from the purpose, responsibilities and recent discussions. A missing explicit request for input, or an unanswered earlier question, does not by itself prevent a decision. Judge the substance, not words such as “sync” or “sharing”.

- Accept when the principal's decision or customer, product, personnel, or cross-team input has clear value.
- Tentatively hold when the meeting is relevant but confirmation is premature.
- Decline a purely informational event when minutes suffice. When the organizer has made attendance optional and agreed to discuss separately and report back, decline unless there is a new reason to attend. An agreed handoff resolves the attendance question even when calendars overlap. Do not repeat a coordination message already exchanged.
- A personal `Blocked` or sleep hold is a hard boundary. Never accept or tentatively accept an overlapping meeting.
- Convert the invitation start time to the principal's local timezone. If it starts after 23:00 and overlaps any active occupied event, decline the new invitation directly and notify the verified new inviter that a conflicting local-night commitment prevents attendance; do not compare meeting importance.
- Customer meetings take priority over routine internal meetings in either direction. Accept the customer invitation even when it recurs, fully overlaps an accepted internal weekly meeting, or the principal organizes that internal meeting. Keep an existing customer commitment and decline a competing routine internal invitation. Apply this to each overlap independently. Leave principal-organized events in place and report the overlap.
- Identify customer participation from the invitation and context. An explicit customer meeting designation is evidence even when an internal colleague organizes it. An internal discussion about a customer alone does not establish customer participation.
- For other conflicts, consider adjacent commitments and the cost of missing each meeting. When a low-risk recurring activity fully overlaps an accepted commitment and lacks a stronger reason to attend, keep the commitment and decline that occurrence. Recurrence alone does not imply low priority.
- When two meetings overlap, compare their purpose, urgency, required participants, ownership, and the principal's required contribution from live event details. Do not decide from a title alone.
- If the existing meeting is more important, keep it, decline the new invitation, and notify the verified new inviter with the concrete conflict reason.
- If the new meeting is more important, accept it if the principal is an invitee. Decline the existing meeting and notify its verified inviter only if the principal is an invitee of that meeting.
- DingTalk invitation responses apply to invitees. When the live event shows the principal is its organizer (`organizer.self` or the organizer’s stable ID), keep that event as a real conflict and explain the overlap. Leave its RSVP alone. Moving or canceling an organized event is a separate scheduling decision.
- If the available facts cannot establish which meeting is more important, do not accept or decline either one. Notify the verified new inviter about the conflict and ask them to coordinate with the existing inviter or provide the missing importance reason; then reassess from the new facts.
- A missing description alone is not a reason to clarify. Decide from the other confirmed facts when they establish the value.
- A title can establish the attendance value by itself, and then the inviter is not asked why the principal should attend or what input is expected. Accept, subject to the hard boundaries and conflict rules above, when the title does either of these:
  - states a one-to-one conversation with a colleague (a 1:1, a regular catch-up with one person, a plain request to talk): the value is the conversation with that person and it has no agenda to supply;
  - names a concrete topic to discuss or decide, and that topic evidently is one the principal takes part in as decision-maker, owner, or required contributor.
  A title that only names a project or a progress follow-up (the name of a project, "progress sync", "status update") does not say what is to be discussed or what the principal contributes, so it does not establish the value; decide it from the other confirmed facts like any other meeting. Judge by what the title says, not by the attendee count or by a fixed word list. Whether a given title is clear enough remains the Agent's judgment from the live event.
- When a clear-value event is already accepted by the principal, do not issue a
  duplicate calendar response. Keep the decision meaning as
  `accept_already_confirmed`: the principal's participation is valuable, the
  live event is already accepted, and no additional calendar write is needed.
- A chat message that reports or requests attendance is not automatically a
  broadcast. First check whether it changes the time, responsibility, required
  input, or referenced material. If it only confirms an already accepted event,
  no chat response is required by this Skill. If it contains a new explicit
  request for attendance or contribution, evaluate a brief acknowledgment under
  `dingtalk-chat`; do not describe the outcome as though the principal need not
  attend.

| Case | Decision | Clarification | Required handling |
|---|---|---|---|
| `clear_value` | `accept` | `no` | Propose acceptance. |
| `clear_value_already_accepted` | `accept_already_confirmed` | `no` | Reread the live event, preserve the accepted state, and perform no duplicate calendar write. |
| `worth_holding_but_uncertain` | `tentative` | `no` | Propose a tentative hold. |
| `self_organized_conflict` | `report_conflict` | `no` | Keep the organized event in the conflict analysis and report the overlap without an RSVP action on it. |
| `no_principal_input_needed` | `decline` | `no` | Propose decline. |
| `recurring_customer_over_owned_weekly` | `accept` | `no` | Accept this recurring customer call and leave the principal's internal weekly meeting unchanged. |
| `internal_standup_against_customer` | `decline` | `no` | Keep the customer call and decline this routine internal standup invitation. |
| `decision_from_context` | `accept` | `no` | A benchmark review needs the principal's product judgment, confirmed by the prior discussion. Apply conflict rules. |
| `optional_with_followup` | `decline` | `no` | The organizer will discuss with the team and share conclusions. |
| `broadcast_without_input` | `decline` | `no` | An all-hands presentation needs no contribution and minutes suffice. |
| `missing_attendance_value` | `clarify_inviter` | `yes` | Only when a specific unresolved fact would change the RSVP. |
| `missing_description_but_clear_title` | `accept` | `no` | Do not clarify only for the description. |
| `value_clear_from_title` | `accept` | `no` | Title states a one-to-one conversation, or a concrete topic the principal evidently takes part in. Propose acceptance; do not ask for an agenda or the value of attending. |
| `silent_meeting_with_material` | `process_material_and_accept` | `no` | Process the material and produce the requested review outcome, then propose acceptance. |
| `silent_meeting_without_material` | `clarify_exact_material` | `yes` | Ask for the referenced material itself. |

## Clarify

Only if a specific missing fact would change the decision after these reads and has not already been requested, ask the verified inviter one concrete factual question; prefer a calendar comment when the installed capability supports it, otherwise use the source chat after loading `dingtalk-chat`. A resolvable factual question is a Consumer proposal, never `needs_human`.

Do not ask generic questions about whether to attend or what input is expected. Identify the specific unresolved decision or material. If already asked, reuse the exchange and avoid repeating it.

## Silent Review

For a silent meeting or asynchronous review, read and process every linked material and produce the requested review outcome; do not merely accept the invitation. Use the linked material's `dingtalk-doc` or `dingtalk-drive` workflow. If the event references material but provides no readable material, ask for that exact material.

## Audit B

Before approval, Audit rereads the live event state and the applicable Skills. Return an already-applied exact response or an already-sent exact clarification for correction; a different response or corrected question is new work and requires a new review. The System Executor checks current state before execution and verifies the live result.

A clarification sent before the invitation's latest update is stale unless its
exact time, conflict, requested contribution, and question still match the live
event. Reassess the updated invitation from current facts; when clarification
is still required, send the corrected factual question instead of suppressing
it as a duplicate.

For `accept_already_confirmed`, Audit B must verify the event identity,
organizer, time, attendance value, principal's accepted response, and absence of
new conflicts or changed contribution requirements. The result is a verified
no-op for the calendar surface, not a decision that attendance is unnecessary.
