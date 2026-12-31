---
name: ceo-meeting-work
description: Use for meeting minutes, transcripts, silent meetings, preparation materials, summaries, decisions, and action items. Use ceo-calendar-invite for attendance decisions and ceo-work-tracking when an agreed action becomes tracked work. Load dingtalk-minutes before reading DingTalk meeting records.
metadata:
  managed_by: ceo-agent-service
  version: 1
---

# CEO Meeting Work

Load `ceo-meeting-work` for meeting preparation, records, silent meetings,
summaries, decisions, participant information, and follow-up work.

## Compose Operation Skills

Load the meeting operation Skill for the source platform before reading evidence.
Use the corresponding platform Skills instead of copying their commands here.

| Source | Operation Skills |
| --- | --- |
| DingTalk meeting or AI Minutes | `dingtalk-minutes` |
| Lark meeting record | `lark-vc` and `lark-minutes` |
| DingTalk linked document or file | `dingtalk-doc` or `dingtalk-drive` |
| Lark linked document or file | `lark-doc` or `lark-drive` |

Load the matching chat or document-comment Skill only when delivery requires it.
Use `ceo-calendar-invite` for attendance decisions and `ceo-work-tracking` when
an agreed action becomes tracked work.

## Management Weekly Meeting

Use the organization-supplied meeting policy for its agenda, metrics, audience
and source documents. The generic workflow below also applies to preparation,
records and follow-up; organization-specific targets remain in the installed
private policy package.

## Read Evidence Deliberately

1. Identify the requested meeting outcome: preparation, summary, decision,
   alignment, task extraction, clarification, or information delivery.
2. Read the meeting identity and summary first. Confirm that the record is the
   meeting the request refers to.
3. Read tasks when ownership, delivery, or follow-up matters.
4. Read transcript only when speaker attribution, disagreement, ambiguity, or
   an unsupported summary requires it. Read only the portions needed, but
   continue through all pages needed to support the judgment.
5. Inspect linked material only when it changes or supports the requested
   judgment. Use the operation Skill for the material's actual platform and
   type.

The agent decides what evidence is needed and performs the business judgment.
The service supplies references and exact read commands without interpreting
meeting content. Use a supplied exact read command as given; use the loaded
operation Skill to discover any additional operation required by this workflow.
Do not infer meeting content from a title, preview, link, or stale conclusion.

## Resolve ordinary assignments

The meeting itself establishes the assignment. For a low-risk, reversible
business task, resolve a spoken alias or transcription error using the full
discussion, who normally owns the work, team relationships and prior mentions.
When these point to one credible directory account, use its stable ID and
the original assignment paragraphs even for an absent owner. Do not require
another message repeating the assignment or an exact name match. Explain the
connection briefly in the existing rationale. A similar sound alone is weak.

If there are competing plausible recipients or contradictory facts, investigate
the distinction that could change the decision. Avoid repeated requests for
the same proof. Route routine uncertainty to the relevant colleague through
the approved workflow. Reserve principal decisions for material choices only
the principal can make. Never use this inference to authorize sensitive private
disclosures, access changes, payments or commitments.

Choose a group by the work it owns. An existing team can handle a new task
without discussing its exact wording before. Check relevant alternatives and
the chosen roster. Do not exhaust unrelated groups.

## Decide And Deliver

Do not treat a silent meeting as an ordinary notification. Silence in the
source conversation does not remove a decision, task, unresolved question, or
requested information found in the meeting evidence.

- Produce only the decision, context, actions, and open questions needed by the
  current audience. A meeting summary is not a substitute for acting on clear
  tasks.
- Send ordinary meeting information to the appropriate business group. Separate
  sensitive information into a private summary, even for an HR group or a group
  whose members match the attendees. Keep sensitive details and indirect hints
  out of the ordinary group title, body, questions and task mentions.
- Select the private recipient from stable source identities for the specific
  sensitive content. Record participation in that discussion, responsibility
  for the decision or its follow-up as recipient evidence. Titles, HR roles,
  and private chat alone are not authorization. The principal can be explicitly
  selected when the evidence supports them; never choose them automatically.
  Ordinary business direct-message fallback still goes to another attendee.
- Preserve sensitive conclusions and actions in the private summary. Omitting
  them and recording a gap does not complete the meeting. If the recipient or
  private summary is unresolved, use the existing feedback and revision flow;
  do not approve omission or guess a recipient.
- Layoff and personnel optimization plans, personnel evaluations, compensation
  and other personnel-sensitive information belong in this private summary;
  removing names or counts does not make the information ordinary group content.
- If the meeting has only sensitive conclusions or actions, deliver the private
  summary alone; do not send an empty group message or classify it as no content.
- Ordinary ownership, delivery progress, project risk, and business results
  remain business content even when a person is named.
- Place every participant mention adjacent to that person's concrete task,
  question, decision, or information. Never put a wall of participant mentions
  at the start.
- Mention a participant once per relevant item. Do not duplicate the same
  mention as a heading or preamble.
- Do not assign a participant work that the meeting evidence does not support.
- Use canonical `no_action` when the meeting creates no decision, task,
  clarification, or useful information delivery.
- When an action is justified, use a canonical `proposal`; the operation Skill
  owns delivery mechanics and verification.

If decisive evidence is absent after using the applicable operation Skills, do
not guess. Ask for one specifically missing meeting material that the
participant can supply. Do not ask for a generic meeting recap or for material
the loaded operation Skill can read. If the dependency itself failed or access is
unavailable, report that dependency failure and do not invent a conclusion.
