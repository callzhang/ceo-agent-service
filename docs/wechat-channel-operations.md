# WeChat Personal-Account Channel — Operations

Personal WeChat replies use audited drafts. Open **工作台 → 微信回复草稿** to copy a draft, then select the conversation, paste, and send in WeChat. The **空闲时提醒** switch under the WeChat settings is off by default. The Reader confirms manual sends from the local message database.

## What is implemented (`app/wechat/`)

| Module | Role |
| --- | --- |
| `models.py` | Immutable channel contracts + trigger validation |
| `discovery.py` / `snapshot.py` | Account/DB discovery; read-only snapshots |
| `key_provider.py` | Passphrase provider boundary (blocked / persisted file) |
| `cipher.py` / `schema.py` / `backend.py` | SQLCipher-4 decrypt (passphrase→PBKDF2), zstd, `Msg_<md5>`/`Name2Id`/`contact.db` parsing, decrypted mirror |
| `reader.py` | Capability-gated normalized reads |
| `producer.py` | Eligible-message → channel-isolated reply task (exact group @-gate) |
| `standard_context.py` / `reply_drafts.py` | Consumer context, approved draft queue and manual-send readback |
| `accessibility.py` | Passive WeChat window readiness and historical delivery support |
| `reply_panel.py` / `sender_helper.py` | Native floating panel and signed helper entrypoint for health and readiness |
| `memory_import.py` / `memory_writer.py` | Bounded extraction + deterministic cleanup; claimed, approved-only Memory writer (`memory.py` keeps public imports) |
| `setup.py` / `audit_web.py` | Tutorial connect service + visible contact/group picker |
| `service.py` / `cli.py` | Scheduled Reader pass and diagnostics |
| `scheduled_command.py` | `wechat-produce-once`: the producer pass as an in-process scheduled service command (no Agent), with reader-health reporting |
| `scripts/wechat_key_probe.py` | Fingerprint-only key/schema gate |

Store isolation: reply tasks, reply attempts and sent replies carry a `channel`
field (default `dingtalk`); claims are channel-filtered so the DingTalk worker
never claims WeChat work. WeChat data lives as record types of the unified
tables: `wechat_read_state` in `state`, `wechat_reply_scopes` in `configs`,
`wechat_deliveries` in `actions`, `wechat_memory_candidate` in `business`.

WeChat reply tasks follow the common Consumer → Audit → SystemExecutor flow. The local action is `wechat / prepare_reply`. Audit sees the final text with the existing signature and any applicable feedback content. SystemExecutor records a reference to the exact candidate so every copy uses the same text.

## One-time key capture (SIP stays on, real app untouched)

See `~/wx_read_toolkit/README.md`. Summary: shadow-copy WeChat → re-sign the copy
(`get-task-allow`, strip Hardened Runtime) → `capture_driver.py` breakpoints
`CCKeyDerivationPBKDF` → log out/in → the 32-byte passphrase is validated against
`message_0.db` and saved to `~/.config/wx_read/passphrase.hex` (chmod 600). The
passphrase is account-stable; re-capture only after logout/reinstall.

## Dedicated Reader permission boundary

The production reader is the dedicated **CEO WeChat Reader** executable with a
fixed bundle identifier and stable signing identity. Only that helper receives
storage permission; it returns normalized, bounded results to the main service
over a local authenticated IPC interface, so the main Python service never opens
the WeChat database. Granting App Data / Full Disk Access to a shared Python
interpreter is neither required nor recommended. First authorization remains an
explicit local user action; zero-click deployment requires managed macOS/MDM
privacy policy.

On macOS 15 and later, the inline **access data from other apps** approval is
intentionally valid only for the current application instance. It prompts again
after the Reader process restarts. For unattended operation, add
`~/Applications/CEO WeChat Reader.app` once under **System Settings → Privacy &
Security → Full Disk Access**. Do not add Miniforge Python or the main service.

### Tutorial permission onboarding

Tutorial keeps exactly two WeChat actions: **Check** and **Connect WeChat**.
Connect is a durable two-phase workflow:

1. The first Connect validates that the dedicated Reader app and LaunchAgent are
   installed, opens the macOS Full Disk Access pane, and persists
   `full_disk_access_prompted=true` with step status `needs_action`. This phase
   does not construct the Reader client and makes zero WeChat database requests.
2. The user must manually add or enable **CEO WeChat Reader.app** in Full Disk
   Access. Do not grant this permission to `python3.12`, Miniforge, the main CEO
   service, or WeChat Sender. macOS authentication and the permission toggle
   cannot be completed silently by the service.
3. The next Connect restarts the dedicated Reader, waits for its IPC health with
   a fixed timeout, discovers the single account, and performs a bounded real
   read. It examines at most ten direct-chat candidates and then ten group-chat
   candidates, reading at most one message per candidate until one succeeds.
   Only `database_status=ready` together with
   `message_read_verified=true` can complete the Tutorial step as `done`.

If Full Disk Access is still missing, the second phase records
`database_status=permission_required`, `message_read_verified=false`, and leaves
the step `blocked`. It does not reopen System Settings and has no background
retry loop; another restart/read attempt occurs only after the user deliberately
clicks Connect again. A Reader restart timeout is likewise `blocked` and skips
database verification. Once the stored account and successful-read evidence
match, Connect checks the current connection without reopening settings or
restarting the Reader.

The status surfaces intentionally preserve two layers. The Tutorial event keeps
the precise diagnostic evidence (`permission_required`,
`message_read_unverified`, or a blocked Reader health check), while the account's
durable `capability_status` is not `ready` unless a real message was read. This
prevents a detailed error code from being mistaken for a usable account. Both
the React Console API and the legacy Tutorial endpoint persist the action event,
resulting step status, and redacted summary, so a page refresh retains the same
phase and guidance.

**Check is read-only:** it reads the dedicated Reader's health, the stored
account capability, and Sender Accessibility status. It never opens System
Settings, restarts the Reader, or requests WeChat database access.

### Reader runtime resilience

The Reader owns one mutable decrypted mirror, so database operations are
serialized inside the helper; health checks remain independent. A source shard
change may require decrypting tens or hundreds of megabytes before the query can
run, therefore the IPC timeout defaults to 120 seconds
(`CEO_WECHAT_READER_TIMEOUT_SECONDS`) rather than 5 seconds.

On 2026-07-22 the previous 5-second timeout was confirmed to cause client
disconnects, `BrokenPipeError` in the helper, and repeated
`wechat-producer stopped unexpectedly` notifications. Runtime handling now
distinguishes the two cases:

- a transient socket refusal or timeout is retried on the next scheduled
  pass; after three consecutive failures the producer command requests one
  Reader restart, marks the `wechat.reader` health component `degraded`, and
  records a single `wechat_reader_unavailable`. The next successful pass marks
  the component `healthy` and resolves that error. The `wechat-sender` loop
  keeps the same debounce for failures it meets while sending;
- an explicit `permission_required` response (or `EACCES`/`EPERM` from macOS)
  records `wechat_data_permission_required` once. The producer command keeps
  returning a "paused: data permission required" summary on every pass without
  recording again until a read succeeds; the sender loop pauses until service
  restart. Neither re-triggers macOS permission prompts or background load.

Do not treat every IPC timeout as revoked App Data permission. Confirm helper
health, the structured IPC error code, and a bounded real read before changing
TCC settings.

### Reader query latency

The Reader keeps read-only SQLite connections, contact display-name maps, and
per-shard sender-ID maps open while their corresponding encrypted source file
version is unchanged. Every request still checks source mtimes; before refreshing
a changed mirror it closes the old connection and discards the related maps.
This preserves current-message correctness without repeatedly parsing all 14
historical shard schemas. On the production-sized local mirror, the measured
in-process `probe + read_messages(limit=10)` hot path is 65–71ms after one-time
warm-up. First open and any source-change decryption remain slower by design and
must not be reported as hot-query latency.

The production Reader must have a fixed bundle ID and stable code-signing
identity; the installer rejects ad-hoc builds. This keeps the application's code
requirement stable for a persistent Full Disk Access record. Signing alone does
not turn the inline App Data prompt into a permanent grant: macOS 26 was observed
creating a new `SystemPolicyAppData` decision after every Reader PID change even
for an Apple Team-signed, hardened build. Persistent unattended reads therefore
require the one-time Full Disk Access setting above.

## Drafts in Workbench and the floating panel

The Workbench uses the local console URL `/#wechat-reply-drafts`. Each conversation contributes only its latest available draft. A card shows the conversation name and type, the original message time and summary, and the full approved reply. **复制回复** copies the entire text. Copying leaves the draft pending.

Enable **空闲时提醒** in the WeChat settings to use the optional macOS panel. It uses the existing Accessibility grant to `~/Applications/CEO WeChat Sender.app` with bundle ID `com.stardust.ceo-agent.wechat-sender`. The app keeps the prior identity and installation path to preserve the macOS permission binding. If macOS requests the grant after installation, enable that app manually in System Settings. The Workbench works without the grant.

After 30 seconds without HID input, the panel checks a usable WeChat window in the current desktop session and places WeChat in front. The panel is nonactivating and sits to the right of the WeChat window where space permits, otherwise to the left. It moves with the window. A lock screen, a login prompt, a closed or unavailable window, or insufficient space leaves the draft available in Workbench. The panel displays one draft and records the reminder after the panel is visible. An interrupted activation can retry in the next idle period. A shown batch reminds once. Switching away, closing the header, or clicking **稍后** closes the panel. The card has separate original-message and reply sections. Its main green button is **复制回复**, with **在微信中粘贴并发送** below it. **复制回复** updates the clipboard and shows **已复制** while WeChat keeps focus. Choose the destination conversation and send in WeChat.

## Signed helper release

Build using the existing trusted signing identity and the repository build environment.

```bash
CEO_WECHAT_SENDER_SIGNING_IDENTITY='CEO Agent Local Signing' \
    bash scripts/build-wechat-sender-app.sh
bash scripts/install-wechat-sender-app.sh
```

Pin the reviewed WeChat Skill revision in the WeChat scheduled task and the runtime Skill configuration before cutover. The startup loader follows the enabled scheduled task’s Skill reference. Verify the loaded digest on the new process.

The helper exposes read-only health and readiness over the existing local socket. Install it with the matching release after in-flight work has drained and the server has cut over. Verify the signature, launchd job, and health. The default-off reminder stays off during read-only production verification.

## Diagnostic CLI

```bash
"$HOME/miniforge3/bin/python" -m app.wechat.cli status                     # probe capability per account
"$HOME/miniforge3/bin/python" -m app.wechat.cli read-recent --db data/auto-reply.sqlite3 --target-id filehelper --limit 100   # uses persisted self_user_id; redacted metadata
"$HOME/miniforge3/bin/python" -m app.wechat.cli read-recent --db data/auto-reply.sqlite3 --target-id filehelper --include-text  # explicit local verify
"$HOME/miniforge3/bin/python" -m app.wechat.cli produce-once               # scan enabled scopes → enqueue
"$HOME/miniforge3/bin/python" -m app.cli wechat import-memory --db data/auto-reply.sqlite3 \
    --account-id '<ready-account-id>' --target-id '<wxid-or-chatroom-id>' \
    --since '2026-01-01' --until '2026-07-20T23:59:59+08:00' --limit 1000
"$HOME/miniforge3/bin/python" scripts/wechat_key_probe.py --passphrase-file ~/.config/wx_read/passphrase.hex \
    --account-db-dir "$HOME/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files/<acct>/db_storage"
```

`import-memory` is an explicit, one-shot operation. It requires exactly one
persisted `ready` account with a resolved self wxid, one or more `--target-id`
values (maximum 100), a date bound, and a total `--limit` from 1–10000. It reads
at most that limit from each target, keeps the globally newest bounded set
independent of target argument order, and sends only non-empty text messages to
the extraction runner. It reads only those local conversations, creates
cleaned `pending` rows, and never changes the automatic-reply activation
watermark or calls `memory_write`. Repeating the exact same account, targets,
bounds, and limit is idempotent.

Review the result at `/wechat/memory-review`. Each row shows the cleaned
statement, category, confidence, sensitivity, minimal redacted evidence, source
time and message/conversation IDs, cleanup notes, reviewer/time, review state,
Memory id/error, and write state. Approval is deliberately
per-row and requires an editable final statement and reviewer. Memory writing is
a second explicit action that processes only checked, already-approved IDs.
Bulk reject is available; bulk approve is not. A rejected or revoked row cannot
be written. If a previously written row is revoked, the page records
`revocation_unavailable` because the current Memory backend has no supported
delete/revoke operation; it does not claim that the Memory was removed.

The writer transactionally claims each approved row. Concurrent clicks can call
the backend at most once. A confirmed successful `memory_write` tool event and a
stable Memory id are required before `written` is recorded. Ambiguous results are
marked `unknown` and are never retried automatically; clear failures are marked
`failed` for an intentional manual retry. Extraction and review persist no raw
chat transcript, DB path, passphrase, token, or API key.
If the process crashes while a row is `writing`, an operator can use that row's
“中断写入标记为 unknown” action; it never turns the row back into an automatically
retryable state. Cross-run candidates with the same normalized statement reuse
the existing row and merge source IDs/time without resetting its review/write
state; rejected/revoked rows do not suppress a later import. Before any pending
row is created, a read-only Codex matcher is hard-limited to the
`memory_connector.memory_recall` tool. Exact durable-Memory matches are skipped;
compatible matches use a separately validated merged statement and remain
pending; contradictory matches retain the new statement and are flagged pending.
Every non-`none` relation must cite a Memory id and minimal evidence that are
programmatically verified against the same object in the connector's returned
`memories` list; an empty list is a successful `none` result. The recall query
is deterministic for the whole candidate batch and must match the sole audited
tool call exactly. Missing, ambiguous, unrelated, or tool-noncompliant recall
fails the import closed.
Model-provided cleanup notes are never persisted. The interrupted-write action
also requires explicit confirmation and a row that has remained `writing` for at
least 15 minutes.

## Shared-file integration status

1. ✅ **`app/setup_wizard.py`** (updated 2026-09-06) — `wechat_connection` step registered
   (Phase 3, gates only on local `preflight`, independent of optional Memory MCP,
   `service_config`, and `data_corpus`; actions `check`/`connect` only).
   `run_setup_action`/`check_setup_step` dispatch to
   `WechatSetupService` via `service.build_setup_service`. The first Connect opens
   Full Disk Access without constructing that service; later Connect requests
   restart and bounded read verification. `SetupWizardEvent.next_step_status`
   keeps a successful action's resulting step `needs_action` or `blocked` when
   setup is not complete.
2. ✅ **`app/audit_web.py`** (updated 2026-07-21) — Tutorial shows only Check and
   Connect WeChat as soon as preflight is complete. Config → WeChat exposes one
   combined search for friends and groups (the results carry a visible type
   label) backed by `GET /config/wechat/conversations` and
   `POST /config/wechat/reply-scope`.
   Direct chats use `every_inbound_text`; groups are fixed to
   `mention_current_account`. The page does not expose DB paths or raw messages.
3. **`app/cli.py`** forwards `ceo-agent wechat` to `app.wechat.cli`. The status command detects and saves the WeChat self ID. The Dispatcher runs `wechat-produce-once` every five minutes under the configured WeChat scheduled task. The service skips the pass when the Reader is disabled or there is no uniquely ready account. Eligible messages enter the common reply queue as usual, and the pass also performs read-only send verification. If macOS denies access to app data, the command records one `wechat_data_permission_required` error and waits for access to recover.

## History and verified manual sends

History and Attempt detail show draft preparation and the WeChat outcome separately. A prepared draft is **待本人发送**; a verified send is **发送已核验**, with the native WeChat message ID and send time. The Reader checks the same account and conversation for a unique exact match among the user's own outbound messages after draft generation. An incomplete read, edited text, duplicate match or missing native ID leaves the draft pending. A recognized WeChat message can confirm one draft.

Existing automatic-send and confirm settings both migrate to manual replies. Earlier delivery receipts and unknown records remain available for historical inspection and read-only reconciliation. For an eligible historical failure use **重新起草** to start a new audited draft.

## Verification and control

Use the focused WeChat tests and the standard deployment checks. For native verification, use an isolated test conversation and inspect right and left placement, narrow and multiple displays, moving the window, lock and login behavior, focus after copy, and dismissal. The Workbench must still offer the draft after dismissal. Verify that a single matching native message ID is required for delivery status. After deployment, read back the service PID, health, reminders setting, draft queue, and History.

Turn off **空闲时提醒** to disable desktop presentation. Pause the WeChat scheduled task or set `CEO_WECHAT_READER_ENABLED=0` to pause new reads. The channel uses the existing local Reader and decrypted mirror. The Reader keeps the mirror directory at mode 700 and files at mode 600.

## Known residual risks / TODO

- **Exact `@self` group detection** ✅ (done 2026-07-18): mentions are stored as a
  comma-separated wxid list in the message `source` column's
  `<msgsource><atuserlist>` (NOT `packed_info_data`, which is only flags). The
  reader (`schema.parse_mentions` + `backend.py`) extracts them, handling zstd
  (`WCDB_CT_source==4`); `WechatMessage.mentions_user(self_wxid)` gates group
  replies. Verified end-to-end on real data (self wxid `derek840121` matched in
  real group @-messages). Group triggers require `self_user_id` populated on the
  account so the gate has a wxid to match.
- **Direction**: real outbound/inbound needs the self-wxid; defaults inbound
  until `self_username` is populated. The diagnostic CLI now requires a resolved
  self-wxid before reading, so it cannot silently label every row inbound.
  The scheduled producer pass returns a skipped summary without it. One-shot produce commands build their
  reader with that persisted id.
- **Activation watermark**: each selected scope starts at its activation time;
  historical messages are never fed into new reply drafts. The producer advances that
  scope only after the entire normalized batch has been handled. Producer pages
  oldest-first after the watermark while retaining every row in the watermark
  second as overlap; the unique task key removes duplicates without losing a
  same-second row that becomes visible later. Historical Memory import remains a
  separate, bounded, human-reviewed operation.
