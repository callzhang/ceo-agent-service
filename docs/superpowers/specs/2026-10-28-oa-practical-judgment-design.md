# OA practical judgment — proposed design

Status: proposal for review; no implementation or publication yet.

## Outcome

An authorized OA reviewer should understand the decision, weigh its business
value and consequences, use sufficient decision-relevant facts, and reach a
practical conclusion. Applicant questions should resolve an uncertainty capable
of changing that conclusion. The outward remark should read like a manager's
approval or specific question, with internal scoring and tooling kept internal.

## Evidence and diagnosis

The current common OA Skill mixes judgment, scoring, tool recipes, permission
recovery, action contracts and historical case corrections in a large document.
It contains useful materiality guidance alongside instructions that prevent
approval even for missing secondary details, inconsistent coverage thresholds,
and broad risk labels. The actual shared decision validator requires full
coverage at all risk levels, while one common Skill table permits a lower
coverage band for low risk. A business Skill can also retain an older checklist
beside a later standard that supersedes it, creating competing instructions.

Observed traces include both valuable corrections of amounts, entities and
current task targets, and avoidable revisions about scoring or completeness.
An ordinary short absence has been returned because the applicant did not prove
there was no work requiring coverage. Other traces show known early-stage
uncertainties being repeatedly rephrased as missing submissions. These findings
justify a coherent judgment contract; they do not establish that every Audit
return or material request was wrong.

## Options

A. Recommended: rebuild the OA judgment main line, align the six business Skills,
and calibrate OA-specific Audit to materiality. Preserve shared runtime contracts,
existing mandatory business rules and the normal execution/readback lifecycle.
This addresses both initial over-questioning and Audit-driven over-questioning.

B. Calibrate only OA Audit. Smaller change, but the Consumer still receives the
competing checklists and may originate unnecessary requests itself.

C. Also redesign scoring and human-decision contracts. This could remove broader
structural restrictions, but shared validators and new human choices affect
other task families. It requires its own product and contract decision; it is
not an incidental OA prompt edit.

## Recommended judgment contract

1. Start with the actual decision: what is being approved now, why it is useful
   or necessary, what it costs, and what can go wrong. Distinguish exploration,
   formal commitment, payment, and retrospective confirmation.
2. Apply the mandatory rules and authority that actually govern that decision.
   Preserve explicit legal-review requirements, sourced financial/project
   thresholds and restrictions on acting for another approver. Do not invent
   new monetary limits or broaden existing exception authority.
3. Establish sufficient facts for this decision. Read its substantive sources
   completely, including explicitly mandatory materials. Use existing form,
   comments, responsible approver statements and linked evidence together.
   Interpret estimates, budget ceilings and confirmed commitments by their
   meaning, scope and time rather than requiring every number to be identical.
4. Resolve relevance before declaring a gap. Ask whether plausible answers could
   change the decision or a material condition. An absent field, theoretical
   risk or lack of proof that no problem exists does not by itself establish a
   missing requirement. Reasonable inference may support judgment but must not
   be represented as a verified fact or create a company policy.
5. Match scrutiny to consequence and stage. A routine, bounded, reversible
   request gets a proportionate review; material financial, contractual or
   personnel consequences get the checks their actual risk requires. For an
   exploratory request, use existing rules for that stage rather than demand
   the result the exploration is intended to discover. Unmet explicit gates
   still follow the existing authorized exception or correction path.
6. Use the narrowest useful question. Carry resolved issues forward; ask only a
   material remaining issue the recipient can actually answer. When the fact is
   known to be unavailable, judge its importance to the present decision and
   identify a feasible next step under existing rules. Stop collecting evidence
   once the decision is adequately supported.
7. Produce a direct conclusion. Ordinary approval comments usually need the
   conclusion and one or two material reasons. Mention an unknown externally
   only when the recipient needs it to understand a condition, action or real
   risk; avoid defensive disclaimers about irrelevant possibilities.

## OA-specific Audit

Audit evaluates business correctness, applicable mandatory conditions, materially
accurate outward statements, and the exact current action/target. A return must
identify a substantive consequence: a wrong decision, an unsupported material
condition, a false outward assertion, a genuine policy/authority issue, or an
invalid executable action. Wording preferences and non-material details can be
noted in the existing review summary without starting another business revision.
A prior resolved issue is reopened only with a new material fact or an explicit
applicable-rule conflict. Output-schema and action-contract errors retain their
existing validation path; no invalid output is silently accepted or rewritten.

This is an explicitly scoped OA Audit change, to be implemented and committed
separately from unrelated work. No generic Audit rule, cross-task decision
threshold, new approval flow or result schema is changed in option A.

## Skill structure and implementation boundaries

Rewrite the common OA judgment sections into a single, ordered source of truth;
remove duplicated or superseded decision language. Keep sourced substantive
thresholds and company decisions in their owning business Skill. Apply the same
materiality principles across attendance, people, finance, project, contract and
cloud-resource reviews. Validate referenced tool material through the existing
read-only Skill mechanism before moving any operational instructions; preserve
frozen-task evidence rather than making an active turn read a different version.

For option A, the existing score fields and validator remain. OA completeness
means the required facts for this decision are sufficient; it does not mean all
possible facts are known. Align conflicting OA text to the shared executable
contract rather than change a cross-task threshold through one Skill. If that
contract itself prevents a required target behavior in fixed evaluations, report
that finding and make the necessary broader change a separate decision.

No name/ID exceptions, keyword/regex business routing, new runtime-route branches,
status-only repairs, or weakening of provider receipts/readback are proposed.

## Fixed evaluation before publication

Freeze anonymized facts and expected business outcomes before changing Skills.
Use the same model/settings, role contracts and evidence for baseline/candidate;
evaluate both Consumer and Audit. Do not send private production trajectories
through a separate model replay. The initial suite covers 18 scenarios across
six business families: four attendance, three people, four finance, three project,
two contract, and two cloud-resource scenarios. It includes normal approvals and
real counterexamples: insufficient balance, uncovered work, conflicting payee or
amount, missing mandatory legal opinion, unauthorized exception and resource
spending without a required plan.

Acceptance requires correct business actions on each fixed scenario, fewer
unnecessary applicant questions/returns in the normal cases, and preservation of
necessary blocks in the counterexamples. Audit returns are classified by business
importance; a lower return count alone is not success. Track needless read/tool
repetition and elapsed time as secondary measures. Use targeted source/contract
regressions and the repository's mandatory standard deployment gate. After
publication, verify loaded Skill digests, service/queue/History/Attention state,
and a bounded natural sample. Do not replay completed external effects merely
to obtain acceptance evidence.

## Approval requested

Approve option A as the first implementation scope, or choose B/C if a different
scope is intended. Option A includes the OA-specific Audit calibration above,
common/business Skill consolidation, fixed before/after evaluations and standard
publication; it preserves the current cross-task execution and human-choice
contracts. This document remains a proposal until that design is approved.
