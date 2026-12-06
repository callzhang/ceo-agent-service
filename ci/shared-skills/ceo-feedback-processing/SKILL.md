---
name: ceo-feedback-processing
description: Use when an Agent is asked to diagnose and repair repository feedback recorded in the local feedback queue. The Skill owns the repository workflow and evidence receipt; the service owns persistence and state transitions.
metadata:
  managed_by: ceo-agent-service
  version: 1
---

# CEO Feedback Processing

Use persisted `feedback_key` as the stable identity. Confirm the repository root,
current branch, and current HEAD; preserve uncommitted user changes. The Console
API is local-only with no auth at
`http://127.0.0.1:8765/api/console/feedback`. Import formatting never calls a
model. No new UI workflow or `service_bugfix` route is allowed. Direct SQLite
writes are forbidden.

## Exact operations

| Purpose | Operation |
| --- | --- |
| pending/detail | `GET /api/console/feedback`; `GET /api/console/feedback/{feedback_key}` |
| claim/detail | `POST /api/console/feedback/batches`; `GET /api/console/feedback/batches/{batch_id}` |
| associate | `PATCH /api/console/feedback/batches/{batch_id}` |
| evidence | `PATCH /api/console/feedback/items/{feedback_key}` |
| reopen | `POST /api/console/feedback/items/{feedback_key}/reopen` |
| resolve | `POST /api/console/feedback/batches/{batch_id}/resolve` |

## Repository workflow

1. Read the pending batch and detail for every selected item before claiming
   the batch. Use the brainstorming skill if there is a decision to make.
   Use supplied task, attempt, run, persisted summaries, and references; never
   invent IDs.
2. reproduce before editing. Capture the exact command, failure, and references.
   Add a regression test; run focused tests. Record
   each command, `exit_code=0`, run time, and brief output.
3. Claim only requested keys. Associate the supplied Workbench task using
   `workbench_task_id`, `workbench_turn_id`, `attempt_id`, and `agent_run_id`.
   Read batch detail back before editing.
4. Make the smallest repair and `git commit`. Verify `git rev-parse HEAD`
   matches the committed SHA before recording evidence.

## Reopen and current-round rules

Reopen with exactly `{"reason":"<factual reason>"}`. It returns to `pending`
and creates no round. Read back pending, then claim a new batch; claim creates
the new processing round. Never copy or reuse old evidence, green receipts, or
Workbench associations. Only the current round's result may resolve the item.

## Evidence and resolution

For an operational correction or delivery check, use the original business
workflow. After the current feedback's independently approved result is
verified, the service closes the feedback itself. An existing verified result
can be closed through the resolve endpoint with an empty JSON object. Read back
the batch and current feedback round. Never re-send for the sake of closure.

For an engineering change, persist per-item evidence for the work that was done:
code and focused tests, or the applicable Skill/configuration load receipt.
When the change is deployed, record restart evidence for
`com.ceo-agent-service.main` (check `launchctl print` and before/after PID) and
health evidence (`/healthz`). The service's processing, failed and retryable
counts describe the queue independently.

Evidence-free resolve is forbidden. Incomplete evidence leaves the item in the
same batch and Workbench task until the necessary result can be verified.
