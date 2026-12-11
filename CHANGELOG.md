# Changelog

## 2026-12-11 — 修复 main 上已失败的 CI 用例

- 通知页文案已改为「浏览器通知」（35563db81），`test_browser_notifications_page_is_available` 仍断言旧的「Chrome 通知」，改为断言现行文案。
- 代码默认 seed 为 12 个任务（9 个服务命令，没有 Chrome 登录态同步），README 仍写 13/10；README 对齐代码，`test_cron_docs_list_all_default_seeds` 改为要求「12 个」。
- 真实 Chromium 的退订 e2e 用例在没有安装浏览器的 `python-tests` 任务里恒为 `failed_browser`；与同类浏览器用例一样用 `WORKBENCH_BROWSER_TESTS=1` 门控，并加入已安装 Chromium 的 `workbench-browser` 任务运行。

## 2026-12-11 — 主服务启动脚本恢复 OKR 实时来源命令

- d5055b07a 把 launchd 主任务改成独立脚本 `scripts/ceo-agent-service` 时丢掉了 `CEO_OKR_LIVE_SOURCE_COMMAND` 默认值，OKR 读取会报 "required"，`test_main_launch_agent_runs_single_keepalive_supervisor` 在 main 上同样失败。脚本现在在该变量为空时恢复默认的 headless 来源命令。

## 2026-12-11 — 退订导航停在浏览器错误页时如实记录导航失败

- 退订 `open_entry` 的 `goto` 因 `ERR_ABORTED`/超时/连接关闭失败后，浏览器会停在 `chrome-error://` 错误页；旧代码把这个页面当作「已提交的提供方页面」去校验，抛出 `navigation_target_invalid`，掩盖真实的导航失败（Attempt #19425，同类任务近期反复出现）。现在抛出原始导航异常，归为 `operation_failed`/`operation_timeout`。新增回归用例。

## 2026-11-13 — Claude 连接被重置归为传输失败

- Claude CLI 重试耗尽后只留下 `API Error: Connection dropped (ECONNRESET)`，旧分类器不认这两个标记，记为 `claude_runtime_unclassified`（错误 #16373）。现在归为 `claude_transport_failed`（传输类，允许换路由）。新增回归用例。

## 2026-11-05 — 补充信息提交冲突后刷新 Attempt

- 「提交补充信息」遇到服务端 `409`（提交版本已失效或当前状态不再允许）时，现在会重新读取 Attempt 并显示明确提示；不再把失败看成按钮无反应，也避免继续停留在过期的决策表单。提交成功但随后刷新失败时，会明确提示“已提交、但未能刷新”，不误报为提交失败。

## 2026-10-24 — 微信统一路径阶段 2：登记 `wechat / send_message` 与处理器

- 登记 `wechat / send_message`（目标 `account_id`、`target_type`、`target_id`、`conversation_id`，参数 `text`）；新增 `WechatSendMessageHandler`，同步驱动现有 Sender，并把投递状态映射为动作结果；`WechatSender.send` 可接收预备消息；`create_standard_wechat_delivery` 对发送前失败的投递可重新置为待发送。
- 没有任何路径提议这个动作，线上行为不变。新增 8 个测试（`tests/wechat/test_send_message_handler.py`）。

## 2026-10-24 — 微信发送放行判定认标准审核（审计类，单独提交）

- **方案 G2（Derek 2026-10-24）**：微信投递的放行判定除原微信审核外，也认标准 Consumer → Audit 审核，且绑定到逐字相同的目标和文本；任何一项对不上都不放行。新增 `AutoReplyStore.create_standard_wechat_delivery` 和 `app/wechat/standard_review.py`；原流水线不能写标准证据字段。
- 只改判定和投递创建，没有登记动作、处理器或路由，线上行为不变。新增 21 个测试（`tests/wechat/test_standard_review_gate.py`）。`tests/wechat` 里另有 25 个失败在未改动的 main 上同样失败（测试仍在读已改掉的 `tasks.record_type`），与本项无关。

## 2026-10-24 — 设计文档：Consumer 权限模型是 auto 模式

- 只改文档（Derek 2026-10-24）：Consumer 应运行在 CLI 原生 auto 模式，不用只读／工作区写沙箱限制能力；外发动作仍走 Audit，Audit 仍只读。当前实现（Codex `workspace-write`、Claude shell 沙箱）尚未达到，差距、原因（沙箱挡住钥匙串，周报读不到 CRM）和切换前提都写在 `docs/architecture.md`「Consumer 权限模型」一节。没有改任何运行代码。

## 2026-10-24 — 新增 OA 加签动作 `append_task`

- **系统可以给当前审批加一个审批人**（Derek 2026-10-24：审批缺必需的审批关系时在审批里加上，而不是退回）：新增 `dingtalk-oa / append_task`，目标是流程实例、任务和被加签人的 userId，`type` 只支持 `before`（前加签）和 `parallel`（并加签）；固定依次审批、必须同意。Consumer 的 OA 输出新增 `add_approver`。
- 只在你自己的运行中任务上执行；被加签的人已有运行中的任务时拒绝；读回要求出现一个新的、归属该人的运行中任务才算成功。`after` 不支持：后加签要等你操作后才产生任务，这里验证不了。
- 这次只是动作本身，不改任何 Skill。Skill 什么时候该加签（缺哪些必需审批人），由后续单独的提交规定。

## 2026-10-24 — Task/Run 阶段 2 发布（已部署）

- 将 Task5 的 Task/Run 实体与 `origin/main` 最新的任务记忆退役、会议冻结候选复核和编号来源文档行为正常合并，并把仍支持的会议错误迁移和排空测试读取改到原生 Task 所有者。
- 部署提交 `665ca943` 于 2026-10-24 09:45:03 UTC 在生产运行，PID 65521、NativeStore 版本 2026-10-23.1；09:46:26 的 System Health 为 healthy、violations=0（391 native-readable，13 unavailable），09:46:57 的 `/healthz` 为 OK。UI Status healthy，scheduler、dispatcher、Meeting delivery/heartbeat 均有新 tick。
- Startup recovery 最终收口九个 Task：7 done（40679、384446、384447、384453、384454、384467、385946），2 skipped（41045、341173）；failed summary 从35回到基线26，processing为0。pending 78、retryable email backlog 6、Attention 5、History 20 是该次读数。当前 History Task 40679 和 Attempt 9689 API 均返回200，浏览器打开 History 与 Attempt detail；Attempt detail 展示全部7条 Run 记录及状态，其对应原生过程记录显示不可用。
- 原生 FK finding `('runs', 190042, 'tasks', 1)` 未变。Email schema version 为53；整个数据库共48张表（47张用户表加 `sqlite_sequence`），物理 DB 514,969,600 bytes/free 15,656 pages，active inverse sidecar 30,771,892 bytes。39.74 MiB 是包含30,764,762-byte sidecar 的同数据 packed-net 比较；没有 VACUUM，也不声称物理文件收缩。最新正式备份 `auto-reply-2026-10-24.sqlite3` 的 `complete_application_marker=true`；活跃 inverse sidecar 不参与备份轮换。
- Task5 宽测试历史结果仍为316通过、59失败、3个 setup 错误；确切失败节点列表未保存，不能据此宣称全绿。Task5、whole-branch 和 post-deploy scoped review 均按各自范围通过；13个 unavailable native checks、Attempt detail 可查询全部7条Run记录及状态；对应原生过程记录显示不可用、原FK finding和未执行物理收缩仍是明确边界。较早的未部署、web-only健康、SQL错误和待读回状态都属于对应历史检查点，最终 worker startup 已按 full recovery 链验证。

## 2026-10-24 — 已执行的手动反馈不再让 Status 变 degraded

- **质量门的「反馈没有结案」分两类**（Derek 2026-10-24 批准，单独提交）：手动反馈（`manual:<attempt>`）在反馈到达之后又重跑了一轮、该轮执行 `done` 且所有动作已 `verified`、并且从未被重新打开时，改为提示 `acted_unresolved`；其余仍是错误。此前 5 条这样的反馈（15716、15718、15719、15869、15810）让 Status 一直 degraded，而结案需要代码、Skill 或配置证据，重跑审批不产生这些。
- 反馈记录不动、仍是待处理；提示不证明重跑做对了。

## 2026-10-24 — 会议结论不再由服务写 Memory

- **去掉会议结论的服务写入**（Derek 2026-10-24：任务那一路去掉后，会议这一路不应是另一条路径）：删除 `app/meeting_memory_write.py`、服务自己注册的 OAuth 客户端 `app/memory_connector_client.py` 和 `authorize-memory-connector` 命令、`meeting-memory-write` 健康组件、`--meeting-memory-workers` / `CEO_MEETING_MEMORY_WORKERS`、`scan-meetings-once` 里的入队与写入、控制台 Status 的 `meeting_memory_health` 卡片、Attention 的 `meeting_memory_write_failed` 和部署排空对会议 Memory 租约的计数。
- **原因**：服务的凭据与 Agent 读 memory 的不是同一份，后端对它返回 500 `FRIDAY_INTROSPECTION_FAILED`，昨天 07:51 UTC 之后 9 条会议结论写入全部失败；任务那一路已改成 Agent 自己写。
- 9 条失败行与历史 `meeting_memory_write_events` 记录保留不动，不再出现在 Attention；这 9 场会议的结论由人工补写进 Memory。

## 2026-10-24 — 任务长期记忆改回 Agent 自己写

- **去掉任务记忆的服务层**（Derek 2026-10-24）：Consumer 结果不再有 `durable_memories`，任务结束不再入队 `task_memory_write_events`，删除 `app/task_memory_write.py`、`TaskMemoryWriteQueueAdapter`、Attention 里的 `task_memory_write_failed` 和控制台的「任务 Memory 写入」队列。Consumer 提示要求它在结束前检查本轮是否确认了应长期保留的信息，有则自己调用 `memory_connector.memory_write`。
- **原因**：判断一直是 Agent 做的，服务层不会让它记得更多（10-20 以来 248 个任务里 245 个为空）；服务写入用的是独立注册的 OAuth 凭据，与 Agent 读 memory 的不是同一份，后端现在对它返回 500 `FRIDAY_INTROSPECTION_FAILED`。
- **限制**：Codex 路线的 Consumer 有 `memory_connector` 全部工具；Claude 路线的 Consumer 只连 `agent_cli`，没有 Memory 工具，走该路线的任务不会写长期记忆。会议结论仍由服务写入，未改动。
- 历史 `task_memory_write_events` 行与索引保留（删除需要数据库迁移）；旧结果里的 `durable_memories` 读回时被丢弃。

## 2026-10-28 — 撤销微信语音转写缓存

- Derek 撤销缓存：Audit 角色说明已要求不重复获取 Consumer 已取得的信息。Store 28.4→28.5 配对发布删除 `wechat_voice_transcripts`（inverse 重建表并写回行）。
- 删除 `save_voice_transcript` 与 `save_message_audio` 的缓存命中；工具恢复为只存音频文件。

## 2026-10-28 — 微信语音转写改走一次性上传地址

- `read_wechat_voice` 换成通用的 `save_message_audio(message_id, resource_id)`（微信与钉钉语音都存为任务文件，其他渠道报错），新增通用工具 `upload_audio_file(name, upload_url)`：Agent 先调 `ai_services.create_audio_upload` 取一次性地址，服务把音频文件直接 POST 过去，再调 `get_audio_transcription(job_id)` 取文字。音频不经过模型，服务不存任何转写凭据，所有线路用普通工具调用，不再需要 CodeMode。撤回微信的 `code_mode_handoff`（OA 的不动）。

## 2026-10-26 — 微信语音

- 语音消息不再是空文本：`kind=voice` 加非空占位，直接聊天的入站语音触发回复。新增 Reader IPC `read_voice` 和 Agent 工具 `read_wechat_voice`（SILK→WAV，交给原生 `ai_services.transcribe_audio`）。图片不在本次范围，转写不缓存。新依赖 `pilk==0.2.4`；Reader 需要重建才有 `read_voice`。

## 2026-10-24 — 微信统一路径：阶段 0 与阶段 1

- **阶段 0（测试，无行为变化）**：`tests/wechat` 在 main 上原有 66 个失败（发送前没有独立 Audit 批准、直接访问重构前的旧表、写死旧重试上限），已通过真实 store 接口修复；新增端到端特征测试与黄金输出文件，固定微信流水线今天的行为，并记录一个潜在问题：审核器的 `wechat_audit_candidate_changed`、`wechat_audit_unavailable` 关闭路径会抛 `AgentRunLeaseLostError`，会挡住排在后面的投递。
- **阶段 1**：新增 `read_wechat_messages` 读取工具（只读当前微信任务自己的会话），Consumer 与 Audit 同样可用，为微信任务改走标准 Consumer → Audit → 修订路径做准备。

## 2026-10-24 — 服务改动类请求的回复规则

- **「请修一下分身」这类请求不再卡死在审核循环里**：`ceo-message-triage` Skill 新增规则——请求要改 CEO Agent 服务本身时，Consumer 只回复一次，引导发信人用回复末尾的「👎 需改进」链接提交反馈；会话里已有时用 `no_action`。同一 Skill 的 Audit 解释把这条回复视为已满足请求，不因服务尚未修复而退回。此前任务 15810 在「再回复」与 `no_action` 之间被来回退回，三轮用完失败（`audit_revision_exhausted`）。该变更是 Skill 与 Audit 规则变更，需 `--publish-consumer-system-contracts` 发布后生效。

## 2026-10-24 — Consumer 工作工具面改为黑名单

- **Consumer 不再被白名单限制工具**：此前 `make_role_agent_command` 对 Consumer 与 Audit 一样固定关闭 `apps`、`plugins`、`remote_plugin`，只放行 4 个 MCP server 的写死只读工具，并强制关闭本机的其他 MCP server，所以 Figma 等外部读取（Figma 走 apps 通道）和本机其他工具对 Consumer 一律不可用，任务以 `operation_unavailable` 失败（如 15886）。现在 Consumer 沿用本机 CLI 配置：保留 `disabled_servers`、`multi_agent`、`computer_use`、`browser_use*` 关闭，其余 server 全部可用并自动批准。Audit 命令不变。

## 2026-10-23 — Attention 失败项修复

- **邮件动作队列卡死已修复**：自 10-22 23:59 UTC 起没有邮件动作执行完，队列积压 615 条。领取动作时拿「视图里显示的 started_at」比对，而 10-22 11:33 UTC 之前写入的待处理动作库里存的是空字符串，每次领取都报 `EmailActionAttemptConflict`；最老的一条总是先被领取，于是后面全被堵住。现在改为按事务内读到的库里实际值比对，状态和尝试次数的检查不变，不改写任何已存数据。
- **重启后的卡顿与写锁长时间占用**：邮件直接动作领取对每个候选分类各查一次同组动作，每次都扫描全部直接动作；约 600 个 pending 动作时一次评估约 17 秒（负载下 30–60 秒），而且 `BEGIN IMMEDIATE` 内的重核又来一遍，期间所有进程的写入都在等锁（日志里的 `database is locked`、`slow set_service_state`）。改为按 500 个分类一批一次读出，评估约 0.3 秒，选出的动作与原实现逐行一致。
- **发送前失败的微信投递可在 History 重试**：自动重试用尽的发送前失败一直停在 `failed`，只有手动 CLI 才能改成 `skipped`，而「重试发送」只在 `skipped` 出现，导致最需要重发的失败投递没有入口（#140）。现在 `failed` 的发送前失败同样显示「重试发送」并可重新入队；Audit 拒绝的投递不受影响。
- **WeChat 发送前失败的 Attention 文案写出真实原因**：投递 #140 实际失败于 `wechat_ui_not_ready`（微信界面没就绪），Attention 却一律写成「目标无法打开」。现在文案带上实际错误码，仍说明没有发出任何消息。
- **DWS 网关 5xx 视为可重试**：10-21 一次群消息读取收到 `HTTP 500`（`error.code=1`、`error.reason=http_500`），因为只看通用 code `1`，既不重试也被记成 Attention 错误。现在 `http_5xx` 作为错误码，消息读取命令按共享上限重试，发送命令仍不重试。
- **听记登录选第一个组织**：登录后的“选择你管理的组织”页不再按公司名查找，改为点击列表第一项（Derek 2026-10-23）。10-22、10-23 的申请听记权限任务因页面上找不到写死的名称而超时失败；已用真实选择页验证点击第一项能进入听记后台。

## 2026-10-22 — OA 审批错误修复与近 3 天审批复核

起因：Yuhang Cao 的“软件算法售卖报价（第二曲线）”审批连续失败 3 次（#15870、#15880、#15887），同事反映 AI 审批要求不合理。复核近 3 天 28 次运行：实际执行 22 个动作，其中 20 次退回、1 次同意、1 次评论。

- **权限等待用完后，新触发不再判失败**（`bb9d0119`）：权限预算属于业务对象，新触发没有本代 Consumer run，原先被判 `permission_retry_state_invalid` / `failed`，每次扫描多一条失败。现在挂靠该对象最近一次已完成的 Consumer run，记为 `permission_blocked` / `blocked`。
- **退回前先实读附件**（#233）：权限等待用完后，Consumer 提退回前必须对被阻塞文件实读一次；能读就按正常审批处理，仍读不了才提退回。起因是这个 PDF 实际可读，却被按“附件读不了”退回给了申请人。
- **失败的 OA 记录在退回后只读收口**（#235）：失败的 OA Attempt，只要钉钉读回显示该节点已被本人的退回取消、且本人名下没有待办，就带证据跳过，不写钉钉。#15870、#15880 因此从 Failed 与 Attention 消失。
- **审批规则**（#231）：同一审批最多退回两次，满两次后按证据判断或转 Derek 一次，取代“第 4 次拒绝”；请假 3 天以内不再要求非本人交接人，请假日期已过不再退回。依据：一天调休被连续退回 3 次，其中第二次退回时请假日已过；组织调整申请被退回 7 次，每次原部门上级都重新同意。
- **部署后跟随最新 main**（#237）：排空等待静默后再取一次远端，安装当时最新的 fast-forward `origin/main`，使排队的部署发现生产已最新而不再排空。排空本身仍不让新任务被领取，这是让在途的活做完的前提。

- **审批本身就是判断**（#257）：`dingtalk-oa-approval` 新增比例原则：审批链上的同意和相关方在流程里的陈述就是证据，只能向申请人要判断所需的事实，不能要“已被批准/已被确认”的证据；小额低风险事项一次最多问一个会改变结论的点；附件读不了先开预览授权再重读，不先让申请人开权限。`stardust-oa-people-review`：审批人再次点同意就是他的回答，不再退回同一个人，也不再要新上级的单独确认记录。只读重放（18 次，内联事实、无工具）里只有组织调整案例能区分新旧版本（旧 0/4 通过，新 2/2），请假案例连旧版本也没重现退回，所以请假部分的效果没有被证明。

读回：OA 失败记录 0 条，Attention 无该审批；生产版本 `25eea1dc`，服务健康。

未解决：钉钉里那次错误退回无法由服务撤销，该审批仍停在申请人节点，由 Derek 在钉钉处理。教训：重新处理一个已用尽权限预算的审批前，先核对耗尽路径会不会直接提退回；部署排空期间任务不会被领取，多个部署连续排空会叠加数十分钟。

## 2026-10-22 — Action Entity test-artifact cleanup follow-up

- Recorded Derek's explicit authorization for seven completed test roots totaling 22,921,090,840 logical bytes. The platform still rejected the exact deletion command before execution; all seven directories remain, so cleanup and reclaimed space are not claimed.
- Updated [production acceptance](docs/action-entity-production-acceptance.md) with exact cleanup targets, the execution-policy blocker and preservation readback. The current daily backup completion marker and SHA-256 were verified; production data and native trajectories were retained. Runtime behavior is unchanged.

## 2026-10-22 — Action Entity Phase 1 production release

- Deployed the first external-Action unit at runtime code `87a34d299d5749af1af454bfdd01c48a936799a4`, Store `2026-10-21.1` / Email53, with 14 ordinary tables. Production readback confirmed 15,472 common Actions, 18,621 receipts, 506 observers, and zero rows for each of seven retired populated source kinds.
- Health, status, queues, Attention, History and sent-detail readback succeeded. The original sole FK finding remains; failed count stayed 36 and Attention stayed 19. The verified backup and bounded same-cohort capacity evidence are recorded in [production acceptance](docs/action-entity-production-acceptance.md).
- Phase 1 is complete; other Action kinds, unsubscribe continuation, Task/Run, Email ownership and remaining business unification work remain separate and incomplete.

## 2026-10-22 — OA 附件预览授权工具

- 评论附件的高级版下载在租户权益过期时返回 `benefit.status.invalid`，表单附件下载返回 `noPermission` 或 `success=false`，分身因此把可读的 PDF 报成没有权限（审批 202601071711000531430）。
- Consumer/Audit 新增 `authorize_dingtalk_oa_attachment_preview(process_instance_id, file_id)`：只为指定审批的指定附件开通预览授权并返回 `space_id`，再由 `read_dingtalk_drive_file` 读取正文。这是两角色唯一改变钉钉访问的工具，由 Derek 于 2026-10-22 选定。
- `dingtalk-oa-approval` Skill 与发布清单摘要、`docs/runtime-mechanism.md` 同步更新；增加回归测试。

## 2026-10-20 — 权限申请阶段停止语义修复

- 保留 Consumer 对 `request_access` 明确给出的 `continue_after_execution=false`，不再由 wire adapter 强行改为 true。
- 经 Audit 批准且执行回执验证成功后，编排器独立启动原有的有界权限等待；重启恢复路径一致处理，并保持后续候选阶段关系正确。
- 保留最多 10 次后续读取、从原始申请起最长 72 小时的退避预算；不把申请送达当成权限恢复。
- 增加回归测试；部署与线上读回结果记录在 [验证记录](docs/consumer-purpose-actions-validation.md)。

## 2026-10-20 — 人工决策说明改为白话短句

- Attempt 人工决策卡片改用“这次要你决定什么”；Consumer/Audit 要求原因用一句中文说明要决定什么及原因，不超过100字。
- Consumer 新输出契约和 JSON Schema 强制限制 `needs_human_reason` 为100字以内；历史结果读取保持兼容，详细依据继续显示在独立证据区。
- 保留是否需要规则反馈及现有选项不变；增加超长理由和页面标题回归测试。

## 2026-10-20 — OKR 原生综合验收与恢复修复

- 正式发布发现已部署财务 Skill/规则卡的旧摘要清单过期；记录当前安装与 managed 摘要，只刷新两项精确旧摘要，并增加冻结前置值回归，严格发布代码保持不变。

- 新增四场景原生 Consumer/Audit 工作流验收，固定事实和预期，保留失败轨迹；严格核对本次来源、复用分析、公式、真实父子页、完整读回与精确消息提案。
- OKR Skill 保留未评分成员的已知职级与逐人来源缺口，分开业务完成档位和领导力/文化行为档位，修正正式维度及80/90包含边界；prepare 明确标记可复用分析，恢复更新现有附录。
- 记录日报、管理周报、OKR 旧版实际发布及读回；新版自然执行单独等待，不重放已发布报告。
- 产物读取明确0起字符偏移，并为整页/分页统一返回范围元数据；按人准备的 schema 提供稳定身份标签，防止同名负责人在合并后丢失归属。
- 原七案例验收和历史失败均保留；详见 docs/scheduled-okr-agent-acceptance.md。

## 2026-10-19 — 定时任务 Agent 验收协议修复

- 统一离线评测 Consumer、Audit 和修订的字段及结果标签，区分最终内容与排除说明的来源追踪。
- 原七案例和评分函数冻结；原失败结果完整保留，schema 约束只接受原标签及输入身份，不提供标准答案。
- 增加回归测试及实际正文/生产动作解析探针，分别记录首轮、审核修订、代码解析与真实外部执行的证据边界。
- 本次只修改评测与文档，生产服务与业务 Skill 无变更。

## 2026-10-19 — 定时任务业务逻辑迁入 Skill

- 14 项默认任务改为声明配置；保留 ID、周期、启停、自定义 prompt 与历史快照。
- 增加通用触发历史、活动事实、Skill 脚本与显式文档接口，支持分页产物和完整文档读回。
- 日报/周报窗口、目标解析、渲染及 OKR 精确公式进入 Skill；业务要求由 Skill/Audit 判断，系统不再强制 publishable。
- OKR 报告使用普通 Agent 生命周期，实时读取按成员完成；部署记录并回滚报告配置迁移及新增 Skill 文件。

## 2026-10-19 — Consumer purpose actions and bounded permission retries

- Use ordinary Consumer `action/reason/target/payload/evidence_refs` output, with
  purpose-specific strict parameters; OA `return` maps to the real `revert_task` action.
- Bind permission waits to a verified request receipt and persist at most ten
  subsequent attempts within 72 hours of the original dispatch. Sessions, revisions
  and restarts cannot reset the budget; waits use exponential backoff.
- Preserve technical read failures as technical failures, and do not infer applicant
  fault or automatically return/reject an OA when retries run out.
- Protocol examples and exact counting/recovery boundaries:
  [Consumer purpose output](docs/consumer-purpose-output.md). Production publication
  and test evidence: [validation record](docs/consumer-purpose-actions-validation.md).

## Fresh message identifier types

- Reject nonstring or blank DingTalk message identifiers when parsing new Consumer
  output, including executable human-choice plans. Preserve exact string values
  and historical Pydantic result reads; update the output schema accordingly.

## Bounded attachment evidence

- Bound downloaded and decompressed attachment material and serialized MCP
  responses. Read download files through one no-follow descriptor, report PDF
  and presentation truncation, and include a byte digest for every format while
  retaining the existing scanned-PDF OCR path.

## Source-verified email recovery

- Add exact, read-only-first recovery of terminal move/trash failures without
  moving mail in the recovery command, resetting attempt counts or rewriting
  historical results. Preserve durable failed-state invariants.

## Audit current-candidate field evidence

- Ground Audit field-error observations in the current candidate JSON, rather
  than stale revision feedback; retain real contract validation and receipts.

## 2026-09-30

- Fixed meeting group discovery's DingTalk conversation shim so provider message
  reads receive the complete conversation contract, including the optional last
  message timestamp. This prevents a runtime attribute error from cascading
  into SQLite error handling and worker restarts.

## Unreleased

- Meeting Todo scanning no longer drops an entire meeting solely because its
  transcript endpoint is unavailable. It still reads the independent meeting
  summary, queues the observed Todos with an explicit transcript-unavailable
  marker, and tells Task Agent not to infer owners or commitments from missing
  evidence. Summary read failures remain retryable and visible as scanner
  errors.

- Store Consumer task artifacts in a private task/generation-specific `/tmp`
  workspace rather than the durable memory workspace. Keep artifacts available
  through task recovery and Audit readback, lazily migrate legacy task folders
  on access, remove all generations on terminal completion, and include the
  durable-memory/temporary-work rule in both role prompts.

- Reject null or malformed DingTalk message-list responses with a typed provider
  contract error instead of an `AttributeError` or an empty-message result; do
  not repeat unread reads through the recent-message fallback for JSON `null`,
  and retry null responses only within the existing read retry budget.

- Validate every complete historical feedback callback pair in captured source
  text that may combine multiple messages, preserving origin, path, query,
  rating, token and attempt checks. Strict outgoing-body validation is unchanged.

- Include deterministic JSON Pointer paths, exact scalar literals and JSON
  types derived from the current adopted candidate in Audit's task input, so
  field-type feedback can be checked against the candidate under review.

- Avoid SQLite writer-lock waits during idle meeting delivery batch polls.
  Probe the existing ready/unlocked/due predicate read-only, retaining the
  original transactional recheck and claim-token mutation. Cover empty,
  settled, future and already-claimed queues under an unrelated live writer,
  plus a competing claimant between the probe and transaction.

- Align real Chrome unsubscribe fixtures with current contracts: keep private
  entry URLs only in the permitted receipt field, validate redacted persisted
  records, bind incremental proposals to action identity, and distinguish
  permitted page-load GETs from unapproved form submissions. Browser network
  policy is unchanged.

- Add exact-identity, preview-first cancellation for failed email unsubscribe
  tasks when the principal explicitly chooses to retain the subscription.
  Preserve failure history without a provider receipt; fence cancelled actions
  in direct execution, locked browser preflight and durable write claims.

- Keep stable email classification existence checks independent of ActionPlan
  hydration so corrupt committed plans remain durable conflicts. Update legacy
  migration and provider-index fixtures without relaxing immutable-plan checks.

- Fill a unique empty native email field from the original message recipient
  before direct unsubscribe form submission, never from the account login.
  Missing, invalid or ambiguous recipients cannot substitute the primary mailbox.
  Rebind the complete control semantics, preserve existing values and hidden
  fields, and retain the separate connected-account email-OTP path.

- Bind native DingTalk attachments to verified stable message/resource identities
  and content digests instead of persisting expiring download capabilities in
  reviewed candidates. Preserve source-change, credential and action guards.

- 2026-10-10: Stop double-counting candidate packaging against a captured
  source's JSON-decoding depth during sensitive/local-runtime validation.
  Check authored data, source metadata and source values separately with the
  existing predicates and limits; retain callback checks and full codec size
  limits, without redacting or dropping source evidence.

- 2026-10-10: Observe submitted runtime prompts through real append callbacks
  in test RAM, not terminal archives. Worker fixtures read exact synthetic
  native tool windows while persisted audit events remain empty. Quality
  fixtures explicitly distinguish unavailable native coverage from violations;
  SQLite timing stubs retain the connection's write-count contract.

- 2026-10-10: Check adopted candidate/review data in orchestration, scheduled
  and no-action fixtures without restoring raw SQL results. Technical Consumer
  failures retain failed runs; unbound historical questions remain non-actionable
  with no selection or execution records after reopening.

- 2026-10-10: Align audit-page fixtures with candidate-bound approvals and
  native-only process visibility. Keep legacy-body non-exposure, unavailable
  result, malformed candidate, tool formatting and native range assertions.

- 2026-10-10: Give Task semantic-repair fixtures native records with exact
  original and correction ranges. Reopening reuses the matching result without
  another provider invocation; an invalid reference remains a failed readback.

- 2026-10-10: Repair the Task Attention inspector to read validated native
  decisions instead of retired SQLite result bodies. Explicitly close read-only
  query connections before native IO; unavailable evidence remains unavailable
  while original projection receipts and Project context stay inspectable.

- 2026-10-10: Bind routed-result recovery fixtures to exact isolated native
  session ranges. Keep codec mismatch, UTF-8 size limits and effectful
  no-replay assertions; oversized-result faults now target the native source
  instead of the retired SQLite result envelope.

- 2026-10-10: Update Project replay readback fixtures to isolated native Task
  records and schema-valid assessments with their actual source input. Preserve
  missing evidence, missing projection receipt and incomplete storage failures;
  the legacy storage comparison remains read-only.

- 2026-10-10: Give audited email Web projection fixtures complete validated
  proposals and candidate-bound approvals, sharing the existing synthetic
  review helper without changing its checks. Retain privacy, entry-access,
  receipt, search-count and multi-round lineage rejection assertions.

- 2026-10-10: Give obsolete-rule retirement fixtures explicit isolated native
  sources, including the CLI child process. Preserve original native bytes and
  canonical receipt hashes, require preview to leave schema and data unchanged,
  and inject invalid-question faults into the actual native result.

- 2026-10-10: Give Consumer executor fixtures isolated native records while
  preserving malformed stdout and missing-session failures. Check prompt
  assembly through actual submission callbacks, not an invented terminal
  archive, and bind revision fixtures to valid candidate-specific Audit returns.

- 2026-10-10: Keep unmatched native Codex tool starts in chronological history
  as started attempts, without manufacturing completion or results. Preserve
  matched completion inputs, including legacy MCP end records.

- 2026-10-10: Verify persisted Consumer source bindings against the adopted
  candidate while requiring the retired raw AgentRun SQL body to stay empty.
  Preserve exact historical feedback, complete calendar material and source
  change/digest assertions; this does not establish native trace availability.

- 2026-10-10: Bind audited email-unsubscribe fixtures to contract-valid reviews
  of the actual adopted candidate. Keep technical browser failures as failed
  runs, inject parent-result faults into authoritative candidate records, and
  retain continuation, identity, recovery and receipt-rejection assertions.
  Synthetic unit approvals are not external execution receipts.

- 2026-10-10: Honor an explicit nonretryable error on the newly failed AgentRun
  when the Reply worker records a runtime exception. Neither caller retry nor
  clean-session retry can override that denial; keep existing retry limits,
  wait policies, failure evidence and generation-checked finalization.

- 2026-10-10: Verify terminal AgentRun replay with native evidence outside the
  SQLite writer transaction. Recheck run, task and exact runtime reference
  before accepting replay, derive independent WeChat decisions using the
  runner's envelope and dependency finalization, and hydrate returned runs
  after releasing the writer lock. Missing or changed evidence cannot authorize
  a conflicting terminal rewrite.

- 2026-10-10: Keep valid independent WeChat decisions out of reviewed-candidate
  adoption. Preserve generation and role checks, reject malformed or mixed
  contracts, and do not create an Audit approval or restore SQL result bodies.

- 2026-10-10: Capture isolated native Task decisions in evaluation unit fixtures
  instead of restoring removed SQL bodies. Keep semantic rejection, rollback,
  projection and adoption assertions; synthetic records are not business eval
  or external execution receipts.

- 2026-10-10: Read Task evaluation decisions from exact native references rather
  than removed SQL bodies. Share runtime candidate selection while retaining
  original fields, and fail explicitly when no native decision is available.

- 2026-10-10: Give deterministic calendar and Workbench end-to-end fixtures
  isolated native records and lifecycle references. Retain message, tool,
  streaming, stop and read-only historical-confirmation assertions.

- 2026-10-10: Read runtime-worker business assertions from adopted candidates
  and reviews, and give the scripted protocol executor isolated native session
  records so terminal tool-evidence assertions exercise the native reader.

- 2026-10-10: Bind scripted runtime-worker Audit fixtures to the adopted
  candidate digest instead of a fabricated digest, retaining the production
  candidate/review consistency check and the original execution assertions.

- 2026-10-10: Attribute credential-bearing captured source rejection to service
  source validation, rather than provider execution failure. Keep the security
  rejection and source evidence; do not retry another provider for this failure.

- 2026-10-10: Remove unused Audit test result assignments that blocked lint
  before the shared full suite; preserve runner calls and existing assertions.

- 2026-10-10: Avoid hydrating historical email payloads in terminal unsubscribe
  probes; load full classifications only for missing-receipt terminal tasks and
  retain current-plan guards and failed-task exclusion.

- 2026-10-10: Verify worker attempt snapshots execute one projection query
  without requiring the superseded window-ranking SQL implementation.

- 2026-10-10: Narrow quality-gate Reply/OA window projections to required fields,
  avoiding repeated sorting of business payloads while retaining receipt,
  current-trigger and reviewed human-decision checks.

- 2026-10-10: Align training payload reads, pins and idle cleanup with the
  existing per-type label baseline. Alternating folder/selected publication
  retains each latest baseline while removing superseded same-type data.

- 2026-10-10: Reuse complete account scan-folder validation in lightweight
  initialization and propagate previous snapshot corruption during publication.
  Add invalid folder and publication rollback regressions; corrupted label
  history cannot advance watermarks.

- 2026-10-10: Validate Email account configuration on lightweight runtime
  initialization so corrupt account JSON cannot escape the email-unavailable
  boundary, without restoring full historical validation scans.

- 2026-10-10: Verify external Email training payloads against frozen persisted
  snapshot metadata on readback, rejecting parent timestamp/version tampering
  while preserving per-snapshot reads and normal round trips.

- 2026-10-10: Resolve earlier same-component Cron incidents after a successful
  scheduler or dispatcher tick. Later incidents remain unresolved, and empty
  recovery checks do not acquire a SQLite writer transaction.

- 2026-10-10: Initialize resumed runtime transcript ranges at their start
  offset, so failure persistence retains the original runtime error rather
  than raising a secondary invalid-range error. Completion range validation
  remains unchanged.

- 2026-10-09: Avoid SQLite writer admission for empty, settled, delayed and
  live-leased Email classification polls. Due work and expired leases still
  recover and claim exclusively under BEGIN IMMEDIATE; a concurrent claim is
  rechecked rather than trusted from the preliminary read.

- 2026-10-09: Preserve terminal failures before an Agent run starts. The Reply
  worker records the original failure without inventing a run or retrying a
  non-retryable result; missing nonzero final run IDs remain integrity errors.

- 2026-10-08: Probe direct Email action eligibility without a SQLite writer
  lock. Empty, settled, account-excluded and retry-blocked polls remain reads;
  actual claims recompute all plan and dependency checks under BEGIN IMMEDIATE.
  Held-writer and intervening-claim regressions preserve exclusive delivery.

- 2026-10-08: Index the existing integer-cast scheduled Reply execution link
  so current failed Reply recovery does not scan unrelated scheduled history.
  The partial expression index preserves existing conversion and recovery
  semantics; VM-budget and legacy-link regressions cover the remaining scan.

- 2026-10-08: Locate scheduled incident source runs by indexed event ID or
  canonical primary key, preserving exact identity and later same-task terminal
  recovery checks. Select failed Email action rows before classification payload
  joins. Both repair measured Attention read amplification without queue caches
  or business-state changes, with query-plan and instruction-budget regressions.

- 2026-10-08: Add the manifest-required partial unresolved-errors index through
  the normal schema migration. Attention keeps all current recovery predicates
  and historical incidents while avoiding resolved-error payload scans. Query
  plan and SQLite VM-budget regressions cover large settled history.

- 2026-10-08: Reply queue polling no longer acquires a SQLite write lock when
  the requested channel has no due work. A read-only preview is followed by the
  original transactional recheck and claim, preserving concurrent ownership,
  due-time semantics and future arrivals without caching queue state.
- 2026-10-08: Split slow SQLite context timing into body, commit/rollback and
  close phases for both stores, without logging SQL parameters or changing
  transaction/error behavior. Aggregate elapsed time is not lock-hold evidence.

- 2026-10-08: Meeting history denials remain typed candidate evidence rather
  than aborting all audience discovery. Preserve actual full roster IDs/counts;
  denied discussion remains unknown and does not authorize another recipient.
  The independent meeting planner now reuses the shared message-audience
  contract. Stable non-principal source recipients, same-audience merging and
  no automatic group-to-organizer switching are checked before delivery.
  Formal analysis reruns reject partial/prepared effects and active ownership
  transactionally, preserving original meeting identity and historical runs.
  This does not migrate the meeting engine or bypass provider risk refusals.
  Legacy partial split deliveries keep their immutable primary body and
  sensitive action identity; recipient equality alone never proves completion.
  Both persisted bodies are verified before any effect, including rejecting
  an old HR-merged primary that discloses another recipient's sensitive text.
  Meeting preparation atomically binds each canonical recipient using existing
  service state, and dispatch verifies it again before reusing any receipt.
  Legacy preparations without recipient proof remain blocked, never backfilled
  from a new decision; this introduces no schema migration or history replay.
  Full roster evidence is scope-validated and deduplicated before counting.
  The meeting Skill and current documentation no longer suggest self fallback.

- 2026-10-07: Runtime history quality checks resolve the forbidden path
  configuration once per scan rather than once per field. Every row and
  credential/path check remains covered; each new scan rereads configuration.
  Regressions bound configuration resolution and preserve empty-prefix,
  fixed runtime-path and changed-configuration detection. No result cache,
  schema migration or relaxed security policy.

- 2026-10-07: Workbench idle claim polls no longer acquire a SQLite writer
  lock when no queued or expired running turn exists. A closed read preflight
  avoids contention with unrelated writers, while real work retains the
  original transactional expiry recovery, eligibility checks and CAS claim.
  Regressions cover a competing writer, live leases, concurrent enqueue and
  expired recovery; no queue cache or lease/retry policy changes.

- 2026-10-07: Anchor Attention's scheduled recovery checks to the exact stale
  run before searching later successful replies. Nested EXISTS prevents
  unrelated dispatched successes from repeatedly scanning scheduled history.
  VM-budget regressions cover both failed tasks and errors; same-schedule,
  later-run, dispatched and done/skipped requirements remain unchanged. No
  cache, schema migration, failure suppression or recovery policy change.

- 2026-10-07: Skill prompt regressions now verify the complete current
  Consumer and Audit instruction bodies on their respective roles, rather
  than relying on the obsolete combined paragraph from the common template.
  Existing Skill policy assertions remain; runtime code and rules are unchanged.

- 2026-10-07: Synchronize the Git-tracked common Developer prompt with the
  already approved Chinese default and pin byte-for-byte equality in release
  regression tests. Retain template tracking, publication receipts and the
  existing deployment dirty-tree check; no prompt or audit policy changes.

- 2026-10-07: Invalid current Work Item Project citations now enter the existing
  bounded Task Agent correction loop before atomic apply. The same source and
  contiguous-quote checks still run during apply, including nested context and
  assessment evidence; exhausted corrections remain failed without partial
  domain writes. Historical citation checks and the retry budget are unchanged.

- 2026-10-06: Rejected sensitive Audit output is recorded as an invalid result,
  not a CLI execution outage. The existing result-correction and bounded retry
  path now receives this failure; the sensitive-value rejection is unchanged.

- 2026-10-06: Daily report history facts retain each attempt's conversation
  and trigger IDs, creation time and Agent run ID. Identically titled reports
  from different scheduled runs no longer lose their original source identity
  in the fact payload. Windows, statuses, counts and Audit rules are unchanged.

- 2026-10-06: DingTalk's current message ledger can return null text for a
  message with no rendered body. Its text projection now stays empty while
  retaining the original message identity and raw payload, so one textless
  message no longer prevents reading an entire meeting candidate group.
  Nontext values remain invalid; recipient and delivery rules are unchanged.

- 2026-10-06: Daily report document receipts now include the exact folder
  metadata already resolved from the provider. This preserves the folder URL
  needed by the notification without synthesizing links, adding writes, or
  changing Audit, delivery, or weekly-report receipts.

- 2026-10-06: Queue failure diagnostics and the other Attention sources also
  select failed row IDs before loading payloads. Latest nonblank errors,
  case-insensitive matching, ordering, limits and fresh recovery visibility
  retain their existing semantics without new indexes or migrations.

- 2026-10-06: Attention selects failed Reply task IDs through the existing
  covering status index before reading message payloads. Case-insensitive
  status matching, recovery/current-object exclusions and fresh read-only
  snapshots are unchanged; no schema migration or business-state cache.

- 2026-10-06: Captured participant feedback links are checked by their exact
  configured URL and pair data rather than the principal's outgoing signature
  and labels. Markdown/JSON source parsing leaves canonical snapshots intact;
  foreign hosts, malformed tokens, mismatched pairs, extra URLs/parameters and
  other credentials remain rejected. Outbound rendering stays strict.

- 2026-10-06: Captured provider sources no longer inherit Agent-authored
  short-field limits. Full calendar cards remain unchanged in source bindings
  and candidate digests; credential, callback, nesting and total codec limits
  remain enforced, as do authored reference bounds.

- 2026-10-05: Consumer result inspection now distinguishes captured historical
  feedback rendering and serialized provider containers from current outgoing
  text. Original source snapshots remain bound to the candidate and reread;
  the existing strict callback and credential checks remain active. Invalid
  captured callbacks are recorded as nonretryable service result failures
  instead of repeatable CLI process failures.

- 2026-10-05: Obsolete task-class questions now have an explicit single-attempt
  retirement command with read-only preview and retained provenance. Original
  results and statuses remain historical; retired questions consistently show
  skipped in detail, History and queues and cannot be rerun. Current malformed
  questions still fail the unchanged quality gate.

- 2026-10-05: Interrupted meeting delivery releases its own unfinished batch
  claims without changing persisted send receipts. A durable UUID claim token
  prevents same-second successor claims from being released by an old owner.
  Delivery and cleanup failures are both retained in the recorded exception;
  confirmed sends resume only their unfinished calendar stage.
  Ownership is persisted in a separate claim table, preserving the strict job
  row shape required by the previous release during code rollback.

- 2026-10-05: A runtime `provider_risk_rejected` refusal can no longer be
  replayed from a failed Attempt's manual rerun button or POST endpoint. The
  detail page explains that the original candidate is blocked; normal failed
  attempts keep their existing rerun behavior.

- 2026-10-04: An absent organization chooser is accepted only after redirecting
  to the configured OKR application's origin and path, not any non-login URL.
  Regression coverage includes blank and unrelated pages, real JWT parsing and
  expiry boundaries, and valid headers arriving during the refresh wait loop.

- 2026-10-04: The OKR service wrapper reuses the shared source's validated
  request-header collector. An early expired or incomplete request no longer
  prevents a later valid SSO token from being captured. Expired credentials
  are still rejected before the live API read, without printing tokens.

- 2026-10-04: OKR local SSO selects an already-visible target organization
  without requiring a nonexistent native confirmation dialog. An organization
  selection failure on the login page remains a failure; only a completed
  redirect may omit that selection. The same account, organization and
  headless source boundaries remain unchanged.

- 2026-10-04: WeChat Reader Skill operations require and forward an explicit
  service database path. Status and bounded reads can no longer silently inspect
  a checkout-local database. Missing database arguments fail before IPC starts;
  Sender behavior, delivery authorization and historical outcomes are unchanged.

- 2026-10-04: Attempt processing steps distinguish the Agent run's business
  status from its runtime call status. A returned model call no longer displays
  a failed Audit run as a completed business step. Both original statuses are
  preserved; Audit decisions and recovery eligibility remain unchanged.
  Session-unavailable tests also provide the real AgentRun status contract and
  verify that unavailable transcripts do not alter either execution status.

- 2026-10-04: History detail initializes EmailStore only for an existing email
  Attempt. Non-email and missing records no longer trigger full email-history
  validation. Email context and unsubscribe receipts remain fresh per request,
  and persistence validation failures still propagate.

- 2026-10-04: Status reuses the worker payload's fresh read-only SQLite
  snapshot for queue totals, Attention and human decisions. It no longer
  scans each section twice or mixes snapshots within one response; subsequent
  requests still read current state, and existing failure/recovery rules stay
  unchanged.

- 2026-10-02: Meeting group discovery requests the supported 100-item DWS
  search pages so large participant queries finish within the pagination budget.
  Incomplete provider results still block recipient selection.

- 2026-09-24: The weekly CEO report now produces output. Runs 384443/384444
  stopped because the Skill wanted the target document's link as an input the
  trigger never had, blocked on any missing business-line report, and forbade
  publishing. A service read command, `weekly-report-materials`, resolves the
  upcoming Monday's 管理层周会 document and the previous one by title and lists
  the week's meetings from the meeting queue; the report writes only 二、CEO本周判断,
  三、公司级重点指标 and new rows of the 一、重点问题及待办跟踪 table, leaving the
  business-line sections its owners fill in untouched; a missing business-line
  report is a coverage note, not a block. It runs Saturday 12:00
  America/Los_Angeles (Sunday 03:00 Beijing), authorized to publish (Derek).

- 2026-09-24: Long-term memory is now named by the Consumer and written by the
  service. The Consumer result requires `durable_memories` (title, content,
  source time, source refs, optional subject; may be empty). Finishing a task
  queues it in `task_memory_write_events` in the same transaction, one row per
  task execution, and a Dispatcher adapter (`task_memory_write`) claims the row
  at once and writes each item through the service's memory-connector client with
  service-filled thread, source and provenance metadata, retrying with backoff
  and surfacing exhausted rows in Attention. Nothing reviews them (Derek).
  Service `codex exec` turns now run with `--disable hooks`: the memory-connector
  Stop hook made the model emit a second schema-valid result that replaced the
  real one (daily-report runs 83977, 83997). The never-used per-task queue shape
  and its sweep are replaced. Writing is automatic system behaviour, not a
  scheduled task (Derek); the brief scheduled-task form in 1498683b never
  shipped.

- 2026-09-24: A scheduled Agent task's runtime route is now its first choice,
  not its only one. It starts there and, on failure, takes the same unified
  fallback as every other Agent turn: capacity retries on that route, then a
  route pause and the next configured route. A trigger or execution is skipped
  only when no route in that order can take it. Before, a paused route skipped
  the run outright (daily report run 83750, Codex at capacity).

- 2026-09-24: The daily report now covers everything since the last report
  that went out, not one calendar day: `daily-report-facts --scheduled-run
  <id>` ends the window at this trigger and starts it where the latest earlier
  successful report ended, so missed days fold into the next report and a
  same-day rerun keeps the original start. A task that never succeeded looks
  back 24 hours.

- 2026-09-24: New paused Agent task “发送 CEO 每日总结” (21:00 Asia/Shanghai,
  Skill `ceo-daily-report`). Its required input comes from the new read-only
  command `app.cli daily-report-facts --date <Beijing date>`: the day's sent
  meeting follow-ups, business Tasks that changed that day with their events,
  active business attention items, handled items, and what waits on Derek.
  The Agent adds that day's group messages, writes a seven-section report,
  publishes it as that day's DingTalk document and sends Derek the link by bot.
  A source it cannot read goes into the report's coverage section instead of
  becoming a question for Derek.

- 2026-09-24: Tasks now use a semantic Task-first model instead of treating
  every work item as a Project. The Tasks console opens on business “需关注”
  and separates attention, all Tasks, official Projects, provisional Project
  candidates, and explicitly labeled legacy Project history. New Task Agent
  decisions no longer write `work_projects` or `work_todos`; Task-keyed TODO
  mirroring requires an accepted commitment and a source-backed parseable
  committed deadline. Legacy import is manifest-driven: only proven formal
  Tasks and exact registered Projects become semantic records; ambiguous and
  candidate-only rows remain in legacy history instead of becoming candidate
  Tasks or Attention. Imported Tasks retain unknown business relevance unless
  there is explicit evidence, so they do not enter default Attention merely
  because they existed in the old store. The old records remain traceable
  rather than being mechanically copied one-for-one. Import remains gated:
  production data has not been applied. Runtime deployment and live readback
  are still pending.

- 2026-09-22: Attention now counts only error rows. Valid `needs_human` rule
  decisions remain visible in the separate human-decision list and no longer
  inflate the Attention API or status summary.

- 2026-09-22: The console status response now accepts the evidence label and
  detail on a human rule-decision row. A valid decision no longer makes the
  entire status endpoint return HTTP 500.

- 2026-09-22: Current reply-task recovery and Attention now require an
  attempt's Agent run to belong to the task's current execution generation.
  An older OA scan revision can no longer fail a newer task generation or
  appear as an additional current error beside that task. History's current
  status view and its operation-log API apply the same generation rule.

- 2026-09-22: `needs_human` now requires a clear reason and evidence chain from
  the current Agent run. OA authorizations must name one bounded action and
  match the current process and task; technical failures cannot create an
  authorization card. Attempt details render the evidence behind a valid card,
  while invalid stale projections appear as failed work.

- 2026-09-22: Audit's service-owned DingTalk action executor now supports a
  Consumer's native reply operation instead of rejecting it after review. The
  executor requires the proposal's conversation and message IDs to match the
  persisted trigger, sends the persisted prepared body through the native reply
  adapter, and reuses the durable delivery receipt on retry.

- 2026-09-22: Consumer and Audit turns now identify themselves as background
  service executions whose current work profile is already injected. Interactive
  `memory_connector.user_get` bootstrap rules no longer become an unrelated hard
  dependency for every DingTalk reply, while task-specific Memory reads remain
  available when durable memory evidence is actually required.

- 2026-09-22: Audit no longer turns service-owned DingTalk feedback callbacks
  into an impossible Consumer revision loop, and provider confirmation flags
  named either `confirmation_required` or `authorization_required` are treated
  as execution-contract corrections for already reviewed typed actions rather
  than business authorization. Consumer result retries still preserve a useful
  conversation session, but two identical, continuable result-validation
  failures in the same session now open a fresh session so a stale conclusion
  cannot consume every retry.

- 2026-09-22: Audit's service-owned DingTalk sender now accepts the Consumer's
  established `reply` and `send_group_message` operation names. The proposal
  contract already allowed those names, but outbound preparation only recognized
  older aliases, so Audit exhausted retries with
  `dingtalk_message_action_unsupported` before any provider call. Both aliases
  now use the same prepared body, durable delivery key and target validation as
  the existing message operations.

- 2026-09-22: Consumer 不再把 Skill、提示词或 wire-contract 版本变化当作
  Codex 会话身份变化。新 generation/revision 在同一路由的 session 仍可访问时继续该对话，
  并在本次 turn 更新契约回执；只有 provider 明确证明 session 不存在、不可访问或认证失效才
  建立新会话。这避免新 Skill 丢失同一业务对象上一轮已经核验的事实后，重新制造
  `needs_human`。

- 2026-09-21: Audit now sends reviewed DingTalk chat actions through a
  service-owned tool that loads the exact persisted proposal, prepared body,
  recipient and idempotency key. Audit can no longer be instructed to issue a
  shell send that the result validator must reject. Failed historical runs can
  also reconcile a provider send and exact readback recorded in the same run.

- 2026-09-21: Current Attempt status now follows the latest Consumer run in
  the task's active execution generation. A completed, typed, one-time external
  authorization decision is restored as `needs_human` with its exact choices;
  generic provider confirmation or retry errors remain `failed`. This prevents
  a concrete OA authorization boundary from appearing in Attention and History
  as a technical failure after restart.

- 2026-09-21: Reply-task recovery now follows the latest attempt even when the
  stale task is `needs_human`, not only when it is `failed`. A selected human
  decision is terminal `done`; a failed attempt with persisted settlement
  evidence is also `done`; and a durable delivery ledger closes either stale
  projection without replaying the provider action. Read-only external
  readback can close an already-settled task while retaining resolved evidence
  instead of creating a new Attention error, and that evidence prevents an old
  failed run from reopening the task during the next service start.

- 2026-09-21: OA recovery now reconciles the principal's exact approval task,
  not only the process-wide status. After a complete pending-task scan, an old
  task is terminal when its `taskId` is no longer pending even if a redirect or
  downstream approver keeps the process `RUNNING`. Incomplete pagination never
  treats absence as proof, so tasks on an unread page remain open.

- 2026-09-21: Attention recovery can now reconcile DingTalk messages that were
  delivered before their Agent run failed validation. The recovery compares the
  authored body independently from service feedback links, understands the
  provider's `--markdown` send form, preserves the exact live readback text,
  and accepts provider-rendered punctuation only when the receipt identifies
  that same message. Duplicate shell sends remain blocked unless one live
  message is uniquely proven. Failed OA attempts whose owning task is also
  failed now remain eligible for read-only terminal reconciliation, and a
  confirmed terminal approval task closes both the attempt and its task even
  when a redirect leaves the wider approval process running.

- 2026-09-21: WeChat deliveries whose send result is unknown can now be retried
  through an explicit recovery command only after target-scoped, read-only
  reconciliation records that no matching outbound message exists. Other
  unknown sends and superseded execution generations remain blocked, avoiding
  both an indefinite reconciliation loop and an unsafe duplicate send. The
  explicit CLI recovery uses the same user-initiated path as the console, so it
  does not enter the automatic sender's idle wait after the operator acts.

- 2026-09-21: 定时任务的重叠保护现在按完整的 Reply Task 终态判断。此前只承认
  `done/failed`，导致已经 `skipped` 或 `needs_human` 的历史执行仍被当作运行中；每周
  OKR 周报因此被一个五天前已经结束的旧任务阻塞。调度器现在也承认这两个明确终态，
  同时继续阻止 `pending/running/processing` 的并发执行。

- 2026-09-19: A delivered meeting conclusion reaches Memory in about three
  seconds instead of ninety. Recording one calls a single connector tool with
  arguments the service already decided, and running that through an Agent turn
  cost 74-95 seconds each and made Memory depend on a model route — when the
  route paused, conclusions stopped being recorded for reasons unrelated to
  Memory. The service now calls the connector directly, authenticated by its own
  OAuth client: the connector issues no API keys, so `authorize-memory-connector`
  registers a public client once and keeps its refresh token. It never borrows
  another tool's credential, which expires on that tool's schedule. Missing
  authorization fails the event immediately, because retrying cannot create a
  credential.

- 2026-09-18: Meeting Memory writes stop being capped by the queue batch size.
  They run inside the ten-minute meeting scan, and the pass took
  `settings.max_batches` items — `CEO_MAX_BATCHES=4` — so at most four
  already-delivered conclusions reached Memory every ten minutes, and a backlog
  a paused route left behind drained at that same rate: thirty writes took over
  an hour. A pass now drains the due writes. The per-write runtime ceiling also
  drops from the generic twenty minutes to five, measured against writes that
  take 74-95 seconds, so a stuck one stops holding its worker for the rest of
  the scan interval.

- 2026-09-19: 会议跟进的桌面通知现在点得开对应的钉钉会话。钉钉接受发送后只回一个
  `openTaskId`，会话和消息 id 要另外问一次，所以存下来的回执两者都没有，通知也就没有
  可点的目标。投递时解析一次并写进回执，通知和后续撤回都不必再问。测试替身此前返回的是
  真实接口不会给的 `openMessageId`，这正是这个缺口一直没被测出来的原因，现已对齐。

- 2026-09-19: 会议跟进不再因为 provider 改动而整天静默丢失，也不再对同一场会议发两次。
  钉钉在 2026-09-18 移除了听记列表的 `endTime` 并新增 `status`，两个写给旧载荷的判断
  各自否决了当天全部十七场会议：一个要求列表与详情报出相同的结束时间（两者描述的是同一段
  录制，从不是一致性信号，现在相差一秒到四十一分钟），另一个要求状态读作 `ended`（钉钉改
  报数字码，已结束的录制上 2 和 4 都出现过）。后者不留记录，所以直到丢失变成全量才被发现。
  两个判断都已删除，发现窗口从两周收到一周。

  解除拦截后暴露出被静默掩盖的问题：此前读不到的听记正在变为可读，每一份都带新的 taskUuid，
  于是几天前已经跟进过的会议又以新会议的身份回来。现在同名且相邻录制间隔不超过两小时算同一
  场会议（按间隔而非自然日，跨零点的会议保持完整），后到的录制并入已有任务并对整场会议重新
  生成总结，标题标注「第二次总结」，发送成功后撤回它替代的旧消息。

- 2026-09-18: `~/.agents/skills` is the single source of truth for Skills, and
  this repository no longer keeps a second copy. Two copies meant an edit could
  land in the one nothing loads, and a publish to the shared Skills library
  could overwrite it — which is exactly what happened to an update written into
  the installed copy. The service imports its managed baseline from there
  (`CEO_SKILLS_ROOT` overrides it for tests), `skills/` is deleted, and
  `scripts/bootstrap-local-components.sh` reports whether the Skills are present
  instead of installing a repository copy that no longer exists: a fresh machine
  gets them from the shared Skills library.

- 2026-09-18: `ceo-weekly-report` becomes a managed Skill, and 准备 CEO 管理周报
  runs it every Saturday at 12:00 Asia/Shanghai. Unlike the minutes upkeep this
  is judgement throughout — which meetings matter, what the evidence supports,
  which deviation needs a decision — so it is an Agent task. It prepares and
  stops: the Skill requires Derek's explicit authorization before the DingTalk
  document is written, so the run ends with a draft and what needs him.

- 2026-09-18: The 听记 archive walk no longer stops at the first
  already-archived minute. That boundary assumed minutes are archived in
  listing order; they are not. A minute whose owner grants access days later is
  archived long after the minutes above it, so it sits below the boundary while
  the boundary only moves further away — it would never be offered again. Now
  every page of every scope is read and deduplicated against the archived set,
  which costs one listing walk a day and cannot skip a minute.

- 2026-09-18: Asking for 听记 access is its own scheduled task, 申请读不到的钉钉
  AI 听记, running `request-minutes-access` at 19:30, half an hour before the
  archive. The two steps need different things — asking needs a signed-in
  console session and the organisation's 听记 admin role, archiving needs
  neither — so as one command a console this account cannot open would have to
  be told apart from an archive failure inside it. As two tasks each one's
  state says which is unhappy, and an account without the role turns the asking
  task off. A console that serves no listing is now its own failure,
  `MinutesConsoleUnavailable`, distinct from an expired session, because
  signing in again would not change it.

- 2026-09-18: A new `request-minutes-access` service command asks each minute's
  owner for the access the read API refuses. The read API lists only minutes
  this account already has, so a minute nobody shared stays invisible and can
  never be archived; the 听记 admin console is the only place it appears, and
  the minute's own page the only place a request can be sent. The pass reads
  the console, asks the provider which of its minutes are refused, submits one
  request per minute, and counts it only when the page reads the request back —
  `dws minutes +apply-permission` answers `requested: true` for a request its
  owner never receives. A minute is asked for once, a cleaned minute is never
  asked for, and an expired console session fails the command instead of
  reporting an empty pass. The session lasts about a month and the command
  prints how long is left.

- 2026-09-17: The 听记 sync can finally tell one restricted minute from a broken
  credential. The provider refuses a single minute with a business error
  carrying `server_key: "minutes"` and `message: "no permission"` — observed
  live against six minutes the 听记 admin backend lists and the read API
  refuses, while every other minute in the same pass read normally. Such a
  minute is now recorded `permission_pending` and retried instead of counting
  as `failed`, which used to raise the whole scheduled command, so one
  unreadable minute could fail that day's archive for every other minute.
  `DwsError` carries the provider's `message` and `server_key` so callers stop
  re-parsing formatted command text. The service still sends no access request
  of its own: `dws minutes +apply-permission` reports `requested: true` for a
  request its owner never receives. The provider spells the refusal two ways,
  `no permission` and `B_PERMISSION_NoPermission`, and both count: matching
  only the first left 13 of 253 minutes recorded as failures.

- 2026-09-17: 归档新增的钉钉 AI 听记 reads every listing scope instead of one.
  The pass enumerated with `dws minutes list all`, whose name suggests a
  complete listing and is not one: measured live, `shared` held 20 minutes that
  `all` never returned. The pass now walks `all`, `mine` and `shared`, merges
  them by taskUuid, and keeps the per-scope early exit at the first known
  minute, so a daily run still reads one page per scope. A scope that fails
  no longer discards the scopes that succeeded — their minutes are archived
  and the failure still holds back the run's success marker.

- 2026-09-17: Claude's model and thinking strength are chosen from lists, not
  typed. Thinking strength was a free-text field although the service refuses
  anything outside low/medium/high/xhigh, and Claude's model was free text on
  both Claude cards. The Claude API route also carries its own model
  (`CEO_CLAUDE_API_MODEL`, falling back to the login's) the way Codex API
  already did, so choosing a model id there no longer changes what the local
  Claude login runs.

- 2026-09-17: 归档新增的钉钉 AI 听记 no longer keeps only the four newest minutes
  a day. The scheduled pass was invoked with `CEO_MAX_BATCHES` (4) as a
  per-pass item cap, and its candidate list is the newest-first listing, so the
  fifth and older minute of each day was dropped — and because the sync's
  durable boundary is the archived set, a dropped minute fell below the newest
  listing page by the next run and was never offered again. Over the eight days
  the daily pass had run, 21 of the 41 listed minutes never reached the archive.
  `sync-minutes-once` now takes no per-pass cap; the listing walk already stops
  at the first known minute, so a daily pass still reads one page.

- 2026-09-17: Settings / Agent Runtime is the failover order, instead of
  describing it. The separate order strip is gone: cards sit on a numbered rail
  that runs down the left, a card switched off keeps its place in the list
  without a number, and dragging a card onto another reorders the failover. The
  page opens read-only; 编辑 unlocks the fields, the switches, delete, drag and
  an added route's name, and 新增 runtime moves to the header, where it opens one
  editable card instead of a form that is always on screen.

- 2026-09-17: Friday Runtime has one path and no settings. The service always
  reaches it through the CLI the desktop app ships, so the console no longer
  shows a Friday service address, a provider endpoint, model or token, or a
  choice between starting Friday itself and using the desktop runtime — the
  address comes from the CLI on every save and every turn, and the model is
  Friday's own configuration. The ticket and session-token rules go with them.
  A credential field now matches the plain inputs beside it, with the reveal
  control inside the field, so a card's fields read as one row.

- 2026-09-17: Settings / Agent Runtime drops what it never needed to ask or
  say. Friday's credential switch and its ticket and session-token fields are
  gone: the route this service starts runs with authentication off, and the
  desktop CLI path signs its own ticket, so neither mode has a credential to
  type. The Friday card is one flat row of fields instead of two nested boxes,
  a card's description is one line, field cells align to the top of the row,
  and "已保存的凭据已回填" no longer repeats under every filled credential and
  again at the bottom of the card — a filled field already shows that.

- 2026-09-17: Friday Runtime can run through the CLI its desktop app ships, and
  then asks for nothing: `friday runtime start` starts or reuses the shared
  headless runtime, the service reads the address Friday records in
  `~/.friday/runtime/default.json`, and signs a short-lived RuntimeTicket from
  the local auth record, the way Friday's own CLI trusts it. The model is
  Friday's own configuration in that mode, so the provider fields disappear.
  Saving the route verifies it: the CLI has to serve a runtime that accepts the
  minted ticket, or the save is refused. Delete is a trash icon now, and the
  runtime cards' buttons share one icon style.

- 2026-09-17: Settings / Agent Runtime tells a switched-off route from a
  deleted one. Switching a route off keeps its card and its settings; deleting
  it hides the card, records the name in `CEO_AGENT_RUNTIME_HIDDEN_ROUTES` and
  clears only the credential that route owns, leaving shared settings such as
  `CEO_CODEX_API_BASE_URL`, which the email classifier also reads. A deleted
  built-in route comes back from the 新增 runtime card. Friday Runtime is greyed
  out, and refused on save, when the Friday desktop app is absent: that app
  ships the CLI this service runs, and the service never installs its own.

- 2026-09-17: An added runtime now picks one of four kinds — Codex CLI or
  Claude CLI, on this machine's login or on an API key — and the card asks only
  for what that kind needs, so a local-login route carries a model and no
  token. Settings / Agent Runtime lays a card's fields three to a row, gives
  Claude API the shared model and thinking strength it was missing, groups
  Friday's own service settings apart from the model service it calls, and no
  longer asks for a Friday project id: Friday rejects an invented one, so the
  service asks Friday for a project when none is configured.

- 2026-09-17: Settings / Agent Runtime asks for Friday's credential only when
  it is needed. The local Friday Runtime starts with authentication switched
  off and the service refuses a credential in that mode, yet the card always
  showed both a Runtime ticket and a Session token field. An 接口鉴权 switch now
  carries that state, and with it on the card asks for one credential type at a
  time, clearing the other one the service will not store beside it. Runtime
  cards also sit one per row instead of pairing up at wide widths.

- 2026-09-17: Agent Runtime routes are no longer a fixed set of five names. A
  name outside the built-in set is an added route that describes itself through
  `CEO_RUNTIME_<NAME>_KIND/BASE_URL/MODEL/API_KEY`, so one provider kind can
  appear as many times as it is configured, each with its own endpoint, model
  and token; a service-API route now carries its own base URL instead of
  sharing one global value. `CEO_AGENT_RUNTIME_ROUTES` is the failover order as
  submitted, and Settings / Agent Runtime can add a runtime, remove it, and
  move a route up or down.

- 2026-09-17: Settings / Agent Runtime now has a Claude API card, and a save
  that names no route is refused. The panel listed `claude_api` in its failover
  order and reported it 未启用, but had no card for it, so the route could never
  be enabled or given a token from the console. Separately, a save whose payload
  carried no route selection answered 200 已保存 while writing
  `CEO_AGENT_RUNTIME_ROUTES=codex_oauth`, silently disabling Codex API, Claude
  OAuth and Friday Runtime; that shape is now a validation error and the
  configured routes are left alone.

- 2026-09-17: The runtime probe now allows a full-length turn (300s, was 60s in
  the class and 120s in the service) and `probe-agent-runtimes --route` accepts
  every supported route instead of only the two Codex ones. A Friday Runtime
  turn answering the probe prompt measured 62-102s, so the old ceiling reported
  a healthy route as unreachable, and the route a failover actually falls back
  to could not be tested at all. The command also asks for this process's own
  probe: it no longer adopts another process's recent snapshot, which made an
  operator's explicit check return "healthy" in 0.4s without calling the route.

- 2026-09-15: New-email discovery is now a visible `分类新邮件` Agent Cron
  task instead of a hidden Email Worker timer. Its service command performs one
  deterministic account scan, then the existing internal classifier,
  provider-action delivery, Email action consumer and training loops process
  durable work. Classification inputs retain the producing Trigger id, the
  editable additive prompt and only the exact `ceo-email-classifier` Skill;
  rescanning the same stable email keeps the first immutable Trigger context.

- 2026-09-15: History's time chart now classifies reply attempts through the
  same current-result projection as the History list. A failed attempt that a
  later terminal task or replacement attempt recovered no longer leaves a
  false `Failed` bar; genuinely queued work remains Pending or Running.

- 2026-09-15: A successful Meeting-to-Memory worker cycle now clears the
  component's previous `latest_error` and error timestamp. The durable error
  remains in History, but Status no longer presents an already-recovered
  SQLite failure beside a newer healthy heartbeat.

- 2026-09-15: A successful DWS conversation read now closes only the matching
  unresolved read incident for that conversation and reader type. Transient
  provider parameter failures therefore leave Attention after an actual
  successful retry, without hiding a failure from another conversation or
  reader.

- 2026-09-15: Status now reports Meeting-to-Memory queue health from the
  durable event lease and matching runtime lease rather than a historical
  runtime status. It shows pending/due/delayed/processing/retryable/failed,
  oldest waiting time, hourly completions, active Agents and orphaned runtime
  records; a delayed queue or orphaned record degrades system health. The
  worker no longer reports a claimed wave that completed nothing as healthy.
  Reply-attempt counts also treat a direct task that has subsequently reached
  `done` or `skipped` as recovered rather than retaining the old physical
  failure in Status.

- Meeting-to-Memory writes now renew a live event lease while a routed Memory
  call is still running, using a separate short-lived SQLite connection. A
  renewal that loses ownership or reaches expiry makes the old worker stop
  without settling the event, so a reclaimed event cannot be overwritten after
  failover or a long-running route.

- Fixed SQLite startup migration ordering for legacy Workbench turn tables: the
  service now adds the lease fields before creating the recovery index that
  uses them, so a stale local schema cannot fail service startup with a missing
  `lease_expires_at` column.

- 2026-09-15: Meeting-to-Memory writes now settle only while their worker lease
  is still live, claim work only when a bounded worker can start it, and derive
  lease duration from the configured runtime timeout plus a recovery margin.
  `CEO_MEETING_MEMORY_WORKERS` controls this queue independently (default 2,
  bounded to 1–4), so slower Memory writes do not consume message-consumer
  capacity or permit a stale worker to overwrite a reclaimed event.

- 2026-09-15: Meeting-to-Memory runtime attempts now recognize their parent
  event while it holds the worker lease (`processing`). Previously the parent
  check expected the pre-lease `pending` state and rejected every actual write
  as missing. Existing failed events can be safely requeued after deployment;
  no meeting conclusion or Memory content is changed by this lifecycle fix.

- 2026-09-15: A runtime that stops at an explicit provider confirmation now
  retains a valid `needs_human` Attempt instead of being overwritten as a
  technical failure. Startup also restores that decision projection for legacy
  failed runs without replaying their external action.

- 2026-09-15: Meeting-to-Memory delivery now atomically leases due events
  before execution and settles only from the current lease owner. The worker
  can process a bounded number of independently connected events in parallel;
  expired leases recover safely through the existing runtime generation fence.
  Idle sent-meeting scans use a set-based anti-join, so already-enqueued rows
  are not conflict-written and SQLite's event sequence no longer grows on an
  empty scan.

- 2026-09-15: Folder-derived Email training observations now look up processed
  message identities in bounded batches instead of opening SQLite once per
  cached message. Large Junk and Trash folders remain eligible training
  evidence without monopolizing the training scheduler before it can publish a
  frozen snapshot.

- 2026-09-15: Startup recovery now projects terminal email-unsubscribe receipts
  onto their failed reply tasks. Completed or already-complete operations become
  `done`; safe no-action outcomes become `skipped`; browser and provider
  failures remain failed. Recovery is keyed by the immutable email action
  identity and never reopens a browser or repeats an unsubscribe action.

- 2026-09-15: Startup recovery now also reconciles a failed reply task with
  the latest terminal attempt for the same channel, conversation and trigger.
  This removes duplicate Attention errors after a later sent, completed,
  skipped or real human-decision outcome without replaying an external action.

- 2026-09-15: Dispatcher queue `latest_error` now reports only errors attached
  to sources the Dispatcher can currently claim. Terminal source failures stay
  visible in Queue, Attention, and history without leaving an obsolete
  Dispatcher-health error; reply and scheduled-execution errors remain
  channel-scoped.

- 2026-09-15: Completion-check validation that proposes protected project
  changes or no lifecycle transition now ends as a policy skip. It no longer
  consumes retry budget or creates a misleading task-agent service error.

- 2026-09-15: A successful meeting-to-Memory worker cycle now refreshes its
  system-health component immediately. Historical Memory write errors no
  longer keep the service health card degraded after the worker has recovered.

- 2026-09-15: Mutable WAL connections no longer retain SQLite memory-mapped
  pages. This prevents short-read I/O failures when long-lived workers overlap
  checkpoints or maintenance snapshots, while preserving the bounded read
  cache and normal WAL transactions.

- 2026-09-15: Service-error recovery now matches component names across the
  legacy hyphenated and current underscored forms, so a later healthy cycle
  removes the obsolete error from Attention without changing the business
  task's state.

- 2026-09-14: Scheduled-task run history now resolves Agent Attempt lineage
  from the three supported Trigger payload locations instead of recursively
  expanding every JSON node. Unrelated nested identifiers are ignored, while
  the effective Trigger and its Attempt link remain unchanged. Producer shapes
  are mutually exclusive; malformed mixed-shape payloads use fixed precedence
  and cannot link one input to multiple Trigger runs.

- 2026-09-14: SQLite connection setup now names extended failures and closes
  partially configured connections. Schema checks propagate I/O, corruption,
  invalid-database, and open failures instead of treating them as migrations.

- 2026-09-14: Meeting-to-Memory writes now recognize the current Codex CLI
  `response_item` result shape and safely normalize a structured success
  diagnostic. A valid `success` receipt with a Memory ID can no longer be
  misclassified as a parser failure solely because its optional `detail`
  field is an object or `null`.

- 2026-09-14: Email list search now matches sender, subject and saved visible
  body before pagination, including the unsubscribe filter. The debounced search
  preserves its query in the URL, supports Chinese composition and clearing,
  and distinguishes zero matches from request failures.

- 2026-09-14: Email now uses an in-flow reading panel with compact mail rows,
  original-text and processing tabs, persistent reader navigation, and editable
  classifications for both pending and processed mail. Structured unsubscribe
  outcomes distinguish success, skipped work and unknown results; verified
  Attempt links remain visible when no valid entry URL is available.
- 2026-09-14: Email model training now has a runtime overview, compact promotion
  checks, version filters and separate setup/promotion panels. Training setup
  previews the unique selected frozen dataset without starting a run. Historical
  registry status is not presented as the current runtime primary model.

- 2026-09-14: Attention now includes failed meeting-to-Memory deliveries as
  service errors. Pending and active Memory deliveries remain outside
  Attention, while each failed delivery identifies its delivered meeting and
  retains the concrete provider or runtime error.

- 2026-09-14: Memory entries created from delivered meeting conclusions now use
  the first substantive conclusion sentence as their title. The DingTalk
  meeting ID has moved to trailing lookup metadata and can no longer become
  the entry title.

- 2026-09-14: The Memory writing agent must pass the supplied conclusion
  summary verbatim as `source_description`, which is the Memory console's
  visible title; it can no longer substitute a meeting source identifier.

- 2026-09-14: Successful Memory write receipts now retain their optional
  provider code and explanatory detail. Verified writes are completed rather
  than being misclassified as parse failures and retried.

- 2026-09-14: The Email unsubscribe drawer now links only verified matching
  Attempt records and can reveal a saved entry address only after an explicit
  request. Normal list and detail responses remain redacted; the dedicated
  address response is non-cacheable and refuses incomplete or mismatched
  receipt/task/ActionPlan lineage.

- 2026-09-14: Agent Cron history now folds consecutive successful service
  checks that produced no Agent Attempt and consecutive
  `scheduled_task_previous_execution_active` skips into compact summary rows.
  The API also returns the latest Trigger that actually produced an Attempt,
  even when it is older than the current history page, so the UI keeps its
  Attempt detail link visible. The scheduled Dispatcher queue treats overlap
  skips as normal control flow and clears an older execution error after a
  later successful dispatch. A scheduled Trigger whose recorded owner PID no
  longer exists is now reclaimed immediately with a new fenced generation,
  rather than waiting for the old five-minute lease to expire.

- 2026-09-14: The former `整理工作区中的新工作记录` Cron now appears as
  `将会议行动项整理到 Tasks`. Its deterministic Trigger reads explicit
  DingTalk meeting Todo collections instead of Markdown or text files, queues
  only non-empty new or revised Todo payloads, and keeps failed or deferred
  reads retryable. The targeted Consumer now loads `ceo-meeting-work`,
  `ceo-work-tracking`, and `dingtalk-minutes` so it can verify the meeting
  evidence and create or update Tasks without inferring ownership from meeting
  attendance.

- 2026-09-14: `同步会议结论与管理者视角` now records each delivered DingTalk
  alignment summary directly through Memory Connector. The durable queue is
  keyed by meeting ID and its text is exactly the sent `final_message` with
  meeting identity; it no longer scans local AI minutes, writes JSONL files, or
  appends a transcript, an AI summary, or unsent internal decision material.
  Memory delivery has its own retry and audit state, so an already sent meeting
  remains terminal even if the connector is temporarily unavailable.

- 2026-09-14: The launchd service now reads the ignored local
  `data/config/service-mcp.json` manifest. MCP enablement choices apply to the
  next Agent turn after service reload and no longer belong in repository
  history. Downloaded local files are ignored as well.

- 2026-09-14: The scheduled-task list now grows naturally with the page on
  desktop and narrow layouts. It no longer uses a viewport-bound height or a
  nested scrollbar, so every task remains in the document flow and the browser
  owns vertical scrolling.

- 2026-09-14: Six-field Cron expressions with a minute interval, such as
  `0 */10 * * * *`, now display `每10分钟执行` both while editing and after
  saving instead of falling back to `按自定义计划执行`.

- 2026-09-14: Dispatcher due-time selection now parses `available_at` as a
  SQLite timestamp for Reply and Work Summary queues. Retries stored as ISO
  8601 timestamps with a timezone offset can no longer remain pending after
  their due time because of a lexical `T` versus space comparison. Future
  follow-up drafts keep their current `pending` status but enter the History
  activity chart at their scheduled time, rather than when a planning refresh
  last touched the draft.

- 2026-09-14: Email unsubscribe task reload now reconstructs an existing task
  from its immutable, redacted ActionPlan payload rather than re-selecting a
  browser entry from a provider's latest rendering. A provider body or header
  change can no longer strand a task that already has a terminal receipt in a
  failed state. The next Consumer/Audit generation reads the receipt and
  records its own successful terminal run without reopening the browser.

- 2026-09-14: The built-in hourly DingTalk OA workflow is now named
  `处理新的钉钉 OA 审批`, making the approval task directly discoverable in the
  scheduled-task list. Service startup upgrades only the untouched repository
  default name; user-edited names, descriptions, Cron settings, prompts,
  Skills, enablement, and history remain unchanged.

- 2026-09-14: Reply History no longer lets a `reply_task=done` queue envelope
  overwrite a failed Agent run. For Consumer/Audit work, the final run in the
  current execution generation is authoritative: a durable provider receipt
  prevents duplicate external work but cannot transform a failed Audit run
  into `Done`. A failed Audit with a receipt now automatically enters a fresh
  generation whose Audit reads that receipt without repeating the browser
  action; it closes only after that run succeeds. Genuine pending and
  processing tasks continue to show their live queue state.

- 2026-09-14: History's activity chart now uses one lifecycle-status dimension:
  `Pending`, `Running`, `Done`, `Skipped`, `Failed`, and `Needs human`.
  Successful message, reaction, calendar, approval, meeting, task, and follow-up
  actions all project to `Done`; their object and action types remain available
  in History details. Record age no longer rewrites a failed item as
  `Historical`, so the four-hour service-health observation window cannot alter
  an individual item's status.

- 2026-09-14: Email classification now gives Responses API calls a 120-second
  request budget instead of the HTTP client's five-second default. Retryable
  classifier and expired-lease failures remain in the same durable task with
  shared exponential backoff capped at 15 minutes, while non-retryable failures
  remain explicit. The classifier queue is now included in Status, Attention,
  and the hourly quality gate so these failures cannot be hidden by aggregate
  Email worker health. Classification recovery also has its own 25-task,
  120-second drain budget instead of sharing the provider-action two-second
  budget, so a slow classifier call cannot reduce recovery to one task per
  scan interval. Semantically invalid model output now uses the same bounded
  immediate retry schedule before returning to durable capped backoff, while
  genuine non-retryable API failures remain terminal through an explicit error
  classification instead of being accidentally requeued.

- 2026-09-14: The dedicated headless email unsubscribe browser now uses a
  30-second operation budget instead of a five-second page default. Real
  unsubscribe pages may load or settle beyond five seconds; the longer budget
  preserves the existing single-profile, bounded-control execution limits while
  preventing ordinary provider latency from exhausting the task retry ladder.
  If the Agent runtime rejects the already-authorized `unsubscribe_email` tool
  before the MCP server executes it, the service now invokes the same
  task-bound, idempotent direct operation itself. This removes an extra runtime
  behavior-review gate without broadening the durable ActionPlan.
  An unsubscribe task whose page receipt is already persisted also closes
  immediately when a later provider reread cannot resolve the original entry;
  receipt-backed terminal work no longer loops through candidate rechecks.
  Deterministic provider actions now likewise use a 120-second drain window;
  ordinary IMAP connection latency no longer reduces approved move, flag, or
  trash recovery to one action per minute.

- 2026-09-14: Audit now treats its approval of a typed, Skill-covered
  service-triggered action as the execution confirmation. Provider
  non-interactive confirmation flags acknowledge that reviewed action instead
  of creating a second business decision for the principal. An Audit result
  that reports `confirmation_required` for an existing typed action is rejected
  as an invalid result and resumed for correction, preventing low-risk calendar
  conflict clarifications and other covered automated writes from being closed
  as `needs_human` without attempting the provider operation.

- 2026-09-14: DingTalk message recovery now detects an in-place calendar-card
  revision even when DingTalk reuses the original message ID. If the rendered
  card changed and the live event is still active and awaiting the current
  user's response, the existing business task receives a new input version and
  is requeued exactly once. Recovery identifies prior processing from the
  existing business task rather than the `seen_messages` skip ledger, because
  successfully queued messages are deduplicated by their business key and do
  not enter that ledger. A clarification based on the pre-update time or
  conflict no longer suppresses the corrected action for the revised invite.
  DingTalk message Trigger tasks bind the calendar invite policy and calendar
  operation Skills explicitly; ordinary messages remain deduplicated.

- 2026-09-13: 每个 Agent Cron 任务现在都保存并展示必填的任务描述；服务命令任务也有独立的可读说明，Agent 执行提示词继续单独保存。旧任务和历史运行快照在迁移时按已有 Prompt 或任务名称补齐描述。

- 2026-09-13: the Tasks console now preserves its dense one-row filters on
  wide screens and switches to a two-row filter layout from 721px through
  1100px. The same breakpoint compacts every top-level navigation destination,
  and the intentionally wide Sent TODOs table owns its horizontal scroll, so
  1024px and tablet viewports no longer make the whole page scroll sideways.

- 2026-09-13: the Responses API email classifier now publishes the shared
  health vocabulary (`ready`, `degraded`, `unavailable`) while retaining its
  per-request outcome as `request_status` (`success`, `retry`, `error`). The
  Status page previously treated a successful `email-agent-api` observation as
  unavailable because the health projection correctly rejected the operation-
  outcome word `success` as an unknown health state.

- 2026-09-13: service startup now closes weekly OKR analysis jobs whose
  technical runtime or result-validation failure has been replaced by a later
  successful analysis for the same manager. Result-contract failures join
  route and lease failures in this recovery path, while business rejections
  remain failed.
- 2026-09-13: the headless Dingteam OKR source now scopes the QR-login tab to
  the active login panel and confirms desktop DingTalk SSO through the actual
  accessibility action. The confirmation must disappear before the refresh is
  accepted, and accessibility traversal no longer drops controls when PyObjC
  reuses temporary wrapper addresses.

- 2026-09-13: meeting alignment's provider-facing response schema now marks
  every declared top-level property as required and removes Pydantic defaults
  from that schema while preserving those defaults for legacy persisted input.
  Native Codex `invalid_json_schema` failures are also classified as the
  explicit result-contract error `codex_output_schema_invalid` instead of the
  generic `runtime_unclassified`, so the underlying local defect is visible.

- 2026-09-13: meeting analysis now resolves a named calendar organizer through
  DingTalk's live organization directory before asking the Agent to choose its
  recipients. The verified user and open-DingTalk IDs are copied to the unique
  matching attendee, so business-summary fallback and an HR-only private note
  use the same identity. This closes the gap where delivery could resolve the
  organizer but the earlier source-aware validation stopped at `needs_human`.

- 2026-09-13: task project creation and repair are now source-aware. Automatic
  `local_file` inputs may update a clearly matched active project but cannot
  create one; no-change completion checks must skip; candidate ranking searches
  the complete active/waiting project set instead of only the most recent 500.
  Project updates reject schema-default values that would erase durable title,
  ownership, goal, background, facts, or source metadata, and project creation
  requires a non-empty title. The Tasks API hides archived projects by default,
  labels unresolved blank titles as integrity failures, and keeps archived
  projects available through its explicit filter. A fingerprinted, idempotent
  repair manifest can restore traceable blank fields and archive only projects
  backed exclusively by old local-file material with no TODO or follow-up.

- 2026-09-13: Settings → Status now represents Email worker as one process with
  separate runtime-loop, account, and internal-check groups instead of calling
  every persisted health scope a worker. Process health now distinguishes the
  three actual runtime loops from the two loops required for startup readiness.
  Every Email worker start also stamps one process-instance id on its health
  records, and the status API excludes records left by earlier instances; this
  prevents old `ready` checks from appearing as current health. Healthy internal
  checks are collapsed by default, while degraded or failed checks open
  automatically.

- 2026-09-13: the React Status API now preserves required fields whose current
  value is `null`. The route previously excluded every `None` value during
  response serialization, so an empty dispatcher queue omitted its required
  `oldest_available_at` field and the strict frontend rejected the otherwise
  valid HTTP 200 response as `invalid status response`. The frontend contract
  now also accepts explicit `null` for the response model's optional email
  health and Attention detail fields while continuing to reject unknown fields
  and invalid non-null types.

- 2026-09-12: an unsubscribe receipt now records the entry URL it was earned
  against (`email_unsubscribe_receipts.entry_url`, schema v37). Until now the
  only durable trace was `entry_reference`, the sha256 of the private URL, and
  the HTML body the candidate came from is not stored either, so an outcome
  like `skipped_no_reliable_entry` named a host (`r.openai.com`) and no
  address: attempt #9129 could not be reproduced by hand from anything this
  service kept. Derek asked for the full URL rather than a redacted origin, so
  the column holds the query and token the provider put in the link and opening
  it performs a real unsubscribe - anyone who can read the table or the Attempt
  page can unsubscribe on the user's behalf. The value is checked against
  `entry_reference` (its sha256 must match) and is deliberately exempt from
  `assert_no_credentials`, which rejects exactly those tokens. Receipts written
  before this change keep an empty value; their URL is not recoverable.

- 2026-09-12: the Attempt page now carries the evidence its run produced. The
  detail DTO dropped `tool_uses` whenever an Attempt had agent runs, deferring
  to a per-role execution page that only ever rendered route/model metadata, so
  no agent Attempt showed what it called. Each role's calls now come from the
  run that made them, both Codex transcripts are linked (only the last role's
  was), an email Attempt carries its message and unsubscribe receipt, and an
  email Attempt no longer offers a DingTalk conversation link built from an
  email thread digest.

- 2026-09-12: the service no longer reads its own deliveries back as triggers.
  DWS sends as the signed-in user, so a meeting follow-up delivered into the
  robot chat returns with the user as its sender and passed every identity
  check: `read_robot_direct_messages` only excludes the robot's own open ids,
  and `_is_current_user_message_for_candidate_filter` exempts robot-direct
  messages outright. Eight follow-ups opened a run on themselves that way.
  `_candidate_messages` now drops any message whose body matches one this
  service recorded sending (`outbound_postfixes`), compared through
  `outbound_body_echo_key` because DingTalk rewrites a sent blank line as a
  markdown hard break. That record replaces the `（by X 分身）` signature check,
  which recognised the same thing by content and never ran on this path.

- 2026-09-12: a history row now carries what the run produced - the reply it
  sent, or the audit conclusion when it sent nothing - instead of leaving the
  console to fall back to the trigger text. A skipped attempt rendered its own
  trigger under 答, reading as though the service had answered with the message
  it was given.

- 2026-09-11: a runtime health probe no longer requires the provider's reply to
  be nothing but the canonical object. MiniMax-M3 returns it inside a
  `<think>...</think>` block, so `friday_runtime` was marked unhealthy and
  skipped even though the business path would have succeeded on the same reply -
  `parse_typed_agent_result` reads through fences, prose and reasoning blocks
  via `_first_balanced_json_object`. A probe that gates a route must not be
  stricter than the work it gates, so all three probe checks (the Friday result,
  `_parse_probe_result`, and the Claude event grammar) now share that extraction
  through the new `extract_first_json_object`. The extracted object still has to
  be exactly `{"ok":true}`, and the Claude grammar still requires the terminal
  result to equal the assistant message.

- 2026-09-11: email unsubscribe tasks with durable browser steps but no
  terminal receipt now stop at an explicit `needs_human` decision instead of
  remaining failed or being replayed. The choices are bounded to read-only
  reconciliation or stopping without another browser write.

- 2026-09-11: runtime/provider `confirmation_required` failures are now kept as
  explicit technical failures instead of being misclassified as `needs_human`;
  current unresolved `needs_human` reply attempts are also included in the
  Attention projection so the UI and API cannot hide genuine management
  decisions.

- 2026-09-11: calendar-backed meeting summaries now keep the calendar creator as
  the stable organizer identity when the Minutes list item only supplies a weak
  creator name. A later producer pass could pass the weak Minutes creator into
  `read_meeting_source`, which replaced the calendar creator's stable user id
  and made the Consumer/Audit loop fail again with the same target schema
  mismatch even after the delivery-side organizer lookup was fixed. Calendar
  evidence is now the source of truth for organizer identity whenever the
  meeting is calendar-backed; transcript-only sources keep the previous Minutes
  creator fallback.

- 2026-09-11: meeting alignment now gives source-aware target failures one
  structured correction turn before failing the meeting job. The existing
  output-schema retry only covered malformed JSON and cross-field schema
  errors; once the model returned a syntactically valid decision, roster-aware
  checks such as "business direct fallback requires a stable calendar
  organizer identity" and "sensitive private target must identify one meeting
  participant" failed after parsing with no feedback loop. The retry prompt
  now includes the exact target error, the previous decision, and the original
  meeting source so the next decision can switch to a valid business group,
  stable organizer fallback, or valid private-recipient target without sending
  anything during the repair turn. If DingTalk's calendar row names an organizer
  but omits stable ids, delivery now performs the same exact-profile resolution
  used for participant mentions before treating the organizer as unresolved.
  When that exact lookup succeeds, a direct fallback whose user id was empty in
  the Agent result now sends to the resolved organizer id; a non-empty mismatched
  id is still rejected.

- 2026-09-11: an unusable Claude credential is classified as
  `claude_credentials_unavailable` instead of `claude_runtime_unclassified`. The provider
  reports it in its terminal result (`is_error: true` while the subtype is still
  `success`) rather than on stderr, so neither the stderr scan nor
  `_trusted_error_subtypes` saw it. The route therefore stayed unpaused and spent
  another CLI invocation every probe cycle on a credential the service cannot
  repair, and the stored snapshot kept no trace of the one remedy that works.
  Only a result the provider itself marked an error is read. The code and detail
  stay neutral about the cause, which this consumer cannot verify: the quota
  guard refills the access token from the auth pool, and only repeated failure
  means the owner must sign in. Naming `claude /login` as *the* remedy would have
  been right today by accident and wrong in the ordinary case.

- 2026-09-11: the service checkout moves to `/Users/derek/Projects/ceo-agent-service`.
  `~/Documents` and `~/Desktop` are synced by iCloud Drive, which races with Git's
  rewrites of `.git/index` and `.git/refs`: it produced `name 2` conflict copies
  throughout the tree, twice replaced a branch ref (`main`, `codex/agent-cron`)
  with an unusable copy, and evicted Git objects to the cloud as `.icloud`
  placeholders in a neighbouring repository. Deleting the copies is not enough -
  `.git/index 2` reappeared within the hour - so the checkout leaves the synced
  scope instead. `launchd/com.ceo-agent-service.main.plist` carried the old path
  twice, in the `service_root` default inside the CDATA block and in
  `WorkingDirectory`; both are updated here so a later
  `scripts/install-auto-reply-agents.sh` cannot reinstate it. The database
  (`~/Library/Application Support/ceo-agent-service`) and the workspace
  (`~/Documents/memory`) are unaffected, and `CEO_CORPUS_DIR` derives from the
  service root.

- 2026-09-11: unsubscribe discovery now gives an explicit already-unsubscribed
  terminal page precedence over a coexisting sign-in prompt. Some providers
  render both strings for an account that is already unsubscribed; classifying
  the login marker first incorrectly projected a completed skip as
  `needs_human`.

- 2026-09-11: the delivery-projection repair scan no longer requires the
  decision-quality judgement in order to rebuild a delivery fact.
  `_repair_completed_message_delivery_projections` validated each stored result
  against the *current* `AuditAgentResult` / `ConsumerAgentResult` and swallowed
  the failure with `except ValidationError: continue`, so every contract change
  silently removed more stored results from the scan - even though
  `_sent_reply_projection_from_result` reads only `external_result` and the
  proposal's actions. The two coverage fields are now defaulted at that read
  boundary, matching the policy already used in `app/quality_gate.py`; risk and
  confidence stay mandatory so an old opaque result cannot acquire a fabricated
  judgement.

  Scope, measured rather than assumed: the scan's input is
  `list_completed_audit_runs_missing_delivery_projection()`, which currently
  holds **2 rows**, not the 1454 stored audit results. One of the two is
  repaired by this change; the other additionally carries pre-contract extra
  fields (`external_result.verification_summary`,
  `proposal.actions[].expected_verification`) and would need legacy-shape
  compatibility code, which this repository forbids.

- 2026-09-11: SQLite failures out of the store now name their extended result
  code. `disk I/O error` is the primary code SQLITE_IOERR and says nothing about
  which operation failed; the extended name separates a failing read
  (`SQLITE_IOERR_READ`) from a shared-memory map (`SQLITE_IOERR_SHMMAP`) or an
  fsync, which is what tells a damaged page apart from a filesystem or locking
  problem. The error is re-raised unchanged - this names it, it does not handle
  it.

- 2026-09-11: the store's schema-currency fast path no longer reads
  `scheduled_task_runs` rows. That check ran on **every** `AutoReplyStore()`
  construction, so one damaged page in a table that grows with every scheduled
  run was fatal at startup for every CLI subprocess and crash-looped the cron
  dispatcher; `database disk image is malformed` also arrives as
  `sqlite3.DatabaseError`, which the callers' `except sqlite3.OperationalError`
  never caught. The row check moves to the post-migration verification, where a
  migration has just claimed to have written those fields.

  This needs the version to carry the guarantee instead, so
  `STORE_SCHEMA_VERSION` is bumped to `2026-09-11.1`: `e35e4dad` introduced the
  snapshot fields **without** a bump, so databases migrated by builds between
  the two carry a current version beside legacy snapshots, and dropping the
  fast-path read would have left them unrepaired forever. On a copy of the
  962 MB live database (7753 runs) the resulting migration takes 1.3s.

  One guarantee is deliberately traded away: a database that carries the
  current version *and* legacy snapshots no longer self-heals. After this bump
  that state can only arise if a later change alters the persisted snapshot
  shape without bumping again, which the repository already forbids.

- 2026-09-11: the schema-currency check no longer scans `scheduled_task_runs`
  in full on every `AutoReplyStore()` construction. It asks SQLite for the
  first snapshot that predates the command columns and stops there
  (`json_valid` skips corrupt rows, `json_type` distinguishes an absent key
  from a JSON null value, so the semantics are unchanged). The table grows
  with every scheduled run (7,618 rows), and every CLI subprocess ran the
  scan at startup, which is why one damaged page in that single table took
  down `agent-cron-dispatcher` with `database disk image is malformed`
  instead of keeping the damage local to the row that reads it.

- 2026-09-10: documented the decision-quality contract and projection gate: Consumer/Audit
  results now share required `risk`, `confidence`, `rule_coverage`, and
  `information_completeness` fields; information-incomplete results use the existing
  ask-back path, while only the exact risk/coverage predicate may produce `needs_human`.
  Technical/provider/read/route/schema/Audit/retry failures remain `failed`, feedback may
  combine one-time and Skill updates on the same attempt, and quality/Attention counts are
  fail-closed against the current latest projection only. Controlled legacy hydration and
  preservation of historical runs are explicit.

- 2026-09-10 (round 6): the remaining live email and meeting failure classes.
  - A terminal unsubscribe **skip** now ends the task where the lifecycle
    already put it instead of as a technical failure. The audited tool decides
    the outcome before the model answers (`disposition_for_unsubscribe_outcome`
    gives every `SKIPPED_*` a non-retryable `skipped` disposition and returns
    `status="done"` with the typed outcome), but that decision was dropped at
    the Audit boundary, so the free-text error code the model chose for an
    operation the service is not allowed to complete became the task's
    terminal state (tasks 383232 and 383234 ended `failed` with
    `login_required` while their receipts read `skipped_login_required`).
    `_finalize_email_task` now projects the persisted receipt:
    `skipped_login_required` / `skipped_captcha` / `skipped_payment` close
    done/needs_human as the user handoff the runtime doc requires for a
    password, MFA or CAPTCHA wall the service must never pass itself, and
    `skipped_no_reliable_entry` / `already_unsubscribed` close done/skipped
    with an empty error. A genuine needs_human or authorization boundary is
    never rewritten by the projection.
  - `MeetingAlignmentDecision`'s 19 cross-field rules no longer live only
    inside `raise ValueError(...)`: they are constants
    (`MEETING_ALIGNMENT_CROSS_FIELD_RULES`) rendered into the main prompt, the
    repair prompt and `model_json_schema()` (so the committed
    `--output-schema` carries them too). The repair prompt appends the
    requirement for the rule that fired and relists every rule, because a
    pydantic after-validator short-circuits on the first one while the
    correction turn happens once — six live `result_validation_correction`
    attempts had each fixed one rule and broken the next.
  - Browser failures carry a fixed internal category
    (`UnsubscribeBrowserFailure`) beside the coarse task-level code, so a
    generic `email_unsubscribe_browser_failed` is diagnosable without ever
    recording page text or a URL. The code deliberately stays coarse: the
    explicit-retry release path in `app/email_store.py` matches
    `email_unsubscribe_browser_failed` exactly, and a test now pins that
    cross-module dependency. A settled page whose controls none of the model
    reached reports `page_controls_unmodelled` (this browser's own limit)
    rather than an undetermined page state.

- 2026-09-10: the Claude event grammar recognizes the two telemetry events the
  live transport emits around a turn — the subscription quota window
  (`rate_limit_event`, which can arrive before session init) and the
  extended-thinking budget notice (`system/thinking_tokens`, raised by
  `--effort`). Both carry no turn item and map to no runtime event, while every
  other event shape stays a grammar violation. Without this a real
  `claude_oauth` turn failed with `claude_init_missing` or
  `claude_event_unrecognized` before reaching its result.

- 2026-09-10: the console's Agent Runtime panel carries the Claude route. The
  SPA settings bridge (`/api/console/settings/agent-runtime`) whitelists the
  fields it forwards to the legacy save handler, so a save from the console
  would have dropped `claude_oauth` from `CEO_AGENT_RUNTIME_ROUTES`; it now
  derives the route from the stored value the same way `codex_api` already did
  and carries `CEO_CLAUDE_MODEL` / `CEO_CLAUDE_MODEL_REASONING_EFFORT` in both
  directions. A blank or omitted Claude field keeps the configured value
  instead of failing the save.

- 2026-09-10: `claude_oauth` joins `codex_oauth`, `codex_api`, `claude_api` and
  `friday_runtime` as an Agent Runtime route. It runs the host's `claude` CLI
  against the machine's existing login, so it needs no Anthropic API key, and
  defaults to model `sonnet` with `--effort medium`
  (`CEO_CLAUDE_MODEL` / `CEO_CLAUDE_MODEL_REASONING_EFFORT`, shared with
  `claude_api`); a scheduled task's thinking option overrides the effort per
  run, as it already did for Codex. Two facts of the CLI shaped the command:
  `--bare` resolves Anthropic auth strictly from `ANTHROPIC_API_KEY`, so the
  subscription route drops it, and `--safe-mode` would also drop the service's
  own `--mcp-config` servers, so neither route uses it. Isolation still comes
  from `--setting-sources ""`, `--settings` and
  `--strict-mcp-config --mcp-config`, which keep the caller's CLAUDE.md,
  skills, plugins and hooks out of a service run. Two defects that only a live
  Claude route could surface are fixed with it: the stdio MCP proxy buffered a
  whole 64 KB `read()` before forwarding, so every service stdio MCP server
  (`agent_cli`) failed its handshake while the client held stdin open, and the
  event normalizer rejected the subscription transport's `rate_limit_event` as
  an unrecognized event, which failed the route's health probe.

- 2026-09-10: a work item whose bounded decision repair rounds are exhausted
  (`TaskDecisionRepairExhausted`) is retried on a later pass within the
  work-item attempt budget instead of being terminalized on the structural
  validation error.

- 2026-09-10: `AutoReplyStore.complete_superseded_failed_weekly_okr_analysis_jobs`
  extends the documented supersede recovery to analysis jobs that ended with
  a technical failure (`runtime_route_unavailable`, `runtime_lease_expired`):
  when the same manager has a completed analysis for a later week, or a
  completed analysis started after the failed one (the rerun that shipped
  that report), the job is closed as `superseded_by_later_completed_week`.
  The existing recovery only handled still-`running` jobs, so 12 outage-era
  jobs from late August and 3 lease-expired jobs from 2026-09-08 (whose
  managers' 2026-09-06 analyses completed the same morning) stayed in the
  failed set indefinitely; all 15 were closed with it.

- 2026-09-10 (email queue unblocked at the root):
  - A process whose capability registry lacks a route (every service child
    starts empty) now adopts a sibling process's fresh, healthy snapshot from
    the shared store instead of probing the provider again
    (`RuntimeCapabilityRefresher._shared_healthy_snapshot`). The email
    worker had been failing its own probes while the same routes served the
    service process, so its Consumer turns saw `codex_api=snapshot_missing`
    / `snapshot_unhealthy` and the whole queue sat in deferrals; adoption
    also removes the duplicate probe load on rate-limited providers.
  - A turn that finds every route paused or unprobed no longer leaves a
    failed Consumer/Audit run behind: `AgentTurnProcess` discards the
    unstarted run (`AutoReplyStore.discard_unstarted_agent_run`, only for
    the claiming owner and only while the run has no runtime attempt, tool
    event, effect intent or receipt) and the orchestrator defers the task
    without a run. One email task had accumulated 458 failed Consumer runs
    (3,342 across 29 tasks in one hour) purely from outage polls; those
    rows inflated `agent_runs`, `reply_attempts` and the History failed
    projection and pushed `turn_attempt` into the hundreds.

- 2026-09-10 (round 5 + email worker stability, subagent-verified):
  - `EmailStore._connect` is now a closing context manager (split into
    `_open_connection` + `_connect`, mirroring `AutoReplyStore`): the bare
    connection it used to return was only committed/rolled back by `with`,
    and a reference cycle through the statement cache kept ~90 call sites'
    connections (2 fds each: db + WAL) alive until cyclic GC. The
    email-worker process climbed to launchd's 256-fd soft limit, then
    `Too many open files` / `unable to open database file` killed its
    threads (`email worker component exited unexpectedly`, 60 child
    restarts), and every restart began with an empty capability registry so
    `codex_api` showed `snapshot_missing` and the whole email queue sat in
    `runtime_provider_unreachable` deferrals. The launchd plist template
    now sets `SoftResourceLimits/NumberOfFiles=4096` (re-install with
    `scripts/install-auto-reply-agents.sh`; `kickstart -k` does not re-read
    it). A regression test asserts the fd count stays flat under repeated
    store calls.
  - Meeting alignment shares the workers' outage gate
    (`app.worker._is_runtime_outage_error`): a no-route outage or a
    capacity/transport failure of the last live route defers the job with a
    capped per-turn backoff (attempt handed back, no Attention row) instead
    of ending it `failed` on the first pass (jobs 2675/2695/2717/2743).
  - An Audit result's `proposal_revision` is bound from the Audit run
    instead of hard-failing the turn when the model echoes a different
    number (`audit_proposal_revision_mismatch`; MiniMax wrote the revision it
    was requesting). The Audit rules now state that the echoed value names
    the candidate reviewed, never the requested revision.
  - Task-agent decision repair runs up to `TASK_DECISION_REPAIR_ROUNDS` (2)
    repair turns, so a repaired decision that trips another repairable rule
    (live pattern: `update_project requires project`, then
    `project.memory_context`) is repaired again instead of escaping as a
    terminal work-item failure; exhaustion raises the typed
    `TaskDecisionRepairExhausted`. The repair prompt's garbled memory_recall
    sentence is fixed and it now states the `project.memory_context`
    contract (query + summary/memories, the "no relevant memory found"
    sentence, the `memory_connector_runtime_unavailable` escape hatch, and
    `skip` when nothing changes).

- 2026-09-10: keep domain-specific email unsubscribe and other provider/policy
  rejections as explicit failures instead of converting them to `needs_human`.
  `needs_human` now remains reserved for the generic `authorization_required`
  boundary after the common `risk`/`confidence` and actionable-options checks;
  the architecture and runtime documents now state this rule for every task
  type, not only email.

- 2026-09-10 (round 4, owner decisions, subagent-verified): three contract
  decisions from Derek.
  - `StrictTaskModel` (app/task_models.py) treats JSON `null` on any optional
    field with a non-null default (`owner_evidence`, `blocker`,
    `evidence_check`, `tags`, `memory_context`, `todo_changes`, ...) as the
    field being omitted: a before-validator drops the key so downstream code
    keeps seeing the declared default, and
    `TaskAgentDecision.model_json_schema()` — embedded in every task prompt —
    renders those fields as nullable (`anyOf` with `null`). Required fields
    and the evidence objects an action needs stay non-nullable, and the
    correction prompt no longer claims `null` is forbidden everywhere.
    MiniMax's habitual `owner_evidence: null` had cost a correction turn and
    then failed the run (47 failures since 2026-09-09).
  - No legacy model-output compatibility left: `parse_codex_json` loses its
    `allow_legacy` mode (pre-envelope `{action, reply_text}` objects, the
    lenient envelope-like fallback that invented audit summaries, the legacy
    `okr_review` + `request_id/result` conversion, the OKR audit normaliser
    and the action-free `no_reply` shorthand are gone). A wrong shape gets
    the single same-session correction naming the pydantic field paths;
    otherwise the task fails and is rerun.
  - After the one same-session correction turn, a capacity/transport failure
    of that turn is waited out up to `CAPACITY_WAITS_BEFORE_FAILOVER` (3)
    times before the workload leaves the route: each failure raises the
    retryable `runtime_execution_failed` (`correction_capacity_wait:<n>`)
    that the workers defer, a persisted correction with a capacity/transport
    failure resumes on its own route while the wait budget lasts
    (`persisted_correction_route_unavailable` while that route is paused),
    and the 4th failure fails over to a successor route with a fresh session,
    the original prompt and its own correction budget. Non-outage failures of
    the correction turn stay terminal.

- 2026-09-10: two `tests/test_agent_runtime_worker.py` baselines
  (`test_worker_stops_retryable_orchestration_at_attempt_limit`,
  `test_nonzero_native_write_uses_failed_retry_path_in_real_runner_protocol`)
  had been stale since 86060e4b (2026-09-08, "enforce durable role retry
  ceiling"), which never got a changelog entry: a Consumer/Audit turn that
  exhausts the in-process role retry ceiling (`MAX_ROLE_ATTEMPTS_PER_PROCESS`,
  two turns per proposal revision) with a genuinely retryable failure
  (`audit_dependency_unavailable`, `native_write_failed`) ends the
  orchestration `failed_terminal`, so the DingTalk reply task ends `failed`
  in the same pass with the last run's typed code instead of going back to
  `pending` for another pass of Audit turns (which let the scheduled-task
  consumer and the active-recovery path re-enter the same generation without
  bound). Outage, authorization and deferred codes are excluded from that
  ceiling and keep deferring without spending the budget. Test-only change.

- 2026-09-10: scheduled-tasks page no longer shows fabricated configuration.
  The service-command branch had a hardcoded "Consumer Agent 系统提示词",
  an unsaved "Consumer Agent 自定义描述" textarea, hardcoded Skill chips and a
  "Consumer Agent Runtime" select with literal `codex_api`/`codex_oauth`
  options, and the Agent branch showed a system prompt the service does not
  have. Command tasks now show one read-only note about downstream
  consumption; Agent tasks keep the real 任务描述, Runtime and structured
  Skills; the execution-type selector is disabled for repository-seeded
  tasks, matching the API's immutable-command rule. Console status tests:
  the four fakes left behind by the strict WorkerStatus contract are
  complete again, the email-account fixture no longer sends the removed
  `scan_interval_seconds`, and the four contract tests dropped by merge
  2d8f17cb are restored. The Agent Cron spec is revised in place for the
  service-command execution form and the paused-route Attention rule.

- 2026-09-10 (round 3, subagent-verified): the WeChat reply path and a test
  regression.
  - The WeChat/Codex decision parser (`app/codex_decision.py`, used by
    `WechatDecisionRunner`) extracts the `AgentEnvelope` from fenced or
    prose-wrapped agent messages through the shared
    `agent_message_json_objects` extractor (last object first); a candidate
    that looks like an envelope but violates the schema raises the
    field-level `ValidationError` and gets the single same-session correction
    turn instead of being accepted by the lenient envelope-like fallback
    (now reachable only with `allow_legacy=True`). `_decide_routed` attaches
    `raw_output` to `RoutedResultValidationError`, so the correction prompt
    can list `- <field.path>: <msg>` problems (paths and validator messages
    only, capped) and render the contract from
    `AgentEnvelope.model_json_schema()` instead of a hand-copied hint that
    had drifted (missing `oa_approval`, `reply_text_ref`, OA action types).
    MiniMax's fenced but valid correction turns (agent runs 9576/9581) had
    been rejected for the fence alone, and one envelope lacking
    `audit.confidence` (9586) had been accepted.
  - The WeChat consumer (`app/wechat/consumer.py`) shares the DingTalk
    worker's outage gate (`app.worker._is_runtime_outage_error`): a decision
    turn that could not enter a route, or whose last live route failed on
    capacity/transport with every other route paused, defers as
    `runtime_provider_unreachable` with a per-turn backoff, hands the attempt
    back, writes no `reply_attempts` row and no Attention item.
    Authentication, result, process and `STOP_WITH_ERROR` failures stay
    bounded by `max_task_attempts`. Decision turns are numbered from the
    persisted Consumer runs of the generation (any terminal run advances the
    turn; only a running run keeps it), which also removes a silent requeue
    loop where a retryable `STOP_WITH_ERROR` or a stale-claim recovery
    re-derived the same turn forever.
  - `tests/test_agent_cron_seeds.py::test_seed_is_disabled_when_exact_repository_revision_is_not_loaded`
    had a stale baseline since merge 2d8f17cb (repository import now adds a
    child config with the email-classifier binding); the test compares
    against the post-import config. No runtime change.
  - Three `tests/test_codex_decision.py` command-shape assertions assumed the
    codex command ends with `--cd <dir> -` / `--image <img> <session> -`;
    since the service MCP manifest is spliced into every routed command
    (2026-09-09) they check the option pairs instead of the tail.

- 2026-09-10 (round 2, subagent-verified): five more Attention root causes.
  - A provider outage discovered only after entering the last live route
    (that route fails on capacity/transport, e.g. `codex_provider_overloaded`
    on `codex_oauth` while `codex_api` is paused) is now treated exactly like
    `runtime_unavailable`: work items and DingTalk reply tasks defer with
    backoff under `runtime_provider_unreachable`, attempts are handed back
    and no per-item Service error is recorded. The classification lives in
    `app.worker._is_runtime_outage_error` and is shared by `app/cli.py` and
    `app/worker.py`; authentication, result, process and capability failures
    stay bounded. Previously 54 `task_agent` Attention rows and reply tasks
    383510-383512 ended failed this way.
  - The task-agent parser distinguishes "no `TaskAgentDecision` JSON" from
    "decision object found but schema-invalid" and reports the pydantic
    field errors of the last candidate (path + message only, never the
    model's values). The correction prompt lists those problems plus the
    rules MiniMax breaks most (`null` for string/object fields, project
    fields outside `project`, `skip` when nothing changes, `update_project`
    needs a stable id and `project.memory_context`). Runs 7460/7472/7475/7491
    had returned complete decisions with `owner_evidence: null` and were
    reported as "no JSON found", so the correction turn resent the same
    object.
  - Meeting alignment's schema correction turn now actually fires:
    `parse_meeting_alignment_decision` raises the typed
    `RoutedResultValidationError` instead of a plain `ValueError` (which the
    router recorded as terminal `runtime_result_invalid`; 15 MiniMax runs,
    zero correction attempts). The repair prompt collapses per-index topic
    errors and de-duplicates before its cap, and both prompts embed the
    `MeetingAlignmentDecision` JSON schema derived from the model, because
    third-party providers ignore `--output-schema`.
  - The OKR-review (`structured`) `AgentEnvelope` correction prompt names the
    concrete field problems of the last JSON candidate and restates the
    contract from `AgentEnvelope.model_json_schema()` instead of quoting a
    4000-character excerpt. (The WeChat reply path parses in
    `app/codex_decision.py`, not here — fixed separately.)
  - The scheduled-task scheduler no longer records a `Service error` when an
    event is skipped because the task's runtime route is merely paused or
    unprobed (typed per-route reason classified with the router's
    `route_unavailable_code`); the `skipped` run row stays and a warning is
    logged. Missing capabilities, authentication pauses and an unconfigured
    runtime id still enter Attention. Task 4 had produced one row per hour
    during the outage.

- 2026-09-10: the email consumer loop defers a task whose context load hit
  a transient mailbox/network failure (IMAP TLS handshake timeout,
  connection reset, imaplib transport errors) with backoff for up to five
  attempts (`email_provider_transient:<type>`) instead of failing it
  terminally as `email_consumer_runtime_error:TimeoutError`; a task
  superseded mid-turn by a rerun or stale-claim recovery is left to its new
  generation instead of being failed.

- 2026-09-10: meeting alignment gets one same-session schema correction
  turn (third-party providers ignore Codex's output schema); the correction
  prompt lists the exact `MeetingAlignmentDecision` field errors of the last
  candidate. The WeChat `AgentEnvelope` parser skips non-JSON lines around
  the Codex JSONL stream instead of failing the whole result, and the router
  logs the reason behind every `runtime_result_validation_failed` (never the
  raw output).

- 2026-09-10: an evidence-backed `executed` Audit result now takes its
  `external_result.operation_id` from the Audit run itself. The tool receipt
  bound to the run is the evidence; the opaque operation id is service-owned,
  and a model that retyped it (e.g. wrote the action identity instead) used
  to end the task in `domain_continuation_state_invalid`. `executed` without
  any `external_result` is a `codex_result_invalid` correction instead.

- 2026-09-10: email schema v36 finishes the network-policy removal: v35
  rewrote `reply_tasks.trigger_message_json` but left the immutable
  `reply_task_inputs` copy untouched, so every pre-v35 unsubscribe task that
  ran again failed with `email_consumer_runtime_error:EmailAgentTaskConflict`
  (the adapter re-derives the payload and compares it with the input row).
  The email consumer loop now logs the exception message and traceback for
  every `email_consumer_runtime_error:*` (the task row keeps only the type).
  The same loop now reclaims its own orphaned claims before each pass (an
  email task left in `processing` for 10 minutes without a live Agent run,
  or for 60 minutes in total, is requeued as `stale_email_task_recovery`) and
  claims 5 tasks per pass instead of 50: tasks run one at a time there, so a
  restart mid-batch used to strand the unstarted tail in `processing`
  indefinitely, invisible to Attention (61 such tasks were found).

- 2026-09-10: five Attention root causes fixed after the ChatGPT/MiniMax
  outage review.
  - Work items no longer spend their bounded retry budget while every
    runtime route is paused or unprobed: the router marks that state as
    `runtime_unavailable`, and the work-item worker defers the item with
    backoff (attempts untouched, no per-item Service error). Previously each
    outage pass counted as a failed attempt, so items ended in
    `runtime_execution_failed` after three passes.
  - The task-agent, WeChat (`AgentEnvelope`) and meeting-alignment parsers
    share one extractor (`agent_message_json_objects`) that finds every
    top-level JSON object inside an agent message, through Markdown fences
    and prose, and validates the last complete one. MiniMax answers of that
    shape were reported as `No TaskAgentDecision JSON found`,
    `runtime_result_validation_failed` (WeChat) or `runtime_result_invalid`
    (meetings) even when the JSON itself was valid.
  - `execute_audited_email_unsubscribe` binds the Audit's acceptance by
    `action_identity` and executes the Consumer's persisted proposal. The
    model no longer has to retype the proposal byte for byte (missing
    `description`, a truncated digest, or the whole proposal instead of one
    action used to be `unsubscribe_operation_rejected:ValueError`), and a
    rejection now carries its reason in the tool summary.
  - The unsubscribe browser waits up to 5 s for script-rendered page text
    before reporting `email_unsubscribe_page_state_missing`; navigation
    returns at `domcontentloaded`, when such pages still have an empty body.
  - Codex's generic "We're currently experiencing high demand" wrapper
    (a provider 429/5xx, e.g. an exhausted MiniMax token plan) is classified
    as `codex_provider_overloaded` (capacity, failover, route pause) instead
    of `codex_transport_disconnected`.

- 2026-09-09: when every runtime route is paused or unprobed at the start
  of a routed workload (task agent, meeting, classification, workbench), the
  router now reports the outage as a retryable external dependency, so the
  work item is deferred with backoff instead of being failed and surfaced in
  Attention. Authentication pauses and missing capabilities stay terminal.
  The route-unavailability classifier moved into the router and is shared
  with the Agent turn runner.

- 2026-09-09: an audited email unsubscribe Audit turn may report `executed`
  only when `execute_audited_email_unsubscribe` actually ran for that turn
  (a claim or effect bound to the Audit run id). An unbacked `executed` is
  now a `codex_result_invalid` result whose next turn carries the
  `## Result Correction` block, instead of a task that ends in
  `domain_continuation_state_invalid`; the orchestration guard stays as the
  final backstop. The Audit prompt states the rule explicitly.

- 2026-09-09: add Settings → MCP. The page lists every MCP server Codex would
  load for a run (from `codex mcp list --json`, URLs shown without query
  tokens) with a per-server "available to background agents" switch, plus the
  service manifest's own servers with add/remove. The switch writes
  `disabled_servers` into the selected service manifest; service Codex
  commands disable those servers with a whole-table `enabled = false`
  override, effective from the next Agent turn. `cua_repl` (the desktop
  computer-use REPL, which had leaked into audited email turns) is disabled by
  default.
  The manifest is now applied by the runtime adapter to every routed Codex
  command (task, meeting, classification, workbench, probe turns included),
  not only to Consumer/Audit role commands.

- 2026-09-09: remove the dead WeChat producer/consumer loop roles. The
  internal loop now only runs the sender (`_run_wechat_sender_loop`); reading
  is the `wechat-produce-once` scheduled service command and replies are
  consumed through the unified Dispatcher, so the loop no longer marks the
  reader healthy or maps consumer failures. `wechat_loop_names` is gone. Loop
  failures are recorded as `wechat_sender_loop_error`.

- 2026-09-09: run Codex turns on `service_api` routes without the automatic
  reviewer. The reviewer is a call to the `codex-auto-review` model on the
  route's provider; MiniMax rejects it as an unknown model, so every reviewed
  action on the fallback route (the audited unsubscribe tool included) was
  refused "due to unacceptable risk" and surfaced as model-invented error
  codes. `service_api` turns now use `approval_policy="never"` with the
  sandbox intact; `codex_oauth` keeps `auto_review`.

- 2026-09-09: run the WeChat message check as a service command too. The
  catalog gains `wechat-produce-once` (the same pass as
  `app.wechat.cli produce-once`), bound in-process with the legacy loop's
  reader-health semantics: no ready account or an unreachable Reader app
  returns a summary, reports once through the `wechat.reader` health
  component and the error log, requests one Reader restart after three IPC
  failures, and clears on the next successful pass; only other exceptions
  fail the trigger. The seeded `wechat-message-check-v1` task is converted in
  place; an untouched legacy seed (version 1) becomes enabled because its
  disabled state only reflected the Agent form's missing Skill revision,
  while an edited task keeps the user's enabled state. The command returns a
  skipped summary without touching the Reader while
  `CEO_WECHAT_READER_ENABLED` is off. README, the WeChat operations guide,
  the user guide, and the error catalog now describe service command tasks
  and the surviving sender-only loop.

- 2026-09-09: run the DingTalk message check as a service command instead of an
  Agent task. A scheduled task now has a `command` field (schema adds
  `scheduled_tasks.command` and backfills persisted run snapshots). A command
  task names one entry of the service command catalog (`produce-once`, the same
  operation as `app.cli produce-once`); the Dispatcher runs it in-process inside
  the trigger claim and links `service_command` as the trigger execution
  (`dispatched`), or ends the trigger `failed` with
  `scheduled_task_service_command_failed` in Attention. Command tasks create no
  reply task, agent run, or reply_attempt, need no Runtime, Skills, or working
  directory, and are gated before dispatch only by
  `scheduled_task_service_command_unavailable`. The seeded
  `dingtalk-message-check-v1` task is converted in place on startup (name,
  Cron, timezone, and enabled state kept) and its command is immutable through
  the Console API, which now also lists `service_command_options`. This
  replaces the migration-key special case that ran the prompt's backtick
  command as a subprocess and recorded success as `skipped`.

- 2026-09-09: remove the email unsubscribe browser network policy. The
  exact-origin allowlist, private/loopback address resolution checks, provider
  redirect/resource family rules and WebSocket rejection are gone; the browser
  only requires absolute http(s) navigation targets. The policy reference and
  origin references leave the effect identity, task payload, proposal target,
  continuation record and audit binding; email schema v35 re-hashes persisted
  effects without them (updating the claims, continuations, steps and receipts
  that point at those digests) and strips the two policy keys from queued
  email task payloads.

- 2026-09-09: accept `null` as the wire `error_code` for results without an
  error (normalized to the empty string). The fallback model kept returning
  `"error_code": null` even after a correction turn, so the strict string
  sentinel was rejecting otherwise valid proposals.

- 2026-09-09: derive the route-unavailable failure code from the router's
  typed per-route reasons instead of substring matching on the display
  string (the route name `codex_oauth` used to classify a missing probe
  snapshot as an authentication failure). Missing/expired snapshots and
  non-authentication pauses defer the turn as `runtime_provider_unreachable`;
  the Email task loop now requeues deferred orchestration results with
  backoff like the DingTalk worker instead of failing them as
  `email_consumer_runtime_error`.

- 2026-09-09: classify Codex `server_overloaded` ("Selected model is at
  capacity") as a `capacity` runtime failure (`codex_provider_overloaded`).
  The turn now fails over to the next configured route inside the same Agent
  run, pauses the overloaded route until the probe sees it healthy, and defers
  the task when every route is overloaded instead of exhausting same-route
  retries into `codex_process_failed`.

- 2026-09-09: report a schema-violating typed result as `codex_result_invalid`
  with its field locations instead of `codex_result_missing`, and feed those
  locations back to the same role's next turn as `## Result Correction` so the
  retry can repair the wire result rather than repeat it. A turn that returned
  prose without any JSON object (`codex_result_missing`) gets the same
  correction block.

- 2026-09-12: repair legacy `agent_runs` databases that are missing the
  `tool_events_json` column before replaying persisted Agent events. The schema
  manifest now detects the incomplete table and initialization restores the
  empty-event default without affecting existing runs.

- 2026-09-08: register the installed Fxiaoke `sharecrm` CLI in Settings →
  Connectors. The page now reports executable/authentication readiness, current
  CRM user, CLI version, and the read-only status check used by the service.

- 2026-09-08: route main-page Agent turns through the shared Service Runtime.
  Main-page work now shares route selection, runtime-attempt persistence,
  session continuity, failover, cancellation, and native CLI `auto_review`
  with other service Agents; the production path no longer starts the separate
  Workbench Codex runtime or uses approval bypass. Legacy Workbench confirmations
  remain visible as read-only history and cannot execute from the UI or API.

- 2026-09-08: allow `send-attempt` to reopen a `needs_human` result only when
  an explicit reviewed instruction is supplied. The instruction creates a new
  Consumer/Audit revision while preserving the original decision record; sent
  or completed attempts remain non-replayable.

- 2026-09-07: remove the foreground-capable WeChat Sender preparation RPC.
  Actual delivery now owns the one bounded UI activation it needs; an unavailable
  window can no longer leave a delivery queued and repeatedly activate WeChat
  on each sender poll.

- 2026-09-07: align hourly quality-check `needs_human` attention and the
  Workers reply-attempt summary with the stable-business-object current
  projection. Historical attempts remain queryable in History but stop
  contributing to current counts after `business_object_tasks` points to a
  different task.

- 2026-09-07: keep exhausted Audit feedback loops as explicit failures instead
  of synthesizing `needs_human`; human escalation still requires Audit's valid
  high-risk, low-confidence, Skill-gap result and actionable choices.

- 2026-09-07: keep each Agent DingTalk feedback revision's corrected prepared
  message body distinct from earlier revisions, while retaining the stable
  external action identity that prevents duplicate provider effects.

- 2026-09-07: keep an unresolved `needs_human` result visible after its queue
  task reaches `done`. The queue task is closed so workers do not re-execute it,
  while the latest reply-attempt projection remains actionable in Attention and
  in the hourly quality report until a decision or revision resolves it.

- 2026-09-07: make DingTalk meeting-summary delivery resumable across a service
  restart. A prepared delivery now has a stable provider UUID and durable receipt;
  a recovered worker continues that delivery rather than sending a second message.

- 2026-09-06: require every meeting-alignment run to produce one delivered
  summary. The structured decision contract now permits only `send`; business
  group-discovery and delivery problems remain retryable or failed work rather
  than terminal `no_action`; the sole exception is a confirmed deleted Minutes
  source, which has no recoverable content and is terminal `no_action`.

- 2026-09-06: split WeChat Sender readiness into two distinct operations:
  passive `check_readiness` for Tutorial and service checks, and
  foreground-capable `prepare_delivery` reserved for an actual delivery.
  Tutorial verification now reuses its initial passive result instead of
  checking the same Accessibility state twice.

- 2026-09-06: stop the idle WeChat Sender loop from actively preflighting the
  desktop client. It now reads the local `ready_to_send` queue first and only
  performs the foreground-capable accessibility check for an actual delivery.

- 2026-09-06: add sender-local foreground telemetry for WeChat. The dedicated
  Sender records only foreground transitions and its own activation call site,
  with no contact or message content, so any unexpected desktop switch can be
  attributed without relying on operator observation.

- 2026-09-06: make Tutorial's WeChat connection check passive. Connecting now
  verifies the dedicated Reader and Sender without activating the WeChat app;
  its Accessibility permission prompt also reports permission only, rather than
  running a second window check. Only an actual queued message delivery is
  allowed to bring WeChat forward.

- 2026-09-06: make WeChat Sender window checks delivery-scoped. Status polling
  now verifies only the dedicated Reader and Sender helpers; it never probes or
  foregrounds the WeChat window. Accessibility/window preflight may activate
  WeChat only for an actual queued delivery.

- 2026-09-06: stop appending web feedback callbacks to WeChat replies. Personal
  WeChat text messages do not render Markdown links, so new WeChat deliveries
  now keep the configured assistant signature without exposing long internal
  feedback URLs; DingTalk feedback links and local History feedback remain
  available.

- 2026-09-06: restore WeChat preflight activation before retrying an empty AX
  window tree. The Sender now uses the same cross-Space activation path during
  health checks as it does before delivery, preventing Tutorial and Status from
  blocking while WeChat is open on another Mission Control Space.

- 2026-08-31: restore the configured assistant postfix for DingTalk messages
  sent by meeting-alignment delivery and weekly OKR group summaries. These
  two system-generated send paths now use the same idempotent signature
  formatter as ordinary replies, so the postfix is added exactly once.

- 2026-08-30: WeChat Accessibility preflight now opens the running WeChat app
  before raising its process, which switches a window from another Mission
  Control Space into the active Space. Preflight retries activation up to three
  times with one-second settling intervals before reporting the window as
  unavailable.

- 2026-08-31: when a conversation has an unread marker but the unread-message
  response lacks message rows, the producer now reads that conversation's
  recent messages as the context fallback instead of treating the conversation
  as empty. The original read error remains auditable and the fallback uses the
  source message ordering and timestamps.

- 2026-08-30: normalize follow-up times in `Asia/Shanghai` before applying
  work-hour rules, so timezone-qualified model output cannot bypass the same
  business-window validation used when persisting a task-agent decision.

- 2026-08-30: recover two deterministic background-agent validation failures.
  Candidate-interview `no_action` now explicitly overrides the 1:1 meeting
  delivery-target contract, so analysis produces `target=null` and never enters
  message delivery. Task-agent decisions that select `update_project` without
  a stable integer project ID now receive one bounded structured correction
  turn instead of immediately terminalizing the work item; if the ID still
  cannot be established, the corrected decision can skip without creating a
  duplicate project.

- 2026-08-30: allow a resolved user-feedback item to be reopened through the
  existing local, unauthenticated Feedback API with an exact operator-supplied
  reason. Reopen returns only the current projection to pending; the next claim
  creates a new immutable batch and processing round, while prior associations
  and receipts remain readable and cannot satisfy the new round. Resolution
  now accepts only current-round evidence proving the implementation, tests,
  commit ancestry, service restart and new PID, health, authoritative zero
  processing/failed/retryable backlog, and persisted API readback. The change
  adds no new Agent workflow or remote-authentication surface.

- 2026-08-29: ordinary Consumer and Audit turns now receive the configured
  work profile, and profile changes rotate stale Consumer sessions. Audit asks
  Consumer for a replacement when a safe receipt-only candidate does not
  genuinely engage with substantive input; the response itself remains guided
  by the current profile, conversation, and inspected evidence rather than a
  domain template or keyword classifier.

- 2026-08-29: add the local user-feedback processing workflow. Pending
  feedback can be claimed as a deterministic batch, imported into a Workbench
  brainstorm conversation with attempt/run/task references, and resolved only
  after matching commit, test, launchd restart, and `/healthz` receipts are
  persisted. Original feedback comments remain unchanged. See the [approved
  design spec](docs/superpowers/specs/2026-08-29-feedback-processing-api-and-workbench-design.md)
  and [implementation plan](docs/superpowers/plans/2026-08-29-feedback-processing-api-and-workbench.md).

- 2026-08-29: Settings → Connectors → WeChat now embeds the reply-scope
  editor. Saved targets, target search, unsaved-change state, and explicit
  save feedback are rendered in the React page without navigating to a
  separate conversation page. Added JSON target-list and reply-scope command
  endpoints; empty WeChat display names fall back to stable target IDs.

- 2026-08-28: when all runtime snapshots reject a task, force one fresh route
  probe before returning `runtime_route_unavailable`, allowing a recovered
  provider to be used before its previous unhealthy snapshot expires.

- 2026-08-28: prevent the audit console from sending the synthetic
  `oa_pending_scan` conversation id to DingTalk's chat-opening API. Service
  tasks now expose their stored OA detail URL instead of a broken chat-jump
  action.

- 2026-08-28: preserve live OA applicant identity mappings in
  `org_user_profiles` and pass a resolved `openDingTalkId` through the
  applicant-notification context when DWS provides one, avoiding name-based
  target resolution.

- 2026-08-28: make the Consumer and Audit prompts expose only the typed wire
  contract. The application result model is an internal persistence shape and
  is no longer rendered beside the wire schema, preventing Codex from
  returning nested `error` results that the strict transport parser rejects.

- 2026-08-28: recover a typed Agent result from the bound Codex session when
  stdout closes before the terminal assistant response is streamed. Recovery
  is limited to the current attempt's session and transcript range, then uses
  the existing typed-result parser and validation; unrelated sessions and
  malformed assistant messages remain failures.

- 2026-08-27: enabled the explicitly installed WeChat reader/sender channel
  workers in the production launchd environment (`reader=1`, `sender=1`,
  `send_mode=auto`). Workers now remain present while the dedicated Reader app
  is still publishing its ready-account state, rather than being omitted for
  the entire service lifetime because of a startup race. A missing direct-chat
  target is treated as an empty context in strict queued-task reads, so an
  unavailable historical target does not create a false service error or abort
  the worker.

- 2026-08-27: removed the hardcoded `HTTP_PROXY`, `HTTPS_PROXY`, and
  `ALL_PROXY` values from the CEO launchd service, and explicitly clear both
  uppercase and lowercase proxy variables inherited from the login shell.
  Launchd no longer routes the service through the unavailable local endpoint
  at `127.0.0.1:7897`; the service uses the direct network path.

- 2026-08-27: add the `friday_runtime` Agent Runtime route. Friday owns provider,
  model, credential, and protocol selection (including MiniMax Chat Completions),
  while CEO Agent uses the Thread/turn/operation/Artifact HTTP contract. A route
  fallback stays in the same Agent run and preserves its task, generation, and
  proposal/revision relation. Document the required project/auth configuration,
  default synthetic failover E2E versus opt-in live provider E2E, and the stable
  `friday_runtime_unreachable`, `friday_runtime_auth_failed`,
  `friday_runtime_result_invalid`, `friday_runtime_failed`, and
  `friday_runtime_unavailable` failure codes.

- 2026-08-26: aligned task-agent timeout ceilings with launchd (`900s` total,
  `300s` idle) after Codex/DWS reads exceeded the previous `180s` idle bound;
  added recovery for orphaned task-agent runs whose parent input is no longer
  processing.
- 2026-08-26: deferred the typed `external_boundary` field until the autonomy
  policy is stable. Bounded external replies still state the four risk-control
  elements in natural language and remain subject to Audit's full-context model
  review, without blocking ordinary proposals on an extra structured field.

## 2026-08-26

- Require autonomous external-action replies to carry their own risk controls:
  state what the Agent may do now, the concrete risk, what the recipient must
  not do, and what still requires Derek's decision. Audit preserves and
  verifies these boundaries in the exact message body instead of accepting a
  risk only in an internal summary.

- Preserve local evidence paths only in explicit task-result `source` and
  `source_ref` fields; continue rejecting runtime paths elsewhere.
- Keep `dingokr.dingteam.com` in launchd `NO_PROXY` so live Dingteam OKR reads
  use a direct network path even when an ambient proxy is unavailable.

- Remove the Audit-side mechanical CLI contract gate. Audit now reviews the
  business proposal and target semantics; external writes still require the
  execution authorization, typed target, confirmation, and live readback
  controls at the execution boundary.

- Reopen historical direct-message deliveries only when the exact trigger is
  absent from the delivery ledger; group messages now require the canonical
  executable `payload.argv` contract and no legacy capability or payload
  normalization is performed. Add an atomic repair for terminal Audit runs that were persisted
  as `completed` with `side_effect_state=unknown` after an exact absent
  readback, rotating the task into a fresh Consumer generation without
  replaying the old external write.

- Close terminal legacy Audit runs whose trigger was later resolved by a newer
  reply, recording a no-effect supersession instead of leaving
  `side_effect_state=unknown` indefinitely.

- Close the legacy `reply_attempts` row paired with a repaired absent Audit
  run, so the History/attempt view no longer surfaces the stale
  `audit_recovery_ambiguous` decision card after the run and task are settled.

- Allow a strictly read-only Audit reconciliation to fail over from a crashed
  or unclassified provider process to another configured runtime even when the
  original unknown action has only an `item.started` marker and no receipt.

  Recovery skips already-attempted routes when an alternative is available,
  preserves the underlying runtime failure code, and ignores obsolete
  unreviewed commands while reading old session evidence instead of trapping
  historical unknown runs as `audit_recovery_result_invalid`.

- Stop treating provider-specific CLI serialization as an Audit business-rule
  failure. External writes still require the existing effect registry and
  one-shot execution authorization, while exact service-owned feedback links
  remain valid inside a DingTalk message body.

- Fix reaction-only acknowledgments being rejected by Audit when the live DWS
  schema does not expose the registered reaction command. The configured
  readback relation now supplies the reviewed write contract, preventing
  unnecessary Consumer/Audit revision runs. Bump the store schema to
  `2026-08-23.2` for the removed-runtime table migration and align Workbench
  upgrade assertions.

- Restore the configured Agent signature and counterparty feedback links on
  DingTalk messages proposed by Consumer Agent A. The service now prepares the
  executable message text after validating the Agent result and before Audit B
  reviews or persists it, so review, execution, recovery digests, and delivery
  readback all use the same final body. Confirmed delivery rows also retain the
  generated feedback token so later feedback synchronization works again.

- Close expired, effect-free Codex task-runtime leases whose parent task run is
  already terminal. Startup and routine work-item processing now recover these
  abandoned attempts, so a historical `runtime_attempt_active` cannot remain
  permanently open after its input retries under a new task-run ID. Attempts
  that crossed the external-effect boundary remain untouched for reconciliation.

- Add the Agent-run recovery lookup index used by the periodic legacy-delivery
  scan.  The service no longer repeatedly scans the large reply-attempt history
  for every completed Audit run, so an outstanding unknown Audit reconciliation
  cannot be starved by SQLite read/write contention.

- Keep a claimed `processing` task under its active Consumer worker while an
  unknown Audit effect is being reconciled.  A second Consumer loop no longer
  moves it back to `pending` and starves the recovery; true orphaned processing
  tasks remain covered by startup and stale-task recovery.

- Replay every legacy, terminal `audit_recovery_session_missing` delivery by
  cloning its completed Consumer decision into a fresh execution generation.
  The recovered Audit freezes that decision and executes its authorized external
  action with target-matched readback, without requesting a new Consumer
  proposal. Delayed text replays append `原消息生成于 YYYY-M-D HH:MM` and rotate
  an existing idempotency key so the retry is an explicit new delivery. A
  preserved revision-1/2 proposal now remains at that exact revision; a stale
  Audit revision request is retried against the same saved action, and a replay
  without a confirmed Audit effect is reopened rather than being mistaken for
  successful delivery. The delayed-message annotation now updates both
  `payload.content` and `payload.text` contracts, including their executable
  argv and expected readback text. Replay eligibility is independent of action
  type, but an existing `sent_replies` entry or safe persisted execution receipt
  for the same trigger is treated as successful delivery and is not resent.

- Automatically reopen a historical Audit failure exactly once when its
  Consumer parent has a durable proposal and the whole execution generation is
  proven effect-free. The retry reuses that immutable proposal rather than
  regenerating a decision, but still runs Audit's current authorization and
  verification gates before any write. Unknown, started, delivered, or
  receipt-bearing effects remain excluded from this path.

- Update effectful Codex command construction for Codex CLI 0.149: use its
  supported `on-failure` approval policy instead of the removed `untrusted`
  value. OAuth and service-API Audit execution can now start normally while
  retaining automatic review, controlled MCP tools, and one-shot write
  authorization.

- Give isolated Task and Meeting background decisions the same explicit
  preloaded-context boundary as Consumer and Audit turns. They no longer try
  to reopen `AGENT.md` or Skill files through generic `exec`, which had been
  correctly rejected as an unreviewed runtime effect before a decision could
  be produced.

- Permit an unknown Audit run to start its fresh, read-only reconciliation when
  the original provider attempt durably crossed the runtime effect boundary but
  crashed before emitting a normalized tool event. This closes the prior
  `unknown recovery agent run is not safely claimed` dead end without allowing
  any replay or new external write.

- Continue an unknown Audit through its fresh, isolated read-only
  reconciliation even when the interrupted run did not persist a Codex session
  ID. The original unknown effect remains unknown unless readback proves it;
  absence of an old session can no longer prematurely create
  `audit_recovery_session_missing` or authorize a write replay.

- Show a recovered terminal task on the detail page for historical
  `runtime_route_unavailable` and `runtime_unclassified` attempts. The original
  failed attempt remains immutable and visible, while its later completed task
  is shown as the authoritative recovery outcome.

- Let a healthy service-owned Agent CLI route accept an Audit turn that names
  a concrete, persisted Skill receipt. Route selection now advertises receipt
  revalidation rather than pretending every installed Skill is a static
  provider capability; the turn still verifies the exact path, name, and
  content digest before it can act.

- Accept the documented action-free WeChat no-reply result
  (`user_mode: no_reply`, `reply: null`) in strict Codex result validation.
  The parser remains closed to that exact no-side-effect shape, so a reply,
  additional fields, or another mode still requires the normal Agent envelope.

- Schedule an unknown Audit run's bounded, read-only reconciliation from its
  own persisted due time, rather than holding it behind an unrelated ordinary
  reply retry delay. Only the matching current-generation unknown Audit run
  may bypass that delay, and only after its lease is absent or expired; normal
  retries and all write recovery remain unchanged.

- Reconcile unknown DingTalk chat writes from a bounded, target-scoped message
  history read. The service now hashes the approved full message text, retains
  only matching text hashes and completeness/window facts from DWS, and
  deterministically confirms `present` without trusting the model's label.
  Missing content proves `absent` only for a complete query no wider than two
  hours that covers the original Audit start; partial, unbounded, stale, or
  mismatched reads remain `ambiguous` and never authorize a replay.

- Continue unknown Audit reconciliation with the existing capped fifteen-minute
  read-only backoff after a historical attempt or event window is exhausted.
  The worker never replays the original external action; it rolls old
  reconciliation-event detail forward instead of permanently suspending the
  target-matched confirmation loop.

- Avoid full DWS-schema preloading during Agent runtime health checks. Route
  selection now declares the service-owned `agent_cli` transport directly;
  each actual command retains its existing metadata and read/write validation.
  Installed Skills are read through the existing authorized Skill path and
  receipt checks instead of a static route capability list.
- Close an active runtime-attempt record when startup recovery has already
  proved its parent Agent run failed before any external effect. Unknown or
  effectful runs remain untouched for reconciliation.

- Require candidate and hiring reviews to read Xiaoqing's authoritative job,
  resume, interview, and assessment context before escalating the remaining
  sensitive hiring decision to Derek.
- Inject the validated service MCP manifest into Consumer and Audit Codex
  commands while retaining the authenticated Codex OAuth session, and disable
  only user-configured servers not owned by that manifest.
- Keep Xiaoqing in the generated service MCP manifest through its stable OAuth
  endpoint, so candidate and resume requests can read the authoritative
  interview package instead of being escalated because an optional local
  transport command was absent.

- Restore SQLite WAL mode on every service process startup even when the schema
  is already current, preventing a database restored in rollback-journal mode
  from serializing readers behind long-running writers.

- Retry isolated SQLite lock contention in DingTalk reads, meeting consumption,
  and follow-up delivery; record an error only when the same loop remains locked
  for three consecutive attempts.

- Retry transient SQLite contention in WeChat loops and report it only when the lock persists for three consecutive iterations.
- Keep valid unread DingTalk messages when DWS returns an unsupported row in the same unread window, without promoting older read-overlap rows.

- Add an opt-in, synthetic-only live verification suite and staged operator
  runbook for Codex OAuth-to-API failover. Runtime probes and pauses are
  route-scoped; the API credential is process-environment-only and is checked
  against captured output, SQLite, and rendered History. Failover remains
  bounded to proven read-only attempts, while unknown or started writes stop
  for reconciliation instead of switching providers.

- Add a guarded failed-task settlement path for stale or superseded replies. It records an explicit skipped attempt and refuses to close tasks with active runs, delivery receipts, or external side effects, preventing unsafe replay without hiding the audit trail.

- Isolate background Consumer and Audit Codex turns from desktop plugins,
  browser features, session memory, and unrelated user MCP servers while
  retaining the configured model provider and existing Codex login.
- Treat the canonical shared rules embedded in role prompts as already read, so
  background agents cannot fail by reopening `AGENT.md` through native shell.
- Anchor task-agent follow-up rescheduling to the current execution time so a
  delayed or retried work-summary input cannot emit an already-expired due time.

- Reconcile unknown direct follow-up sends with a complete, exact DingTalk
  conversation readback. A matching outbound message now finalizes delivery;
  a complete absence releases the same revision for an idempotent retry, while
  partial or failed reads remain unknown and are never replayed.

- Keep Codex capacity exhaustion recoverable across days. Reply, work-summary,
  and meeting queues no longer spend their business retry limit while waiting
  for capacity; probes back off from 30 minutes to a four-hour ceiling, retain
  the capacity incident through generic process disconnects, and reset after a
  successful Codex turn.

- Resolve the weekly OKR recipient through DingTalk's paginated group search
  instead of the recent-conversation feed. Exact-name uniqueness is now checked
  across every search page, so an inactive but valid management group is not
  misreported as missing.

- Allow a complete weekly OKR manager review up to 15 minutes. The structured
  Codex CLI emits only on completion, so its no-output deadline matches the
  total limit instead of terminating a valid evidence-heavy review early.

- Recover a missed weekly OKR report after the scheduled Sunday window. The
  retry retains the missed Sunday as the report date and week end, rather than
  publishing a partial report for the recovery day.

- Associate work-item execution errors with their exact input and close them
  once that input reaches a terminal state, instead of retaining a generic
  four-hour quality-gate failure after verified recovery.
- Settle legacy unknown Audit runs when an exact channel, conversation, and
  trigger match already has a persisted direct-delivery receipt. Completed
  tasks no longer retain an unresolvable unknown-side-effect warning.
- Atomically finish a pending unknown Audit when its delivery ledger names the
  exact Agent run and operation, while rejecting older-generation or unrelated
  sends. Bound Agent CLI command output below the Codex MCP transport limit so
  oversized reads return a valid `agent_cli_output_limit_exceeded` receipt
  instead of truncated JSON that appears to have no receipt; operators may then
  reopen an effect-free failed Audit turn without rotating or replaying its
  proposal.
- Recognize `doc info` on the same document node as the live readback for a
  controlled `doc +move`, so a completed document move can reconcile from its
  persisted digest instead of exhausting retries as unrelated evidence.
- Fix meeting-alignment jobs created during the settling window so they become
  claimable when their eligibility time arrives, even if discovery does not
  encounter the same meeting again.

### Runtime deployment

- Persist the production release checkout as `CEO_SERVICE_ROOT` in the main
  LaunchAgent. Reloading the job can no longer silently fall back to the
  developer checkout after inherited shell variables are cleared.
- Recover terminal native-Codex authentication failures only after a fresh
  `codex login status` succeeds, and only when the original task has no delivery
  ledger, unknown effect, execution receipt, or started WeChat delivery. The
  original message is requeued without replaying a prior external action.
- Keep group sends out of the direct-message recovery path. A group-send ledger
  can no longer close an unknown Audit run through a direct-delivery shortcut.
- Allow a suspended Audit run to be closed from its requeued `pending` task
  after a structured live reconciliation confirms the original effect. The
  closure remains generation-bound and rejects active work.

### Weekly OKR reporting

- Bound each manager score to the configured deadline or five minutes,
  whichever is sooner, and stop waiting after 90 seconds without Codex
  output. A failed score now cancels queued managers instead of allowing the
  executor to continue launching the full roster; valid per-manager caches
  remain available for the next deduplicated run.
- Run scoring with the dedicated weekly-OKR prompt and schema only. It no
  longer inherits the interactive message-consumer contract, which requires
  unrelated memory and Audit steps before it can return a report.
- Use an isolated Codex CLI configuration for scoring, so an unavailable MCP
  plugin cannot prevent a read-only report from returning its final JSON.

### Material reading and local parsing

- Treat URL-only Markdown images, including presentation avatars in quoted or
  coalesced messages, as unreadable text metadata rather than required image
  attachments. Native DingTalk media and download-code images still require an
  authenticated local file and fail closed when one is unavailable.

### Audit visibility

- Keep each approval History card anchored to its newest persisted Attempt,
  ordered by creation time and ID, so filtering, pagination, attention, and
  recovery reflect the current workflow state. Resolve the separate business
  outcome from confirmed evidence across every Attempt in that OA process,
  without N+1 reads or trusting generated action labels. Add a system dark-mode
  palette for History text, approval pills, and filter controls.
- Require both Consumer and Audit `needs_human` results to include two to four
  actionable choices. Persist those choices on the History item itself so
  post-completion conflicts and non-Agent recovery paths remain actionable even
  when their original Agent run was already successful; missing legacy choices
  fall back to safe re-verification or stop-without-action options.
- Show an active work item's persisted summary in Workers Attention instead of
  its opaque internal source reference, while retaining the source type and
  underlying error state for diagnosis.
- Fall back to an active work item's persisted title before its source
  reference, so queued AI minutes never expose raw structured payloads in
  Workers Attention.
- Include failed WeChat deliveries in Workers Attention. Pre-send failures now
  state that no message left the service and require a fresh target check,
  rather than exposing only an internal error code.

### Task-agent recovery

- Align task-agent follow-up prompts with the persisted participant contract:
  every draft now requires a non-empty set of live-resolved stable user IDs,
  and unsupported drafts are omitted instead of failing the complete work
  summary before any external write. Owner evidence now repeats the assigned
  stable ID and name, so valid first-pass decisions do not need a broad repair
  read merely to satisfy persisted identity validation. The prompt names the
  project, TODO, and follow-up evidence paths explicitly, rather than relying
  on the model to generalize that contract.
- Allow a required live DWS read up to three minutes without Codex JSONL output
  while retaining the five-minute total task-agent cap. This avoids falsely
  terminating material-backed decisions during a slow read.
- Keep task-agent output on its native `TaskAgentDecision` contract instead of
  injecting the message-consumer envelope. Bound a stalled task run to five
  minutes total or 90 seconds without output, and stop automatic requeueing
  after the configured transient retry limit so unavailable Codex runs cannot
  consume the work queue indefinitely.
- Preserve the initial task-agent receipt when a proposed owner lacks a stable
  identity, then make one bounded repair pass using live directory evidence.
  If the owner remains unresolved, retain only an unassigned project update and
  omit owner-dependent TODOs and follow-ups instead of failing the work item or
  sending a message.
- Require every non-discard task decision to call `memory_recall` when it is
  available, while retaining live DWS reads as the proof of current state.
- Define the task-agent's memory-tool-unavailable receipt value in the prompt,
  so a completed tool-discovery check can continue with recorded live evidence
  instead of failing on an undocumented output-contract mismatch.
- Route a stable owner whose evidence omits the same identity fields through
  the bounded owner-repair decision, rather than failing before persistence;
  unrecoverable owners still remove owner-dependent TODOs and follow-ups.

### Test reliability

- Isolate CLI default and task-maintenance tests from developer environment
  variables and the current calendar date, so local full-suite results do not
  change when a batch limit is configured or the weekly OKR window is open.

### Audit reconciliation

- Treat `chat-id` and the read-side conversation identifiers as the same
  DingTalk conversation during controlled Audit readback matching. Event-limited
  unknown runs now receive one evidence-only recovery pass before suspension,
  preventing a completed multi-action approval from accumulating retries when
  its source-chat readback uses a different canonical identifier label.

- Redact every failed outbound chat-send command before persistence, and record
  direct-recipient rejection as an explicit no-delivery terminal result so an
  inactive recipient is not retried or reported as an ambiguous service error.

- Close delivery-ledger-backed native `chat +dm` Audit recoveries without a
  duplicate external send, and terminate authorization waits immediately when
  DingTalk supplies no actionable scope to request. Authorization waits with a
  valid scope retain their retry accounting and bounded retry limit.
- Restrict that recovery to the original single-chat recipient and reject
  duplicate controlled writes in one Audit turn. Ordinary transient deferrals
  still refund their claim attempt; authorization deferrals do not.

- Close an unknown Audit run directly when every approved controlled write has
  a completed lifecycle and a target-matched post-write readback. This avoids
  indefinite reconciliation caused by a malformed recovery summary while
  retaining command, target, and readback checks before any terminal state.
- Register DingTalk reply and TODO-update readback pairs in the effect contract,
  so verified `messages-reply` and `todo task update` operations can close a
  recovery without weakening target matching for other commands.
- Require Consumer A to resolve low-consequence operating choices from focused
  memory context, the applicable Skills, and live evidence before escalating.
  The Consumer session contract now fingerprints this instruction so prior
  sessions cannot silently continue under the old escalation rule.
- Retry an Agent-run write transaction when SQLite reports a short-lived lock,
  so lease heartbeats do not interrupt a no-effect Audit turn during concurrent
  queue activity.
- Treat a bounded internal preparation action for an already-confirmed event or
  tracked commitment as low consequence when it cannot alter the work's scope,
  timing, owner, or business meaning.
- Make Audit B honor the authorized minimum reversible path for low-consequence
  choices, so it does not require an earlier message that repeats the same
  routine decision.
- Fix audit validation so a valid parsed native command is normalized to its
  controlled CLI contract instead of being rejected because the Consumer used
  a non-canonical capability label.
- Include every current `needs_human` trigger in hourly quality attention, so
  the repair heartbeat must inspect and explain its concrete action instead of
  reporting only an aggregate count.

- Registered the current direct-message send/read pair for audit reconciliation,
  while retaining target-scoped matching so a read from another recipient cannot
  confirm or suppress a pending delivery.
- Applied the same delivery-ledger recovery to persisted legacy direct-message
  actions, so a missing local delivery record requeues a new generation instead
  of attempting an unnecessary external reconciliation.
- Restored omitted direct-delivery ledger rows from the original Audit run's
  validated controlled receipt, while keeping recovery-only authorization
  checks restricted to recovery execution.
- Finalize an unknown Audit run from that restored ledger when it contains one
  matching direct-message action, avoiding a second model reconciliation or
  duplicate delivery; multi-action and non-direct work still requires normal
  reconciliation evidence.

### Material reading and local parsing

- Made the default downloaded-material reader detect OOXML workbooks by their
  file content, so extensionless downloads no longer fail after being treated
  as UTF-8 text.
- Added bounded PPTX text previews and fixed Audit parent validation after a
  retrying Consumer run, so a successful retry can continue into Audit.

### Skill-first Agent runtime

- Added seven distributable CEO business Skills for message triage, calendar invitations, document review,
  meeting work, mail review, personnel communication, and the combined task extraction/follow-up lifecycle.
- Consumer A now discovers and reads business and operation Skills dynamically. Audit B rereads the same
  Skills from verified completed tool-event receipts before reviewing or executing a candidate.
- The exact installed business-Skill catalog is now part of Consumer A's developer-level protocol, and a
  Consumer session rotates when that protocol changes. This prevents a turn from returning before any
  business Skill was read without introducing a service-side domain router.
- Corrected Consumer/Audit instructions to use the current nested proposal, feedback, external-result, and
  reconciliation fields while retaining the wire contract's top-level error fields. Audit results now fail
  closed when the required Consumer Skill receipts were not reread.
- Removed business keyword routing and service-side material interpretation from the documented architecture.
  The service transports references and exact read commands; Agents decide what evidence to read and how it
  affects the task.
- Kept OA, interview, and OKR logic in their existing specialist Skills instead of copying those rules into
  the CEO general prompt.
- Kept detailed Skill/tool audit in native Codex session JSONL and existing run/attempt/receipt persistence;
  no parallel Skill audit database is introduced.
- Added ownership-safe installation of the seven managed Skills under `~/.agents/skills`. User Skills under
  the same root are preserved, and no user Skills are installed under `~/.codex/skills`.
- Updated the native Skill-runtime fixtures to advertise their two MCP tools as read-only and non-destructive,
  and added live coverage for a three-message mail thread plus a full Consumer/Audit calendar dry-run.
- Expanded the sanitized Skill-runtime comparison matrix from 11 to 19 cases. The added cases cover
  authorized personnel delivery, the create/follow-up/complete work lifecycle, OA approve/return/reject
  decisions with applicant notification, and read-only recovery when an external side effect is unknown.

- Clarify reconciled invalid `needs_human` projections as technical failures in Attention, so malformed historical decision payloads cannot be mistaken for live human authorization requests.
# Unreleased

- Let permission retries use the exact verified legacy OA material-access
  comment receipt when its candidate predates `purpose_output`; ordinary
  comments still cannot authorize a permission retry.

- Count live dispatcher leases, meeting preparation and claimed meeting delivery
  in the deployment quiet gate, including before an Agent runtime is created.

- Avoid reading title-discarded group rosters for transcript-only meeting
  audiences. Preserve sendability-first selection, authoritative attendee
  coverage ordering, and full evidence checks on every retained candidate.

- Isolate weekly OKR member collection and terminal result-validation gaps with
  system-owned UID binding and full-roster unscored sections. Shared or untrusted
  source failures still block publication. Require verified period/objective-list
  source receipts; never manufacture zero scores or reuse another quarter. Keep
  raw diagnostics private and preserve scoring, cache, leases and delivery keys.

- Add a shared Consumer/Audit message-audience contract for discussion and member
  responsibility evidence, audience-specific multi-action plans and no split-message
  self-delivery. Saved custom rules retain the fixed contract. Historical risk guards
  and System receipt/recovery semantics remain unchanged. Native audience evaluation
  is a separate release gate; this entry does not imply installation or delivery.
