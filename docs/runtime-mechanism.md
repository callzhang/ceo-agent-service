# Current Runtime Mechanism

### 本人交接选项与反馈闭环

任何 `handoff_*` 交接在显示给本人前都必须有 1 到 3 个当前事项选项。本人可以选择一个，也可以填写自定义处理要求和反馈。系统保存选择或文字的原始内容，使用现有人工重跑入口建立新的执行代次，并把反馈作为下一代 Agent 的输入证据。选项只影响当前事项，不会未经单独确认改变可复用规则。交接源 Attempt 保留历史事实，后续代次按正常 Consumer、Audit、执行和回执流程推进，防止重复发送。
交接必须以 target 的会话 ID 和消息 ID 指向原钉钉消息；evidence_refs 建议写 `message:<message_id>`，只写消息 ID 也接受，不因写法不同拒绝。

安装向导和组织通讯录缓存分别由各自的存储模块负责。运行时 Skill 的配置版本、启用绑定和加载回执由 `app/runtime_skill_store.py` 管理。调用沿用原 Store 接口及连接和事务入口。

恢复选项、现有专用命令和待关注状态见 [任务恢复与 Attention](recovery-operations.md)。

> 本文只放现行合同。已退役／历史章节和日期化迁移实施记录原样存于 [archive/runtime-mechanism-superseded-notes.md](archive/runtime-mechanism-superseded-notes.md)；新增日期化变更说明写完即并入对应现行小节，不再堆在文件顶部。

## 数据库结构与迁移合同

标准 schema 声明只按“无／有 Email migration ledger”两种语义缓存，容量保持两项。无参和显式 `email_ledger=False` 共用同一项，避免等价调用互相驱逐后反复重建参照 schema。真实数据库仍按原有文件身份及 SQLite schema cookie 失效规则读取结构并作完整比对；DDL、替换文件、备份恢复、版本与缺失对象的检查不变。

非 Reply 的通用 Action 写入按真实 `actions` 表声明固定可写引用列，复用 SQLite 自身的参数化语句缓存，避免每种动作的列清单重复编译相同约束。每次仍按与 INSERT 相同的 SQLite 表名解析顺序读取当前声明；仅原 `_kind_references` 指定的引用执行原有父身份转换，其余已声明引用列保持原默认 NULL，payload 中同名业务值不提升为父引用。必需但缺失的引用列仍保留在 INSERT 中，由 SQLite 报错，不静默丢弃。公开 ID 分配、writer lock／事务、`INSERT OR IGNORE`、`RETURNING`、FK／CHECK／唯一性以及 Schema 均不变；没有缓存校验结果或增加 SQLite 缓存容量。

Attempt HTML／JSON详情只接受当前公开Attempt ID；不再把Actions物理ID转换成公开ID或重定向。History链接沿用公开身份。旧service-bugfix候选的生产／查询入口及DTO已退休，其唯一历史记录保留在原存储中，不形成当前待执行任务。同步outbox与跟进回执的应用读取只保留真实运行调用；单元测试使用测试目录内的当前投影窄查询，不在应用中保留测试专用DAO。 Run 按原生 ID 读取；memory 写入事件保留现行写入与重建，测试按当前投影读取。同步和任务投递的测试造数放在测试支持层，不保留测试专用应用写入口。

Derek于2026-10-24批准分阶段退役历史迁移链：部署路径 `prepare_database_schema_release` 只处理当前 Store／Email 版本、Store `2026-10-30.1`→`2026-12-16.1` 的 business/task kind 枚举退役迁移（见下），以及仅 Email 变化的发布；其他版本一律以 `Store schema release needs a verified inverse for this transition` 或 `unsupported current Action source schema; explicit paired release required` 拒绝，较旧提交不再有自动逆迁。部署进度 DAO（`ExistingSchemaUpgradeStateStore`）只接受 Email 账本版本 52／53／54，Email 51 及更早的账本报 `unsupported committed Email schema role`。

Derek于2026-12-16批准通用数据结构方向："应该做到非常通用的数据结构，不至于一个新的 connector 或者渠道就要改 schema"。第一步（`app/business_task_kind_enum_release.py`，Store `2026-10-30.1`→`2026-12-16.1`）去掉了 `business.record_type` 和 `tasks.kind` 上封闭的 `CHECK(... IN (...))` 枚举，改由 Python 侧 kind 注册表把关：`business` 的非 candidate kind 走 `app/business_legacy_fields.py` 的 `CURRENT_BUSINESS_FIELDS`，candidate kind 走 `app/business_candidate_definitions.py` 的 `CANDIDATE_KINDS`（两者已存在，未新增）；`tasks.kind` 新增 `app/task_entity_storage.py` 的 `TASK_KINDS`，在 `create_task()` 里校验。每个现有 kind 的生成列、按 kind 的 CHECK 校验块、索引、外键、触发器全部保留不动——只去掉了那两条总览式枚举 CHECK，和 `delivery_channel` 列（`4f9a58288`）的先例同一思路。之后新增一个 kind（或连接新 connector/渠道）只需要在对应 Python 注册表里加一项，不再需要动 DDL 或走一次 schema 迁移。

发布门禁和安装用同一把仓库互斥锁（`GitRepository.mutex`）。拿到锁后先检查生产是否已被别的发布推进，再对待发布的精确提交运行测试。通过结果记录在服务数据库同目录 `deploy-gate-passed/<sha>.json`，包括提交、时间、选择项数和测试摘要。同一提交重试可复用通过记录。测试失败、超时和检出失败均不写入通过记录。

门禁通过 `tests.support.gate_collection` 复用本次不可变检出副本中原生目录收集器的子节点。逐文件的相同目录枚举只做一次，文件选择、参数化、Package 初始化和夹具仍保留原生行为；错误继续抛出，不缓存测试结果或放宽门禁清单。目录枚举缓存只存于当前 pytest 进程中的收集器，跨提交／进程不复用。回归覆盖原生目录枚举次数、完整用例 ID／顺序、包级夹具、未选文件不执行及收集／断言失败传播；正式门禁仍执行全部选中用例并保持 600 秒／2 GB 限制。

正式部署在一个 pytest 进程中执行 `tests/deploy_gate_cases.txt` 指定的关键用例，覆盖发布、回滚、数据库兼容、队列保留和发送去重。进程继续受 600 秒／2 GB 约束，失败或中止拒绝发布。广覆盖回归由 GitHub Quality CI 分片执行。IMAP 慢速 TLS 响应回归在会话初始化后开始测量，继续断言命令本身受 120 毫秒总时限约束。

功能门禁用少量合成记录复现反馈不在通用列表首屏的场景，验证批次详情仍返回该项已保存的摘要。

反馈批次的规模验证通过 `python -m tests.performance.feedback_batch_scale` 单独运行。它在临时 SQLite 中批量造数，用 10,001 条较新的合成反馈验证真实的 10,000 条列表边界，并报告造数和批次详情请求各自的耗时。常规 pytest 收集和正式发布门禁均不运行此项。

测试空库模板同样适用于带普通关键字选项的 Store／EmailStore 构造；复制模板后仍由真实构造器原样接收选项并验证 schema。各测试使用独立数据库，模板只减少重复 DDL，不跳过校验或调整测试预算。
清单缺失或为空、运行超过 12 分钟（`TEST_GATE_TIMEOUT_SECONDS`；测试进程自身另有 10 分钟和 2 GB 上限）、或无法检出该提交，同样拒绝。失败时保留日志并在报错里给出路径。`--restart` 不运行新代码，不受此限。实现见 `app/deploy.py` 的 `require_green_suite`。

正常空库直接建立当前声明；运行时只接受真正空库或精确当前声明冷启动，缺表/列/索引/触发器及版本混合均在修改前拒绝，不自动补表或回填。 Email 分类、退订与学习读取直接使用当前表和 Store 方法；无 Run 的直接回执仍可展示，已审计 lineage 仍核对绑定；没有激活模型、训练快照或扫描进度时保留各自的空值或不可用状态。Store-first 可暂缺 Email 账本；Email 构造器只在准确状态下建立账本与首次默认配置。验收和边界见[Phase 1 生产验收](action-entity-production-acceptance.md)。
当前验收见[运行时声明清理验证](archive/records/runtime-current-schema-validation.md)。历史 GPT-6 原生链路证据见[此前发布验收](archive/records/database-gpt6-release-validation.md)。

Action Entity Phase 1 已部署，当前生产即使用统一 Action owner：`actions` 的 `_kind=70` 保存共同 Action，`action_receipts` 保存逐次 provider/execution 事实，`action_observers` 保存多个 Run 的观察关系，typed identity map 保留精确旧身份。创建、CAS 领取和结果更新由 `app.action_entity_storage` 提供，调用方持有事务。生产读回、准确退休清单、copy 容量结果和剩余路线见[Phase 1 生产验收](action-entity-production-acceptance.md)。
字段映射见 `docs/action-entity-field-map.json`；`docs/action-entity-target.sql` 是初始字段合同夹具，当前完整 Store/Email 目标声明见 `docs/action-entity-current-target.sql`。

Meeting 的业务结果由 `task_results` 中的 `(task_id, result_kind)` 唯一持有。局部结果更新使用一次明确指向该主键的 UPSERT：首次插入使用现有默认值，已有行只更新本次提供的结果字段，不覆盖其他已保存的消息、发送回执或日历结果。专业运行详情与副本验收通过原生 `runs.id` 和 `run_provenance` 读取，不再使用旧 Run 容器的 writer／projection。

Reply Attempt 的摘要与独立原因使用当前同一 owner 编码；相同文本不重复保存，空字符串不同于缺省引用。完全一致的 session/start/end 三元组只引用精确的终态 Run，其他三元组保留在 Attempt。读取通过当前固定投影按类型解析引用，保留原 TEXT／INTEGER 比较亲和性与 BLOB／非数字值；没有按旧 schema、route 或历史类型回退。条件更新在原有事务／CAS 内还原旧事实后修改，再归一存储，仍只执行一次实际 Action 更新。Email、定时和消息三种编排终结调用都传一个最终摘要与 Run 身份；不重复传送 Run 的来源字段。

直接 Email Action 的 classification、account 和当前 operation 参数由精确不可变 Plan 持有；共同 Action 不存这些重复字段。Action JSON 对象键顺序不是业务事实。已完成的 Store29.2→30.1 转换器及其专用夹具／工具随发布窗口退休，运行时初始化只接受当前声明。

业务会议总结的私聊显示名由当前名册提供。仅在显示名去掉标点和空白后唯一匹配、且稳定用户 ID 一致时，Consumer 才采用名册原显示名。普通私聊与敏感附录均使用这条规则，继续由现有目标校验和独立 Audit 审核。

当前 native `tasks` 表的 `kind` 合同包含八类：`reply`、`work_summary`、
`meeting_alignment`、`okr_review`、`okr_analysis`、`workbench_turn`、
`email_classification` 和 `feedback_processing`。Task 的生命周期
字段与 `parameters_json` 由 `tasks` 持有；Reply 输入由 `task_inputs` 持有，
WorkSummary、Email classification、Feedback processing 和 Workbench turn 的
类型化明细由各自 owner 表持有。原来源类型及迁移结构不是当前运行时 kind 或
兼容层。当前字段、约束和类型定义见 `app/task_run_entity_definitions.py`.

截至 2026-10-25，Task/Run 统一已部署并构成当前生产运行时。当前部署和证据边界见
[业务模型当前进度](business-model-execution-progress.md)。

## 运行角色

钉钉引用回复的发送与只读对账统一使用持久触发消息的原生 `open_conversation_id` / `open_message_id`，队列 `conversation_id` 可为同一会话的读取别名，不用作供应商发送身份。两条路径都核对已审核动作目标、原触发消息 ID 和单聊/群聊类型；错消息、错会话或类型不符时在调用 Sender/供应商前拒绝。已精简输入沿用原消息 ID 的现有原生读取与发送者、时间核对，不重新猜收件人。

钉钉精确原消息读取保留原生 `senderId`；需要恢复引用回复身份时，在当前账号通讯录中以稳定 ID 唯一匹配真实 userId/openDingTalkId，姓名仅作为查询条件，不能按同名第一项选人。已经保留的未压缩输入在回复前使用同一解析方法。缺少稳定身份、匹配歧义或字段冲突时在供应商消息调用前拒绝，并明确记录未派发；System 保留脱敏后的原生错误详情，供后续纠正与对账，已开始发送的错误仍按原规则处理。

恢复面板也提供原钉钉回复核对。选项只在历史 Audit 能唯一绑定原动作时提供。提交沿同一只读核对流程。

History 的只读 `retry` 可显式绑定 `action_attempt_id` 和当前 `execution_generation`，对旧版原生引用回复的发送者预检故障保存对账。它要求旧 Consumer/Audit 均完成且候选摘要匹配、原动作/原任务/原目标一致、原执行无供应商回执，并从该 Run 绑定的原生调用记录提取真实 Original trigger，证明原调用缺少回复必需的发送者 ID。重新精确读取的原消息须与旧输入的稳定发送者、时间和全文一致，当前账号完整窗口必须证明原审核正文零命中。事务内再次比较任务和旧回执后，沿原动作账本记录 `confirmed_no_effect`，保留旧错误、原输入摘要、原审核和读回证据；不改 Task 终态或旧执行失败、不构造 Sender。缺输入、已有发送、身份变化、不完整读回、在途任务或历史风险拒绝均不恢复。之后只有重新形成并审核的原业务候选才可继续派发。 已结束的同一任务也可核对旧动作，原 Task 终态及字段保持不变；不能仅因 Task 为 done 就视为提醒送达。

钉钉文档在审核后派发前复核来源时，忽略读取响应的顶层 `logId`。它由钉钉为每次读取请求分配。文档节点身份、标题、链接、正文及其他响应字段仍逐项比较，真实变化继续触发重新审核。原始审核候选、来源快照和审核摘要保持原样。

钉钉 reaction 读回的 `replyUsers[]` 是显示名/昵称，不是组织 userId。执行器通过当前目录搜索，按完整姓名或昵称唯一解析到稳定 userId 后与当前账号比较；原消息 ID 和 emoji 仍须精确匹配。无法解析或同名歧义时保持未确认。核对已有 reaction 仅调用读取，不重复添加。

两角色都可通过 `read_dingtalk_group_members` 读取精确群 ID 的 DWS 真人/机器人
成员桶和原生有界自动分页结果；调用方检查 complete、hasMore、buckets 和 failures。
`read_dingtalk_user_profiles` 按已验证的组织 userId 批量读取原始资料，不进行姓名搜索
或身份补全，并保留原始组织字段和空资料；title 必须由真实返回证据确认。群 openDingtalkId
不能直接传为组织 userId；姓名搜索只发现候选，须按稳定 open ID 关联后才能读企业资料。
工具在 Consumer/Audit 的实际目录及原生 CLI enabled_tools 中一致注册为只读，Audit
仍没有写能力。本修复仅补齐读取能力，不新增成员变化门禁或来源绑定策略。

微信 Reader Skill 的 `status`、`read-recent` 和 `produce-once` 都必须显式接收调用方提供的
绝对服务数据库路径，并原样传给受控 IPC CLI。缺少 `--db` 时在启动 IPC 前拒绝执行，
不能从工作树的 `data/` 推断生产账号就绪状态。该路径修正不改变 Sender、目标选择、
外部回检、发送授权或历史投递状态。

运行时发送工具拒绝 `provider_risk_rejected` 时，服务保留该错误代码并停止自动重试，
不将其降级为通用可重试失败或改成 `needs_human`。恢复必须先取得知情授权或形成实质更安全的
候选，再按原业务身份经过正式审核、外部回检及投递流程；不得换工具绕过拒绝。

失败 Reply task 的 Attention 保留当前执行代最新 run 的原始诊断：优先 `source_code`，
否则 `code`，并展示来源及「Agent 说明」`reported_summary`。因此已保存的
`provider_risk_rejected` 不会只剩通用 `agent_reported_failure`；这些诊断不是外部效果证明。
旧代或无法解析的诊断不替换任务错误；读取不修改状态或恢复边界。
Attempt 停止原因的 `sentence` 优先使用本次失败已有的 `reported_summary`，没有说明时回退到错误码的解释。
通用失败文案只说明处理未完成。重跑等操作由现有操作入口展示，运行时拒绝仍显示具体处理方式。

日报的 task-bound `consumer_document_write` 回执除报告文档和 provider 写入结果外，还原样返回
已从目标知识库完整目录解析出的 `folder` 元数据。Consumer 使用其中 provider 实际提供的
`url` / `docUrl` 完成日报文件夹链接要求；服务不由 node ID 拼接 URL，也不为返回该元数据
新增写操作。provider 未提供链接时仍保留缺失事实。周报回执、审核和消息投递边界不变。

通用文档写入采用 DWS 原生 `doc create/update`，成功返回 `ok=true/status=success`、provider 写入回执、文档身份及正文 SHA；`readback=null`，不输出内容核验结论。自动正文读回、格式比较和读回产物生成已移除。JSONML 输入解析、revision 检查及版本保存保留，未执行或提交状态未知仍抛出错误，不自动重写。创建后目标解析失败保留已执行的写入回执及解析错误。Agent/Audit 仍判断业务目标是否达到，执行状态不明或具体内容有疑问时可使用既有读取入口调查。

所有系统业务审核项必须对应实际系统任务及其当前业务实例；工具或接口存在不构成审核需求。没有对应系统任务就不设置该业务的系统审核项。当前对应关系见 [系统任务与审核范围](audit-task-scope.md)。小青面试与提交由 Derek 在个人对话中处理，不属于本次后台系统审核范围。扫描、下载和登录命令沿用既有技术结果验证，不因这条范围规则新增 Audit 回合。

Consumer 的原生输出合同不接受 `source_bindings`；来源值由服务在准备候选时从当前任务和原生读取中采集并覆盖。这些已绑定的原始来源值是内部证据，原输入包含凭据不再单独导致候选失败；凭据检查仍覆盖 Agent 编写的回复、提案／动作参数、其他结果字段和来源标识。原始来源的结构与嵌套 JSON 深度仍按原阈值独立检查，超限继续报告来源无效；总编码大小、本机路径及既有反馈链接格式校验也保持原样；来源身份和内容变化仍通过原复核触发重审。此边界不授权把来源凭据放入任何外发正文或动作，也不改变独立 Audit、System 执行和回执规则。

Consumer 负责业务准备和完整候选，Audit 只读审核整份候选，系统执行已持久化且审核通过的完整结构化动作。所有 Consumer 入口共用同一条行为指令：不直接向外发送消息或邮件，也不直接执行审批；返回结构化决定或候选，由服务处理外部效果。Audit 的角色规则逐项核对外发候选的收件人/目标、内容、证据和任务范围；候选文本不作实际执行或送达证明，Audit 不发送或执行任何动作。若来源或任务明确要求只要草稿或由用户发送，Audit 退回或拒绝拟发送消息、邮件的候选；其他有效结构化外发提案也只能由 System Executor 在 Audit 批准后执行，只有服务回执证明外部效果。Consumer 保留报告、文档准备能力，不自行执行提交审核的受控动作；没有新增 update_daily_report 动作。Email 退订保持独立的系统直接流程。该指令不构成工具或凭据的强制权限隔离。

离职当前审批节点按 People Skill 判断是否同意离职及离职时间；普通逐项签收、账号和资产交割按既有后续办理阶段处理。
已核实责任人的具体确认可作为该事项的证据；仅影响当前决定的实质矛盾或适用规则明确要求的缺项进入补正。
新的审阅轮次绑定更新后的冻结 Skill，历史退回记录和他人当前节点不因规则更新重新执行。

OA 的可配置 Audit 第14条只引用当前任务绑定的业务 Skill 与通用 OA Skill：业务 Skill 提供判断条件，通用 Skill 提供证据、评分、阶段和动作映射。卡片的 partial 标记或缺少单独动作列表本身不构成本单规则缺口；真实材料、制度和授权缺口仍按适用 Skill 处理。已解决的问题不因旧规则重新打开；只读及终态任务不得由该条额外产生评论、通知或审批动作。默认种子更新不覆盖已有自定义文件；本次已获明确授权的线上第14条通过现有 Audit Rules 设置保存，其余自定义条款保留。
OA Attention 只保留独立审核明确交给本人作业务决定或认证的当前节点；审核结果为 `no_action`、等待申请人/主管/HR/来源更新的事项继续保留在 OA 和 History，但不投影为本人 Attention。

Consumer 的普通工具工作不因写入而自动进入系统动作审核。任务绑定的本地文件由
`consumer_artifact_write` 写入 `/tmp/ceo-agent-service-task-artifacts/<task_id>/<execution_generation>`，
Consumer 与 Audit 可用 `read_task_artifact`、`list_task_artifacts` 读取当前代材料；Audit 没有写工具。
恢复材料与清单共用同一文件范围。只复用旧代顶层普通文件，跳过工具工作子目录，不递归复制，符号链接仍按原规则拒绝。
清单只列文件名并流式计算 SHA-256，单个文件超过正文读取上限仍可列出；正文读取继续受原有大小上限约束。
任务处于 `pending` 或 `processing` 时保留文件供恢复和审核。定时任务失败后保留其 task-bound 工件；
同一 Task 经正式重跑并切换执行代次时，Consumer 将旧代文件复制到当前代，当前代仍有独立写入围栏，
已有同名当前代文件优先，源代文件不移动。任务进入 `done`、`needs_human` 或 `skipped` 后清理所有代次；
非定时任务的失败清理保持不变。Consumer 与 Audit 运行指令均要求把 memory
作为耐久参考区、禁止把临时代码、测试、数据库、日志、下载、截图、缓存、草稿、中间结果或单次运行
工件存入 memory，临时文件只使用 task-bound `/tmp` 工作区；有价值的最终材料仅在已有授权目的地按主题
归档。部署前遗留的 workspace 工件会在任务下次读写时迁入 `/tmp`，终态清理也会清除尚未访问的旧位置。
`consumer_document_write` 处理当前 scheduled 任务产物和显式文档目标。工具返回的 provider 回执与提交正文 SHA
记录普通材料写入，不是已审核消息或 OA 动作的 System 回执。原生 V8 可调用具名工具和计算，
Codex Consumer 可在 task-bound `/tmp` 工作区进行原生代码执行；Audit 只读。实际不可用的工具应如实报告，不能伪造执行。
系统注册且需要审核的动作仍只由 SystemExecutor 执行。Consumer 的结果解析只验证严格 wire，
不再对整份文字扫描“已发送”等完成短语；历史事实和本轮工作由完整来源及真实回执支撑，
摘要不会生成 candidate execution、外部动作回执或 sent_replies。此规则不改变已有运行时风险拒绝、
授权缺失或历史拒绝不可重放的处理。

Codex 的运行适配器不再注入 `features.apps=false`；新建和续跑都沿用本机连接器配置，随后由角色边界决定可用范围，Audit 仍显式关闭 apps 和浏览器。配置继承不证明连接器已经安装、登录或能读取某个账号，必须以真实工具返回核实。

Codex 适配器把 `Failed to refresh token` 加上 `session has ended`、`invalid refresh token` 或 CLI 实际输出的错误码 `invalid_refresh_token`（下划线写法，2026-11-08 Attempt 17030）判为 `codex_login_required`：属认证类失败，暂停该路由并允许 failover。漏判时它会落成 `runtime_unclassified`，同一路由上白白连续失败 4 个 turn。

Codex Consumer 的工作工具面不是白名单（Derek 2026-10-24）：`make_role_agent_command` 对 Consumer 不再强制关闭
`features.apps`、`features.plugins`、`features.remote_plugin`，也不再关闭 `~/.codex/config.toml` 里的其他 MCP server
或限制它们的工具，而是沿用本机 CLI 的配置，并对这些 server 设置 `default_tools_approval_mode="approve"`
（Audit 的 `approval_policy="never"` 下否则工具会被拒绝）。仍然关闭的是：服务 MCP 清单（Settings → MCP）的 `disabled_servers`、桌面控制类 server（`computer-use`、`computer-history`、`cua_repl`，代码常量 `CONSUMER_ALWAYS_DISABLED_SERVERS`）、
`multi_agent`、`computer_use`、`in_app_local_automation` 等原生功能。Consumer 的 `browser_use`、`browser_use_external`、`browser_use_full_cdp_access` 和 `in_app_browser` 沿用 CLI 原生配置；显式传入的 `-c` 值保留，未传入时不注入覆盖值，新建和续跑命令行为一致。可继承功能（包含 apps/plugins）的显式参数同样不被清除。原生浏览器权限仍由宿主运行时决定，配置存在不证明已取得浏览器或账户访问；Audit 继续关闭浏览器，电脑控制类 MCP 的禁止列表保持不变。Email 退订仍由系统独立执行器负责，不因 Consumer 浏览器配置变化而重试或改变回执。读取 Figma 这类外部信息属于处理过程中的工作工具，不走提议；
只有发消息和发邮件等需要 Audit 的终态动作走 typed action，该约束仍是提示词约束（Consumer 不得经 shell 的 `dws` 发消息、发邮件）。
Consumer 现有 Node REPL 的 `js`（包含原生浏览器调用）按工具设置 `approval_mode="prompt"`，覆盖普通 MCP 工作工具的默认 approve，由 CLI 原有自动审批处理；没有自动审批的路线仍为 never，不静默放行该工具。服务不创建或启用缺失、被 manifest 禁用的 Node server；Audit 继续关闭 Node 和浏览器。浏览器可用性以原生探针或任务工具返回为准，不以匿名远程渲染器的结果替代本人会话。
Audit 的命令不变：仍关闭上述功能；服务清单中的 MCP server 全部可用，写入类工具按名称禁用（`AUDIT_DISABLED_MCP_TOOLS`：Codex 用 `mcp_servers.<name>.disabled_tools`，Claude 用 `--disallowedTools`），不在服务清单里的继承 server 仍强制关闭。新增写入工具必须登记到该表，否则 Audit 可调用。
Runtime Context 对没有 `enabled_tools` 限制的 server 声明 `mcp__<server>__*`（全部工具，参数以本轮工具 schema 为准），不再逐个枚举。

要求修改 CEO Agent 服务本身的请求（例如「请磊哥修一下分身」，任务 15810）不是回复或 Agent 能完成的事。`ceo-message-triage` Skill 规定 Consumer 只回复一次，引导发信人用回复末尾的「👎 需改进」反馈链接提交，使其进入用户反馈流程；会话里已有这条回复时用 `no_action`。同一 Skill 的 Audit 解释把这条回复（或之后的 `no_action`）视为已满足请求，不得因服务尚未修复而退回，重复发送同样的指引属于重复。

微信统一路径阶段 1（Derek 2026-10-24，微信 Consumer 与其他频道使用相同工具面）：Consumer 与 Audit 的 `agent_cli` 读取工具新增 `read_wechat_messages(limit)`，读取当前认领的微信任务自己的会话（最新消息在后，链接带文章正文）。工具不接受会话参数，会话 ID 和单聊/群聊类型取自认领任务，任务不是微信频道、执行代变化或没有就绪账号都会拒绝。微信目前仍走自己的流水线，所以只有微信任务才会用到它；其他频道的任务调用它会得到「不是微信会话」的拒绝。

Codex Consumer 命令按当前 `consumer_purpose` 选择 general/OA 原生输出 Schema，并在模型输出后
把动态 JSON 键值条目无损还原，再交给现有严格 wire/Pydantic 解析器；OA 动作仍按原有
action-specific target/payload 合同校验。已完成运行结果的 schema identity 绑定实际提交的 Schema
字节，避免用旧自由格式结果恢复新原生格式运行。Consumer 的 Codex 与 Claude 原生 schema 路线不再把同一份 Pydantic wire schema 重复放进服务 Developer 文本；Friday 无原生 schema 的路线仍保留完整文本，Audit 输入不变。预览及运行快照使用同一路线装配。所有 Consumer 继续共用“不得直接发送对外消息、邮件或执行审批”的约束。

Codex 的 Consumer 和 Audit 共用原生结果解析入口。最终文本有 JSON 语法错误时，入口用已有的 `robust-json-parser` 定位唯一完整对象，把原文交给同一个 Pydantic 解析器。无完整对象、有多个对象或对象本身语法无效时，沿用原有结果失败处理。业务判断、审核与 SystemExecutor 外部动作流程沿用原契约。

通用 Consumer 的 `plan` 在原生输出中仍需完整 `payload`。通过动作合同校验后，若它与生成的 `proposal` 在完整 JSON 中一致，候选只在 `proposal` 中保存这份计划，`purpose_output` 保留用途、原因、目标和证据引用。JSON 有差异的 `plan` 与其他动作继续保存原 `purpose_output.payload`。服务预备后的最终正文在 `proposal` 中送审和执行，完整来源绑定、凭据校验和 64 KiB UTF-8 候选上限沿用现有规则。历史候选继续按原样读取。

Consumer 新结果中的每个 proposal action（包括 needs_human 选项内的 plan）都必须使用 `docs/system-action-contracts.md` 注册的 capability/operation pair。typed-result parser 在 Audit 前拒绝未注册 pair，并交由现有同会话结果修正处理；历史已持久化候选保持原样读取。该校验只确认动作名称已注册，不改变 Audit 判断、System Executor 分派或外部动作授权。

Consumer 的动作专属合同在 `target`、`payload` 各自字段上校验，嵌套错误保留完整字段路径和数组位置，例如 `payload.remark`、`payload.actions.0.payload`。既有有界重试收到这些路径与合同说明，不包含被拒绝的输入值；原生 Schema、合法输入范围及审核、执行规则不变。钉钉消息类动作（`reply_to_message`、`send_message`、`send_group_message`、`send_direct_message`）必须在 `payload.content`（或 `text`、`reply_text`）带非空正文，否则在方案校验时退回 Consumer；不发消息就不提消息动作。

Codex Audit 原生输出 Schema 的每个 `decision.anyOf` 分支都会为 `outcome` 同时声明字符串类型和固定值。虽然通用 JSON Schema 允许只写 `const`，Codex 的结构化输出校验要求显式 `type`；省略会在模型运行前被拒绝为无效 Schema。

绑定 `dingtang-okr-review` 的 Consumer 读取当前评分详情并提交 `dingtang-okr/score_kr` 候选，不直接运行评分脚本或写入接口。该动作走现有候选、Audit 和 SystemExecutor 执行记录；服务通过
现有 Ego Lite 应用中已登录的标签调用页面原生 API。只读入口返回周期、当前批次、目标、
评价人及登录用户的评分详情；写入前核对周期列表与批次名称、详情中的周期和目标、
KR 评分配置，以及登录用户与候选评价人一致。页面的 `makeScore` 只接收目标和 KR 记录，
按登录用户写入当前批次；写入后逐项回读同一周期、批次、KR、评价人、分数、评语和完成状态。
页面的评分详情与评分提交请求使用原页面认证，只对这两个端点将 `X-Space-Id`
置空；其余页面请求不改。只读详情的提供方对象错误保留数值 code 与消息，经既有
凭据脱敏后返回，不泄露 traceId；读取成功不产生评分写入回执。
不确定回执只允许只读 reconcile；不能因进程恢复重新提交 `makeScore`。

启动恢复只会保留满足当前 Consumer 结果合同的待选决策。旧式 `requested_input` 或缺少可复用规则选项的候选仍可在 History 只读查看；若它仍占据当前、经 Audit 批准且未选择的投影，`reconcile_invalid_needs_human_projections` 会把当前 Attempt/Task 投影转为 `failed`、清空可执行选项，并保留原候选、Audit 与 run 原文。之后须由正常 Consumer/Audit 闭环生成普通回复或向来源人追问；该对账不发送消息、不执行当前分支，也不把失败伪装成完成。有效的 task-class 规则问题保持 `needs_human`。

若 DingTalk trigger 引用了一条本服务通过 provider 成功发送状态回读确认的 Agent 消息，系统将该关系作为结构化输入来源传给 Consumer；模型不得将其续接/恢复任务升级为 `needs_human`。此判定使用 conversation、quoted message ID 与发送回执的对应关系，不根据正文里是否有 AI 签名做字符串匹配。Consumer 结果校验和 Audit 对同一当前任务上下文独立执行该限制。

通用消息受众契约由 Consumer/Audit 共用的固定审核规则注入，已保存或空的自定义规则均不会
省略该契约。候选应依据相关群讨论、完整当前成员、稳定身份及当前 title/职责判断实际内容
的披露范围；职位只是证据，不是自动授权，私聊也不自动安全。同一受众适合全部内容时保持
单条消息；确需不同受众时沿用既有多动作候选，各自保存准确正文、目标与 action identity。
拆分后的私聊只能发给已核实的对应人员，不能发给 principal 自己或其已验证别名、默认抄送
自己或把自己作为未知对应人员的兜底；另行明确要求给 principal 的报告不受此拆分约束影响。
每个动作独立核对既有回执并恢复未完成结果；拆分不得绕过历史运行时风险拒绝。这是准备和
审核规则，不是新增发送器，不以 prompt 注入成功替代原生业务验收或生产回执。

Consumer 的未审核外部效果检测只把写入操作的 provider 回执视作副作用；
群消息列表中的 `conversationMessagesList[*].messages[*].openMessageId` 是历史消息身份，
不能据此判定 Consumer 发送了消息或阻止后续安全恢复。检测只读取 provider 的
`data` / `result` / `provider_result` 结果封装中的回执，MCP `content[*].text` 与
`structuredContent` 先按传输封装解码；正式发送工具的 `provider_result.result.openTaskId`
同样保留为执行证据，不递归
业务正文、历史消息样本或其重新组织后的预览。拒绝结果不作为已接受的效果，真实
发送结果继续保留回执的出现顺序并去重。这是诊断证据边界，不改变审核、发送授权或恢复规则。

规则问题也先经过 Audit。Audit 检查：适用规则是否确有缺口、规则/代码/Skill/记忆/会话/读取是否可自行解决、当前事实是否应由来源人补充、是否把技术失败或当前实例决定伪装成规则选择、上下文和理由是否充分、2–4 个规则选项是否互斥可行且确有差异、每个执行分支是否完整并有依据。仅当前版本 approve 后才进入 `needs_human` 并通知；审核通过不等于业务 done。

Attempt 详情仅在当前状态要求人工决定，或该候选已有历史选择时显示人工决策依据；未选择且已失效的旧候选保留在历史数据中，但不再向用户展示为当前待决定事项。

多动作按声明顺序执行，前置结果验证后才执行依赖动作。每个阶段是一份新完整候选和审核，`stage_index`、`predecessor_review_id` 绑定前一已完成阶段的回执；阶段上限独立于每阶段最多十次内容反馈周期（`MAX_CONTENT_FEEDBACK_CYCLES`）。Consumer wire 仍携带这两个字段，但解析器用编排器提供的当前阶段绑定覆盖模型回传值。Audit 返回后的同阶段修订保留原阶段和原前置审核；其 immediate parent Audit 审核上一份同阶段候选，候选 lineage 仍关联前一阶段 Audit。只有前一阶段审核通过且动作回执已验证，编排器才允许下一阶段。候选存储按现有契约验证非空的前置 Audit Run ID 是否对应同一任务/代际、前一阶段、批准结论和已完成动作回执；迁移保留的历史候选 JSON 与摘要不改写，关系读取 native adopted result 外键。

Audit 返回或拒绝后，Consumer 必须提交当前阶段的完整修订候选。服务从当前编排上下文绑定 `stage_index` 与 `predecessor_review_id`，模型复述错误不会将候选误判为跨阶段或错误前置。返回反馈不会推进阶段；仅当前阶段审核通过且其动作有已验证的完成回执，后续阶段才会开放。候选的阶段、前置审核、代际及执行验证仍由服务严格校验。

主页面 `/` 只是同一 Service Runtime 的一个输入和展示入口。失败页保留路由的具体错误码，按本轮持久化原生调用展示失败类别和完整轨迹链接；历史读取不改写原始错误或失败状态。未关联原生调用时使用工作台自身的错误码，不复制原生 stdout/stderr。此投影不改变执行时限、自动续接或重试预算。页面 turn 使用 `workbench`
workload 进入 `RoutedCodexExecution`，共用模型路由、会话、runtime attempt、失败切换和 CLI
原生 `auto_review`；页面不启动自己的 Codex runtime，也不定义独立审批策略。
旧版确认记录只读，不能从页面或 API 恢复执行。

模型路由的名字：只有 `codex_oauth`、`claude_oauth`、`friday_runtime` 三条内置路由名字固定；其余
路由（含名为 `codex_api`、`claude_api` 的）都是添加的线路，由 `CEO_RUNTIME_<名字>_*` 描述、可改名，
运行时规则按路由种类而不按名字判断（详见 `docs/architecture.md` 的「Agent Runtime 路由模型」）。
内置 Codex OAuth 路由默认使用 GPT-6.1 Terra（`gpt-6.1-terra`）。显式配置的
`CEO_CODEX_MODEL` 优先，控制台保存后经主服务重启生效。
添加的 Codex 路由可设置独立的 `REASONING_EFFORT`（`low`/`medium`/`high`/`xhigh`）；
留空沿用全局 Codex 默认值，任务本轮显式指定的值仍优先。路线改名和删除会同步处理此设置。
旧的 `CEO_CODEX_API_*` / `CEO_CLAUDE_API_*` 在服务启动时由 supervisor 先行一次性迁移，名字不变，
迁移前备份 `.env`。添加的线路改名由服务端一次完成：先在一个数据库事务里改定时任务首选线路、可派发的
定时运行快照、会话续接、线路暂停和能力快照，再改 `.env`；运行尝试历史保留旧名。重启后生效。

## 标准生命周期

Dingteam OKR 的会话过期和权限错误保持真实失败状态并立即出现在 Attention。页面提示恢复登录或读取权限，并可从详情查看原错误。

已知外部错误使用原代码和其写入方采用的分隔符匹配。单条判断和 SQL 筛选共用同一个定义，避免具有相似名字的新错误被当作已登记的外部失败。

会议消息已确认发送、日历摘要失败且已有下次执行时间时，History 显示「消息已发送，日历待更新」及重试时间。未投递的已审核方案显示待发送。当前来源登录或授权失败的说明优先于原审核摘要。

失败回合保留原始错误码以及由运行时类型得出的失败类别。新出现的未知错误码保留为未分类。适配器已判定认证失败时，路由器仍可按能力尝试其他线路，回合最终失败后不再以普通任务重试重复提交。

```text
pending -> processing -> done
                     -> failed
                     -> needs_human
                     -> skipped
```

- `pending`：已持久化，等待执行。
- `processing`：正在执行，或正处于“审核 Agent 要求修改、执行 Agent 重跑”的反馈闭环中；
  闭环期间任务始终停留在这个状态，不切到单独的“待反馈”“待修正”状态——修改请求记在
  `AuditAgentResult.feedback`（`rule`/`observation`/`requested_revision`），修正次数记在
  `proposal_revision` 计数器上。
- `done`：逻辑完成且结果已持久化。
- `skipped`：判定为不可执行或不必执行，主动收口，不再重试。
- `needs_human`：当前完整 Consumer 规则问题已通过 Audit，只等待对适用于这一类任务的 2–4 个规则选项作出反馈。选项必须标记 `applies_to=task_class`，不能要求 Derek 决定当前具体事项；当前事实问题应由 Agent 通过普通、安全的 proposal 处理。历史问题和未经审核的 Consumer 输出不能作为当前人工待办。分数是结果分类的硬门槛：信息完整度低于 0.5 时先 ask-back；否则只有高风险且置信度低于 0.5，或规则覆盖低于 0.5，才可能进入 `needs_human`。
- `failed`：执行、依赖、解析、状态转换或外部系统最终失败；必须保留失败原因和阶段。

钉钉原消息若要求代读、转发或使用他人的一次性登录验证码，Consumer 可提交 `handoff_authentication`，附同一触发会话和消息的证据。独立 Audit 批准后，服务以无外发动作结案，并在 Attention 显示「待本人处理」。投影仅取当前执行代的最新结果，已有发送回执的历史消息不会重新挂起。仅提及验证码、普通报销和账号权限咨询继续按原消息分流处理。

群里直接告知本人或分身迟到、暂离或请假时，Consumer 用原消息提出一次简短文字回复，例如「收到，注意休息」。已有表情仍需确认是否有文字回应。等义文字已发时收口。群回复只用群聊上下文，和原 OA 的办理及通知独立进行。

钉钉催办明确要求本人审阅并回复已核实的原邮件，邮件尚未处理且当前任务没有邮件回复能力时，Consumer 使用 `handoff_email_approval`，引用原触发消息和原邮件。沿用现有的审核后内部交接，Attention 和 Attempt 详情显示「待本人处理」。它无外发计划，也没有审批回执。原邮件已经回复时用普通 `no_action`，真实读取失败继续保留各自的错误。 多条钉钉催办经审核后都明确引用同一邮箱和原邮件 ID 时，Attention 仅保留最新的未处理提醒。引用多封邮件或没有唯一原邮件的事项继续独立显示，每条原始处理记录保留在 History。

Consumer 先按对应业务流程完成 Agent 能做的取证、草稿和已授权动作。点名本人、共同分工或仍未办完的工作沿原流程跟进。协作者已接手的事项按原分工继续跟踪。只有当前确有一项由本人拍板的具体决定，才用 `handoff_principal`，说明已准备的材料、要决定的内容和依据。 “对方说需要本人审批”只作为线索，不能单独触发交接。服务必须以实时来源核对开放状态和当前节点归属，并确认存在具体的人工作出决定边界或决定性读取阻塞；能按适用 Skill 自行判断的事项继续推进。 当 Agent 已在处理该事项但因可由催办人补正的材料、权限、接口或外部依赖遇阻时，Consumer 在原会话说明真实阻塞和下一步补救，不生成 `handoff_principal`；补救完成后沿原任务继续。Audit 独立核对原消息及适用规则，确认该决定仍未作出且确实归本人，才在 Attention 显示「待本人处理」。本机提醒只显示通用标题，点击可查看原消息和审核说明。重新执行同一已交接任务沿用原提醒，已有发送回执的事项不再提醒。本人在原渠道处理明确交接的剩余步骤。原消息明确要求处理 OA 审批本身、且能核实唯一 OA 流程时，审核候选可绑定该流程。一个已绑定流程只保留一条聊天待办，若当前已有对应 OA 待办则优先显示 OA 入口。OA 扫描在原流程明确终结，或在流转中查到本人唯一已决定的原节点时，仅追加本地交接收口证据。流转中的收口要求钉钉确认节点所有人和同意或拒绝结果、决定时间不早于原消息、同一流程未出现新的本人待办（含暂停节点）。查询失败、身份不符、证据不明确时保留提醒。后续重新轮到本人时，由当前 OA 节点继续提醒。旧交接可通过 `reconcile-oa-handoffs --bind ATTEMPT=OA_PROCESS` 绑定审核候选中唯一的 OA 引用。旧审核只引用消息时，可指定 `--source-message MESSAGE_ID` 回读同一会话中被引用的原消息，并核对唯一的钉钉 OA 流程链接。已人工核实确为同一个待办、且审核记录有共同原消息的通用聊天催办，可以通过 `reconcile-duplicate-handoffs --replace OLD=NEW` 保留较新的提醒并记下关系。多条同类消息仅因标题接近时仍独立保留。Attention 和详情页的「关闭提醒」只关闭本地待本人处理提醒，详情页可附备注，关闭后可撤销。手动关闭与原系统核对共用历史记录，记录来源、时间和处理依据，原任务和执行结果保持原样。同一 OA 流程或原邮件在关闭时已经聚合的提醒一起关闭，后续新提醒仍可显示。失败队列与当前 OA 审批节点沿用各自的状态。详情页可按已绑定的 OA、邮件、会议纪要核对，也可补充钉钉听记链接。邮件须回读同一完整会话且最新回复确实来自本人已发送邮件；纪要须晚于原提醒且明确记载同一事项已经处理。邮件和纪要的正文只交给本机 Apple Foundation Models 的设备端模型核对。设备端模型选择能证明已办结的原文段落，服务保存该段原文，再次读回源记录核对版本，并且只关闭仍符合本次核对的当前提醒。设备端模型不可用或证据不足时可继续手动处理。定时 OA 扫描结束后附带核对一条已有原邮件或听记链接的提醒，轮流推进。

审核批准交接时检查风险和选项。审核退回或拒绝时，保留对原候选的反馈和字段断言校验。交接本身的缺陷由执行 Agent 修订，避免对同一候选反复重试审核。

Attempt 详情的顶部操作区和状态标签使用同一个当前展示状态。本人交接提醒仍打开时显示「待本人处理」和现有提醒操作，关闭后才按当前终态显示「无需操作」。Agent 提案、审核结果和历史重试继续按各自记录显示。

单条钉钉消息的执行结果为 `external_action_uncertain` 时，当前运行以执行器记录的供应商错误和待核实结果结束。正式恢复使用同一动作及其回执；旧的 Consumer 核对轮给出 `no_action` 时，仍按原执行记录展示待核实结果。钉钉引用回复仍按同一会话、原引用和发送身份在完整窗口内找唯一匹配。反馈区完整等于已审核的后缀时，换行差异不影响匹配，回执摘要使用实际读回的正文。

服务捕获内部 Python 名称错误并定位到服务源文件时，将原错误和缺陷位置在同一事务入队。运行时、来源、未知外部效果等失败的原记录继续参与既有恢复和关注规则。旧自动队列项若无缺陷证据且尚无修复执行意图，结束其修复分支并保留原错误。已领取的修复及用户反馈路径沿用已有流程。

Attention 只在该服务错误绑定的自动代码修复回合已入队或持有效租约运行时暂缓提醒。回合停止、租约失效或回合完成而源错误未结案时，关注条目再次可见。修复 PR 状态不证明业务恢复。

会议日历摘要续办读取原活动，按完整摘要区块确认写入。响应中断后，若原活动已经包含本次摘要，补记日历已更新而不再写入。日历失败次数和下一次执行时间同事务保存，并使用独立的现有重试上限。耗尽后保留消息回执，停止日历自动重试。

支持原生 IMAP MOVE 的移动和移至废纸篓动作，在发出命令后遇到异常时使用同账号的只读会话核对。目标文件夹唯一匹配、原文件夹无同一邮件时写入真实回执及新位置。服务端明确拒绝且只读查询证明邮件仍在原 UID、目标文件夹没有同一邮件时，原动作按既有预算自动续办。命令响应不明确、目标多重匹配、两处同时有记录或无法核对时保留待核实，停用该次失败的自动写入重试。重启接管尚未记录结果的移动时也只执行核对。

已读、重要标记与标签在 STORE 应答丢失、写后核对失败或进程中断时，下一次领取只读原邮件的当前状态。满足目标时记录 `reconciled_state_readback`。已验证 DWS 移动的后续已读及重要标记使用同一 DWS 回执核对，满足目标时记录 `dws_reconciled_state_readback`。DWS 的 `mail message batch-update` 每次领取最多调用一次，写入超时后由 Worker 只读核对。归档沿精确 MOVE 读回核对。未能证明目标状态时保存 `state_readback_unresolved`，暂时性读取失败只消耗原预算重读，预算用尽或状态仍无结论时保留待核实。读回的事实和原写入尝试分别保留。

会议发送在目标已绑定后先记录该准备动作的派发边界。遇到响应中断时保留审核计划和各目标回执，从原派发时间对原目标读取完整消息窗口。唯一匹配才补记回执。尚未查证的目标不重发。有原生预检拒绝证据时记录同一派发确认未发生，再由原投递队列按预算续办。

统一恢复入口的会议核对使用最新处理 Run、原投递键和原回执版本，调用现有的单目标投递证据读取。它返回本次查询确认的结果。历史单聊若缺少审核决策中的稳定收件人，恢复入口返回暂无选项。自动投递队列独立负责日历续办。已有原日历证据时可选择「继续更新原日历」。确认原目标回执后，事务内绑定原始目标键、已发送正文及当前日历进度，再由现有队列处理日历。

派发故障以 `agent-cron-dispatcher` 持久组件状态和同一故障时间识别。该条目的受影响列表复用 Reply 和 Scheduled Execution 派发器的到期条件，仅包含未被领取的任务。组件故障按一项计数，关联任务可展开。当前组件成功恢复时，单项失败继续按各任务的当前状态与回执计算。通用线程心跳只刷新存活时间。采集到组件真正执行成功的检查周期后才清除该次故障。当前配置的所有模型线路均有有效暂停记录时，Attention 汇总为一条线路故障，并关联等待线路的当前回复任务。任一线路恢复可用后撤下该条，仍需动作核实的任务继续根据各自回执展示。

Attempt 详情以当前执行结果显示状态。当前没有失败且此前自动修复以「无需代码变更」结束时，诊断保留在当前结果下方，可展开查看。当前仍失败时，自动修复诊断保持可见。

对于钉钉消息生产或补查生成的任务，手动重跑时，新执行代按原生产任务当前绑定的 Skill 重新冻结快照。原始钉钉消息、来源调度记录和原提示词继续保留。原生 Consumer 使用与结构化动作定义一致的已提交 JSON Schema。

### 失败与人工决策通知

钉钉常规消息轮询和补查按触发消息携带的原生会话 ID 与消息 ID 创建同一 Reply Task。钉钉标记为 `reply` 的引用回复有正文时，按普通文字消息进入处理，以回复为唯一触发和回复目标。钉钉返回的被引用消息 ID、发送者及正文随触发消息一起呈现，保留原始引用关系。近期上下文仅含实际读取的会话消息，被引用原文若出现在实际会话流水中仍保留。被引用内容不可见时仍可处理回复本身，空白引用回复沿用通知过滤。历史别名重复可用 `POST /api/console/history/tasks/{task_id}/reconcile-dingtalk-duplicate`，绑定明确的 `successor_task_id`。要求旧任务无自身执行证据、两条输入的原生触发一致、当前账号能精确读回原消息，以及后续同一候选通过独立 Audit 并有同一 provider 任务当前送达回执。落盘前重查两条任务和回执，在事务内保存对账证据并结清旧任务。原失败 Attempt 保留，入口只读钉钉，不调度发送。对账同时绑定旧任务执行代次和最新 Consumer/Audit Run。启动投影保留同一旧 Run 已核验的结案，仍按新 Run 或新执行代次记录其失败。

`failed` 和 `needs_human` 都使用同一条通用本地通知链路，不按业务频道假定目标是钉钉。通知携带当前
`attempt_id`，点击通过 `/open-attempt` 打开对应审计详情；若存在已打开的 CEO 页面，由 Service Worker
导航到 `/attempts/{attempt_id}`，否则由本机通知回退直接打开该详情页。钉钉会话只能作为额外上下文入口，
不能成为邮件、听记、任务或其他来源通知的唯一点击目标。

`audit_revision_exhausted` 的钉钉回复任务，在同一会话读到发送者身份已验证、非当前用户且严格晚于失败时间的新消息时，
自动以该批消息身份生成一次新的执行代次。当前用户自己的消息和缺少发送者身份的记录不触发重放。相同来源修订幂等；
只有旧任务仍为该错误、代次未变、没有活跃 run、发送回执、
受控动作执行回执或 provider 风险拒绝时才入队。失败后没有新来源不重复空跑；已发送或风险拒绝任务不自动重放。

OA 扫描按已验证的当前用户 ID 归属待办，任务节点凡未处于终态（包括 `PENDING`、`IN_PROGRESS` 和
无状态记录）都作为未完成节点，不只识别 `RUNNING`。来源不完整或所有者无法验证时，不把本地状态当作审批完成。
如果失败回复的当前代次审核候选指向精确 OA 流程和任务，扫描器只有在实时详情同时证明流程及该任务节点均为
终态后，才记录外部读回证据并以代次 CAS 将该回复任务收口；OA 仍待办、ID 不匹配或读取失败都保留原状态。
Attention 只投影当前未解决状态。OA 审阅以 `no_action` 收口、内部 Attempt 记录为 `skipped`，或本轮仅完成留言时，最近一次钉钉待办核验仍属于 Derek 的同一节点继续出现在 Attention 和审批详情，直到源端确认节点离开待办。旧 OA 游标须经完整实时读回才可清除。 如果同一执行代已有同一 OA 流程和节点的已核验决策回执，后续只读审核记录为 `skipped` 时，Attention 与审批详情使用同一条前序回执；扫描游标尚未刷新也不再提示该节点待审批。钉钉待办列表中的发起节点须与已核实归属的同一任务 ID 匹配才记为待发起人补正，扫描任务上下文及审批详情复用这一节点证据。
Consumer 和 Audit 的工具目录按当前任务绑定提供读取能力。只有定时任务提供定时上下文、服务活动统计和会议归档读取。普通钉钉消息读取听记仍使用钉钉听记工具。

Reply Task 启动时的 pre-Agent orphan recovery 只接管 Agent 执行通道；由专用 worker 消费的其他通道继续由各自 owner 按租约恢复，不会仅因不存在 AgentRun 被重置。

高风险 OA 同意还须核验当前用户对当前实例、当前任务的明确授权。材料完整、会议结论或
定时任务的概括性授权均不能代替该授权；缺少时不执行外部动作，保留对象身份和
`authorization_required` 错误供人工确认后重试。此门禁与证据质量评分分开，不能通过
调低 `confidence` 或 `rule_coverage` 伪造 `needs_human` 分类。

已有 typed proposal 只代表待审核的动作，不代表真实外部授权。Audit 返回
`authorization_required` 时，解析器保留此错误，不将其误判为无效 JSON 或普通 CLI
确认参数问题。服务认定为不可重试的授权缺失，在 Consumer 和 Audit 两条路径都落为
`failed_terminal`；再次调度以及任务上已保存同一错误码都不能触发自动重试。
这不会授权发送、伪造 `needs_human` 或修改历史失败；明确授权后的恢复仍须走正式入口。

回复类 Attention 以当前 Reply Task 的状态为准。当前任务为失败时显示一个任务条目，进入该任务的 History 详情查看执行记录；任务等待重试、正在处理或已结束时，旧的失败 Attempt 留在 History。没有当前 Task 的历史 Attempt 也只在 History 查询。对于同一定时 Agent task，Attention 只统计最新的已派发 run：较早 run 的失败 Reply task、失败 Attempt 及绑定该 run 的读取错误仅保留在 History，不再作为当前 Attention；当 `scheduled-task-run:<id>` 已无法关联到现存 run 时，其读取错误也仅保留在 History。与 occurrence 关联的 `scheduled_task_execution_unavailable` 事件，如果同一 occurrence 已派发的 Reply task 当前为 `done` 或 `skipped`，即由该 task 终态覆盖；按相同 event ID 绑定，不依赖可能因写入顺序差异而倒置的时间戳。其他旧事件需后续已派发 run 的 Reply task 终态覆盖。最新 run 失败时仍显示其失败。未派发触发和其他 scheduled task 的成功均不覆盖当前状态。
回复类历史任务 `GET /api/console/recovery/reply-task/{id}` 提供当前状态、执行代及允许的恢复操作。`retry_current_input` 在 POST 中绑定显示的执行代和来源 Run，复用原任务重试及事务内 CAS。旧代请求或重复操作返回 409 和当前状态。成功后原 Run 保留，新执行回到原队列。

对于当前执行代唯一待核实的钉钉日历回复，恢复预览检查原审核动作、保存的动作记录和钉钉当前账号。该账号读回同一日程仍为组织者，且实际回复不同于原请求时，预览展示当前不可执行的原因。读取失败或结果吻合时仍用原待核实说明。此读取保留原任务、回执、提醒与恢复操作。

原 Attempt 的 OA 恢复接口 `/api/console/recovery/reply-attempt/{id}` 使用已审核候选、review、执行代及原动作 Attempt 绑定只读核对。提供方仍不明确时保留原状态。查证退回后按原结案逻辑补记回执。

从失败 Attempt 手动重跑时，Consumer 与 Audit 的上下文必须带入来源代次的结构化 Audit 反馈；
旧候选被否决的点仍须解决，或用新证据明确说明其不再适用，不得把相同候选当作未审核的新建议。
微信 worker 构建及刷新重跑上下文时复用同一手动重跑构建器，从任务绑定的来源 Attempt 载入已保存的人工反馈、建议正文和原 Audit 退回意见。上下文还读取同一任务旧执行代的发送动作账本，保留状态、失败原因、派发时间和投递／回执引用。即使中间一次重跑没有进入系统执行，仍可看见此前的创建投递失败。Consumer 和独立 Audit 使用同一份上下文评估是否还需要回复。
已结案的 `skipped` OA review 仅在审核者提交明确反馈、同一钉钉 OA task 仍为 pending、流程/task
身份仍匹配且原审核没有外部动作回执时，允许手动创建新一代 Consumer→Audit 审核。该入口不重开
`needs_human`、其他 skipped 项或已有外部动作的 OA 审核；新的业务动作仍须经过原有审核与效果回执。
旧 Attempt 即使缺少 `resolved_at` 也可进入同一判定；跳过状态、任务身份、反馈与无外部效果条件仍须全部成立。
Codex CLI 报告同一 session 有其他 active writer 时，运行时将其视为本地 session 冲突，
在原路由和原 session 上限次指数退避重试，不因此暂停整个 provider。
服务启动时恢复被中断的会议作业，会在同一事务内将作业改为 `retry`、关闭运行记录并释放
该作业的 dispatcher claim；不再等待旧进程的租约自然到期才允许重新领取。
会议群消息发送的 DWS 可重试故障即使超过普通尝试次数，也保留同一任务和投递键进入
`retry`，按共享指数退避且最长等待 15 分钟；错误记录须保留 provider 原因。只有非外部
依赖故障才按普通尝试上限进入 `failed`，重试前必须核对本地回执及可用外部读回。
旧版本已落为 `failed` 的会议发送，只有在原决策、原群目标完整且本地无发送回执，
并独立确认群内未收到该摘要后，才可受限恢复至 `ready_to_send`；恢复保留原正文和投递键。

### 发布期间单实例调度暂缓

`python -m app.reply_task_deferral --db <absolute-db> --task-id <id>` 默认只读预览，
不初始化或迁移 Store。2026-10-05 的明确操作授权仅覆盖原 386130/386131，不能扩展到历史
风险拒绝或其他业务任务。显式 `--apply` 必须携带预览的业务对象、执行代、输入版本、最新失败
Consumer run ID/指纹、独立验证备份、原因、请求 ID 和 60–86400 秒的有界时长。
模块在 `BEGIN IMMEDIATE` 中再次核对所有身份、原生运行、租约、Dispatcher 活跃所有者、
候选及可归属的真实/未知效果（含本触发的发送记录）。仍有活跃所有者就拒绝，不能强制抢占。
仅在无这些阻断时把原任务留为 pending、设置未来 available_at，并同事务保存独立调度回执；
输入、代次、尝试数、错误、Agent 历史和外部回执保留。预览中的已暂停任务明确显示 already_paused。

正式部署后，`--resume --receipt-id <id> --request-id <id>` 再次锁内核对该回执的原身份、
失败指纹与精确延迟，确认没有新工作或效果后恢复原 available_at；它不创建新任务或代次，
也不是业务成功。相同请求幂等，不同请求或中间变化明确拒绝。CLI 每次只做一个原子操作；
发布方的有界等待只轮询只读资格，每次应用仍独立复验。现有不透明出站键只有通过任务的候选、
动作、运行、工具和发送事实才能归属，不能用不相关的全局出站记录阻断一个实例。

## 功能机制开关与任务生产

Task2D6 的 Email 分类实现使用原生 `tasks(kind='email_classification')` 持久化队列；输入与结果分别由 `email_classification_inputs` 和 `task_results(result_kind='email_classification')` 拥有。运行期状态仍为 `pending/running/done/failed`，路由工作键只使用规范 Task ID。每封邮件是一次经共享
Runtime Router 的 Agent 轮次（`EmailClassifierRoutedBackend`），与其他 Agent 轮次使用同一条线路
顺序和统一 fallback；没有哪条线路名是邮件分类专用的（Derek 2026-09-24）。
离线训练标注命令 `app/email_training_labeler.py` 同样走系统模型路由（Derek 2026-09-25，不再有
`--route` 直连）：路由只运行服务记录为运行中的工作，所以标注命令为每次分类登记原生运行中 Task 和准确输入子项（`EmailClassificationTaskAdapter.open_offline_task`，不含邮件定位、不可被扫描领取），再交给同一个 `EmailClassifierRoutedBackend`。包装器把规范 Task ID 传入委派分类调用，finally-close 按该 ID 删除准确的空输入占位 Task，启动时只清理同 owner 且符合原空输入条件的崩溃遗留。来源 `INSERT OR REPLACE` 重开同一 incoming token 的行为保持不变。
分类器 Codex 调用设置原生 `project_doc_max_bytes=0`，因此不会把仓库 `AGENTS.md`
项目说明重复加入这一封邮件的判断输入；服务仍提交冻结分类 Skill、当前邮件、允许类别及退订候选，
结果仍按严格结构校验，并只用候选索引绑定本轮原 URL。其他任务的原生项目文档设置不变。
同一 Codex 命令使用既有 `skills.config` 目录选择器排除与分类无关的原生 Skills，
并继续排除已内联的 `ceo-email-classifier` 原生副本；默认常驻插件入口可保留。
目录选择在命令构建时读取原生 Skill 根，服务不复制或维护另一套静态清单。
Claude/Friday 路线、完整冻结 Skill 正文和分类结果合同不变。
分类请求允许正常的模型响应时间；临时网络、超时和租约中断在同一任务的四次尝试预算内（首次调用加三次 retry）按共享
指数退避重试，重试间隔最多 15 分钟；第四次失败进入 `failed` 并保留实际错误。输入、契约或
持久化冲突等不可重试错误直接进入 `failed`。修复根因后的显式重试重置当前预算并保留任务身份。Status、Attention 和每小时 quality gate 都必须覆盖该队列，不能只用
Email worker 的汇总健康状态代替任务状态。

Email 处理进度 API 分开提供当前队列与近期活动：`provider_action_backlog` 统计当前 ActionPlan
的全部 `pending`／`processing` 邮件动作，不因创建时间较早而遗漏；`provider_actions` 的待执行数仍是
近 24 小时活动窗口的一部分，仅供近期完成比例。页面的队列为空判断、待执行数和刷新频率使用当前
backlog；吞吐仍用近 30 分钟窗口。该只读投影不会领取、重试、对账或改写动作。

`Settings -> Skills` 的开关位于任务生产边界。功能与业务 Skill 的多对多关系由
`data/config/skill-features.json` 声明，运行时开关由 `data/config/skill-state.json`
持久化；每次生产检查都会读取最新状态，因此常驻 worker 不需要因开关变更而重启。

关闭一个功能只拒绝该功能对应的**新任务/新作业创建**，并不会取消、删除或改写已经存在的
`pending`、`running` 或重试任务。消费者领取和继续处理已有任务时不再重新判断该开关，保证
切换不会中断正在进行的生命周期。缺少或校验失败的关联 Skill 会让该功能标记为配置不完整，
并阻止它继续创建新任务；其他功能不受影响。

Skill 发现描述必须对应其正文的调用角色：`ceo-work-tracking` 是 Task Agent 的
Project/Task 结构化读取器，不回复来源；Consumer 的项目文档审阅及来源回复使用
`ceo-document-review`，一般消息判断使用 `ceo-message-triage`。这不改变现有
任务分类、工具权限或 Skill 正文。仓库 CI 资产与实际加载的安装资产分别验证，
不能从 CI 文件更新推断生产已经加载新描述。

长文档续跑时，`ceo-document-review` 指引 Agent 读取当前源材料和最新工作稿，以原始条目逐项核对拟交付文件和回复中宣称的覆盖范围。

## Runtime-managed Skill 修订与启动配置

生产 launchd 启动时从 macOS SystemConfiguration 读取启用的 HTTP/HTTPS 系统代理，传给 supervisor 启动的各子进程及其原生 CLI。系统代理的域名与网段绕过列表、现有服务 `NO_PROXY` 和回环地址一并传递。未启用对应协议的代理时，该协议不继承 shell 中的旧代理；配置随服务启动读取。 原生 Codex 和 Claude 的环境白名单仅接收由服务启动明确配置的 HTTP/HTTPS 代理及绕过项。


公司业务规则的作者源为独立私有仓库；公共发行保留通用基线模板和合成／运行契约测试。
公司 OA 规则卡、登记表和政策回归不属于公共发布资产，旧显式发布清单也不再发布这些文件。
现有安装目录、不可变修订和加载回执保留；新增公司专用包通过 Settings 的仓库 URL 搜索与
Install 安装。同名内容不覆盖，安装与下次启动加载仍是两个状态。详见
[迁移验证边界](private-business-skill-migration-validation.md)。当前文件分离不改写旧 Git 历史。

Settings 不再直接编辑项目目录或 `~/.agents/skills`。每次保存会在 SQLite 中创建一条不可变的
managed Skill revision，保存原始 `SKILL.md`、精确 SHA-256、父修订和来源。项目内八个
service-owned 业务 Skill 只在首次初始化时导入为基线；导入不扫描、不覆盖用户、插件、系统或
operation Skill，也不会把 Settings 编辑同步回任意运行时目录。

一次启用操作创建一个不可变的 `runtime_skill_config`，其状态只能是
`pending_restart`、`active` 或 `load_failed`。它绑定每个 Skill 的精确 revision、启用位、加载
顺序和用途。运行中的 Agent 不读取可变 Settings：服务进程启动时解析候选配置，加载精确修订，
并写入包含 PID、配置 ID 和每个 Skill SHA 的 append-only load receipt；只有匹配的成功 receipt
才能把候选配置变成 `active`。候选加载失败会记录具体错误并保留前一个 active 配置；回滚同样
创建新的 next-start 配置，不会改写历史记录。

Consumer 在一次 invocation 开始时获得这一不可变 snapshot，之后不会在同一个 invocation 中
重新读取 Settings。`feedback_iteration` 是同一配置中的系统能力，不是第八个业务任务生产开关。
它关闭时，反馈的读取、历史和 reopen 仍可用，但 UI 的“处理反馈”保持可见且 disabled，后端也
拒绝新的 claim；已有处理项按受控配置转换返回 pending/open，并保留其历史。

上述功能开关只控制**新任务/新作业创建**，不控制 Skill 是否可被
runtime config 加载。关闭功能不会取消、删除或改写已存在的 `pending`、`running` 或重试任务。
缺少或校验失败的关联 Skill 会让该功能标记为配置不完整，并阻止它继续创建新任务；其他功能不受影响。

每个 Consumer 和 Audit 结果都严格携带 risk、confidence、rule_coverage、information_completeness；后三项在 [0, 1] 内。四项分值是新结果的强制准入门槛：`information_completeness < 0.5` 时先 ask_back；否则仅 `(risk=high 且 confidence < 0.5) 或 rule_coverage < 0.5` 才可能进入 `needs_human`，其他情况按适用规则自主处理。新 `needs_human` 还必须有 2–4 个互斥的 `applies_to=task_class` 规则选项、且 `requested_input=null`；Audit 在开始审核前和绑定结果校验时独立验证分数及规则选项，不合格结果进入修正流程，不会被投影成 needs_human。已持久化候选的历史读取保留原始证据，不重新套用新准入条件；历史解析不授权新候选绕过 Consumer/Audit 准入。材料可向申请人获得时先由 Agent 形成有边界的普通回复或单问题 proposal；技术、认证、路由和解析失败保持 failed。停止选项明确 skipped 和原因。

新 wire 严格解析新合同；持久化结果的历史证据解析只保留原始评分和分支事实，不会重新评定其当时是否符合现在的准入门槛，也不补齐内容、重审或改写原始 run。当前新候选仍必须通过 Consumer 与 Audit 的准入校验；恢复时按已有 candidate/review 绑定继续，已确认执行结果只读回而不重放。当前人工决策必须绑定原对象、execution_generation、持久化 candidate/review 和未被替代的当前版本；旧的无绑定选项仍可阅读但不能执行。人工决策和错误分别展示；审核批准不是投递完成。

等 Derek 决定的事项出现在他先看的地方（Derek 2026-09-25）：Agent 首页左栏顶部「需要你决定 · N」列出当前 generation 中已经审核通过、未选择且绑定有效的 `needs_human`；旧无绑定问题仅在 History 只读展示，每条以事项名称为标题（OA 扫描取「待处理审批：」后的审批名，钉钉 DING 催办取「提醒您审批…」的审批名并注明催办人，评论提及取审批单名），次行是一句原因，点击打开该 attempt。首页原有的「处理反馈 · N」只计消息反馈，与待决事项无关。点击通知时，服务先在已打开的 Ego Lite 控制台标签页里切到该 attempt 并把窗口提到前面（AppleScript，按控制台 origin 匹配），只有没有已打开的控制台标签页时才新开页面（Derek 2026-09-25）。首次由服务进程控制浏览器时 macOS 会请求一次自动化权限。

## 审核反馈闭环

### 从原文判断，再核对执行条件

1. **准备候选。** Consumer 依据原文和已读取的当前材料确定实际行动、负责人、期限和受众。执行所需的用户 ID、事件 ID、原文引用和动作参数由候选传递。显示名、日程标题、时间和候选摘要等由服务按来源或现有字段填充。解析错误反馈指出无法执行的具体字段和原因。
2. **独立审核。** Audit 核对原文支持的分工、真实期限、受众覆盖和披露范围。等义表述、分散在不同段落的依据及等价的时区表示都可通过。退回须指出会影响实际结果的差错，如负责人错了、交付遗漏、截止时间无依据或敏感内容出现在公开纪要。修订使用上一份候选和本次反馈，保留仍有依据的其他动作。
3. **按审核结果执行。** System 按稳定 ID、已审候选和原动作键执行，核对真实回执。钉钉待办只有约定明确钟点时才传带时区的 `due`。只有日期或星期时把期限写进标题，并保留「尽量」「前」等限定。显示名变化、字段排序或等义改写无需返工。
4. **按已知结果恢复。** 未送达且满足正式恢复条件的失败任务可重跑。已确认效果直接复用回执，部分完成时沿原流程续办尚未完成的动作。结果未确认时原路查询。查证成功则补记回执，确认未产生外部效果后才按已有规则考虑重新派发，其余情况继续待核实。已发送会议照常保留原记录，不为补漏重跑整场。

修改检查项时，先核对真实失败记录，验收使用真实受众和提供方回执。会议回归至少覆盖原邀请漏列实际发言人、未参会者被明确指派、只约定星期，以及身份 ID 相同而显示名不同。核对格式性退回、漏派和重复投递是否减少。

Message Triage 的 Audit 按触发消息判断 Derek 角色是否有待办。对方已明确接手的后续事项即使尚未完成，也不单独构成要求 Derek 追问的理由；但 Audit 仍须退回直接要求 Derek 决策或行动的候选，并且不得把对方承诺写成已完成或已核实。

Audit Task 在完整候选旁附上服务从同一候选 JSON 确定性生成的标量字段证据：JSON Pointer 路径、精确字面值和 JSON 类型。字段类型反馈必须和该证据及候选相符；该索引不是额外来源事实，也不改变审核决策规则。

钉钉引用回复由服务使用 DWS `chat +messages-reply` 投递；该入口核验原消息、发送者与会话一致性，且适用于已确认的单聊会话。投递仍沿原业务对象的幂等键和回执核验，不因引用回复失败自动改发普通消息。

会议总结的业务群候选由正文中的业务词与标题共同检索，排除听记摘要里的时间标签、图片链接等元数据。平台中立的共享群发现服务按标题/摘要与群名筛选，读取完整成员，并以 `member_precision=匹配参会人数/完整群成员数`（3/N）代替参会人召回率。移除至少两人且覆盖60%参会人的过滤条件；业务讨论、主题优先排序，准确率只用于同等业务证据的候选比较。候选保留完整成员 IDs、群人数、匹配人数、准确率及参考参会名单完整性，再交给 Agent 核验业务承接与实际披露授权。当前运行时只有 DingTalk/DWS 适配器，Lark 和 Slack 需要各自 Provider 的认证、读取和外部读回验证后才能启用。发现服务不选择最终目标，也不把 Provider 故障降级成“找不到群”。没有标题命中时仍保留候选做实时名册检查，不能按搜索接口的原始返回顺序截断候选。候选排序依次参考讨论片段分数、标题/摘要与群名的主题分数、人员准确率；词项交集只是检索线索，Agent 必须核对实际讨论、行动负责人和受众。成员准确率仅描述参会人与完整群成员的交集，不证明业务归属或披露权限。业务会议总结优先发到经核验的业务群；完整搜索后没有合适群时按「会议无合适群时的收件人」选择单聊对象。个人事项仍只允许符合条件的个人 1:1，人员敏感内容仍使用独立核验的私聊。历史投递只报告次数，不再赋予 verified_recurring_group 标记，仍须核验当前实际内容和完整受众；此前已发送的总结不会因路由修复自动重发。

候选群讨论使用带 `--start`、`--end` 和 `--order asc` 的 DWS `chat +chat-messages --page-all`。按工作线读取相关时间段，必要时分段查更早讨论；每段以 `complete=true` 和 `hasMore=false` 判定完整，分页错误保留为未读完整。

候选群历史读取返回钉钉 `SAFE_GROUP_BLOCKED`，或返回旧版 DWS `1001` 且业务原因明确为「该群为保密群，无法获取消息记录」时，若服务商未标记该错误可重试，适配器会按群保留拒绝代码、原因及已核实成员证据，继续核验其他候选，并将拒绝证据交给会议 Consumer 和独立 Audit。受限群的讨论仍未知，候选不能由此获得发送权限。无法核实受众或内容时保留真实失败。真实网络故障、未知读取错误及明确标记可重试的错误沿原路径重试。

对于源单聊的澄清动作，Consumer 必须在 action target 中提供已经通过实时读取确认的参与者 `open_dingtalk_id`。若该参与者字段以 `verified_participant_open_dingtalk_id` 表示，System Executor 使用候选中已确认的同一稳定接收人身份执行单聊发送；不会把 `conversation_id` 当作群聊目标。
若单聊候选同时带有原会话的 `conversation_id` 和收件人的 `open_dingtalk_id`，发送入口在核对会话与原任务一致后只保留收件人目标，不把会话 ID 当作第二个互斥目标。DWS 的单聊写入口实际要求 `receiverUid`（userId），因此服务会用原始触发消息中与该 open ID 精确匹配的姓名和 open ID 解析 userId，再只把 userId 传给 DWS；解析不到唯一 userId 时在 provider 写入前失败，不猜姓名、不直接把 open ID 当作 receiverUid。群聊或不匹配会话不作此转换。

当 Audit 因临时授权映射或运行配置失败后被重新调度时，恢复会创建下一次 Audit turn；已失败的 turn 保持历史记录，不能被重复领取。

每个队列任务的 `Original trigger` 是该任务唯一的权威输入，由
`trigger_message_id` 标识。近期会话消息、材料和实时读取结果只能补充事实，不能把
Consumer 的任务改成另一个消息、日程或审批事项。Audit 返回 `return` 或 `reject` 后，服务
必须把规则、观察结果和修改要求传给下一版 Consumer proposal，再创建对应的 Audit run；
Audit 只反馈修改要求，不直接替换 Consumer 的业务正文。
### Task Agent 的项目、任务与判断（已发布；业务验收部分完成）

#### 来源、项目与任务

所有会议、管理/部门/项目周报、聊天、邮件均可作为事实来源；周报不是唯一来源或风险判断前提。
正式 Project 须有真实目标和范围，不把部门、客户标签、主题、孤立小任务或相似性 cluster 当成项目。
确认的报告项目登记表行、明确会议立项可以登记正式 Project；聊天/邮件补充既有项目事实，
不单独建立正式项目身份。保留不同时间、来源的冲突与引用，不静默以某类来源覆盖较新事实。

Project 可选关联 Fxiaoke CRM AccountObj，持久化稳定 `_id` 与 CRM 显示名称，不修改 Project 标题；内部 Project 可以不关联客户。Task 不保存重复客户字段，只有关联到已确认 Project 的 Task 才在读取时继承其客户名称，独立 Task 保持无客户。Task Agent prompt/Skill 引导写入当前证据支持的持久项目风险和重要进度/状态更新，保留原始来源引用与来源时间，区分来源事实和有证据的风险推断；不写单条 Task/TODO、日常或临时信息、无依据猜测、秘密、原始转录及重复更新。不增加工具白名单、通用只读模式或 CLI/MCP 写入拦截。

CRM 查询使用 `sharecrm data record query-by-name` 对 AccountObj 做只读名称解析，不写 CRM。Agent 提供的 `crm_customer_evidence` 必须同时、完全一致地出现在 Project `evidence` 中。该解析器不能证明候选精确或穷尽；Task Agent 和 Project 页面返回的每个候选（包括单条候选）都保持未关联，只有用户明确确认后才建立本地关联。Resolver `NO_MATCH` 与 CLI/认证/查询不可用分开记录。查询失败或后续冲突不会清除已确认关联。客户汇总按 CRM `_id` 分组，只包含已确认关联的 Project；未关联项目仍在常规项目视图。

AI Minutes 的来源定位包含 transcript_excerpts 时，必须同时记录真实生成格式
`transcript_excerpt_format`：当前生产者为 sentence_v1，已核实历史整段格式为 paragraph_v1。
两者沿用相同的前六段、后四段窗口，仅行序列化不同；读取严格选择指定格式，缺失或未知格式
在访问 provider 前返回无效定位，hash 不匹配也不尝试另一种格式。没有转录片段的定位不保存
格式字段。这是本地精确读取能力，不表示已选择最终物理表或删除历史正文。

#### 一个 Agent 的当前输出与应用

TaskAgentDecision 必须明确返回三项无默认列表：
`project_decisions`、`task_decisions`、`project_assessments`，各为 0..N。
项目资料/判断可以有零 Task，空 Task 不等于无业务结果；没有相关项目/线索的空 assessment
仍需非空 update_summary。当前 parser 不接受 TaskDecision 中的旧 project_proposal、
project_link_proposal、attention_proposal。历史运行只保存原生执行引用，原始决定按该次准确范围读取；
原生来源缺失或旧格式无法解析时，过程详情明确不可用，不从数据库副本恢复或重新执行。
已应用的业务投影回执仍由服务保存。 `scripts/inspect_task_attention.py` 以只读 URI 打开数据库，通过当前 Store 的 Task／Run 公共投影读取输入状态、公开身份和投影回执；原生决定读取在查询连接关闭后进行，不依赖已退休的平铺字段或保存正文。
Codex CLI 路径通过 `--output-schema` 使用 `app/schemas/task_agent_decision.schema.json`，
该文件由 `TaskAgentDecision.model_json_schema()` 生成并由测试校验一致；strict schema
要求每个对象显式返回全部属性，省略值用其契约允许的 `null` 表示。服务仍运行本地 Pydantic
语义校验，失败时最多在同一 session 修正一次；结构化输出不取代业务校验。Task 任务正文不重复附加完整 schema；Codex 使用上述原生通道，Claude 由现有运行适配器将同一份完整 schema 拼入单条消息（Friday 不具备 Task 所需能力，不执行 Task）。Skill、事实、业务规则和会话绑定保持不变。
新建、候选及 skip 决定携带 `status` 或 `business_relevance` 时，校验明确要求省略这两个初始字段；只有既有 Task 的 `update_task` 配合 `update_fields` 才能修改它们。该诊断不放宽来源、身份或业务校验。
Task 业务指导以当前 `ceo-work-tracking` Skill 为主；每轮包装对所有可执行 Task 的路线只给出该文件的绝对路径和 SHA-256，不复制完整正文。Agent 冷启动先读全文；续会话仅在相同版本全文仍处于当前上下文时复用，否则重新读取。包装保留 Skill 未完整描述的输出约束：assessment 选择器、顺序依赖建议、状态更新 transition、晋升 suggestion、owner_evidence 结构、Attention 决定成员与相同事实提案去重。动态来源、时间、visible_ranges 和当前 Project/Task 上下文保持完整。不新增读取工具、权限或路线；原先完整注入阶段的固定对照见 docs/archive/records/task-guidance-dedup-evidence.md，按需读取对照见 docs/archive/records/task-skill-on-demand-validation.md。

#### 回执、检索及尚未完成的关注集成

检索先读取正式 Project 当前资料/证据，再相关 Tasks；同来源旧身份强制保留，预算先给它们。
正式 Task 的负责人原文核验先处理全部同来源记录，再按排名填满已核验与待核验两个展示桶；两桶都满后不再读取不会展示的后续 Task 来源。同来源超额记录、已选 Task 的证据及来源失败语义不变。
零 Task 项目仍可读 context、当前职责/事实证明与有界近期来源，context revision limit=1，
证据有界并固定保留引用 ID。current_project_attention 保留真实卡成员和原 assessment 原文。
Task 语义上下文用无损紧凑 JSON 序列化，省去排版缩进；字段、顺序、原文字符串、引用偏移和检索选择保持不变。
source_documents 以完整来源绑定身份键提供精确版本的共享正文一次，每份 document 带 `doc` 序号和其 Signal 共有的来源字段（source_type/source_ref/source_time、会话、作者）及 `document_id` 一次；source_signals 只保留 Signal id、`doc`、`context`（指向 `signal_contexts` 里的 context_json 文本，相同文本只写一次）、`created_at`，某个共有字段取值与其 document 不同时才在该 Signal 上重复写出。Agent 引用仍是 Signal id 加该 document 的 source_ref，服务校验引文不变；数据库内部 dedupe_key 不进入 Agent 输入，持久去重键及其查询行为不变。
同一轮 Task semantic context 中完全相同的 `visible_ranges` 与 `decoded_excerpts` 只序列化一次，其余文档用 `duplicate_of_document_id` 指向首份投影；文档身份、元数据、信号和引用保持独立，展开后与原始 source bundle 完全一致。若压缩后的完整 bundle 不更短，则保留原始表示。
Task 输入里，当前 WorkItem 的正文就是 Work Item JSON 里的 `summary`，只出现一次；语义上下文不再含
`current_work_item`，也没有 `source_metrics`。来源绑定带外部定位信息（provider 或 native 定位，`source_ref`
本身就写明听记 ID 或钉钉文档节点）的历史来源不再复制进输入：其文档只有 `document_id`、
`source_in_input: false`、`body_utf8_bytes` 和已保存的引文 `saved_quotations`，Agent 自己用 dws 读取原文，
Task 运行可见 `dingtalk-minutes`、`dingtalk-doc` 这两个 Skill，并可用 ai_services 的 `transcribe_audio`（听记转写
不可用时的提示里说明）。服务只在决策引用某条来源时才读取其精确绑定版本来核对引文（`PreparedSources` 惰性读取），
不再为拼提示而读取每条历史 Signal。没有定位信息的来源（Console 动作记录）无处可读，保持原有投影：
2048 字符预算内保留首尾及关键引文，`visible_ranges`/`full_length`/`truncated` 和引用超预算明确显示，JSON 解码引用有实际 leaf 路径/偏移。
Task 要求路线具备 `local_process_execution` 能力（Codex CLI 与 Claude CLI 具备，Friday Runtime 不具备，因此不再被选去执行 Task），
调用方不按路线分支。回复任务（reply task）的上下文拼接不变。检索排名不证明身份、分工或业务重大性。

## Business Object、Task、Agent Run 与 Reply Attempt

运行时先用 `business_object_key` 识别同一外部业务事项，再使用三层运行对象：
`reply_task` 是可领取和重试的唯一当前队列投影，`agent_run` 是一次真实的
Consumer/Audit 执行，`reply_attempt` 是稳定的业务结果当前投影。一个 task 可以有
多个 agent run；重跑不新建业务 attempt，而是在原
`reply_attempt` 上更新 current projection，并把新的 agent run 追加到历史。

```text
business_object 1 ── 1 current reply_task
reply_task 1 ──< reply_task_inputs
reply_task 1 ──< agent_runs
business_object 1 ── 1 current reply_attempt
```

`reply_task_inputs` 的输入身份、版本和来源摘要保留；准确正文只供未结算的执行和恢复使用。符合既有终态结算条件后，当前任务、其输入版本及 Attempt 的输入正文改为来源引用与准确摘要，业务结果与执行回执不变。原生过程和准确原文缺失时明确不可用，不由其他结果拼造历史输入。

Store schema `2026-10-11.1` 中，`reply_tasks.current_input_id` 与
`claimed_input_id` 直接外键引用所属输入行。父表不保存正文、provenance 或精简标记副本；
当前展示读取 current，当次队列领取后的执行和冻结 Skill 按代际校验读取 claimed 快照。
再次领取仍捕获当时 current 输入，沿用原有恢复及版本水位行为。
WeChat Agent 的 `read_wechat_messages` 同样读取本轮 claimed TaskInput 的会话，不接受调用者指定会话；
执行期间 current 指针更新不会改写已领取的会话范围。
微信语音（Derek 2026-10-26）：`kind=voice` 的消息，`text` 为非空占位，直接聊天的入站语音与入站文字同样触发回复。Reader 新增 IPC `read_voice(conversation_id, message_id)`，只在该会话的消息表确认语音后，到 `media_N.db.VoiceInfo` 按 `server_id` 取 SILK（最新分片先查，上限 2 MiB，失败码 `voice_unavailable`）。通用 Agent 工具 `save_message_audio(message_id, resource_id)` 按任务渠道把语音存为任务文件（微信：`pilk==0.2.4` 转成 24 kHz 单声道 WAV；钉钉：`dws` 下载消息里 `mediaId` 对应的音频并核对消息身份）；Agent 调 `ai_services.create_audio_upload` 取一次性上传地址，用通用工具 `upload_audio_file(name, upload_url)` 把该任务文件 POST 过去（音频不经过模型，服务不存凭据），再调 `ai_services.get_audio_transcription(job_id)` 取文字；读不到或解不开是明确错误，不当作空消息或已回复。`pilk` 需装进服务 Python（`~/miniforge3`），部署不会替你装；Reader 需重建才有 `read_voice`。解密改为逐页写出，避免 700 MB 的 `media_0.db` 占满 Reader 内存。 自己发的语音是指令（Derek 2026-10-28）：钉钉里本人在以 Agent 名字命名的单聊发的语音消息（含 `[语音消息](mediaId=…)`）和微信里本人在 `filehelper` 发的语音（outbound）都成为候选，不需要 `@磊哥`；仅限语音，其余本人消息仍是历史（`worker._is_principal_voice_to_agent_chat`、`wechat.producer.is_self_voice_command`）。
微信显示不了的消息（Derek 2026-10-28）：本机微信版本渲染不了的 appmsg，微信会用自己的标题「Your current Weixin version does not support this content…」和升级链接 `support.weixin.qq.com/update` 顶替原内容。Reader 的 `decode_message` 识别这个占位（升级链接前缀或中英文「不支持该内容」标题），输出 `[无法显示的内容·本机微信版本不支持这类消息，appmsg 类型 N，看不到发送方发了什么]` 而不是 `[链接]《…》`；`kind_for` 因此把它归为 `unknown`，与图片一样不生成回复任务，只作为会话上下文出现。微信投递状态回写 Attempt 只认当前执行代：`_sync_wechat_delivery_reply_attempt` 在投递的 `execution_generation` 与任务当前代不同时不写回。
Reader 版本（Derek 2026-10-28）：Reader 是 PyInstaller 单独打包的 app，`python -m app.deploy` 不会重建它，所以服务和 Reader 的代码版本由 `app/wechat/reader_version.py` 统一定义：对 Reader 打包进去的源文件（`READER_SOURCE_MODULES`，不含 `app/config.py`）求摘要，取前 16 位。服务从自己的检出算 `expected_reader_version()`；`scripts/build-wechat-reader-app.sh` 把同一摘要写进包内 `reader_version.txt`，Reader 进程用 `running_reader_version()` 读出来（没有戳记的旧包报 `unstamped`）。Reader 的每一条 IPC 回复（成功或失败）都带 `reader_version`，`WechatReaderClient` 每次调用先比对再读结果，不一致就抛 `reader_version_mismatch`，错误文本给出两边版本和重建命令；`health()` 结果里也带 `reader_version`。改了清单里任何一个文件，部署后必须重建并重装 Reader，否则微信读取全部失败并明确说原因，而不是用旧代码继续读。
控制台对 Attempt 的操作有记录（Derek 2026-10-28）：`/api/console/history/{id}/rerun`、`/retry`、`/resend-wechat` 被接受后，服务用 `record_console_attempt_command` 写一条已解决的 error 行（kind `console_<command>_requested`，detail 含 actor、客户端地址、User-Agent、attempt_id），键是该 Attempt 的会话加触发消息；控制台界面的命令请求自带 `X-Console-Actor: console-ui`，脚本或其他 Agent 直接调 API 时 actor 为空、按 User-Agent 显示为「未标识来源」。Attempt 详情的元数据里每条命令一行「操作记录：重新处理 · console-ui · 127.0.0.1 · 时间」。被拒绝的命令不记。
微信读回收口后，Attempt 详情展示当前投递结果。对原来执行失败的单动作微信回复，只有已验证的送达记录与当前任务代次、投递 ID 及原候选和审核记录一致时，页面才显示「微信回复已发送并核验」及消息 ID、发送时间。「原始系统执行记录」保留第一次执行的失败和细节；缺少匹配的送达记录时，详情仍如实显示原有执行结果。已正式跳过的候选继续显示其原有跳过说明。
同一账号和会话内，待发或失败的微信投递按服务持久化的原始消息时间判断新旧。较早的消息即使较晚完成审核，也不会替代已准备或已送达的较新消息。发送成功后恢复旧失败时，同样按原消息时间排序。原始时间相同或无法解析时不据此替代，未知发送结果仍由原有读回门禁约束。
微信投递恢复每轮也核对「当前执行代的投递已为 sent、关联任务仍为 external_action_failed」的记录。复用 History 对账的当前审核、正文和原生 Reader 校验，唯一匹配才结算任务并保存证据。
微信 Skill 不重复追问（Derek 2026-10-28）：`ceo-wechat` 规定对话里已经由本账号向对方问过同一个问题或要过同一份材料、且对方之后没有任何回答时，返回 `no_action` 并在摘要点名那条早先的提问；对方再发一条读不出的、空的或占位消息不算回答，也不重新打开这个追问，要不要再问由本人决定。
同一 OA 审批节点在只留言或未作决定的审阅中收到新输入时，结算按已领取输入保存原审阅记录和已有留言回执，随后以新执行代际领取最新输入。已执行的审批决定不走这条续接路径。控制台以钉钉仍待办的节点为准。较新输入尚未领取时，按同一节点最近一次已领取的输入关联审阅记录，仍显示待办。

输入变化与指针、版本水位在原事务内更新；`input_version`／`claimed_input_version`
仍用于原有并发判断。终态输入正文及重复精简 JSON 为空，旧 API 表示按 provenance 生成。
Attempt 页面保留该精简约定；Trigger 使用独立只读接口 `/api/console/history/{id}/trigger` 异步取得内容。钉钉按 Attempt 自身保存的 `reply_task_id`／`matching_input_id` 找到原输入，再通过现有 DWS 按原生消息 ID 读取正文并核对会话 ID，页面标注为平台当前内容。Trigger 展示使用消息自带的发送者名称，无需查询通讯录里的引用回复身份。OA 待办扫描生成的是内部事件 ID。其正文精简后，Trigger 从该 Attempt 绑定的输入展示扫描来源和保存的触发时间，通过现有「查看审批」入口打开关联审批，跳过聊天原消息查询。未精简正文直接展示；找不到原输入或原消息则明确无法读取，provider 错误只影响 Trigger 区域，无文本消息明确标注无文本。读取不恢复本地正文、不更改任务状态、不触发 Consumer、Audit 或外部写操作。
已结算的真实历史身份不删除，无法证明的旧领取输入不推测。迁移必须在正式 quiet 停止窗口执行。
配对逆迁恢复实际原表声明、索引、序列和旧正文投影，保留迁移后新增业务结果与回执；
逆迁失败时沿用既有发布机制保持 replacement 停止。

新建 Task 工作汇总输入只移除 Task Agent 不注入的 `scheduled_consumer.skill_materials`。
共享 Consumer 上下文、prompt、Skill 名称、协议、来源及既有输入保持原样；
WSI 原有无损压缩和终态清理继续执行，应用边界仍返回准确 JSON 字符串。

OA 的稳定身份是 `process_instance_id + task_id`。同一 OA 从 webhook、pending scan、
用户人工反馈进入时追加 input 并复用同一 task、同一兼容 Consumer session，在当前 run
结束后提高 generation 并重新排队同一 task。服务修复运行时、路由或本地执行环境时，虽仍
复用同一 task 和业务对象，但必须创建新的 execution generation，以隔离不可变的旧 run；只要
provider session 仍可访问，就继续该 session 并在新 turn 注入当前 Skill/契约。只有 provider
明确返回 session 不存在或认证上下文失效时才清除绑定；这两类重跑都保留旧
run/session/provider 事实。

OA 通知不等于 OA 执行任务。来自 `OA审批` 的系统通知只写入
`oa_notification_events(event_kind=system_notification)` 并标记已读；聊天窗口中形如
`[Ding]…提醒您审批` 的催办写入同一表的 `chat_reminder` 事件，保留原会话、原消息、发送人和
原生回复所需的消息 JSON，但不创建 `reply_task`、`agent_run` 或独立审批 Session。定时
`scan-oa-approvals` 读取实时待办后，如果当前用户恰好只有一个 `RUNNING` 节点，就把没有
`task_id` 的催办事件认领到该节点；没有节点或有多个候选节点时不猜测，继续等待下一次扫描。
实际审批仍只由定时扫描创建的 OA `reply_task` 执行。System Executor 保存并回读 OA
动作成功回执后，服务使用 `oa-reminder-result:{event_id}:{attempt_id}` 的稳定投递键，对原催办消息
做一次原生引用回复；发送失败会释放事件等待重试，已发送事件不会重复回复。这样通知页、
系统通知和聊天催办都能作为同一个 OA 案例的观察输入，而不会重复启动审批。

聊天任务回答审批催办时，消息分流 Skill 先用原生引用定位具体审批。只有文字线索时，读取当前待办，按申请人、表单、提交时间和正文事实核对。历史同名终态不能替代当前审批。没有匹配到具体申请时，如仍需回复则请对方提供原链接。聊天核对沿用原审批执行流程。

OA 链接提取遇到括号等语法异常时，仅忽略该 URL 候选，继续提取该消息的其他链接并继续钉钉收件扫描。
直接链接和卡片内嵌链接仍须通过相同的 AFlow 地址校验。

会话 Agent 可以请 OA Agent 重新审阅一笔审批（Derek 2026-11-02）：例如申请人在单聊里回复“权限已开通”，而该审批 Derek 已评论、记录没有变化，扫描本来会一直跳过它。会话 Consumer 提议 `dingtalk-oa` `request_review`（目标 `process_instance_id`，参数 `reason`），经 Audit 批准后，执行器把请求记在 `service_state` 的`oa_review_request:v1:<processInstanceId>`，并立即为 `scan-oa-approvals` 建一次 manual 运行。扫描遇到待处理请求时不因“记录未变且已评论”“当天已重看”或“同一证据已技术失败”跳过，触发 ID 追加 `:r<请求摘要>`，正文附上原因和来源会话/消息，入队后把请求标为 queued。OA 任务仍只由扫描创建，沿用 OA 的 Skill、会话、Audit 和生命周期；扫描不再列为 Derek 待办的审批不会入队。

钉钉 richText 图文消息按正文识别通知，图片标记不遮挡前后文字。纯图片富文本仍跳过，有正文时保留原消息和图片供正常分流、审核和处理。

`calendar-invites-once` 每分钟独立分页查询钉钉主日历未来 14 天的日程，无需消息扫描锁或聊天未读标记。只处理尚未结束、未取消、非本人组织且本人状态为 `needsAction` 的实例。会话和触发标识均用 `calendar:<日程实例 ID>`，原始日程和参会决策要求随任务进入正常处理流程。Agent 按 ceo-calendar-invite 读取已有沟通，复用已发问题，能作决定时直接提出出席响应。仅发送澄清消息时日历仍待响应。重复扫描复用原任务，已结束任务在邀请内容变更且仍待响应时按原修订流程处理。消息增量扫描和小时补查均排除邀请卡片，避免重复入队。

近期邀请先入队。每轮还有余量时再按 14 天一段轮查第 14 至 378 天的单次邀请，完整读完且未达到批次上限才推进游标。周期邀请仅在近期窗口逐实例处理，避免一次展开全年。日程评论及重叠的已接受或暂定安排发生变化时更新输入，按日程 ID 排序避免分页顺序变化触发重跑。冲突时带上结束后两小时内紧接的已接受安排。客户会优先于内部例会，逐场判断。客户会即使周期举行、由同事发起或与本人组织且已接受的内部例会完全重叠，仍优先接受；已有客户会时拒绝冲突的内部例会邀请。保留本人组织的日程并说明重叠。仅内部讨论客户事项不能推定客户参会。其他冲突按缺席代价判断，低风险周期邀请若与已接受的本人安排完全重叠且没有新的优先出席理由，默认保留原安排并拒绝本次邀请。复用已送达的冲突通知。发问满一小时后即使之前已见私聊消息也重新判断一次，形式未定但值得保留且无冲突的低风险会议可暂定。已发送的协调说明继续复用。

实时调度在领取前优先选择新消息、新会议和日历跟进。会议及消息的历史运行、重试排在后面，同级按原顺序领取。多并发时历史工作不能占用所属队列或共享池的最后一个空位。单并发时按优先级领取，不中断执行中的任务。

启动恢复先读取已完成回复任务当前代的末次执行或审核结果，仅对末次失败的任务查询原有回执和结案记录，写入前仍在事务内复查。这样调度器启动无需逐条核对全部已完成任务的外部回执。


仅发出澄清消息的邀请仍由日历扫描跟进。对仍待响应的实例，收到后续私聊消息、发问满一小时或距开会两小时以内时，携带已核实的询问回执重开原任务，复核最新沟通并决定本场响应。私聊有新消息不代表问题已解决。相同跟进输入沿用修订去重。重复日程按钉钉 seriesMasterId 及其实例编号串行入队，复用同系列最近三条已发问题和扫描窗口中较早三场的实际响应，不重复询问。仍待响应时按后续私聊输入编号更新跟进，并在会前一天、两小时分别复核。

DingTalk 日程卡片改期可能原地覆盖卡片内容而不产生新消息 ID。每小时的近期消息恢复读取
该消息当前可读内容；若它和当前 task 投影不同，且实时日程仍有效、本人仍待响应，就以新的
`input_revision_key` 追加一条 `reply_task_inputs`，提高 `input_version`，并为同一个 task
开启新的 execution generation。相同卡片快照不会重复入队，已经接受、拒绝或取消的日程也
不会因此重新触发。

近期单聊恢复只从 `input_compacted=0` 的当前 Reply 输入提取发送者稳定身份。已结算输入的原始
消息 JSON 按保留契约压缩为空串；这些历史输入不参与身份提取，避免把合法的空载荷当成损坏 JSON。

评论通知只有 `process_instance_id` 时，运行时从事件正文提取该身份；若该实例只有一个已知
节点，则归并到该节点。存在多个节点而事件没有 `task_id` 时不得猜测。

`reply_attempt` 的 `agent_run_id` 指向当前投影对应的最新或终态 run；执行历史状态
通过 run 的 task、generation 和关联事件查询。Attempt 页面可以切换多个 Consumer
或 Audit run，但不能编辑或覆盖旧 run。失败状态、session、runtime attempt 和采用的 provider 回执继续保留；原始失败与 tool event 从原生记录按需读取，来源缺失时明确不可用。
Attempt 详情的每条 runtime 记录分别提供 `status`（运行时调用状态）和 `run_status`
（所属 Agent run 的业务运行状态），页面分别标注两者。模型调用返回 `completed` 不代表
业务审核通过、外部动作成功或业务 run 完成；业务 run 仍可能是 `failed` 或 `running`。
此处只投影已有状态，不改写历史记录、Audit 决策或恢复资格。
Session 可用性测试同样按真实 `AgentRun` 提供业务 `status`；缺失 transcript
只影响 `session_available`，不改变业务运行状态或运行时调用状态。
Workers 的当前 attempt 队列统计会排除 `agent_run_id` 指向旧 execution generation
的记录，即使同一业务对象更新了 trigger message；旧 attempt 仍可在历史详情中查看。 同一队列查询将已有送达回执的会话和触发消息身份提取一次并去重，再按原身份核对当前失败记录，避免逐条重复扫描回执。

对进入 Consumer/Audit 的 task，当前投影结合当前 execution_generation 的候选、审核、人工选择、System execution 和真实回执。模型 run 完成或 Audit approve 不等于动作成功。System 已开始的精确动作在同一 candidate/review/generation/selection 下恢复；确认成功的持久化回执可完成执行投影，不要求为取得回执重新运行模型。已经开始的精确动作，其结果（verified／confirmed_no_effect／uncertain／failed）在 Task 的 execution_generation 已轮换之后仍然记录到该动作的原 Attempt，规则与供应商回执一致；轮换不会让已对外执行的动作停在未确认状态。DWS 消息写入 dry-run 返回结构化 `reason=invalid_request` 且 `stage=tool_validation` 时，请求在派发前已被拒绝，记录为 `confirmed_no_effect` 和明确输入失败；其他执行后或结果不明的 provider 异常仍按原规则保留为 `uncertain`。无法确认的外部结果保持 uncertain，不取得再次发送资格。自动技术重试在同一 generation/revision 追加 turn；明确的人工 rerun 或来源补充通过正式入口创建新 generation；旧 run、attempt、session、runtime event 和回执保留为历史事实。真实 pending/processing 仍显示等待/执行中，旧 generation 的失败不覆盖当前进展。

`needs_human` 的有效绑定选项对应已审核的 task-class 规则分支，由 System Executor 执行；停止选项按原方案写入 skipped 和原因。历史 `requested_input` 或新增事实作为新输入进入 Consumer/Audit 生成并审核新 revision，不能改写已经批准的方案，也不能将历史输入问题重新激活成当前 `needs_human`。旧无绑定选项不可执行，未收到规则反馈时不猜测决定。

Console Attention 同时投影当前队列故障和当前有效、已通过 Audit、尚未选择且仍未解决的 `needs_human` 决策。普通 `pending`、`processing` 不进入 Attention。会议等业务队列当前的 `needs_human` 也进入顶部列表。本人决策行必须仍绑定当前 task/generation 与最新有效候选。Status 的 Attention 总数与 `/api/console/attention` 使用相同口径，避免把需要用户选择的已审核事项留在单独列表而漏出 Attention。

Dashboard 的 Attention 标签复用 `/api/console/attention` 的分组记录数，与 Status 的 Attention 总数同口径。每张卡保留单条记录的状态，当前队列的 Failed 计数由 Status 独立展示。 Status 响应中的故障行和人工决定行共用受影响任务列表 `affected_tasks`，客户端接受空列表并校验每条任务的整数 ID、标题和详情链接。

质量门禁按同一当前 Reply Task 的生命周期检查 `needs_human` 投影：Attempt 关联的 Run 必须指向同一 Task ID 和当前 execution generation，且 Task 仍为 `needs_human`，结构化结果缺失或无效才构成当前健康违规。Task 已到 `done`、`skipped` 或 `failed` 终态，或 Attempt 只属于旧 generation 时，该 Attempt 只保留为历史记录，不继续触发 Attention 或健康降级；当前 Task 仍待人工决定时，原有结构化结果校验不变。
Attempt 详情以已完成或已跳过的任务状态显示当前结果，历史 `needs_human` 保留在原始处理记录中。

如果 Derek 已直接在钉钉处理 OA，定时扫描会读取实时详情。整单进入明确终态，或钉钉证实 Derek 已对原任务节点同意、驳回或退回时，服务将对应的本地 `needs_human` Attempt 收口为 `skipped`，记录来源结果，并从 Attention 移除。整单继续在下一节点流转时，也可以关闭已经处理的旧节点提醒。精确节点、负责人和决策必须可核实，待读取或仅从待办列表消失时保持原状态。原 Agent 运行、审批动作和回执继续保留。 本地任务关联使用同一个 OA 节点和执行代次，因此同节点的输入更新也能关闭对应提醒；已记录节点决策但仍挂起的匹配任务会在下一轮核实后收口。

### 重复外发故障的统一排查顺序

当人员收到多条相似或互相矛盾的消息时，不得先把问题归因于某一条 prompt 或某个发送命令。
按以下顺序检查同一稳定业务对象的完整链路：

1. 是否有多个 `reply_tasks.business_object_key` 指向同一个 OA 节点、会议或投递对象；
2. `business_object_tasks.reply_task_id` 是否指向当前唯一 task；
3. 每条入口是否只追加到 `reply_task_inputs`，还是错误创建了并行 task；
4. 已成功动作的 `external_action_key` 和 provider 结果是否被后续 run 复用；
5. 外发消息是否只形成一条 `sent_replies` 投影，其他 run 是否只追加 observer；
6. Workers、Attention 和质量门是否只统计 current projection，而不是历史物理行。

质量门对「反馈没有结案」的处理见 `docs/architecture.md`：已重跑且全部动作已验证的手动反馈是提示，不是错误。

典型错误链是“多个入口生成多个 task → 各自反馈和执行 → 一个 task 成功后其他 task 仍运行”。
修复目标是稳定业务身份、唯一当前投影和动作幂等；不得通过删除历史 run、修改旧 tool event、
按人员姓名硬编码跳过发送，或重新引入应用层命令/证据审核来掩盖重复执行。

只有成功的 provider 结果和真实发送记录可以作为 prior execution receipt。失败的 attempt、解析
错误或调度错误不是执行回执，不能被放入“已完成事实”污染下一轮判断。普通聊天中的规则改进请求
也不依赖 Feedback 页面记录；只有上下文明示 `feedback_key` / `batch_id` 时才进入反馈处理轮次。

OA 判断以当前节点的实际表单为边界：不存在于当前表单的字段不能被判为必填，后续阶段字段也
不能提前阻塞当前审批。该规则同时进入 Consumer 候选契约和 Audit 复核契约。

### OA 审批扫描与决策（2026-09-17 重写）

扫描规则：

- 待办列表读取或 Skill 绑定失败时，任务历史显示失败及原因；只在实际扫描结束后报告入队数。
- **`dws oa approval list-pending` 的行在 `result.values`。** cursor 里 `seen_process_instance_ids` 为空表示**解析失败**，不是"没有待办"。
- **按实时待办发现审批。** 默认查询省略发起日期条件，较早发起、刚流转到当前用户的审批同样进入核对。显式指定发起日期范围时，DWS 的日历日期筛选按 `Asia/Shanghai` 解释。发现后仍逐条校验钉钉当前用户及待办节点。
- **本人的评论不是决策。** `ADD_REMARK` / `COMMENT`
  不终结指纹计算。
- **每条审批一个会话，且每次扫描都从干净会话开始。** 会话按 conversation id 复用，入队时清空该 conversation 的全部路线会话（`clear_conversation_runtime_sessions`）。
- **唤醒条件**：已经评论过的审批不再按天唤醒，等指纹变动——指纹本就排除本人记录，所以只有他人
  评论或操作才会叫醒它；**没有评论过的**保留每日重看，因为那种是静默丢掉的，没有别的机制能捞回来。
- **通知归并**：OA 系统通知和聊天窗口催办不再各自创建 Agent 输入。系统通知只记录观察事件；
  `[Ding]…提醒您审批` 只记录原消息作为待回复目标。扫描器解析实时当前节点后才创建一个 OA
  执行任务；唯一当前节点才允许归并无 `taskId` 的催办，多节点或无法解析时保持待归并状态。
  OA provider 回执确认后，服务沿原消息的会话和消息 ID回复催办人；该回复与 OA 审批 Agent
  执行分开记账并按事件/Attempt 幂等。
- 扫描任务绑定通用 `dingtalk-oa-approval` 与适用的 Stardust 业务 Skills。

业务判断标准在审批 Skill 里。通用决策表、`information_completeness` / `rule_coverage` 评分口径、可补正时的退回路径与附言都在 `dingtalk-oa-approval` 中。Derek 保留所有 OA 驳回决定。Consumer 与 Audit 使用同一节点上的现有人工接手入口，保留待办，由 Derek 在钉钉本人决定。执行器对当前仍为待办的驳回动作拒绝派发，即使候选由之前的版本审核通过。已生效的历史动作仍可只读核验。OA 定时任务冻结绑定
`dingtalk-oa-approval` 以及 Stardust 财务、立项、合同、人员、考勤/出差、云资源六个业务 Skill，本机任务的
Prompt 另写入负责人的个人规则（只存在该定时任务的数据库记录里，代码默认值不含）。未被适用 Skill 明确引用的背景材料可跳过；Skill 明确引用的规则卡、登记表等规范材料必须读取，代码默认 Prompt 不得一概禁止读取参考资料。Consumer 按 live `processCode` 与表单事实
分类，交叉事项组合适用类别；财务规则卡仅约束登记的财务模板，且只提供判断标准，动作按通用决策表。适用业务 Skill 必须覆盖
当前事项的规则条件、例外、权限和动作映射，适用 Skill 完整覆盖时才允许 `rule_coverage=1.0`；其他情况
低于 1.0 描述证据缺口；只有低于 0.5 且缺失的是适用决策规则时，才满足通用质量门槛中的规则覆盖分支。符合门槛仍不等于自动批准、拒绝或升级：Consumer 必须提供完整候选，Audit 复核全部事实和规则，技术或材料缺口不得伪装成政策问题。申请人可补材料但不能替公司制定或关闭政策；材料尚未形成、但申请人仍可协调责任来源方补齐时，先正式退回等待补正和重新提交，不能仅因“当前暂时拿不到”就把本案是否继续交给 Derek。材料阶段完成后，若仍有独立规则、例外或授权边界缺口，再按 `needs_human` 处理。

历史 OA 复核按原动作时点还原证据：只使用能证明当时已可获得的文件/表格版本和评论。动作之后才更新的内容不能倒算成当时已有；只有版本历史或其他可核验时间来源能证明内容及时间，才可用于判断。时间或版本无法核实就标记为“未知”，不能据此认定申请人当时漏交材料，也不能把该轮计为有效退回。
核对历史退回次数时，第一次和第二次退回应一次列清当时已知、影响判断且可补正的缺口，并逐项提出可执行要求；之后新证据揭示的新问题在出现时说明，不能倒算成先前漏提。再读 DWS 完整审批详情的 `operationRecords[].remark`；简化 `approval records` 若只返回时间和动作类型，必须回到完整详情读取理由。DWS `REDIRECT_PROCESS` 记录只证明退回动作发生；若完整详情也没有理由，不能从动作类型推断实际退回内容。本地 Attempt 标记为 `skipped` 或 `uncertain` 不会单独抹去完整 DWS 流水已核实的退回；必须按来源时间及流程/任务信息，把该动作与 DWS 实际 `remark` 和本地回执逐条对账。反过来，只有本地 Consumer 候选或 provider 成功响应、没有 DWS 动作读回时，也不足以证明退回实际发生。Consumer 生成但被跳过或未执行的候选，在没有 DWS 实际备注或其他已发送证据时只是草稿，不证明申请人实际收到过该理由。确认实际理由后，还必须结合退回当时可见的证据、请求所指缺口及后续回应判断该轮有效性；本地 Attempt 状态本身不能决定该轮是否有效。无法确认时标记该轮有效性为“未知”，不计入三次有效退回，并在总退回数与有效轮数对账中说明；无法核对的历史依据保持未知。
OA 退回只允许明确已核实、影响当前决定且可补正的材料缺口或实质不符合。咨询资料或澄清未知情况时只在原单留言，保留当前待办。Consumer 与 Audit 读取当前任务的可退回路径，执行器在退回写入前重新验证。只允许退给本轮紧邻的上一人。存在紧邻审批节点时只退到该节点。首个审批节点仅在唯一回退路径为发起人、最新流转为本人发起或重新提交且人员一致时，才退给发起人补正。执行前同时核验节点与退回方式。多人节点、来源无法核实或该成员无法协调补正时留在当前待办。已存在的回执沿用只读核对流程。

审批服务无法读取已提交附件时，该附件仍视为已提交；权限、下载、解析、OCR 或客户端错误记录为审阅端技术阻塞，审批待办保持未处理。不能要求申请人重复提交同一文件，也不能用此类错误退回支持任何不利决定；只有独立证据确认源文件自身缺失、空白、损坏或缺页，才走申请人补正分支。财务付款审核必须按附件逐项留存文件名或节点 ID、授权读取结果、可读文本/页数或 OCR 结果及已核实事实；某一附件的读取失败只适用于该附件，不得据此声称其他附件也不可读。证据台账和结果摘要只保留与实质付款条件相关且由当前材料核实的事实；OCR 可读不代表字段与付款判断相关。复核历史退回或拒绝时，只报告有独立证据支持的实质缺口轮数；未计入轮次的历史原因不复述，也不以泛称间接指代。财务 Skill 同时约束付款证据判断：无法核验的验收不等于验收失败；供应商付款审核不评估、请求或在证据叙述/决策理由中复述签章相关栏位或历史要求，不将其作为缺口或拒绝依据；只核对交付、客户验收、结算、金额、收款方、发票及双方对实质条款的确认。已终结流程的历史复核仅产生 `no_action` 分析结果，不提出新的 OA 评论、退回或其他审批动作；重新提交时按新流程当前任务及独立证据审核。多个历史退回本身也不授权拒绝。

对供应商付款，财务 Skill 明确要求完全跳过签字、印章、签章栏的存在/缺失/可读性判断，并在任何内部或对外结果中省略相关观察。它们不是付款条件或补正缺口；此规则只覆盖 `supplier_payment`，不改变其他财务模板各自的证据标准。

供应商付款的第三方客户回复正文未取得，表示客户验收状态尚未核实；它本身不能证明申请人没有提交客户确认材料。只有独立证据确认申请材料确实缺少该项且申请人能够补正时，才向申请人提出具体补充请求。否则保持待处理，不因审阅方未取得第三方回复而留言索要，也不把未知转成拒绝。历史终态流程仅作 `no_action` 分析。

供应商付款复核应区分历史动作和当前证据。退回次数没有拒绝门槛；存在需要驳回的实质依据时，保留当前待办，由 Derek 本人决定。读取失败、把“已回复邮件”误述为未回复、要求合同未规定的形式要求，以及已补正的缺口，均不能作为退回依据。

六份 Stardust Skill 都只存在于运行时目录，没有仓库副本，按 `RUNTIME_ONLY_VERSIONED_SKILL_NAMES`
版本化，**不得带 `metadata.managed_by` 标记**——操作 Skill 目录会拒绝带标记的文件，定时任务
也就不能选择它们。Derek 的个人规则仅写在 OA 定时任务 Prompt，不得推广为公司规则。

## 外部动作幂等与依赖

会议读取来源失败时，保留提供方代码以及是否应重试、结束或等待人工的结论。来源读取的预算也约束投递前重新读原文。群发现保留提供方原始异常和身份信息。投递阶段已识别的提供方退避和外部动作核对仍按该阶段的记录运行。

OA 退回与评论、文档创建与评论、消息目标、表情和日历回复共用静态字段规则。Consumer 提交时返回可修正的字段错误。执行器用相同规则为旧方案保留原失败码，并继续按当前外部事实执行和核对。日历 RSVP 使用同一次钉钉日程读取判断当前回应和组织者身份。目标状态已生效时记录读回。已确认当前用户为组织者且目标回应尚未核实时，在写入前按供应商不支持的输入结束本次动作。原日程未返回当前回应时同样适用。其他已完成动作保留各自回执。历史未知动作继续按原读回流程核对。

现有 History `retry` 是只读对账入口。对于旧版误记 failed/uncertain 的钉钉聊天参数拒绝，它复用发送预检的同一原生错误分类器，要求持久化 `DwsError` 证明参数校验阶段未派发、原候选/审核/动作键/目标/执行代次精确一致、没有供应商成功回执，且当前同一任务已有完成并批准的 `no_action`。事务内先验证全部旧动作，再保存 `confirmed_no_effect` 及完整旧错误和当前审核引用，通过 CAS 结案任务并写入 Attempt 的 resolution；原 failed 状态、发送错误及原 System uncertain 历史保留。超时、结果未知、已有回执、身份变化、未完成/未批准审核或历史风险拒绝仍不结案。重复请求幂等，不调用 Sender、不发送消息。质检的“未解决最新失败”计数排除具有正式 `resolved_at` 的 Attempt，不改变历史 failed 事实；无结案标记的未知失败仍告警。

系统执行器使用现有 provider client、ServiceMessageSender、external_action_key 和成功回执库。消息加载审核后的精确正文、目标及服务预先准备的后缀；不要求运行中的 Audit，也不向 Agent 暴露发送工具。OA 使用精确实例、节点、动作和参数，保存并回读节点结果。已完成动作不因后续通知失败而重跑。

原生群消息和直接用户消息在 provider 接受、但本地回执尚未保存的中断后，恢复读取原精确目标，并比对持久化审核正文、本人发送者、未撤回、dispatch 时间下界及唯一消息身份，匹配后补存回执而不重派。窗口读回使用 DingTalk `im.message-list.v1` 完整分页 contract，并验证时间范围、页数、失败数及结果条数；群聊按会话 ID 查询，单聊按稳定 userId/openDingTalkId 查询。若回复任务明确标记 `input_compacted`，触发消息 JSON 是溯源包装而非 `DingTalkMessage`；具名 reconcile 先按保留的原触发消息 ID 只读读取该消息，并核对会话、消息 ID、发送人和时间均与任务元数据一致，再进行原生完整会话消息核对。压缩输入不得导致普通异常重试或进入 dispatch。新 action attempt 在调用 provider 前原子保存 UTC 毫秒 dispatch 时间；旧无时区秒时间不能作为精确归属边界，保持失败并要求新的精确复检；provider 只返回秒时间时，同秒不足以证明消息在 dispatch 后，也保持失败并停止重发。完整窗口唯一精确命中恢复真实发送回执；完整窗口零个匹配的发送人/正文/引用组合记录为未送达，停止旧候选，仅允许确认无效果后由新候选重试；不完整窗口或多匹配保持失败且不派发。若原始发送在准备正文一致性检查处已失败，新执行先对原目标、审核正文和原始派发边界执行只读完整窗口复检。只有完整零命中才把原 action attempt 记录为 `confirmed_no_effect` 并解除动作键门禁；唯一命中记录 verified 回执。若源任务终止而当前待办归档为 skipped，历史中仍保留未送达事实，不投影为已送达。前一次执行留下 `failed`/`uncertain` 的同一动作键（不限于准备正文失败）时，新执行按前一次尝试自己的审核正文和执行代次做同样的读回：唯一命中记 verified 不再发送；尝试已过 10 分钟（`READBACK_SETTLE`）且完整窗口零命中才记 `confirmed_no_effect` 并发送新候选；其余结果以 `external_action_reconciliation_incomplete` 转 `needs_human`，不发送。仍为 `dispatched` 的前次尝试不读回。文档评论和 OA 评论恢复读取原 node/process instance 并保存只读诊断；尚无已验证的 author/time/body/stable-ID 联合归属契约时，不凭相似正文补记成功或再次发送。

历史 code 或 source_code 为 provider_risk_rejected 的同一业务对象不能通过换工具、渠道或执行代自动重放。保留拒绝来源和原始历史记录。native 引用回复仍使用原目标消息和准备正文的正向回读；空的有限消息列表不证明未发送。

当前 Attempt 的结构化运行结果 `code` 或 `source_code` 为 `provider_risk_rejected` 时，历史“重新处理”入口不可用，直接提交该入口也返回冲突且不入队；API、React 和原生 HTML 优先展示该原因。确需新的候选或执行范围时，应通过明确的本次任务和完整候选提交处理，不能用旧入口重放历史候选。对于后端允许重新处理的其他失败，`rerun_label` / `rerun_confirmation` 仍由同一业务对象的结构化历史提供；跨执行代的历史拒绝可使措辞显示“重新评估候选”，普通技术失败保留“重新处理”。只认确切的顶层结构化错误，不匹配正文、嵌套文字或其他对象；System 的既有历史拒绝限制和原始记录继续保留。
原生运行时的完整调用流保存在 Codex/Claude session 中。服务从当前进程的调用事件或原生 session
的精确调用范围读取它；`agent_run_events` 不再持久化调用事件或精简元数据，
参数、命令、工具输出和从原生记录提取的结果均按需读取。中断运行按原生 `task_started` / `task_complete`
边界恢复证据，既有投递核对和恢复契约保持不变。

服务调用 Claude CLI 时沿用共享的总时限、空闲时限和重试预算，新会话和续跑均不额外设置 `--max-turns`。长任务可以在时限内继续取证并返回最终结果。

Codex 执行和审核进程在配置任务工具时，将 `agent_cli` 声明为原生必需 MCP 服务。新会话和续跑均允许服务启动等待 120 秒，初始化失败时由 CLI 报告启动错误。

Codex 角色使用原生 code_mode_only 和 V8 host。Consumer 的内建 functions 命令与补丁接口在当前 task/generation 的 `/tmp/ceo-agent-service-task-artifacts/<task_id>/<generation>` 目录运行，使用 CLI 自带 workspace-write 沙箱，命令网络关闭、额外 writable_roots 为空；MCP agent_cli 的 cwd 仍是服务源码目录。任务终态清理该任务全部代次目录；未到终态时保留工件供恢复及 Audit 读取。Audit 使用 read-only 沙箱并排除 functions namespace，只有具名读取。两角色的 `read_dingtalk_drive_file` 只下载调用方明确指定的已授权钉盘节点；下载层统一返回本次文件的绝对 `path`、节点身份与字节 SHA-256，XLSX/PPTX 解析器无需自行提供文件位置。`read_spreadsheet` 的原生参数 Schema 明示既有预览上限（1–200 行、1–64 列），值读取不证明公式已计算。`read_dingtalk_oa_process_attachment` 按审批实例和表单文件 ID 走 DWS 只读下载地址，不要求通用钉盘节点权限，也不执行授权写入；预览授权不再有服务工具：Consumer 在自己的 shell 里运行 `dws oa approval attachment authorize-preview` 为指定附件开通预览，再用 `read_dingtalk_drive_file` 或 `dws drive +download` 读取（Audit 没有 shell）（精确 OA 下载入口返回预览权限不足时使用）；`read_dingtalk_oa_comment_attachment` 按当前审批流水的流程实例、附件 ID 和文件名使用原生 DWS `oa approval attachment download-url --with-comment-attachment`。读取按当前 DWS 账号权限和现有字节上限完成，沿用同一材料处理、SHA-256 和分页 OCR；权限或下载失败保留原错误；`read_dingtalk_oa_comment_image` 读取审批记录 `images[]` 中没有 file ID 的钉钉图片 URL。该 URL 读取只接受 HTTPS `static.dingtalk.com/media/`，拒绝重定向，并限制下载时长和响应大小。所有材料工具均抽取可读文本；扫描 PDF 的无文本页和受支持的图片材料返回有界的精确源 base64、MIME 类型、PDF 页码与 SHA-256，由 Consumer/Audit 通过服务清单中的原生 `ai_services.ocr_document` MCP 读取。普通 Consumer/非 OA Audit 的 direct-only MCP 命名空间同时包含 `mcp__agent_cli` 和 `mcp__ai_services`。OA Consumer/Audit 把这两个已授权工具放进同一个 CodeMode 调用；OA Audit 的其他已配置 MCP 保持 direct-only，内建命名空间被排除，在 JS 内存中将附件读取结果直接交给 `ai_services.ocr_document`；不把 base64 打印给模型或要求它在下一轮重写。OA 专属会话合同变化只使 OA Consumer 一次性换到兼容的新 session；OA Audit 在 CodeMode 内排除 functions、image_gen、multi_agent_v1、web；其他 Audit 保持 functions 排除，所有任务的既有 session 复用路径不变。服务角色清单仍仅暴露 `ai_services.ocr_document`，其他 AI Services 工具不可见。工具审批配置只对经批准的 AI Services 工具逐工具应用，不改全局审批策略，也不放宽其他 MCP 工具；工具可用性以本轮真实调用为准。 Claude Consumer/Audit 通过内联 MCP 配置直接连接服务清单中的 MCP 服务器，与 Codex 角色一致：两个角色都得到清单中每个服务器的全部工具（含 `xiaoqing_interview` 的面试记录读取），Audit 的写入类工具由 `--disallowedTools` 按名称禁用；需要 OAuth 时使用 Claude CLI 的登录状态，未登录的服务器工具调用会失败，Agent 应据实记录该技术障碍，而不是在未尝试时断言“读不到”。保留 OCR 页码、置信度与警告；读取失败返回技术错误，不能解释为申请人未提供材料。MCP 进程退出时清理目录。受控发送与 OA 等注册操作没有暴露给角色 MCP，仍由审核后的 System 执行。所有任务类型的 Consumer 都不得通过 shell、CLI、MCP、browser 或其他工具直接联系他人或执行影响他人的外部动作（包括消息、邮件和审批）；文档写入保持允许。Consumer 只能提交 typed candidate，由 Audit 审核，System 只执行审核通过的持久化方案。Claude Consumer 通过 CLI 沙箱内的 Bash 工作（Audit 无 shell），Friday 仍不具备角色能力。实际工具调用与文件回读证明执行，无工具固定合成业务比较仅证明判断。

OA 表单附件和评论附件的 `page_number` 请求不要求同一 MCP 进程先读元数据。当前进程没有该准确流程／文件／文件名的本地原件时，先复用原有的流程限定下载与材料化路径取得原件，再执行原有分页渲染；重试后的新 MCP 进程和展示文件名变化都不再被误报为页面来源不可用。原件仅缓存到本进程退出，来源 ID、大小／解压限制、文件类型、页码范围、SHA-256 和真实 provider 错误保持原样。

共享 XLSX 读取器按工作簿所在目录解析相对的工作表部件路径，按压缩包根解析以 `/` 开头的部件路径。OA 表单、评论附件和钉盘文件使用同一解析方式。

`read_dingtalk_oa_process_attachment` 下载后的临时文件路径由材料层显式返回，不依赖 PDF/图片/表格抽取器是否自行附带 `path`。因此表格正文已成功抽取时，两角色都能缓存该准确来源；实例 ID、文件 ID、原字节摘要、大小上限、OCR 分页和 provider 失败语义保持原样。PPTX 使用独立的压缩/解压上限，并为嵌入图片提供按阅读顺序编号的逐页读取；`page_number` 返回来源幻灯片号、原文件摘要及有界 JPEG，由原生 OCR MCP 逐页识别，不把整份大演示文稿塞入一次工具响应。

钉盘只读文件的 `preview_dingtalk_drive_file` 在本次运行新开的 Ego Lite 空间中使用浏览器保存的钉钉登录，结束后关闭该空间。`drive_preview_login_required` 表示需要在原有 Ego Lite 应用中登录。
材料读取器按 OOXML 包内结构识别 DOCX，复用解压与输出上限，按正文顺序提取段落和表格内文字并保留原文件摘要。输出注明是否截断及是否含嵌入媒体，媒体内容需要另行核对。

Codex Consumer/Audit 显式启用原生 `features.code_mode.enabled`。普通 Consumer 和非 OA Audit 将任务 MCP 声明为 direct-only；OA Consumer/Audit 的任务读取与 OCR 由同一个 CodeMode JS 调用衔接。角色工具选择、Audit functions 排除、沙箱和路线不变。超长直接调用结果可能被原生运行时截断，因而不能要求模型复制其中的 base64。

OA Consumer 和 Audit 启动时等待已配置的 ai_services 连接就绪，避免工具列表在连接完成前定稿。只有 CLI 明确报告该服务初始化失败、未创建会话且没有输出事件时，才在剩余时限内关闭该服务启动一次，记录 runtime.ocr.startup_failed，继续审阅其他证据。已开始的会话和 OCR 请求不重放。

PDF 文本解析器无法打开原件时，若 PDFium 能读取未加密文档的页数，按原有大小和页数限制返回逐页 OCR 请求，沿用原文件摘要与页码。实际渲染及识别成功前，不视为已读。

OA Consumer/Audit 处理扫描页时，在当前 Native Codex session 的同一 CodeMode 调用里把读取结果的确切字节、MIME、页码和摘要交给 `ai_services.ocr_document`；只显示 OCR 文本及来源信息。非 OA Audit 和其他角色保持原有直接工具路径。OA 附件 OCR 直接调用服务配置的 `ai_services.ocr_document`，无需逐次确认。该入口缺失、无法连接或授权被拒时记录读取失败，保留具体错误，并按材料是否影响决策进入相应处理流程。工具搜索返回的同名 ChatGPT 应用入口不可替代。嵌套工具目录、shell 清单和其他 Agent 的目录都不能单独证明本轮工具是否可调用；以实际调用结果判断依赖故障，继续区分审阅端读取失败和申请人缺材料。

OA 的已授权外部工具可直接调用。审批所必需的已提交材料仍因审阅端故障读不到时，能核实原单、本人当前节点和留言权限的，Consumer 只提议一次人工接手附言，由 Audit 审核、System 执行，保留 OA 待办与原读取错误。附言告知申请人材料可沿用，并携单号直接在钉钉联系责任审批人。被拒的工具操作不会作为通知的一部分重试。

Audit 不得仅因 OCR/转写来源字节由已配置 AI Services 处理而额外要求人工批准；材料敏感性、任务范围、明确禁止处理要求和真实 provider 错误仍按原规则处理。此项不放宽消息或其他对外动作的审核。

补充人工问题验收使用 `evals/consumer_audit_human_review/` 下的 manifest 和 `python -m scripts.eval_consumer_audit_human_review`，分别调用 baseline/candidate 的真实原生 Audit、完整角色指令和 wire schema，核对候选摘要、修订及审核结果并保存原文。输入是刻意构造且结构合法的候选，不证明 Consumer 实际产生了这些问题；结论仍需独立原文复核，不替代真实发送或生产验收。

需关注中的新审核问题说明适用的任务类别、尚缺的可复用规则和判断依据，并列出已审核的 task-class 规则选项。旧问题的历史状态与选项保留，但不因此重新激活；隐藏旧选项不表示已重新审核或业务完成。

组织架构审批中，空白或“业务调整”等笼统依据属于可向申请人或已核实责任人补齐的事实缺口：先核实接收方，再询问具体业务需要、受影响工作与人员、接收安排和汇报关系；保持待办并独立核验证据。不得仅因 Agent 未查到证据就升级 Derek；`needs_human` 留给真实政策/权限缺口或明确需要 Derek 作出的业务取舍。不得凭未核实陈述直接批准或拒绝。

微信发送前失败（`pre_action_failure=1`，已记录非空 `action_started_at`、从未真正发出）的投递，自动重试用尽后停在 `failed`，History 与重试接口都把它当作可手动重试的投递：详情显示「重试发送」，`requeue_expired_wechat_delivery_for_user` 同时接受 `skipped` 与此类 `failed`。独立 Audit 拒绝（`wechat_audit_rejected`）从未领取，没有 `action_started_at`，不在此列；重新入队后发送仍需通过原有的已批准 Audit 证据才能领取。

微信 Attempt 的恢复面板可核对已绑定的原投递。预览绑定当前审核及投递版本，提交按同一会话和原正文验明结果后补记本地状态。旧选项失效时返回当前状态。

失败微信 Attempt 的 History `POST /api/console/history/{attempt_id}/retry` 是原生读回恢复入口，不要求用户回复确认卡，也不调用 Sender。它先校验当前已审核候选、审核、执行代、动作正文和 Delivery 证据完全绑定。`sent` 仅在 Reader 从准确账号、会话和动作开始时间之后读回唯一匹配的本人消息时结算为 `done`；明确 `superseded_by_newer_wechat_trigger` 链只有在最终 successor 的已发送正文被读回、旧正文在完整有限窗口内不存在且账号/会话/目标相同后才结算为 `skipped`。无法证明时保留真实失败并返回冲突；原失败 Attempt、Run 和动作历史保持不变。
正式 `skipped` 的投递及终点为 `skipped` 的明确替代链，也可用同一入口结算父 Task。每段都必须由微信 Reader 按原账号、会话及动作时间读出完整窗口，确认该段没有匹配的本人发送；事务内重新核对执行代、原审核、正文摘要、替代关系及不存在已派发或成功回执。只结算当前父 Task，保留 Delivery、Attempt 和已有回执。页面说明读回未发送。

同一入口可传入已核实的 `principal_reply_message_id`，用于本次自动回复在创建投递前失败、本人后来已回复的任务。提交方须确认该消息确实是本人对原事项的回复。Reader 在原账号和会话的完整窗口内按 ID 核对原始入站消息与较晚的本人发出消息，并核对审核正文未被发出。事务内复核当前代次、审核、创建投递前的失败记录以及不存在投递、派发标记或服务方回执；已知系统自动回复不能用作本人回复。通过后将当前 Task 结为 `done` 并保存原触发和本人回复的身份，详情显示「本人已回复」。原自动投递失败仍可在历史执行中查看；此分支只使用 Reader。

需要重新执行内部失败的 Attempt 时，调用 `POST /api/console/history/{attempt_id}/rerun`，由原任务流程重新读取并审核当前输入；调用该 API 不要求 Agent 让 Derek 回复聊天确认卡。它与 `/retry` 的外部动作只读对账分开：存在投递或回执时不通过 rerun 重发。

OA 扫描以当前待办节点为目标。判断最近一次有效操作是否由当前审批人完成时，先跳过钉钉生成的抄送流水 `PROCESS_CC`，防止抄送记录遮住上游节点完成后新增的待办。

当前未解决的 OA `needs_human` 审批也可从 Attempt 详情发起“重新评估当前审批”。该入口只对最新 Attempt、仍为 `needs_human` 的任务、完全匹配的流程实例/审批节点/业务对象，且当前候选尚无已选方案、无 OA 动作回执的情况开放；已解决事项、身份不匹配事项和普通非 OA `needs_human` 均不可重跑。提交后使用现有手动 OA rerun 流程刷新当前选中的 OA Skills，并创建新执行修订；旧候选和审核记录保留，新候选仍经 Consumer、Audit 及既有 System 执行门槛，入口本身不会同意、拒绝或退回审批。若 Attempt 引用较早一次 OA 扫描，重新评估仍复用同一业务任务当前扫描输入编号；底层同时按 Attempt 自身原始扫描编号核验该来源 Attempt，两种编号分别标识当前输入和待复核的历史结果。

当这类重评在同一个 OA 业务 Task 中结束，且当前 Consumer 候选的 `no_action` 结果经 digest 匹配的 Audit `approve` 明确通过时，任务完成时及启动恢复都会把绑定的旧 Attempt 投影为 `skipped`，保留新的 Audit run 和结论作为当前详情证据，并记录“未执行审批、退回或留言”。仅有 Task 的 `done` 状态、无 Audit 通过、候选已失效或任何其他结果都不会清除旧 `needs_human`；OA 待办及其处理人保持原状。

钉钉聊天媒体下载使用 DWS 原子写入的目标文件。若命令超时但文件已经完整落盘，读取方继续使用
该本地文件并执行原有内容校验。目标缺失或为空时，清理空文件并继续报告原超时错误。

## 用户反馈处理轮次

Consumer/Audit 的通用应用结果合同只在 Developer 注入一次，不在每轮 Task context 复制。Audit 的重复 Role Boundary 合并到“应用结果合同”段；Task 中显式自定义 Audit Rules、完整候选与 digest、当前事实、阶段和反馈继续保留。会话绑定、角色政策和 wire schema 保持不变，Settings 的当前预览沿用同一装配函数，历史视图继续读取原始已保存输入。

用户反馈处理有自己的当前投影：

```text
pending -> processing -> resolved -> pending
```

它不使用普通 Agent 任务的 `running` / `done` 状态。其中 `pending` 是待领取，
`processing` 是已被唯一批次领取，`resolved` 是当前处理轮次完整结案。
从 `resolved` 重新打开时，本地 API 必须收到不为空的原始 `reason`。该转换只把
当前投影返回 `pending`，记录转换和理由，不创建新轮次。

之后的 claim 才会创建新批次和下一个处理轮次。每个轮次的 Workbench 任务/
turn、可选业务 attempt/run、commit 和测试/重启/健康证据都归属该轮次。新轮次以空关联和
空证据开始；旧批次、旧轮次和旧回执始终不可变，也不参与新轮次的结案。
工程结案按真实 Workbench 处理身份核验：turn 属于关联 task 且已完成，其最新 `workload_kind=workbench` / `workload_key=turn ID` 原生 RuntimeAttempt 已完成且完成时间不早于当前反馈轮次开始。Workbench 本身没有业务 ReplyAttempt/AgentRun，二者可同时省略或为 0；附带业务重跑引用时必须成对、精确绑定，且业务 Run 已在当前轮次完成。错 task/turn、旧运行、未完成运行或伪造业务 ID 均拒绝，原项目保持 processing；决策、测试、重启、健康和业务结果仍按原合同核验。

Workbench 领取反馈批次后，使用响应中的 `start_message` 创建处理回合，再保存回合关联。
领取响应、批次详情和关联响应统一返回 `requested_count`，批次项目只在回执已生成时返回
`scope_receipt`。使用原批次和相同项目重试领取时，复用现有处理轮次。

只有当前 `processing` 轮次可以接收关联或证据 PATCH。没有提交工程证据时，结案入口查找与当前反馈对应的已审核业务结果，要求交付时核验已保存的送达回执；独立审核确认无需执行时直接使用审核结果。没有附加参数时可直接提交无请求体的 POST；已有 JSON 调用保持兼容。已登记的工程方案不参与业务结案校验。反馈结案后，列表和详情以当前结案状态为准，原自动修复记录保留在历史入口。工程结案按已持久化的 feedback-iteration decision scope 校验：`skill_only` 要求
精确 revision/SHA、active config、匹配的启动 load receipt、场景验证和 health；
`runtime_config` 要求前后 config、目标 receipt、场景验证和 health；`code` 要求
本地 `main` 祖先 commit、测试、不同 PID 的重启和 health；`mixed` 同时满足相应
code 与 Skill/config 条件。工程方案为 `needs_human` 时不接受工程结案回执。任一适用
条件不满足时，未满足条件的项目保持 `processing`。`POST /api/console/feedback/batches/{id}/resolve`
可用 `feedback_ids` 结案批内指定项目；没有该字段时仍要求并结案整个批次。指定项目必须通过
所选结案路径所需的校验；服务级队列积压由独立的
健康与队列投影报告，不作为反馈项目的结案条件。未指定项目保持原状态。只有所有项目都结案后，
批次才变为 `resolved`。后续处理应只选择仍处于 `processing`
的项目，不重复结案或重放已结案项目的任务或外部动作。所有关联、证据和结果仍须通过
Feedback API 持久化并回读一致。
显式提交 `associations` 时，其项目集合必须恰好等于本次 `feedback_ids` 选中的项目，每个关联字段仍与当前轮次精确比较；不要求附带未选中项的关联。省略 `feedback_ids` 时仍按整批校验。

结案 HTTP 入口与原生 `ResolutionEvidence` 使用同一字段合同，完整传入配置 ID、前一配置 ID、
load receipt 和 Skill revision 证据；是否需要代码提交由原有 Store scope 校验决定。
若请求提供提交 SHA，HTTP 先核实提交存在且为本地 `main` 祖先；`code`/`mixed` 的工程结案需要该提交。请求未提交工程证据且找不到对应业务结果时，项目保持待处理。客户端 `backlog_evidence` 和未知字段仍不可提交。

Feedback API 是现有本地后端边界内的操作接口，供 Workbench 和仓库 Agent 共用；它不对
公网暴露，也不增加 feedback 专用鉴权或第二套 Agent 流程。

Attempt 反馈由 `AutoReplyStore.record_reply_feedback` 统一写入：非空反馈会在同一事务内同时保存
Attempt 的评语、`feedback_events` 源事件和唯一 `feedback_processing` Task。控制台、旧表单、CLI
等入口因此共享同一条自我迭代触发路径；反馈写入成功就不会留下“只保存评语、没有迭代任务”的孤立状态。

反馈 intake、列表和待处理数读使用实际 native Store。
首次 event upsert 在同一事务中创建唯一 `feedback_processing` Task 和对应 detail，
并依据源 event 当前 `resolved_at` 初始化 Task 状态；重复 upsert 按既有冲突规则更新源 event 并更新 Task.updated_at。新 detail 的 `resolved_at` 使用源 SQL 的 `coalesce(resolved_at, '')`，按原 SQLite 值和存储类型复制；因此空 BLOB 与空格等空白 TEXT 仍保留其原值。Task 状态空值分类沿用 SQLite `trim(resolved_at) <> ''`：新建时空值对应 `pending`，非空值对应 `resolved`。若更新后的 source `resolved_at` 按该表达式非空，则现有 Task 状态变为
`resolved`，Feedback detail 的 `resolved_at` 更新为该源值；若为空，则保留当前
Task 状态和 detail resolution timestamp。重复 intake 不改关联、证据或历史轮次。Task 持有处理状态与
生命周期时间，Feedback detail 持有关联、证据和当前 round。列表与 by-key 读仍按
最新已发送 token attempt 或 manual key 解析回复上下文，role/session 直接读取 native
Run 的 role；`codex_session_id` 仍取 ReplyAttempt 本身的既有 source context。这个回复上下文的 attempt/run 与处理 detail 中保存的 `attempt_id`、`agent_run_id`
是不同事实。pending count 沿用 unresolved、pending、无 reviewer feedback 且无
corrected reply 的原条件。

反馈迭代启用时，Workbench 后台维护循环每分钟使用原有反馈同步器查询一页投递 token；游标持久化，扫完从头开始。同一 token 的后续提交也会导入，已导入的事件按来源键去重。尚无活动诊断时原子领取一条待处理反馈；重复领取或重启复用当前批次、轮次和确定性的 Workbench 回合。Agent 读取本地反馈详情、原 Attempt、Consumer/Audit 轨迹和回执，按固定结果返回代码 PR、可交回原任务的业务修订、仅核验漏送反馈的既有回执、无需变更或阻塞。用户反馈的结果、修复对话和 PR 以当前反馈轮次关联，反馈列表和详情读出同一份持久状态。

代码缺陷进入原有 PR 读回和 CI/review 流程。业务修订复用原有来源修订重跑。普通钉钉回复已完成，或审核修订耗尽且未发生外部动作时，可用同一反馈轮次启动一次新的执行代次。压缩过的原输入从原会话精确读回，并验证身份和原文摘要。保留以前的审核和回执，只有本次修订的提供方回执才证明新内容送达。仅核验漏送时只读取反馈之后已有的发送记录。原任务完成修订后，服务从当前反馈轮次识别原 Attempt 和触发消息，核对该任务当前执行代次独立审核批准且已验证的发送。修订必须精确绑定本轮反馈，漏送核对只接受反馈之后的送达。若实际更正由另一任务交付，复用反馈轮次已保存的结果 Attempt 和 Audit Run。审核证据中的原生消息引用必须精确匹配原发送回执，替代发送必须有独立批准、已完成执行及同操作、同目标的有效新回执。无法唯一核对时保持未结案。自动恢复会先核对已关联的更正结果，回执验证通过即结案，结果不明则保留该关联供核对。原任务重新入队时在同一事务再次核对当前反馈轮次，避免并发关联后重复投递。服务自动结案。也可通过现有 resolve 接口提交空对象，或附上匹配当前轮次的关联 ID。关联 ID 只用来定位反馈轮次，首次结案和重复调用均不因此要求工程证据。结案记录引用业务任务和 Audit Run。发生投递时也记录提供方回执。绑定当前反馈的原任务已经完成复审，最新独立审核明确批准 `no_action` 时，以审核结果结案。两种业务结果都无需额外工程证据，结案入口本身只读核实业务结果并保存状态。身份不符、没有对应审核或应完成的动作尚未验证时保留未结案。

### Email task 的运行边界

Gmail 邮件详情读取通过 IMAP 的 X-GM-LABELS 识别系统「重要」标签。上线模型判为通知且 Gmail 已标重要时，由现有 Email 分类 Agent 评估内容是否为无需关注的常规自动通知。只有分类为「通知」、明确判断不重要，并确认属于常规自动状态、成功回执或无实质新信息的重复提醒，动作计划才先移除 Gmail 的「重要」标签并读回，然后移到已绑定的「通知」文件夹。实际故障、具体审查发现和需要处理的事项按内容判断。移除只操作 Gmail 的系统标签，保留 Star；既有邮件计划按其原动作继续处理。

Service supervisor 先启动主 service，等待其完成启动期任务恢复并发出一次性 ready 信号，才启动
Email worker。主 service 运行中重启时，先停止 Email worker，再等待新 service 的恢复信号后启动；
Audit web 独立运行。这样启动恢复不会把另一个进程刚领取的 Reply task 误判为上次运行遗留。

> **实现与部署状态：** Email folder classifier 与 audited-v2 lifecycle 已合入 `main`；本机
> launchd 的独立 Email worker 已启用，并通过真实 IMAP 可逆验证。SMTP 与自动回复仍禁用。

Email 的分类确认不是 Agent 运行，也不会创建通用 `reply_task`。邮箱服务器中的当前文件夹是
类别的唯一事实来源：业务文件夹映射为相应类别，Inbox 表示未分类，Spam/Trash 映射为内部
`junk`，Sent/Draft 排除。`important` 是与类别正交的标记，由 provider Starred/Important/Flagged
与成熟模型信号取并集；junk 不允许 important。确定性 Email 动作清单是
`label`、`mark_read`、`archive`、`move`、`trash`；独立 Email worker 领取并执行这些动作，
随后读取 provider 状态确认结果。这些确定性动作
不创建 CEO Agent task，也不创建 Consumer/Audit run。`trash` 只能执行可恢复的 move-to-Trash；
永久删除、IMAP `EXPUNGE`
和清空 Trash 不存在可调用路径。

计划中 `trash` 的退订前置条件可由真实退订终态回执，或正式取消退订、保留订阅的决定完成。决定须精确匹配当前账号/稳定邮件身份、classification、ActionPlan 及版本，并绑定仍为取消退订 `skipped` 的原 Task、execution generation 和 input version；存在未决执行标记或退订 claim 时不放行。保留订阅只完成这个前置步骤，不记录退订成功、不重放退订、不替代后续 Trash 自己的 provider 回执。原 worker 随后领取原计划已授权的清理并读回；其他动作依赖、身份不符和未决状态的阻止行为不变。

Reply Task 的 stale 恢复另由独立 Email watchdog 周期执行，不依赖 Agent consumer 处理完当前任务。它复用 generation/CAS 恢复，只回收超过 stale 阈值且当前 generation 没有运行中 Run 或 RuntimeAttempt 的 Email Task；有活动执行记录的任务继续保持 processing。watchdog 只将原任务释放回队列，不执行外部邮件动作、不刷新租约，也不改写 History。

退订入口原文读取复用 `EmailSourceReader`：按当前保存的来源坐标和文件夹事实精确读取原信，位置变化时使用该读取器既有的定位流程，继续核对 UIDVALIDITY、稳定 Message-ID 与原文版本。已知位置有效时不枚举所有文件夹或扫描全邮箱邮件头；读取失败继续进入原任务现有错误处理，不能替换为其他邮件或其他退订入口。
较新的邮箱观测将原位置标为不可用时，按原 Message-ID 在供应商标记的垃圾邮件和废纸篓目录查询索引候选。读取前核对完整 Message-ID、当前 UIDVALIDITY 和唯一性，读取后沿用原有来源版本校验。已知位置仍按原路径读取。找不到、匹配不唯一或位置在读取期间变化时继续报原文不可用。查询只读邮箱，不刷新历史坐标或改变退订和邮件移动的执行条件。

邮件原文与模型输入清理的未完成任务检查，按 `input_compacted` 从当前输入正文或原生 `input_provenance_json.source` 读取同一个 `classification_id`。正式恢复后的 compacted pending/processing 任务仍保留对应原文依赖；无关任务不阻塞清理，也不把已清空的正文当 JSON 解析。

持久来源坐标的 `updated_at` 与 available provider 观察的 `observed_at` 按 UTC 时间比较：旧观察不能覆盖更新的已验证坐标；观察更新时仍按观察文件夹做原有精确定位。同一时刻沿用观察位置。SQLite 无时区时间按 UTC 解释，缺失或无效时间报错；UIDVALIDITY、稳定 Message-ID、原文版本与唯一性核验不变。

`POST /api/console/history/tasks/{task_id}/retry` 的邮件退订分支统一经 `retry_email_unsubscribe_task` 恢复：既有无效果失败路径保持原限制；有回执时仅允许执行器共享的 `skipped_no_reliable_entry`／`skipped_login_required` 重新判读。恢复在同一事务内核对当前 Task/input/generation、当前 ActionPlan、账号／消息／线程／入口与回执及效果摘要，拒绝已取消、成功或其他不可重试回执、未知围栏、活动 Run/Runtime Attempt、未结束 claim/continuation。CAS 只将同一 Task 放回 pending 并生成新代次，原 Attempt、回执、effect 与 step 不变；与无效果失败共用动作身份级累计重试预算，换代不能返还预算。接口自身不调用 provider，原 worker 仍先读取当前页面再按原授权继续。已精简邮件输入只用保留 provenance 核对身份与原入口，再从原文读取器取得并验证真实邮件；不从历史结果重造原文。启动时的自动 receipt 投影恢复规则不变，不因这个手动入口在每次重启重开跳过任务。

退订浏览器的遮挡弹窗处理先核对 DOM 归属：若原已绑定目标位于确认弹窗内部，保留该弹窗并继续点击原目标；仅对弹窗外被遮挡的目标沿用既有关闭处理。

Email task Consumer 串行执行，每轮只领取即将处理的一条任务；后续任务保持 pending，直到轮到它们才创建 processing 锁并开始计时，避免批次内等待被 stale watchdog 误算为执行停滞。领取后的执行、重试和回收阈值沿用现有机制。

稳定 Message-ID 查找若在多个文件夹命中，属于确定性身份歧义：在只读状态定位阶段失败，不执行邮件写入，也不自动重试；超时、DNS 和连接错误仍可重试。身份问题解决后，才可重新处理该邮件动作。

历史 move 因 `readback_missing` 成为 `skipped` 时，可针对单个 action 调用
`reconcile-skipped-email-move-from-dws --action-id … --apply`。该命令只读 DWS：企业账号必须唯一，搜索与目标文件夹读回必须指向同一内部邮件 ID 和会话，发件人与完整主题必须精确一致，收件时间差不得超过 10 秒，且目标文件夹列表必须完整。任何一项不满足都保留原状态和回执；通过后由 EmailStore 追加 `reconciled_dws_readback` 正式回执，不重放 MOVE。依赖该动作的现有队列项再按原 worker 流程执行和读回；此路径不建立 IMAP 连接，也不作用于退订。

Provider observation scan 在一个 SQLite 写事务内发布消息状态、authoritative folder 缺失项对账和
folder generation 时间。generation 按账号和文件夹单独记录，分类状态读取仍投影该文件夹最近一次
扫描时间；消息内容未变时不更新消息行及其索引。扫描成员先放入连接级临时表，再按
`(account_id, provider_folder_id)` 索引对账，避免大批动态 `NOT IN` 参数并缩短共享数据库写锁持有时间。

邮件分类将操作系统的 `ENETUNREACH`（网络不可达）视为瞬时网络错误，原任务沿用既有退避与重试上限。TLS 证书、认证和权限失败仍按各自原规则终止；没有生成分类结果的失败可通过单任务正式入口重试原邮件。

IMAP 移动模式是账号级显式配置：默认 `imap_move_mode=move` 并要求服务端支持 `UID MOVE`；
只有 provider 官方协议把 `UID COPY` 定义为移动时才配置 `copy_as_move`。运行时不按 hostname
自动推断，不对普通 COPY 执行 `\\Deleted`/`EXPUNGE` 补偿；动作完成后统一用稳定 Message-ID
重新定位，确认邮件只存在于目标文件夹并读取新的 UID/UIDVALIDITY。

**对账已失败的 move/trash 动作**（2026-09-25）：`python -m app.cli reconcile-email-actions --account <id>
[--apply] [--limit N] [--after ACTION_ID] [--pause-seconds S]`（`app/email_action_reconcile.py`）
只**读**邮箱来对账：对当前计划里每条 `failed` 的 move/trash，先看原位置（原 UID 还在则没移动，
留 `failed`），再按稳定 Message-ID 在目标文件夹（move 的 `target_folder`、trash 的 `\Trash` 文件夹）
里找，最后才扫全部文件夹。目标里恰好一份、且满足动作时，`--apply` 才把它经由现有状态机
（`claim_failed_direct_action_for_reconciliation` → `complete_direct_action_attempt`）追加一次 `done`
尝试，`provider_operation=reconciled_readback`、`provider_result_id` 以 `reconciled:` 开头，明示这是
事后对账而不是动作当时的回读，同时把分类与邮件的定位更新到新的 UID；原来的 `failed` 尝试原样保留。
其余一律不动、不写库：原位置还在（`in_source`）、在别的文件夹（`elsewhere`）、哪都找不到
（`not_found`，包括 Message-ID 缺失）、重复 Message-ID（`ambiguous`）。命令**不会把任何行改回
`pending` 或重新排队**：`pending` 必须 `attempt_count=0` 且没有尝试记录，`failed` 行没有受支持的
保持不变式的重试入口，仍在原位置的行要重试须另行决定。默认不写库，只有显式 `--apply` 才记 `done`
（若全局 `--dry-run`/`CEO_NOT_SEND_MESSAGE` 生效则拒绝 `--apply`）。**命令永远不改邮箱**：会话被
`ReadOnlyImapSession` 包住，只放行 LIST、EXAMINE（只读 SELECT）、UID SEARCH、UID FETCH（头部与
标志）、CAPABILITY、LOGOUT，其余（STORE、MOVE、COPY、EXPUNGE、APPEND、CREATE 等）在发出前抛
`ReadOnlyViolation`。可重复运行（记成 `done` 的行不再是 `failed`）、每次最多 `--limit` 行（默认 100，
按 action id 排序，输出的 `next_after` 可接着 `--after` 续跑）、行间停 `--pause-seconds`（默认 0.5 秒）；
单封超时或被限流只记为 `error`、丢弃并重连会话、指数退避后继续，连续 5 次错误才停下（`aborted=true`）；每封（含连接）有 `--message-timeout-seconds`（默认 60 秒）的墙钟上限，超时就从外部关掉该连接并记 `error`，不依赖套接字读超时——曾有一次读取卡住 30 分钟；每 25 封输出一行计数进度，Ctrl-C 会带着已有计数正常结束（`interrupted=true`）。
空 `--after` 表示从最小 action ID 开始，适用于规范化后保存为整数的 Action ID；
分页游标与内部领取 API 在边界统一转成文本 ID，不改变记录的原始 ID。对账领取按同一
事务内读取的 Action 当前 `started_at` 精确做 CAS，兼容仍保存空字符串的失败记录。输出只有计数（按
move/trash 分：verified、in_source、elsewhere、not_found、ambiguous、error），不含邮件内容。

如果当前计划的 `move` 已有 `done` 的 `reconciled_dws_readback` 凭证，而同一计划的 `flag_important`
或 `mark_read` 因 `readback_missing` 被记为 `skipped`，`POST /api/console/email/classifications/{id}/continue-after-move-readback`
可按历史 move action ID 追加当前计划版本。邮件详情也可通过「查看恢复选项」读取同一操作。提交绑定原 move action ID、回执和当前计划进度，旧选项及重复提交返回最新状态。它只复制当前计划中因 `readback_missing` 跳过、仍待执行，或在 DWS 写入前因身份校验 ValueError 失败的加星/已读动作及其授权参数，移除已完成的 move 依赖，保留旧计划与所有回执。其他跳过原因、失败动作、退订/自动回复动作、非当前计划或缺少唯一 DWS 读回凭证都会被拒绝。新版本由现有 Email worker 正常领取；对这类有已验证 DWS 移动回执的动作，Worker 以账号、发件人、完整主题和 10 秒时间窗定位唯一邮件；两个时刻复用原 MOVE 核对的日期解析合同，支持合法 RFC／ISO 表示、拒绝无时区或无效值、统一为 UTC且不改写原始来源值；再用回执 SHA-256 校验 DWS conversation ID 与字符串文件夹 ID；不把 IMAP thread ID 当作 DWS conversation ID。DWS 的空搜索结果若带 `total=0` 和固定空占位对象，只按该精确形状转为空集合。状态已满足时只记录读回结果，缺少时才执行原计划授权的加星/已读；非交互 `batch-update` 命令传全局 `--yes` 以通过 CLI 确认，再保存写入后动作回执并读回核实。身份不唯一、哈希不符或字段不符时不写。恢复入口自身不访问邮箱，不重放 MOVE。

DWS `FLAG_IMPORTANT` 沿用原邮箱的标记合同：系统标签 `1` 对应 IMAP `\Flagged`；系统“重要”标签 `11` 和同名自定义标签不是该信号的替代。写入用 `addTags --tags 1`，逐封读回用同一精确身份查询加 `tag:1`，不按显示名称选择标签，也不使用示例字符串 `tag:important`。执行器通过当前账号连接只读 EXAMINE 原 MOVE 参数中的目标文件夹，复用 IMAP 原有 PERMANENTFLAGS 要求；只有要求恰为 `\Flagged` 时可由这条 DWS 映射证明完成。若邮箱还声明 `$Important` 等尚未核实映射的要求，明确失败且不写、不忽略信号。元数据探测发生在 DWS 执行器的原有非自动重试错误边界内；不改变自动重试政策。

`retry-dws-source-verified-email-action --account <account> --action-id <id>` 是独立的显式恢复工具，默认只读 dry-run，`--apply` 才登记一次请求。它只接受当前计划上 `dws_mail_action` 的写后读回不匹配失败，重新核验唯一历史 MOVE 凭证、目标邮件及账号标记要求；factory 配置快照必须与当前账号一致。写锁内再次比较计划、动作、尝试数、参数、失败、来源/MOVE 与配置，确认无并发动作且前序依赖完成后，使用现有 retry request owner 释放同一个 Action。原计划、原 MOVE、失败回执和已有标签保留，不把写后失败解释成无效果，不追加计划、不放开自动重试。普通 Worker 领取后再次核验：状态满足就追加 `dws_readback_noop` 回执；缺少时只执行原授权动作并读回。缺失/变化/不完整的来源证明不释放。


只有确认后不可变 `ActionPlan` 中授权的 `unsubscribe` 创建 `channel=email` 的
`reply_task`，生命周期固定为 `email_unsubscribe_audited_v2`；其他动作和零动作计划不创建
task。`auto_reply`、SMTP 和 `mailto` 发送全部禁用，不能由配置、分类结果、人工确认或 Agent
生成，也不能作为退订 fallback。

Email action task 的去重身份由以下四项确定：

```text
account_id + stable_message_identity + action_type + action_plan_version
```

账户与稳定 thread 身份确定 `conversation_id`，上述动作身份确定
`trigger_message_id`，继续依赖现有 `(channel, conversation_id, trigger_message_id)`
唯一约束。幂等重放返回已有任务，不重置其状态或 execution generation。

Adapter 只创建 `pending` task 和受限上下文，不直接发送邮件、打开网页或写入新的任务
状态。邮件正文和 thread 纯文本在运行时上下文中可用；附件是 metadata-only，没有
image/content material，只包含文件名、MIME、字节大小、数量和 inline 标记，没有读取命令
或 image path。任何组件都不得下载、打开、OCR、解析、总结或推断附件正文。持久 trigger payload 不包含凭证、附件内容、本地路径、
完整私密 URL 或 query token。

模型 ActionPlan 的退订任务修复扫描只读取候选分类身份，确认缺任务后才加载完整分类行；
每次修复后的复核按分类 ID 定点查询，避免每修复一个任务就再次扫描所有历史分类。

退订不做结构化审核。Email worker 直接执行兼容调用语义 `unsubscribe_email(task_id)`：一次调用完成整件事——
打开 ActionPlan 已授权的 entry，按页面当场呈现的控件操作，直到第一个终态页面，然后返回
outcome 和脱敏后的页面原文。它只接受 task id 这一个调用方无法伪造的参数，其余全部从 durable 状态
读出，所以没有 proposal 要抄写、没有 acceptance 要绑定、没有 Audit turn，也没有 continuation 要续。

Direct 浏览器提交退订表单前，只为唯一的空 `type=email` 字段填写当前连接邮箱账户地址。
已有字段值保持不变，不从普通文本字段名称推测身份；缺失账户身份或多个邮箱字段时停止提交。
填写后重新读取真实控件，并核对提交目标、方法、编码、提交按钮和全部成功字段（包括隐藏字段）
与填写前一致，仅允许该邮箱值变化，再使用新控件引用提交。旧结构化审核执行路径不隐式填写字段。

直接退订在 Ego Lite 中为本次运行新开的空间里执行；新的浏览器标签先启动请求拦截，再调用不阻塞拦截事件的导航。表单等目标仍使用共享 DOM 绑定和真实浏览器点击（表单内 `type=button` 的按钮不提交表单、由页面脚本处理，按独立按钮绑定，例如 beehiiv 退订确认弹窗；表单自身的提交按钮仍按表单绑定），核对当前页终态，或读取同一表单 URL 与 HTTP 方法的 204 响应。顶层页面跳到另一个网站时（入口重定向或页面自身导航），拦截边界随之移到新网站（Derek 2026-12-10 批准：此前这类退订一律以 `navigation_target_invalid` 失败）；子框架文档和其他跨源请求仍在发送前拦截；弹窗和下载由页面沙箱约束。Chromium 取消后台请求后，如果拦截令牌已失效（`Invalid InterceptionId.`），只跳过这条事件且不计入回执。文档拦截错误及其他后台拦截错误仍关闭本次页面。失败记录用固定代码区分浏览器事件流断开、文档拦截失败及后台资源拦截失败。原生 RFC 一键 POST 仍无 Cookie、不跟随重定向，需核对服务商终态内容。浏览器命令经本机私有 socket 传送；日志、进程参数和工作区配置不记录私有退订地址。原任务取消检查、稳定身份、动作级锁及 receipt 保持在相同执行入口。 邮件详情的「打开退订页」直接导航到原退订地址。历史回执有原地址时沿用回执，无回执时读回原邮件并按原计划中的地址引用取链接。由服务商页面处理确认，控制台导航不会写本地退订结果。

浏览器启动前，服务按任务绑定的 RFC Message-ID 在当前可选文件夹做只读定位。瞬时 provider/source 读取故障统一记录为 `email_unsubscribe_external_dependency_unavailable`，沿用同一有界指数退避；下一次只重做只读定位，最多初次读取加 3 次重试。只有找到唯一匹配并校验稳定邮件身份后才解析退订入口并进入浏览器。多个匹配、身份不符、服务校验错误和未知结果不重试；缺失或歧义都不改用相邻 UID、主题或时间推断。

幂等性使用动作级 receipt：`email_unsubscribe_receipts` 里每个动作身份一条。除既有可重新判读的跳过结果外，已有终态 receipt 时只返回业务结果与引用，不再读取页面，不会重复退订。本次 Attempt 明确记录 `reused_receipt=true`，不复制原页面和时间作为新观察。这取代了原先的 claim 租约、effect digest 链、owner fence 和
Consumer→Audit 往返——退订在真实世界本来就是幂等的。同理，有浏览器步骤但没有 receipt
不再升级为 needs_human，重跑一次即可。历史 run、session、step、receipt 和失败事实保持不可变。

直接退订的页面判读缓存身份覆盖实际 Developer 指令和 User prompt（主机、实际提交的页面文本与控件）。本次浏览器结果只由现有 Attempt 的 `mail_action_result_json` 拥有，含脱敏文本、摘要、本次步骤和真实起止时间；同结果重读仍保存新观察，不依赖是否替换动作级回执。终态 Attempt 在执行标记结算前保存，结算失败保留事实并让任务按实际错误结束，worker 不重复写 Attempt。详情不读取动作当前回执充当历史运行；局部文本缺失时明确不可用。复用不可重试终态回执只记录业务结果、回执引用和 `reused_receipt`，不复制旧页面或时间。未读到页面的失败保留实际错误码及已有操作阶段。不回填旧记录，不复制 CLI trajectory；既有授权、重试预算、取消与围栏政策不变。

已经创建的退订任务重建上下文时，必须使用任务中保存的不可变、脱敏 ActionPlan 载荷；浏览器入口
只在创建任务时从邮件正文中选择一次。Provider 后续重排正文、移除 header 或无法读取当前邮件时，
不得重新选择入口并改变已有授权。已有终态 receipt 的新 Consumer/Audit 执行只读取该 receipt，
形成新的明确成功 run，不重新打开浏览器或发送新的外部请求。

启动时的终态 receipt 投影恢复只重开“receipt 已落库、任务因旧生命周期超时而失败”的退订任务。`skipped_no_reliable_entry` 和 `skipped_login_required` 两种跳过 receipt 且任务已有执行次数的，不再重开：手动重跑因原邮件已不在邮箱而失败（`email unsubscribe source message is unavailable`）时，每次重启重开只会让同一批任务必然再失败一次。
恢复更新按不可变动作身份连接终态回执，读取任务持久化字段时限定任务表；回执投影只能收口匹配的失败任务，不发起新的退订操作。

每个邮箱账户有两个独立回溯窗口：Agent 默认 30 天，模型默认 365 天。`email-message-check-once`
对单账户的 DNS、连接、网络或主机不可达（`ENETDOWN`、`ENETUNREACH`、`EHOSTDOWN`、`EHOSTUNREACH`）、超时、TLS 连接意外断开（`ssl.SSLEOFError`）及 IMAP 会话中断先按共享指数退避间隔重试，最多 3 次，且同一账户同一轮的重试共用 3 分钟预算（`DISCOVERY_RETRY_BUDGET_SECONDS`）：一次失败的尝试本身可能耗时数分钟（每条 IMAP 命令最长等 90 秒），预算用完后不再重试，由下一分钟的定时轮次接着试，避免一次网络不稳把每分钟的任务占住二十多分钟、期间所有触发都被跳过；同轮其他账户仍独立扫描。仅当失败账户全是这类外部传输故障时，定时任务按短时外部依赖故障处理：保留该轮失败事实，依既有持续故障门槛决定是否写入 Attention，后续定时轮次继续恢复。登录凭据、TLS 配置、扫描结果错误和本地逻辑失败不按传输故障重试或降级；成功轮次仍用既有正式入口消解已恢复的故障记录。

账户扫描把连接阶段的传输故障（DNS、超时、连接中断）作为结果码 `connection_unavailable` 返回而不抛出；定时命令把它与抛出的同类异常同样处理（同一判定函数、同一最多 3 次退避、同一持续故障门槛），不再因此立即写入 Attention。登录被拒、凭据或 TLS 配置错误仍为 `connection_failed`，不重试。

「分类新邮件」每轮失败的记录保留失败账号的内部标识、错误码和可用的异常类型。后续成功更新账号健康状态时，原轮次仍可追溯。定时失败摘要和通知不包含邮箱服务商原始响应、凭据或邮件内容，仍使用原告警门槛和重试次数。

只读 IMAP 在 LOGIN 期间遇到服务器断开或网络超时时关闭当次会话并保留原传输异常，定时扫描使用新会话执行既有退避。服务器实际拒绝登录时仍保留原拒绝原因，按认证失败处理。

独立的邮件分类任务遇到 TLS 连接意外断开（Python `ssl.SSLEOFError`）时，沿用现有的任务级有界退避。证书校验失败、其他 TLS 配置错误及登录失败继续保留为失败。
Embedding 微批给每个等待者返回错误时保留原始异常链，定时扫描沿该链识别 HTTP 500/502/503/504/530、HTTP 请求超时和连接中断（连接失败、读写中断、对端断开，包括 `httpx.RemoteProtocolError` 表示的响应前断连；HTTP 530 表示 Cloudflare 无法连接 Embedding 源站；链上有 TLS 校验等更深层原因时按其判定），以及 Embedding 请求的绝对期限到期（`EmbeddingDeadlineExceeded`），纳入上述同一账户最多 3 次、间隔 1/2 秒的既有退避及持续故障处理。格式错误的 Embedding 响应及其他永久协议错误、认证、TLS 和其他非临时状态仍为普通失败；失败请求不产生分类记录、不推进扫描进度，也不转交 Agent。
Email worker 的只读和确定性 provider IMAP 会话共用系统代理设置及绕过列表。服务配置了系统 HTTPS 代理且邮箱主机不在绕过列表时，通过 HTTP CONNECT 连接原 IMAP 主机和端口；隧道内仍验证原邮箱服务器证书和主机名。绕过列表匹配时直连并执行同样的 TLS 验证；代理连接失败沿用原错误与退避流程。两种会话都使用共享 bounded transport，同时有 90 秒 socket 空闲超时、初始连接及服务器 greeting 90 秒总时限、每条命令 90 秒总时限。跨文件夹精确来源定位把文件夹清单、每个文件夹的匹配与身份核验放在同一个 8 分钟总时限内。TLS 行与 IMAP literal 都通过非阻塞 socket 和剩余截止时长分块接收，不依赖另一个线程关闭 TLS socket 来打断阻塞读取，也不让缓冲文件层持有过期读操作。服务器即使零星发送字节也不能无限占住账号连接或卡住任务 Consumer；单条命令或整次定位到期后关闭该会话，并沿用既有外部超时退避，不把超时当作缺失、唯一匹配或成功。超时后的连接不再继续解析或复用，避免 IMAP 响应流错位。
按当前 runtime 模式只运行其中一条路径：无上线模型时运行 Agent 窗口并遵守账户的“仅未读/全部”
设置；模型上线后只运行模型窗口，优先覆盖全部尚无稳定记录的已读和未读 Inbox/未绑定来源邮件，不
按日期把近期邮件留给 Agent，也不在同一轮创建 Agent 分类任务。模型路径以每文件夹固定批量
在后续定时轮次继续向历史推进。模型 accepted 结果进入现有不可变 ActionPlan 和 provider action
队列；`model_rejected`、`model_others` 与 `model_category_not_promoted` 对 Agent 能接的邮件（未读，或账户设为
“全部”，与 Agent 消费时的资格判断一致）创建 Agent 分类任务，由 Agent 判定；Agent 结果 `certainty` 不是
`certain` 时才存为 `pending_feedback` 等待人工标注（Derek, 2026-09-25：模型不确定先回退 Agent，Agent 不确定再问人）。
Agent 会以 `provider_message_no_longer_eligible` 跳过的已读邮件不入队，直接存为 `pending_feedback`，
否则任务以 skipped 结束且没有任何分类记录，邮件同时从 Agent 和待确认里消失。Embedding、runtime 或持久化技术失败使本轮
失败并在下轮重试，既不写人工待确认，也不当作模型拒绝交给 Agent。定时历史模型 runtime 的 Embedding 请求期限为 120 秒，实时
调用仍是 2 秒，避免批处理复用实时延迟预算后在同一封历史邮件上永久超时。冻结训练 snapshot 直接采用 provider 文件夹和 important 信号，
训练与 shadow 评估均为离线、阶段性作业，不在收信路径实时训练或并行推理；晋升只看最新候选自己的证据，
按类别逐个判断，达标类别由模型决定、其余仍由 Agent 决定，不再要求连续两个候选或标签水位前进。
已上线模型只对照它自己的证据保持生效：后训练的新候选无论达标与否都不会让它下线，候选目录里有无法读取
的文件仍 fail-closed。实时新邮件主路径严格按 `model -> Agent fallback` 顺序执行；定时路径同样如此：模型拒绝
进入 Agent 分类队列，Agent 不确定才进入待确认，技术失败则重试，不调用 Agent。

Provider 训练观察按有界批次运行。观察缓存与请求队列使用各自独立的进程锁和文件锁；长时间 IMAP
扫描不得阻塞实时扫描、分类结果落库或确定性邮箱动作。Email worker 只有在扫描/动作、Agent
consumer、训练三个组件都至少成功完成一轮后才发布 `ready`。

业务类别移动完成后在变更后的 locator 上执行 flag/read 动作，以服务器应答为结果；用户在 provider 中再次移动
邮件时，下一份 snapshot 立即以该文件夹作为训练标签。旧的 staged/manual 历史评测入口仍用于候选
验证；生产历史整理由上述定时模型窗口自动、小批量、可恢复地推进，不会一次性读取整个邮箱。
`junk` 先由代码发现标准退订候选；分类 Agent 只返回本次候选序号，服务按该次调用的候选列表绑定精确 URL，并继续执行既有类别、索引和持久化校验。之后 unsubscribe 使用独立的系统直接网页流程，最终再移动到系统 Trash。连接邮箱 OTP 仅允许站点、收件人、挑战上下文和时间窗全部
匹配的临时读取；普通 CAPTCHA 在隔离 profile 中有限尝试，不能完成的密码/MFA/CAPTCHA 保存不含
秘密的有界 continuation 并交给用户，恢复时不重放已经审计的 operation prefix。

只读 Console API 提供当前 provider-derived category 或 unavailable、文件夹绑定、描述/训练 snapshot
版本、样本与组数量、逐类别历史资格、连续晋升证据、active mode/model、时延与 fallback、动作回读
和退订 continuation。分类列表不暴露完整正文；用户打开单封邮件时，详情接口返回已持久化的文本
正文及收件人信息。API 不暴露完整退订 URL、OTP、secret、raw embedding、附件字节或浏览器 session
私密数据。外部配置的 embedding model/revision 不原样投影，也不返回可被离线枚举的
摘要；API 仅返回固定受控占位符。canonical model/snapshot ID 则按生产构造格式校验。当前 category
来自扫描进程持续写入的 latest-provider-observation 投影，
不读取冻结 snapshot，API 也不会额外连接邮箱；冻结数据只以 training snapshot 字段展示。SMTP、
自动回复和所有 reply/send 路径继续不可达。

### Email folder classifier live verification

Console 的”模型训练”提供版本化门槛配置及显式主模型开关。达标显示红点，用户操作开关才调用 runtime-mode API；缺失测量不能达标；expected mode/model 冲突返回 409。

训练证据区分 head latency 和端到端 latency。趋势图只连接同一评测协议、独立测试集摘要和
类别集合的版本；旧版本缺少这些字段时显示不可比较。单个损坏的 staged 文件仍显示异常条目，
其他健康版本继续展示，晋升判定保留损坏事实。

Embedding 训练观察与线上预测共用 provider 字段映射和 canonical JSON 序列化；正文（含引用）、
允许的邮件头及附件元数据必须产生相同输入和缓存键。旧 TF-IDF 的分词文本不能冒充该输入
schema。候选计时从已读取邮件的输入构建开始，覆盖预热后的缓存查询、远端 Embedding 和输出头，
不包含邮箱网络读取或分类后的外部动作；远端未命中路径和缓存命中路径分别记录。无法验证输入
一致性、缺少 Embedding 配置或测量失败时记录未测量原因，不生成可晋升的延迟数值。

Live checks are opt-in and excluded from normal test runs. The mailbox check requires a
designated reversible message plus `CEO_LIVE_EMAIL_FOLDER_CLASSIFIER_E2E=1`,
`CEO_LIVE_EMAIL_IMAP_HOST`, `CEO_LIVE_EMAIL_IMAP_PORT` (default 993),
`CEO_LIVE_EMAIL_IMAP_USERNAME`, `CEO_LIVE_EMAIL_IMAP_PASSWORD`,
`CEO_LIVE_EMAIL_IMAP_MOVE_MODE` (default `move`; use `copy_as_move` only for a verified provider),
`CEO_LIVE_EMAIL_ACCOUNT_ID`, `CEO_LIVE_EMAIL_MESSAGE_UID`,
`CEO_LIVE_EMAIL_MESSAGE_UIDVALIDITY`, `CEO_LIVE_EMAIL_MESSAGE_ID`,
`CEO_LIVE_EMAIL_LOCATOR_FOLDER`, and `CEO_LIVE_EMAIL_TEST_FOLDER`. UID/folder variables are only locator hints; the test restores the designated message afterwards and never configures SMTP or calls send/reply.

The GPU4 check requires `CEO_LIVE_EMAIL_EMBEDDING_E2E=1` plus the normal
`EmailEmbeddingClient.from_environment` variables. All Embedding clients use the same
`CEO_EMAIL_EMBEDDING_URL`, `CEO_EMAIL_EMBEDDING_API_KEY`, `CEO_EMAIL_EMBEDDING_MODEL`,
`CEO_EMAIL_EMBEDDING_TIMEOUT_SECONDS`, and `CEO_EMAIL_EMBEDDING_DISABLED` configuration.
There is no API-key default in code. Requests go through the model gateway,
`https://llm-api.preseen.ai/v1/embeddings`, with a gateway virtual key that allows the embedding model. The cached check
runs the same normalized message through the warmed production `PromotedEmailClassifierRuntime`,
including normalization, cache lookup, description-aware MLP head, and result validation, and proves
cache hits before requiring P95 below 100 ms. Distinct uncached GPU requests require P95 below 500 ms.
Without explicit opt-in, both live checks skip without external mutation.

Run both opt-in checks only with a designated reversible message and GPU4 configured:

```bash
CEO_LIVE_EMAIL_FOLDER_CLASSIFIER_E2E=1 CEO_LIVE_EMAIL_EMBEDDING_E2E=1 \
pytest --run-live -q -m live tests/test_email_folder_classifier_e2e.py tests/test_email_embedding_client.py
```

## DingTalk / WeChat 统一外发后缀
### 只能发服务准备好的正文

Derek，2026-09-18：外发消息的正文必须是服务为该动作准备好的那一份。Agent 自己编正文发出去
会绕过签名、反馈链接、幂等键和投递台账，
同一条修复又抄坏一次。执行轮发送时若正文不是服务准备的，按结果契约违规处理，走普通纠正轮
（`app/outbound_text_authority.py`）。提案正文里也不得自带反馈链接或签名，服务会自己追加。

所有服务所有的 DingTalk、WeChat 人员可见文本，在 provider 调用前都必须由
`ServiceMessageSender` 生成并持久化 `PreparedOutboundMessage`。持久化键是
`(channel, delivery_key)`；首次准备确定最终正文、feedback token 和后缀版本，之后的重试、恢复、
发送回读与 WeChat 撤回只能复用该记录，不得根据当前配置重新生成。provider adapter 只接收已持久化
的最终正文，业务模块直接调用原始发送方法会被架构测试拒绝。

DingTalk provider 将该最终正文通过 `dws chat +messages-send --as user --markdown` 发送，使 Markdown
标题、列表和反馈链接由钉钉按 Markdown 渲染。回复触发消息用钉钉原生引用回复（`+messages-reply --content`），正文同样按 Markdown 渲染：2026-09-25 在Derek 自己的会话实测，标题、加粗、行内代码、无序与有序列表都正常显示，相邻行的列表项也分行——DWS 帮助里「普通引用按纯文本解释」与实际不符，读回接口把列表拼成一行只是读回的呈现。推送横幅标题去掉 Markdown 标记。Consumer 起草的钉钉消息正文一律写成结构化 Markdown（加粗结论行、`- ` 列表、关键事实加粗，分段时用短`###` 小标题）；微信、OA 审批评论和邮件正文保持纯文本。`needs_human_reason` 用中文大白话一句话写清 Derek 要决定的那一件事和原因，最多100字；详细判断依据留在 `decision_basis`，不出现 rule_coverage、规则卡、partial、动作映射等内部词（Derek 2026-09-24/25/2026-10-19）。群聊、单聊仍使用稳定的 conversation/user/openDingTalk ID；
delivery UUID、结构化群 @ 及 `ServiceMessageSender` 准备的签名与反馈链接保持原样随正文发送。

Consumer 修订版可以原样复用上一 revision 中已持久化的服务反馈链接。敏感值校验只会对配置域名、
固定回调路径、有效签名和成对反馈 token 完全匹配的服务链接做占位化处理；真实凭证、陌生域名、
畸形回调或其他敏感值仍然必须使该 run 失败。
新生成的反馈回调 URL 只携带不透明 feedback token、评分和 attempt ID，不得把触发消息或回复正文写入
URL 查询参数。外部反馈页可以收集评分，但不能通过链接、浏览器历史或访问日志获得内部消息文本。
未持久化的旧格式正文若已包含有效的服务反馈链接，外发准备阶段保留原 token 和消息正文，重新生成
不含正文参数的链接；已持久化的历史投递回执不改写。

这是一条机械传输边界，不是新的业务审核或授权规则。Email 仍是独立的非发送通道：SMTP、自动回复
和 `mailto` 均保持禁用，不受此 DingTalk / WeChat 后缀机制影响。

## 统一禁止事项

- 所有任务都不得使用 `discard` 动作。
- 所有任务都不得写入 `discarded` 状态。
- 不得用“丢弃”代替审核反馈、修正原 run、重新排队、人工升级或失败记录。
- 业务 `reply_attempt` 的 current projection 可以由重跑更新；同一 business object 复用原 attempt ID，
  不创建新的业务 attempt。原始失败作为 append-only state event 保留。其下的 `agent_runs`、proposal
  版本、revision lineage、session、runtime attempt 和 tool event 不得覆盖；attempt 页面可切换查看
  这些底层 run。`business_object_key`、`action_identity`、`operation`、`target` 和 provider
  成功结果是避免重放所需的最小持久化事实。
- 已成功的消息发送或 provider 回执不会因为 attempt 后来失败而失效。下一轮上下文直接读取这些
  append-only 执行事实，不能把解析失败、服务重启或 current projection 失败理解成“尚未发送”。
- Audit approve 后只允许系统执行；全部动作有验证回执后任务才进入 done。

如果任务确定无需执行，应进入 `done`，并在 trace 写入 `agent_output/no_action`；如果结果需要修改，写入 `audit_feedback` 并保持 `running`；如果处理失败，应进入 `failed`。

任务 Agent 的 `memory_recall_used` 是 Agent 提供的上下文记录，不是服务工具调用验收条件。可用时应以聚焦
查询读取稳定背景；当前身份和业务事实仍需依赖相应来源/实时读取，memory 不能作为任务存在、指派授权、
负责人 ID 或接受承诺的证明。

邮件退订由独立系统服务执行，不进入 Consumer/Audit。其原有 ActionPlan、浏览器步骤、回执和退避保留，历史 Audit 退订 run 只作历史事实，不是新的执行路径。
退订动作读取邮件来源时，按精确 RFC Message-ID 在当前所有可选邮箱文件夹中只读定位；仅全邮箱唯一匹配时，才以返回的当前文件夹和 UID 读取邮件并校验稳定身份。已确认当前位置的 UID 无结果属于外部来源暂缺，会在创建执行标记前按共享次数和指数退避重读；没有新鲜文件夹事实时不根据旧 UID 搜索其他文件夹，也不用相邻 UID、主题或时间猜测。重复匹配、身份不匹配、格式错误及策略拒绝仍停止且不重试。规则适用于所有邮箱账号和退订任务；读取来源不会触发退订，也不清理未知结果围栏。
来源读取或身份确认阶段若发生瞬时 provider 传输故障（例如超时、连接重置或 IMAP 传输异常），任务在创建执行标记之前按共享次数和指数退避延后；预算用尽后作为外部退订失败保留在 History，当前失败也显示在 Attention。执行标记之后仍由现有回执与效果围栏约束，不能把未决结果当成可安全重试。
退订入口导航遇到 Playwright 超时、Chromium `net::ERR_TIMED_OUT`，或 `net::ERR_CONNECTION_CLOSED` 时，若同一次导航已离开空白页，执行器直接读取当前页面并检查真实页面回执，不再请求退订 URL；若仍停留在空白页，则保留对应的外部失败处理。其他未识别的导航错误继续失败，不获得重试资格。该读回只恢复已经到达的页面证据，不清除未知执行围栏，也不把页面未读成成功。
退订浏览器仅把固定的内部失败类别投影到错误码；已识别的导航超时和页面状态缺失必须与兜底 `email_unsubscribe_browser_failed` 区分，错误码、步骤日志和页面原文里不得写入 URL 或凭证。结果的 `error_detail` 记下失败是什么：已识别的 `UnsubscribeBrowserError` 写固定枚举 `category=<名称>`（没有专属错误码的类别共用兜底码 `email_unsubscribe_browser_failed`，这里是唯一说明具体类别的地方）；未预期异常（兜底）会留下异常类名和截断到 240 字符的消息：URL、cookie/token/session 一类字段和 32 位以上的长串都先替换掉，再写入回执 evidence、这次尝试的 `audit_summary` 和任务的错误文本（`<码>: <类名: 消息>`，重试判断只看第一个冒号前的码）。所有结构化 `action_type=unsubscribe` 的失败都保持真实 `failed` 状态并留在 History，作为当前故障进入 Dashboard Attention；Attempt 详情同样保留失败状态和原因，但不提供 Attention 处理动作。外部原因的失败（第三方页面拒绝表单或一键请求、页面操作失败或超时、导航目标无效、控件不可用，清单在 `app/external_failures.py`）继续按既有有界指数退避重试。Attention 分类通过任务错误中的固定 `category=` 校验分类，允许其后出现已脱敏 `detail` 和 `operation` 阶段后缀；浏览器/会话自身类别仍作为内部错误显示。兼容旧 Attempt 的 `failed_browser: category=<名称>` 格式。若已有执行标记不满足明确 retryable 状态及身份校验，或 retryable 次数已耗尽，服务以 `email_unsubscribe_outcome_unresolved` 记录未决结果；任务仍失败且作为当前故障进入 Dashboard Attention，不把围栏误报为内部 `ValueError`，不自动重放，也不清除标记。只有终态 receipt 可收口该动作。
旧失败任务的 effect-free 自动重入队要求没有 claim、receipt、effect、浏览器 step 或 Agent run。已有执行标记仍默认阻止重放；旧格式只有在标记绑定当前任务、稳定动作身份和完整输入摘要，Task 错误属于共享外部瞬时失败分类，且历史失败 Attempt 的操作阶段是当前支持的退订操作时，才升级为现有 `retryable` 状态。此规则适用于所有支持的入口来源和操作，不按站点、任务 ID、入口类型或某一个操作阶段区分，并继续使用同一重试预算。来源不支持、阶段不明、错误属于内部/未知类别、身份不匹配或预算耗尽时保留围栏。
执行标记在退订请求前落库。浏览器返回属于瞬时外部失败清单的明确错误时，服务把当前标记原子更新为 `retryable`，只保留错误码、次数和原任务身份；下一次领取仍按本段的固定次数与指数退避执行同一授权动作。`retry_count` 记录已授予的重试次数；共享上限为首次操作之后最多 3 次重试，所以 count 为 3 时仍可执行第 4 次浏览器操作；之后的下一次本地领取在浏览器运行前以 `email_unsubscribe_outcome_unresolved` 拒绝。没有明确失败结果（例如进程中断）、非瞬时错误或无回执异常仍保留原 pending 标记，阻止自动重放；这与已归类的外部浏览器错误分开处理，不能把未知结果当成可重试失败。

一键退订 POST 把实际 HTTP 状态、来源主机和脱敏后的响应交给退订 Agent 只读判断。Agent 结合协议语义和实际响应判断是否完成，异步接受只说明提供方已收到。（Derek 2026-12-16：）2xx 且正文为空（含 `{}`、`[]`、`null`）时不交给 Agent，直接按提供方已接受记完成，响应证据仍写入回执；有正文才判断。程序保存可核对的响应证据，根据结构化结论写入原回执；判断不明、返回错误或读响应时断线继续记录 `email_unsubscribe_outcome_unresolved`，保留原执行标记。已有执行标记仍阻止再次 POST，请求发出前的来源读取重试沿用原流程。

Task error 中的浏览器失败计数表示已经发生的失败次数。计数达到 3 时仍会退避并允许第 4 次调用；第 4 次也失败后才终止。该任务层退避预算与执行围栏共同实现首次调用加 3 次重试。

通过正式 Reply Task 重试后，Task 的 generation 或 input version 可能前进。若原标记是已识别的 `retryable` 外部浏览器失败，只有 task ID、稳定 Action identity 和完整 TaskInput 摘要仍与当前任务相同，才允许将标记接续到新 generation/input version；每次重试继续使用原计数和预算。pending、unknown、非瞬时错误或输入摘要变化的标记不接续，仍需只读核对，不清除围栏或重放来推定成功。

`email_unsubscribe_browser_timeout`、`email_unsubscribe_browser_session_unavailable`、兜底码 `email_unsubscribe_browser_failed` 这三个瞬时失败会先退避重试；用完固定次数后写终态 `failed` 错误文本时，只有兜底码把 `task_error` 里已经带的 `: category=<名称>`（或未预期异常的类名与消息）一并写入，其余两个专属码保持裸码——`app/external_failures.py` 只登记了这个精确格式。控制台看到的失败原因同样有这道口子：一个还没读到任何页面、因而没有回执的退订任务（浏览器在读页面前就报错），观测时间线过去只给状态不给原因，2026-09-28 起把任务自己的错误文本一并投影进 `kind=unsubscribe` 的记录（`list_email_classification_observability` 和 `list_unsubscribe_states` 的 `error` 字段），控制台把已知的码译成人话，未知的码原样显示而不是不显示。钉钉 OKR 登录失效（`okr_headless_session_expired…`、`okr_authorization_required…`）同样是外部原因：只有人能重新登录，也保持 `failed` 并进入 Attention；只有标准错误码 `authorization_required` 才能承载「需要人工」的授权决定，OKR 自己的错误码不行，所以它记为失败而不是人工决定。唯一例外是 `email_unsubscribe_receipts.entry_url`：该列按 Derek 的明确要求保存这次实际打开的完整私密 URL（含 query 与 token），用于人工复现同一个退订入口。写入前校验它的 sha256 等于 `entry_reference` 的摘要，因此不能与生命周期认定的身份漂移；它不经过 `assert_no_credentials`，因为被保存的正是那类 token。打开该 URL 会真实执行退订，任何能读这张表或这个页面的人都能替当事人退订。退订浏览器不再对页面发出的网络请求做 origin 白名单、跳转或资源家族限制。
失败 turn 的下一次 turn 先换线路（Derek 2026-12-10）：选线时排除同一任务、同一 generation、同一角色、同一 proposal revision 之前失败 turn 用过的线路；排除后没有可用线路时，才回到原线路，不因此判为无线路可用。同一个模型拿到同一份提示词往往以同样方式失败：2026-12-09/10 Codex OAuth 超时暂停期间，一条产不出有效 Consumer 结果的线路接走了同一任务的全部重试，26 个任务失败，而另一条健康线路一直空闲。

同一 generation、同一 proposal revision 内，Consumer 或 Audit 每个 worker pass 最多跑 2 次 turn（`MAX_ROLE_ATTEMPTS_PER_PROCESS`）；仍是可重试的通用失败时该 pass 以 `failed_retryable` 结束，并给出 `retry_after_seconds`（共享指数退避，封顶 15 分钟，`external_retry.retry_delay_seconds`）。Consumer 与 Audit 的失败次数分别按持久化同角色 run 计算，首次失败后最多重试 3 次；同一角色 4 次连续失败后，在下一次 provider 调用之前结果为 `failed_terminal`。容量、连接、来源刷新和其他可重试技术失败都计数，另一角色的失败不占用本角色预算，同角色成功 turn 会重置连续失败计数。错误码与 Agent 原文 `source_code` 保留在诊断和结果摘要里，任务结束为 `failed`，不再重新入队。尚未实际执行的活动租约等待不产生失败 turn；授权缺失沿用不可重试终态。该角色预算独立于 worker/task attempt；各自最多 3 次 retry（初始调用之外），不会退款或跨角色共用。定时执行与 Email 延期不再把已失败的 Consumer/Audit turn 退款后无限重跑。内容反馈预算是业务修订循环，不属于技术 retry 预算。

`dependency_read_unavailable` 和 `agent_context_refresh_failed` 都计入该角色最多 4 次失败 turn 的预算，不形成无限外部等待例外。`agent_context_refresh_failed` 仍保留服务侧外部刷新等待；同码持久化 run 按共享退避逐步延长，最长 15 分钟。成功读取但无匹配数据、证据缺失/歧义或规则未定义走正常证据/业务判断，不能伪报依赖故障。权限申请后等待使用经审核的 Consumer purpose `retry`，规则如下。

当路由执行失败时，已分类的 `RoutedCodexExecutionError.retryable_external_dependency` 同时决定 AgentRun 与 Runtime Attempt 的 `retryable` 记录。能力失败保持终止，容量和传输失败继续可重试；没有失败类别的旧式路由错误沿用既有默认值。

## 周期性工作的归属

Derek，2026-09-18：**后台周期性工作必须是定时任务**，在控制台里可见、可开关。不允许把
干活的循环藏在服务进程里，也不允许靠手工 CLI 命令批量灌入。

`scan-task-sources` 只读 AI 听记。
- 并入定时任务「补查遗漏的钉钉消息和日历更新」（`recover-recent-messages`）：钉钉待办完成扫描
  （`scan_completed_dingtalk_todos`，Derek 2026-09-25：完成由新证据驱动，不单独检查）。它按页列出
  Derek 创建的已完成钉钉待办（`dws todo task list --status true --role-types creator`，每页 20 条、
  最多 30 页，找齐所有活动链接即停），列表里出现的已链接待办直接关闭本地 TODO 或业务 Task，
  完成证据记为 `dingtalk_todo:<taskId>`，不经 Agent。同一步先按已保存回执
  收口结果未知的待办创建（`reconcile_unknown_business_task_todo_creates`），这是投递记账，不是完成检查。
- Minutes sync checks duration before reading content, using detail milliseconds or listing microseconds. Known recordings shorter than five minutes enter short_ids in the sync cursor and are excluded from further sync, permission requests and new memory batches. Five minutes qualifies. Unknown durations retain their existing handling. Historical files and accepted checkpoints are preserved.
- Every ten minutes, ceo-minutes-memory-daily-v1 merges baseline.csv and current AI听记 archives by taskUuid. The scheduler avoids overlapping executions. Queued versions of the batch prompt retain the same manifest and checkpoint contract after prompt upgrades. Each generation freezes up to eight IDs in .minutes-cosens/batches/ and supplies minutes-batch.json in the task workspace. Each item carries its DingTalk source_url. A missing local file leaves archive empty so the Consumer can look up the original by taskUuid. After normal execution and audit, results.jsonl must cover the exact batch once before the service atomically saves accepted.json. Only verified episodes and justified exclusions leave the queue. Existing verified-meetings.jsonl and excluded.jsonl are honored. Pending writes are read-only. Inconclusive items and interrupted batches rotate after one hour, with an empty queue skipping the Agent. New CoSens writes retain the original minutes link and timestamp in the episode text as well as the structured request, so a content-only readback can verify provenance. Existing episode receipts are read-only on retry.
- Scheduled Audit receives compact native CoSens memory_write and memory_get receipts from completed Consumer runs of the same generation. A write carries source metadata and the returned episode ID. A read carries the requested and returned matching episode ID. Compare SHA-256 of the submitted and returned UTF-8 text by episode ID. Content equality does not establish factual correctness. Only a read following a successful write of that episode in the same run includes readback_content. Other lookups remain metadata only. The temporary minutes-sources.json provides official or internally recovered summaries with matching archive IDs, excluding transcripts. For missing summaries the Consumer derives a labeled summary from the matching complete transcript and preserves it in the accepted reason. Terminal generation without usable text or accessible audio (expired or unsupported) remains unresolved as 原始材料不可用. Retry after 30 days or after the archive changes subject to the normal one-hour delay. Permission and transient failures retain normal retries. The Consumer cites minutes-lookups.jsonl for source times, relevant recall evidence and source errors by taskUuid. No additional tool access is supplied.
- Startup upgrades retired built-in minutes prompts and adds the cosens_memory requirement. A migrated rerun carries that requirement into its new input. Scheduled Consumers forward the saved requirements to AgentTurnProcess. Its infrastructure filter retains declared native app capabilities for initial and subsequent routing, excluding business actions and Skill names. Continue past unresolved items without counting them as covered. A manual rerun of those snapshots uses the migrated built-in if still selected, preserving the occurrence and prior input. Custom prompts stay unchanged.
- 任务长期记忆不再由服务写入（Derek 2026-10-24）：Consumer 在回合内自己调用 `memory_write`，服务没有任务记忆队列；
  见 `docs/architecture.md`「任务长期记忆」。
- 定时 `scan-meetings-once` 只发现符合条件的已结束会议并报告新建会议任务数；会议结论 Memory 写入器已退役，不会由此服务命令触发或计数。
- `meeting-delivery` 仍是常驻业务循环，只投递已审核通过的会议结论，10 秒一轮就是它的意义。
  每个成功周期会刷新该组件的健康 tick 并清除旧错误；失败周期保留错误，不能用后续成功覆盖业务投递记录。
- 备份、cron 调度/派发和探针等其他常驻循环只承担基础设施工作，不产生业务判断。

数据库备份每小时检查一次，每天保留一份完整性校验通过的备份。每次未暂停且成功的检查都会记录
`database-backup` 健康 tick 并收口该组件较早的错误；暂停的检查不记为成功，备份失败仍走组件故障路径。

Agent Cron Scheduler 在保存触发记录时遇到 SQLite `BUSY`/`LOCKED`，且存储层有限重试仍未取得写锁，
会保留尚未保存的触发点，等待 1 秒后重试。该冲突不会生成失败运行记录或使 Service worker 退出；
触发记录仍由原有原子校验与去重事务创建。

任务卡死的回收由服务启动恢复、Consumer 的 stale-age 检查和 Dispatcher 的过期租约处理共同负责；
不再依赖一个隐藏的业务级维护循环。常驻组件 `runtime-attempt-reclaim` 每 5 分钟运行
`recover_stale_runtime_attempts`、`recover_expired_terminal_task_runtime_attempts` 和
`recover_stale_processing_reply_tasks`。后者使用与 Consumer 相同的停滞阈值和 generation/CAS，
只重新排队锁定时间已超阈值且当前执行代没有 `starting`/`running` Run 或 RuntimeAttempt 的
Reply Task。它独立于同步业务 worker，因此即使该 worker 卡在单次 provider 调用中，其他过期任务仍可恢复；
活跃执行仍保持 processing。邮箱退订的效果围栏与回执核对不变，重新排队本身不代表外部动作成功，
也不绕过其既有重试/对账门禁。恢复结果不会卡住部署前的静默检查。

启动恢复 `reconcile_done_reply_tasks_with_failed_current_run` 会校正当前执行代最新 run 为
`failed`、但 task 投影误为 `done` 的回复任务，并保留成功外部动作和已收口错误的排除条件。

启动和手动回执恢复共用同一个结案条件。若当前执行代已有获批方案，最新获批方案必须已完成系统执行且无需继续下一阶段，才能用消息回执修复任务完成状态。已送达的消息继续显示在 History，未完成的动作或阶段仍以执行结果为准。

## 进程、租约和恢复

- 生产入口是 launchd 管理的 `com.ceo-agent-service.main`，由 supervisor 管理 worker 和 audit-web。
- Supervisor 用每个主 service 进程独有的一次性管道信号等待启动恢复完成，之后才启动 Email worker。主 service 运行中退出时先停止 Email worker，再等待 replacement service 的恢复信号并重启 Email worker；Audit web 独立运行。
- 同一 `conversation_id` 同时只能有一个执行 Agent 持有 Codex session lock。
- 每个执行/审核 run 都有独立 lease、revision 和 transcript 范围。
- Dispatcher 对“租约已过期但 owner 进程仍存活”的来源不重新领取，以免重复执行。处理函数已经返回、只是以错误结束（记下 lease error）时，dispatcher 会把该租约标成“owner 已不在”（`owner_pid=0`、清空到期时间，按 owner 与 generation 围栏），来源随即按常规规则可再领取。
- History 解析本地 Codex session 路径时，按 `session_path_index.jsonl` 的文件签名缓存最新索引
  记录；多个 retry/run 复用同一 session 不会重复解析完整索引。索引被 Codex 或维护程序更新后，
  文件签名变化会使缓存自动失效，因此页面不会因缓存遗漏新 session。
- History 从既有工具事件归纳已完成的 provider 写入时禁用原生 CLI schema 发现；详情读取只使用
  已记录的回执和注册写入定义，不启动 `dws schema` 或其他外部子进程。
- 已被恢复器终态化或被新 generation 替代的 run 视为 lease 丢失；旧执行线程不会把该状态记录成新的任务失败。
- 回复队列的 `processing` 有双重恢复边界：十分钟没有当前 generation 的运行心跳会被恢复；即使运行持续续租，单次队列处理超过一小时也会被释放，进入既有重试或终态路径，避免反馈循环无限占用队列。
- Work summary 输入按 `source_type + source_ref` 幂等入队；重复扫描只能更新同一输入的载荷，不能把已经 `failed` 或 `skipped` 的输入重新打开。需要恢复失败输入时必须调用显式重试入口，避免周期扫描把终态输入反复改回 `pending`。
- 重启时，未完成的 Agent turn 统一按 `failed` 重试；服务不创建 unknown 或独立状态核对队列，也不依据工具事件决定是否重放。下一次 Agent turn 按业务 Skill 读取当前外部状态，再自行判断后续动作。
- 会议发现只相信自己能用的东西。结束时间取详情接口的值：列表与详情描述的是同一段录制，两者从不是一致性信号，钉钉 2026-09-18 移除列表的 `endTime` 后更会相差一秒到四十一分钟，而下游只用它做五分钟时长门槛、投递沉淀延迟、四小时日历匹配窗口和标题里的时间段。录制状态同样不做判断：钉钉改报数字码（已结束的录制上 2 和 4 都出现过），而仍在录制的听记根本不进列表接口。发现窗口为一周——迟到一周的会议跟进对参会者已是噪音，窗口越宽，provider 返回内容的任何变化就越容易变成一次批量重发。

- 一场会议可能被分成几段录制，每段各有自己的 taskUuid。同名且相邻两段间隔不超过两小时算同一场会议（由间隔决定，不按自然日切分，跨零点的会议因此保持完整）。后到的录制并入已有任务：转写与摘要接到第一段之后，会议结束时间顺延到最后一段，任务重开并**对整场会议重新生成总结**，而不是补一段增量。此时标题标注「第二次总结」。只有发送前已保存了另一条旧消息的凭证，才会在新总结发送成功后撤回旧消息；首次发送以及同一条消息的日历备注重试都不撤回自身。provider 拒绝撤回不算会议失败。

- 会议总结在 Agent 决策前，以日历组织者的完整名称通过当前 DingTalk 组织目录解析稳定身份；只有唯一精确姓名或昵称命中才回填组织者及同名唯一参会人，供来源和收件人身份核验使用，不因此决定业务收件目标。模糊、多候选或冲突身份不回填。日历中缺少稳定 ID 的其他参会人也按同一规则做唯一姓名/昵称补全。服务用当前 DWS 群搜索格式检索会议标题和摘要正文里的业务词，再读取候选群近期讨论，把去重后的实时候选及讨论片段交给 Agent。服务先用一次 `chat +chat-list` 取最近活跃群（约 70 个）及其最后一条消息时间，把搜到的群按最近活跃时间、再按群名词项排序，只对前 10 个读群成员和近期聊天；这两项读取结果缓存一天（`group_read_cache:v1:*`，只缓存成功读取，拒读和失败下次重读）。这 10 个按近期讨论、群名词项、参会人匹配排序交给 Agent，每个带 `rank`（如 `3/838`，在全部搜到的群中的名次）和 `last_active_at`；都不承接本次会议时由 Agent 自己搜群（Derek 2026-12-11：曾有会议搜到 836 个群，逐个读取用了 38 分钟，每次修订还要重读，输入 1.1MB 超过 Claude 上限）。Claude 输入超过上限时，尝试记为 `claude_input_contract_too_large`，不再记成 `runtime_executor_failed`。候选仍需核对相关讨论、业务承接和参会人与完整群成员的匹配，不能仅凭群名、词项重合或参会人覆盖发送。群搜索失败或结果不完整时任务重试，不将依赖故障说成“找不到群”。业务总结优先发到按相关讨论和参会人成员匹配选出的群；完整搜索后没有合适群时按「会议无合适群时的收件人」选择单聊对象。普通业务内容无需逐一核验群成员披露授权。裁员、减员、人员优化及其他人员敏感详情必须从业务群正文和标题中拆出，作为独立私信发送给身份、当前职责和该具体内容披露授权均有实时证据的个人；HR 群或高参会人匹配度不构成合并敏感内容的例外。敏感私聊按具体内容选择来源身份唯一匹配的应知情个人，参与该敏感讨论、承担相关决定或后续工作可以构成依据，职务本身不够。本人有依据时可被明确选择，不自动兜底。缺少敏感私聊或收件人依据时由独立 Audit 退回现有反馈修订流程，不能以省略并记录缺口作为完整发送。进入投递后复用同一个持久化投递键：钉钉发送使用由该键确定的 UUID，provider 成功返回会立刻写入同一键的回执。服务重启后，恢复的 worker 先复用回执；若进程恰在 provider 接收后中断，使用相同 UUID 继续投递，provider 的重复 UUID 回应视为原投递已送达，不能产生第二条群消息。

会议消息已有不可变发送回执时，恢复日历摘要先读取原事件；若描述完整包含同一冻结摘要正文，则记录
`already_present` 并结束摘要阶段，不再写日历或重发消息。否则仍按现有标记块更新，并要求原事件读回
与写入内容严格相等。

- 会议跟进的钉钉消息标题取 Agent 按实际受众核验的 `message_title`，原会议标题只有在该受众有权获知时才能沿用，不取群名或私聊收件人名；该标题只到达推送横幅和会话列表，聊天窗口里看不到，所以正文首行以 Markdown 一级标题（`# message_title`）写已核验标题，第二行以斜体呈现时间副标题（`*时间：…*`），二次总结另起斜体说明行。时间按 Asia/Shanghai 呈现：Minutes 交过来的时间戳是 UTC，直接格式化会把上午八点的会写成零点。Agent 的 `final_message` 只承载结论、行动和待确认事项，不重复会议标题和时间。正文用 Markdown 结构化：小节用加粗标签（如 **结论**、**后续行动**、**待确认**），多条并列事项用 `- ` 列表并在列表前空一行；钉钉这些消息以 `--markdown` 发送，加粗、标题和列表都按 Markdown 渲染（Derek 2026-09-24 确认渲染）。发送目标仍由已核实的受众决定，标题不参与路由或投递幂等键。
- 这一恢复规则适用于所有任务：普通服务重启只释放已经停止的 worker 租约，保留同一任务的执行代次、已准备消息和外部回执；恢复 worker 从这些事实继续。若运维明确完成了运行时/路由修复，则服务修复重试创建新的 execution generation 和新的 session 绑定，但仍复用同一业务对象及外部动作幂等事实；用户业务反馈重跑则按反馈闭环复用兼容 session。
- 外部动作的 operation、target 和 provider result identifier（若 provider 返回）会保留用于去重；缺少标识属于 provider/Agent 失败，不转换为额外状态。
- WeChat reader 由独立 launchd job 自动保持运行；worker 连续三次 IPC 超时后主动 kickstart 该 job，处理“进程仍在但 IPC 已卡住”的情况。worker 只恢复 reader 进程，不启动 WeChat 主应用，也不重放消息。
- 微信工作台查询已审定且已完成的 `wechat / prepare_reply` 结果，以任务、执行代和提案版本绑定。相同审核执行恢复时复用本地结果。桌面组件通过同一 loopback API 获取可在当前账号显示的全部待发草稿。「微信前台时显示草稿」默认关闭。
- 微信在前台且主窗口可用时立即显示非激活浮窗，优先贴右，左侧次之，随窗移动。切离微信、窗口关闭或空间不足时暂时隐藏，返回后可恢复。浮窗按入队顺序浏览，一次显示一条。新草稿更新计数，直到当前草稿被取代、核验发送或本人切换时才更换。右上角关闭和「稍后」将这条草稿记为已关闭浮窗，其余草稿可继续显示，工作台仍提供原草稿。复制仅写入剪贴板。
- 旧投递的 History 只读对账维持既有审核、候选、账号、会话和读回证据绑定。对已经完成的 no_action 任务，精确的未派发和完整 Reader 零命中可以用于记录历史 `confirmed_no_effect`。历史自动投递的批准、重试和再次发送入口已停用；旧未知结果继续保留，不进入草稿队列。
- OKR 无头来源启动使用进程锁；并发调用者取得锁后必须再次读取共享缓存，复用前一个调用刚刷新的认证信息，不能重复启动浏览器或把正常刷新误报为锁超时。锁等待上限为 130 秒，worker 运行上限为 220 秒，调用方上限为 240 秒；worker 超时后会先终止并回收自己的 Chromium 进程组。认证刷新通过 `app.service_browser.launch_service_browser` 复用现有 OKR 专用会话，不覆盖其 Cookie 或附属文件；Ego Lite、无头、钥匙串启动参数和既有本机 SSO 保持一致，不启动或清理独立的 bundled Chromium 子进程。其他调用默认仍使用每日 Chrome cookie 副本。本机 SSO 的登录按钮、账号头像和组织选项仅从当前 `.app-page.app-page-curr` 选择；Account 页通过容器外共享 `tablist` 的未选标签进入扫码页，等待 `.app-qr-login-page` 后继续，已在扫码页不反向切换。共享标签依据原生页面状态和 `aria-selected` 定位，不依赖本地化文案或固定索引。旧步骤 DOM 不参与选择。选账号后先等待当前页出现组织选择，仅选择配置的组织；仍停在登录确认页且组织选择没有出现时，才调用原生桌面确认。整次运行上限、账号、目标组织和凭据验证保持不变。
- OKR 共用 Skill source 模块使用 HTTPX 原生连接池复用业务 API 连接；每次请求仍显式绑定同一调用者的 headers/body，保留原无 Cookie processor 行为（含重定向）。周期、目标列表、每目标评论、每 KR 明细和进度均完整串行读取，不缓存业务数据；单阶段 30 秒、传输失败最多 3 次及 1.5/3 秒等待、worker 总计 220 秒均不变。包装器按 HTTPX 原生异常继续区分 HTTP 401 shared、其他 HTTP 状态 member、传输失败 member 与无效响应 member；不以库异常类型变化抹掉原诊断分类。服务依赖已含 httpx，共用 Skill 入口也声明相同安装要求。
- 叮当 OKR 的交互登录与旧无头来源使用同一专用配置目录和Ego Lite，均禁用 Playwright 注入的 mock keychain 与 basic password store 参数。Ego Lite 关闭后，两个入口能读取此配置目录以真实凭据存储保存的会话。
- `scripts/dingteam_okr_connector_snapshot.py` 通过已发布的叮当 OKR 连接器只读查询指定空间、指定季度和已绑定名单的目标及 KR。它保留全部分页收据，并核对目标归属和目标总数。其输出是目标快照，仍需同季度、同目标的钉钉客户端进展历史与评论才能形成完整的周报输入。
- CEO 服务可以将 `CEO_OKR_LIVE_SOURCE_COMMAND` 配置为 `python scripts/dingteam_okr_ego_source.py --user-id {user_id} --period-label {period_label}`，在 Ego Lite 中为本次读取新开的空间里打开页面，复用浏览器的登录态并读取同组织、同应用和套件的 OKR 页面。它调用该页面自身的个人周期、目标、评论、关键结果明细和进展接口，校验原生响应、请求身份、完整分页和关键结果归属。浏览器仍持有认证，命令不取出 Cookie、令牌或请求头，读取和评分遇到钉钉登录时尝试一次当前账号的一键登录，仍需人工完成时保留认证标签，同一窗口已有该登录页时复用它。正常读完后关闭自己的标签。认证不可用或提供方响应不完整时，原任务收到明确的共享来源失败，不能回退到旧业务数据。
- OKR 无头来源在请求业务 API 前校验新捕获认证的有效期。专用浏览器会话过期时返回明确的 `okr_headless_session_expired` 服务错误，不得继续请求并把认证失败误报为周期不存在。
- 个人季度不存在由共享 source 的 `MissingOkrPeriod` 类型表示：只有 provider 整数 code 0、完整且结构有效的个人季度列表及有效季度身份才能产生该结果。服务命令须指向 `scripts/dingteam_okr_headless_source.py`；旧 Skill 浏览器读取入口虽能读取已有目标，却未输出个人季度缺席收据。Codex 子进程保留服务进程的 `CEO_OKR_LIVE_SOURCE_COMMAND`，使 `agent_cli` 不会回读旧 `.env` 命令。headless wrapper 输出绑定请求 userId/periodLabel 的 `availability.status=goals_not_established`、UTC 采集时间、providerCode 0、periodsComplete true 和真实季度列表，不伪造 `processed` 空数组。认证准备、HTTP 401 和未分类共同来源失败保持 shared 技术失败；可明确归属单次成员读取的 HTTP 或格式失败使用 member 范围。错误按结构化 scope/code/detail 回到 source adapter 并抛出 `OkrLiveSourceError`，不靠错误文字猜缺目标或只用失败人数判断共享认证。依赖 wrapper 部署前必须核验本机共享 SDK 类型与打包 source 合同一致；保留共享目录无关改动。
- 过期的单人周 OKR 分析如果已经被同一管理者更晚周期的成功分析覆盖，启动恢复将旧作业置为 `completed`，记录 `superseded_by_later_completed_week` 并清除租约。它不再显示为当前 `running`；若相同自然键缺少缓存，正式分析流程仍会重新领取。
- 周 OKR 分析任务每次获得新的租约时使用新的 runtime 执行代次。单次执行中的结果格式修正保持有界；已终态的旧代次不得阻断同一分析任务在后续租约中的重新执行。
- 周 OKR runtime 租约过期并已记录为技术失败时，启动恢复必须同步关闭仍为 `running` 的父分析任务；父任务不得在没有有效 runtime 所有者时继续显示执行中。
- 所有需要 `BEGIN IMMEDIATE` 的 Store 写路径统一经过同一个有界重试事务。短暂的 SQLite 写锁在 Store 内等待并重试；只有超过上限的持续锁才上升为服务错误。队列 claim、反馈批处理和恢复路径不得绕过这一规则。
- 图片下载失败的服务错误记在需要这张图的 Task 的触发消息上（详情写明图片所在消息），该 Task 完成后随之关闭；图片在被引用的上下文消息里时也一样。

### Cron trigger 与 Consumer Dispatcher

Agent Cron 保存任务定义及其结构化 Skill refs、首选 Runtime route/model/options、工作目录、Cron
和时区。启动或主机恢复后，Scheduler 为每个任务最多补一个最近的已错过触发；更早的错过点合并，
任务创建时间之前的触发不补造，已有触发仍由唯一约束去重。之后恢复到下一个未来触发点。
手动运行只追加一次 manual trigger，不改变 `next_run_at`。正常到期时若上一轮关联 execution 尚未
终态，本轮以 `skipped` 和稳定原因结束；补跑则保留最近错过时间点，等上一轮终态后再提交。
若 Scheduler 派发时首选 Runtime 因 provider 暂时不可达而暂停，它不创建 `skipped` 运行，也不推进
该计划；后续 tick 在路由恢复后按原计划时间派发一次。多个错过点仍合并为最新一点。静态路由配置
错误继续进入 `skipped` 和 Attention。
seed 只迁移精确匹配旧仓库默认周期和时区的现有任务；
用户改过周期或时区时保留原值。配置变更生成新版本，不改写历史运行快照。

`scheduled_task_runs.snapshot_id` 必须引用 `scheduled_task_config_versions` 中的非空 `snapshot_json`。
完全相同的冻结配置只存一份；修改任务会产生新的配置版本，已排队的运行仍引用原版本。
Agent 执行使用 trigger 快照中的精确 managed Skill revision。该 revision 即使未载入当前进程的启动快照，也从不可变 revision store 按 ID 读取；缺失、Skill 身份不匹配或明确禁用仍拒绝，绝不替换为最新版。这样重试可以复用原输入绑定的 Skill 正文。

一次正常到期分为两个可恢复阶段：`scheduled` adapter 领取 `scheduled_task_runs.pending`，在一个
事务中创建或复用唯一 `reply_tasks.channel=scheduled` 输入、保存 execution link，并把 trigger
标记 `dispatched`；`scheduled_execution` adapter 再领取该未结算 execution source，按派发时冻结的
prompt、Skill protocol、首选 route、model、thinking 和 workdir 启动 Agent；首选线路失败时按统一
fallback 换到其余配置线路（Derek 2026-09-24，此前定时任务固定单线路、从不 fallback）。定时任务从同一个服务运行时取得线路配置、健康记录和刷新入口。Consumer 与 Audit 共用按任务首选线路排序的路由器，探针刷新后两者立即看到新的健康记录。managed Skill
使用精确 revision。已派发的 execution 在预检发现全部候选线路因探针过期或其他暂时性 provider 状态不可用时，
用 `scheduled_task_runtime_unavailable` 记录原因，并在同一执行代按现有任务尝试上限退避。线路恢复后从已有运行和动作回执继续；
耗尽时保存失败 Attempt 和路由原因，按常规失败路径通知。配置性线路不可用、Skill revision 或工作目录已不可用时，
execution 仍以 `skipped` 收口并产生 Attention。Scheduler 在派发前发现全部线路不可用时同样记 `skipped`：
配置性原因（未配置、缺能力、认证暂停）每次写 Attention，provider 暂时不可用造成的路由暂停只留下 run 记录和路由暂停状态。

创建 Audit 输入时，编排器从当前代次、当前 reply task 且已完成的 Consumer 运行中（包括此前反馈修订的运行），读取
`agent_cli.consumer_document_write` 已完成调用的结构化返回，或 Claude 轨迹中单个文本块／字符串承载的同一 JSON 对象，并投影文档身份、provider 写入结果摘要和
字节数；不把报告正文重复注入。无匹配返回时 Audit 明确看到空列表。该证据只证明服务工具
返回了什么，不证明文档已被独立核实或报告事实正确。该交接适用于 `channel=scheduled` 的
Agent 任务，不增加日报或周报专属规则，也不改变 Audit 的独立审查标准。
本轮交接与真实写入回执形状的验证见 `docs/archive/records/scheduled-audit-receipt-validation.md`。

服务命令任务（`scheduled_tasks.command` 非空）只有第一阶段：`scheduled` adapter 领取 trigger
后，在同一个 claim 内直接运行服务命令目录中的实现（例如 `produce-once` 是 DingTalk 消息
producer 的一次增量读取，与 `app.cli produce-once` 相同），成功后把
`execution_kind=service_command`、`execution_id=<命令名>` 链接到 trigger 并标记 `dispatched`。
服务命令本身不经过 Runtime、Skill 或 synthetic scheduled Agent；只有命令发现真实对象后，
对应的 reply、meeting 或 work-summary Consumer 才会处理业务队列。正常触发遇到上一轮未终态时，
记为 `skipped`（`scheduled_task_previous_execution_active`），不并行执行；补跑时间点则等待上一轮终态。
服务命令明确标记未执行时（例如消息扫描占锁、渠道未就绪、微信读取暂停），调度器保存为 `skipped`，保留原因，不登记成功执行，不清除旧故障。成功扫描且新增为零仍为正常执行。钉钉未读扫描只在读完列表及会话且未提前退出时推进扫描时间。
命令抛错时 trigger 以 `failed` 和
`scheduled_task_service_command_failed: <原因>` 收口；除依赖短暂不可达（DNS、网关繁忙、超时）
以外的原因每次写入 Attention。依赖不可达按持续时间判断：同一任务连续失败不足 15 分钟，或连续失败的尝试不足 3 次（含本次）时只留在
trigger 记录里，一次外部抖动不会在每分钟的命令上刷出成串同样的条目或 macOS 弹窗（单次慢失败可以自己跑过十几分钟，
只看时间会把两次慢失败误判成持续故障）；连续失败既超过 15 分钟又至少 3 次则写一条 Attention（该条未解决期间不再重复写）并只发一次失败桌面通知，下一次成功自动
在控制台标记为已恢复。从上一轮结束后的下一个计划时刻算起，若再过至少 15 分钟才创建下一轮，连续失败从新一轮重新计算。正常低频调度与运行中的耗时仍按原规则计算。每次失败保留记录，由下一轮正常调度继续尝试，不重放外部动作。
命令幂等，claim 丢失后的
重领会直接重跑。命令名不在目录中时 Scheduler 在派发前以
`scheduled_task_service_command_unavailable` 跳过。服务命令任务不经过 Runtime、Skill、
Consumer 或 Audit，也不产生 reply task、agent run 或 reply_attempt。

`scan-oa-approvals` 保留待办分页读取的原始暂时性异常；该错误只在进入业务任务写入前可以补跑。同一 trigger 分别等待 30 秒和 60 秒后检查领取权，最多发起两次补跑。每次调用前只接受同一调度、同一服务命令的较新成功回执，已有回执则记为 `skipped`，原因 `covered_by_later_service_success`，无新执行回执。认证和权限错误、已进入后续处理阶段的错误按原失败路径结束；预算用尽也保留失败。成功后由原扫描器和调度记录保存扫描结果，并结案可由后续成功覆盖的告警。

手动运行和自动运行采用同一桌面通知规则。服务命令 trigger 或 Agent 任务的 Reply task 写入 `failed` 终态后发送失败通知，依赖故障沿用上面的合并规则。标题包含任务名，正文包含失败原因。
成功留在运行记录；等待重试、跳过、仍在执行及单纯派发均不弹窗。定时任务配置没有通知开关，旧偏好仅用于保持运行快照的身份。
终态保存后，通知以尽力投递处理。所有桌面通知后端均不可用时记录错误，Task 或 run 保留其真实终态。

**内置微信渠道已于 2026-12-03 下线。** 启动 seed 软删除 `wechat-message-check-v1`（运行记录保留，不再触发），`wechat-produce-once` 不再被任何种子任务调用；无论 `CEO_WECHAT_SENDER_ENABLED` / `CEO_WECHAT_SEND_MODE` 如何，服务都不启动微信 sender 循环，不会向微信输入或发送。每小时运行质量扫描随下线移除旧 Reader 和发送队列检查，旧微信投递与核对回执保留原状态供 History 查询。微信已改由外部渠道 skill（messenger-connector）接入；本节以下内容描述当前的 skill Reader 行为（旧内置 Reader/Sender 的解密、IPC 与打包代码已删除）。

微信读取统一走 messenger-connector skill 的 Reader（`app/wechat/skill_reader.py`，`service.build_reader()` 唯一实现，旧内置 Reader app/IPC 代码已删除）。Reader 作为自己的 TCC 责任进程启动（`app/responsible_spawn.py`），完全磁盘访问需授给 Reader.app 本身；未授权时服务调用报 `backend_unavailable`（找不到微信 db_storage），即使在已授权的终端里手动运行能读。`wechat-produce-once` 每轮先用 Reader 的 `status` 记录唯一就绪账号（其他就绪账号标为 blocked），再照常运行 producer。Reader 契约第 2、3 版都接受（`status.schema_version` ∈ {2,3}）；第 3 版新增 `list-contacts`（通讯录，`friend`/`group`）与 `list-members`（群成员，带群昵称），第 2 版没有这两条命令，调用报错后调用方回退。目标选择器优先用通讯录全量（会话并入，`friend`→直聊、`group`→群），取不到通讯录时仅用会话；后端未给出发言人名字时，用按需缓存的通讯录/群成员补齐，`mentioned_user_ids` 保留 wxid。skill Reader 只返回会话最新的至多 500 条消息：按时间窗读取时，若这 500 条可能够不到窗口起点，需要窗口最旧消息或更多条数的调用会得到 `window_truncated` 错误，不会拿到看似完整的截断窗口。语音没有转写时正文为 `[语音·未转写，Reader 未提供转写]`，`save_message_audio` 报 `voice_unavailable`。

微信*发送*没有自动化：`service.build_sender()`、`WechatSender`、`WechatSenderClient` 均已删除（2026-12-16），`wechat / send_message` 不再注册到任何 action handler；`ServiceMessageSender` 只承载 DingTalk 文本准备。`wechat / prepare_reply` 的已核验草稿是 Agent 职责的终点，由本人在微信里亲自发送（见上文渠道草稿一节）；旧投递的只读对账路径（`app/wechat_reconciliation.py`、`app/wechat/accessibility.py` 的 `reconcile_incomplete_deliveries`）不变。Setup Wizard 的 Connect WeChat 步骤与 `app.wechat.cli cmd_status()` 现在都只调用 `reader.sync_account_state(store)` 再读 `service.capability_ready_account_state(store)`，不再假定 skill reader 支持 `discover_accounts()`/`probe()`。`wechat-produce-once` 这条 schedule 在数据库中仍是停用状态（`schedules` 表 id 3，`enabled=0`，2026-12-04 软删除，因读取侧曾停滞 12 天以上）；重新启用是一次部署后的运维操作，不在本次代码变更范围内。

`wechat-produce-once` 默认每五分钟对唯一就绪的微信账号跑一次 producer。Reader 的可用性是
`wechat.reader` 健康事实而不是 trigger 失败：没有就绪账号时命令返回跳过摘要；Reader IPC 连续
失败 3 次时把健康标为 degraded 并只记录一条 `wechat_reader_unavailable`（skill Reader 是按
请求起停的一次性子进程，没有可重启的常驻服务）；App Data 权限缺失只记录一条 `wechat_data_permission_required`；
下一次成功读取恢复 healthy 并清除上述报告。其他异常才是命令失败，trigger 记 `failed`。
独立 Reader helper 的账号发现只检查 Reader backend 支持的 `db_storage/message/message_[0-9]*.db` 分片；不会递归扫描整个 `db_storage` 树。
Reader 会把 WeChat 共享文章的标题、摘要和 URL 解码为文本，因此链接消息进入与普通文本相同的回复队列；图片目前只保留消息类型元数据，未提供媒体文件或视觉输入时不会被当作可读文本触发。
单聊只有非空的可读入站文本可触发回复。producer 在 Reader 扫描时将相邻消息间隔不超过五分钟的候选合成一段，等该段最后一条消息已安静满五分钟后，才以最后一条创建回复任务；未结束的段保持在读取水位之后，下次扫描继续合并。已完成的较早一段可先入队，群聊 @ 规则不变。这样处理时间按实际看到完整安静窗口计算，不依赖任务在下一轮扫描前仍处于 pending。
通过 History 发起的 WeChat 手动 rerun 会在决策提示中明确标记为 Derek 的主动重跑；消息时效和后续上下文仍会提供给 Agent，但不能单独把该 rerun 强制收口为 `no_reply`。

微信 Consumer 与 Audit 走通用 proposal 生命周期。已读的触发消息和近期上下文固定在同一任务输入。服务在 Audit 前准备最终回复文本和分身署名，SystemExecutor 只采用已审核候选。历史独立 `CodexDecision` 仍可从原生轨迹查阅。

同一 `wechat-produce-once` 周期检查待发草稿的本人出站消息，并为旧发送保留只读对账。每份草稿在当前账号和会话中按草稿生成时间查询有限窗口。Reader 返回不足上限且完整的数据时，核对本人身份、消息 ID、时间和逐字正文。匹配多条、读回中断或正文不同时保留未确认。同一会话出现更新草稿后，旧草稿只核验它可用期间已经发出的消息。写入时重新核对该草稿的可用时间窗，按账号、会话类型、会话与微信原生消息 ID 独占结算。复制本身不更新发送状态。

同一 Dispatcher 还通过独立 adapter 领取普通 reply、meeting、work summary、OKR review、
当前 BusinessTask 的 DingTalk Todo outbox。adapter 只读写各自既有事实来源，并统一 claim generation、lease、唤醒、
公平性和容量；Consumer 保持领域边界。主动唤醒之外的有界等待只用于跨进程写入和异常恢复，不是
用户配置。Status 为每个实际 adapter 展示 pending、oldest、running 和 latest error；scheduler
进程/扫描健康与 scheduled run 的业务结果分别展示，空队列不会制造 Agent run。

任务工作进程在 Supervisor 未要求退出时中止，Supervisor 在自动重启前记录进程故障。连续启动失败沿用首次故障的时间。替换进程首次成功完成派发检查后关闭进程故障。已有调度扫描故障以原调度、触发 ID 和冻结命令定位。只有同一配置命令之后完成的执行才关闭原故障。暂时性故障仍按既有重试及持续时间判断何时报告。

默认业务生产任务通过稳定 migration key 幂等 seed，共 13 个（9 个服务命令；CEO 日报、CEO 管理周报、OKR 管理周报和听记长期记忆整理是 Agent 任务）：邮件、钉钉消息、钉钉日历邀请、每小时
`:30` 的“恢复近期 DingTalk 消息”、会议、OA、会议行动项、听记权限申请、CEO 日报、CEO 管理周报、每周 OKR，以及每天
`20:00`（`Asia/Shanghai`）的 AI 听记同步，以及每 10 分钟的“整理会议纪要并写入长期记忆”；清单以 `app/agent_cron/seeds.py` 为准。服务命令任务不创建 Agent run，旧的 producer timing loops
已移除。以 Agent 形式创建的旧 `dingtalk-message-check-v1`、会议、OA、工作来源和
`ceo-minutes-sync-daily-v1` 在启动时原地转换为命令形式（保留名称、Cron、时区和启用状态，已删除的不动）。
仓库已退役的调度（`RETIRED_MIGRATION_KEYS`）在启动时走控制台同一软删除入口。调度和运行记录保留，运行仍可在 History 追溯。删除、启动恢复和在途命令结束时依据真实退役状态以及原失败触发的精确调度与事件身份关闭内部命令故障。暂停的调度仍保留未解决故障。
其中“会议行动项”命令还会在同一轮只读发现管理周报、项目管理部周报和部门产研周报；报告按文档内容摘要建立带
文档 ID、链接、统计周期和内容 digest 的 `work_summary` 输入，重复扫描同一 digest 不重复入队。较大输入的逻辑 JSON 字段使用带版本标记的无损压缩 BLOB，最终 Tasks 向量保留其 SQLite 值类型；Task Agent、语义导入、项目修复和 Attention 投影在读取边界解码。副本回放以当前投影返回的精确 TEXT/BLOB 值做 CAS、通过当前 Tasks 写入器沿用既有 codec，准确来源／状态／正文指纹及 lease 校验不变；小 payload 保持普通 JSON。`python -m app.work_summary_payload --db <database>` 只对仍需保留正文的非终态行按小批事务压缩，可续跑；done/skipped 行继续使用终态精简，不删数据或自动 VACUUM。
新安装创建的全部默认任务都是暂停状态，用户配好连接器后自行启用；seed 从不改变已有任务的启用状态
（Derek 2026-09-23）。独立 ASR 转写的单条听记恢复使用 `app.minutes_archive_recovery`：默认只预览；应用时先核验下载音频与 ASR，保留官方摘要失败和逐字稿，追加明确标示的内部摘要及补充转写，文件读回一致后登记同步游标；应用恢复与听记同步使用同一数据库进程间文件锁。AI 听记普通同步不需要 Agent 判断：分页读取
摘要与逐字稿、写入本地归档、维护内容游标都由 `app/minutes_sync.py` 确定性完成，时长不足五分钟的
会议直接跳过。
听记发现为 `all`、`mine`、`shared` 各页传入同一明确时间范围，从 Unix 时间起点到本轮开始，使用钉钉有界时间查询。按听记 ID 合并三种范围，继续检查迟获权限的历史听记。只有三种范围都到达各自末页才记录发现完整；既有 600 页上限、真实错误和权限处理规则继续适用。
成功运行的归档命令单行结果摘要会持久化到 scheduled run，并显示在定时任务运行记录中，包含
`discovered`、`synced`、`skipped`、`permission_requested`、`permission_pending`、`failed` 计数及可操作的跳过明细。
DWS 重试判断与业务错误读取共用同一 JSON 解析器，忽略前置的 CLI 诊断行，避免把明确的业务拒绝当作未知传输异常反复调用。听记详情明确返回已删除（minutes has been deleted 或 B_MINUTES_DELETED）时，权限任务单独统计 deleted，不申请权限。听记权限每取得一条申请回执即保存，扫描中断后沿用回执。Ego Lite 关闭自有空间失败时仅重试关闭一次。
钉钉听记返回单条业务拒绝（包括结构化的 `0002 / permission not true`）时，归档保留该听记为 `permission_pending`，等待权限开放，即使详情暂时无法提供时长。归档读详情返回结构化的 `1086 / none` 时同样保留待权限状态，仅用于此次读取，不作为申请权限的依据。原生 `dws` 若在 JSON 前输出插件或其他诊断行，服务从末尾 JSON 保留同一 provider 错误身份，不能把这类单条拒绝误记成整轮失败。时长取详情的毫秒值或列表中的微秒值 `durationMicros`，已核实不足五分钟的条目仍按规则跳过。仅有待权限项时，同步命令报告待权限数量并完成本次读取；文件和已归档游标只在实际读取内容后更新。访问请求仍由独立的听记权限任务按原听记页面、可用申请对象和申请回执去重执行。登录、凭据、传输和分页故障照常报错。
DingTalk 对无有效转写文本的摘要返回终态 `textGenerationInfo=SKIPPED/NO_VALID_TEXT` 与上游跳过的视觉摘要；同步器将其识别为空摘要，继续归档已有逐字稿。未知或不完整响应仍保留为单项失败。
History 也显示定时触发（Derek 2026-09-25，类型「定时命令」/「定时任务」，规则见 `docs/architecture.md` 的
「History 语义」）：任何定时任务的失败触发（之后同一任务成功过一次即为 `recovered`）、Agent 形式任务因不可用
被跳过的触发，以及结果不交给 Agent 的服务命令（听记同步、听记权限申请、OKR 周报）的每次成功运行；把结果交给
Agent 的生产命令成功时不进 History，它们排入的每一项各自是一条 History。邮件 provider 动作同样进 History
（类型「邮件动作」）。History 的列表、失败筛选、Attention 和状态统计共用邮件动作重试条件。已安排的延迟重读显示为待处理，缺少有效重试时间且不符合延迟重读条件的失败仍可见。

History 的回复类记录以 task 为核心：列表行带 `task_id` 与 `run_count`，行内链接指向
`/history/tasks/<task_id>`；该页只读取 `tasks`、`runs` 和 Attempt 投影，列出 task 的全部 run
（含历史执行代）与 Attempt，Attempt 详情页保持原样（规则见 `docs/architecture.md` 的「History 语义」）。

`POST /api/console/history/tasks/{task_id}/retry` 对 Reply Task 校验当前执行代最新 Consumer/Audit run 的可重试证据。最新 run 是已通过的 Audit（失败发生在系统执行阶段）时，同样在新执行代重开，等同 Attempt 级 rerun；没有 Attempt 记录的执行失败也能恢复。对直接 Email 退订 Task，只有当前不可变输入精确绑定退订 action identity，且没有 AgentRun、claim、receipt、effect 或 browser step 时，才在新 generation 排队。无执行标记时可开始；已有标记只在 task/action/input 完全匹配、状态为 `retryable`、错误码属于类型化瞬时浏览器错误且 retry budget 未耗尽时接续原预算。pending、unknown、身份不符或超预算标记保持原样并要求 reconciliation；不可变失败 Attempt 保留在 History。每个 action identity 最多 3 次显式重试，预算存于 service state，不随 generation 轮换重置。API 不执行 provider 操作、不写成功状态，worker 仍使用原 ActionPlan 和现有执行围栏。

微信 History 将草稿准备和消息发送分别投影。新草稿默认显示「待本人发送」，仅读回确认后显示「发送已核验」并提供微信消息 ID。对于历史自动投递，同一任务、会话和当前执行代的最新投递为
`failed` 或 `send_unknown` 时，失败 Attempt 继续在列表筛选、详情、状态计数和图表中显示
`failed`，不能被候选任务的 `done` 掩盖。旧代、其他会话和已有后续成功投递的失败不覆盖
当前状态；旧 pending Attempt 对应已完成任务仍显示 `done`。这些读取不改写历史记录或投递
状态，也不派发重试。
该投递优先规则只覆盖物理 `send_status=failed` 的 Attempt；非失败历史行继续按原任务投影，
列表、详情、队列计数和图表不得各用不同的覆盖条件。
听记权限扫描在打开后台后显式查询最近 30 天至次日的历史记录；后台默认只筛当天，
空表不能直接归因为账号缺少管理权限。只能通过听记页面向钉钉确定的负责人发出申请，
页面读回已申请状态后记录回执。最近扫描范围内已有回执的条目按持久游标每次最多复查 40 条，
权限仍未开放的记为 `waiting_for_owner`，尚未轮到本次复查的记为 `recheck_deferred`，不重复发申请。
DWS 读到详情后将条目记为可读。钉钉未提供可申请对象的记为 `unresolved`，后续扫描重查，
不得将其计为已通知。这些是完成的扫描所返回的条目状态，只有登录、传输、列表读取、
申请执行或申请回执验证等技术故障才记为失败。
听记归档保留分页失败前已经写入的文件和归档游标。任一列表范围未完整读回时，扫描结果会携带 `listing_error`，定时运行记录失败；后续完整读取才更新最后成功时间。
退订页返回的固定外部拒绝类别即使附带 `;operation=...` 阶段信息，也保留失败历史、
归为外部依赖故障而不计入待工程修复的 Attention；浏览器/会话自身错误仍计入 Attention。
历史微信投递为 `send_unknown` 时保留原状态。需要继续的旧回复由用户从 History 发起新的草稿任务；该执行只生成待本人发送的正文。

## 本机浏览器会话

听记权限申请、钉盘预览、直接退订和叮当 OKR 读取每次运行都在 Ego Lite 中新开一个服务自己的空间（Derek 2026-12-10：自动任务不占用操作者的窗口和操作）。新空间与操作者共用同一浏览器配置，因此复用已保存的登录态；运行结束即关闭该空间，只有需要人登录时才保留这个空间里的登录标签。不配置空间编号：此前写死的 5 号空间在 Ego Lite 重启后消失，退订因此连续失败为 `email_unsubscribe_browser_session_unavailable`。所有服务运行共用一把本机锁串行执行。原每日同步 Chrome 登录态的内置任务已退役，已有运行保留在历史记录中。通知优先复用 Ego Lite 中已经打开的控制台标签，其余通知链接通过 macOS 默认浏览器打开。

每天 `19:30`（`Asia/Shanghai`）运行的“申请读不到的钉钉 AI 听记”从听记管理后台发现条目，在听记页面提交申请并读回送达。对方批准后，`20:00` 的归档任务读取内容。服务以 `zh-CN` 加载管理页，钉钉显示组织选择时仍选取列表第一个组织。登录失效时在现有 Ego Lite 应用中重新登录。登录页加载超时或组织跳转失败继续保留失败记录，收到完整扫描结果后才恢复。申请去重和运行摘要沿用原有回执。

定时任务固定 Agent 案例在独立离线原生 CLI 中运行。评测 Consumer、Audit 和修订共享同一传输字段、标签与身份投影定义；业务规则仍来自各自精确 Skill 快照。冻结案例和评分函数，不改标历史失败；首轮、一次审核修订、实际正文/动作草稿与外部发布分别记录。参见 [Agent 验收记录](archive/records/scheduled-task-generic-agent-validation.md)。评测协议不改变生产 Consumer/Audit 契约。

叮当 OKR 实时读取和评分共用页面初始化。叮当应用加载后等待有内容的页面或原生钉钉登录。应用挂载后的空壳仍在等待范围内。返回登录时保留该页供继续登录，等待结束仍是已挂载的空壳时，从实际业务请求取得结果。

周报读取以叮当实际请求为准。SDK 返回未登录代码，或对应的原请求返回 HTTP 401／未登录代码时，来源报告共享登录故障 `okr_ego_login_required`。周报成员读取保留该原因，并按来源失败处理。Attention 从当前任务或当前运行记录的明确来源码展示登录提示。确认季度状态仍需成功读取本人周期列表。

管理者 OKR 周报的执行和独立审核按公司政策区分文档可见范围与群通知内容。公司允许全员内部查阅具名 OKR、KR 进展、评分及其依据，沿用原目录权限。内部读者超出管理群名单不构成退回理由。公司级群通知仍只包含公司摘要和独立公司页面链接。该授权不覆盖外部披露和其他隐私信息。恢复时复用原期文档与已核验回执，核对群内是否已送达后只续办缺失动作。

OKR 报告的应用层只读取明确群名的稳定名单和明确人员/周期的实时数据及来源回执。每人一次读取、单次最多 240 秒，模型可见真实步骤结果；纯本地 `ceo-weekly-okr-report/scripts/report.py` 按稳定 userId 准备输入、计算原有精确公式并渲染。Agent 保存成员产物以恢复进度，发布管理报告、成员子页并提出群摘要消息。恢复的 Consumer turn 先读 Audit 与当前执行代的任务工件，再复用同一 scheduled run 中仍存在的名单和成员来源回执；由于没有独立摘要查询接口，刷新缺失成员来源用于发现来源变化。prepare 对照新摘要复用未变化成员的完整分析，只重做来源变化或分析未完成成员；同一 scheduled run 内已有成功回执的来源不重复读取。已保存的成员读取回执只在 userId、姓名、职级、钉钉身份和周期完全匹配时复用；回执文件缺失或明确失败时，只补读该成员，保存新回执后再 prepare。先前曾成功读取不等于当前仍有可验证回执；`source_failed` 回执不会缓存复用。来源摘要相同但带 `analysis_failure` 占位的文件不算完成、不复用。OKR Consumer 同一轮必须继续完成所有可分析成员，不得主动以部分分析结束；只有实际 turn 中断才保留有效产物并返回可重试的不完整结果。逐 KR 检索独立证据，零进度或未找到佐证仍按既有评分规则完成并说明证据缺口；领导力和文化分数须由各自行为证据支持，禁止跨维度借证，Audit逐人核对七项维度证据和分数。未评分成员保留已知职级与逐人来源缺口，不生成分数。业务 KR 的完成档位与领导力/文化行为档位分别应用；行为评分使用正式维度，70–79 为符合标准，80 分及以上须有明确超出当前职级标准的具体效果（经理日常辅导、总监在团队内复用方法本身仍可属于本职标准），90 分及以上须具备对应榜样范围证据；显示分数保留一位小数并采用通常四舍五入。每次渲染后都按当前 manifest 写入或更新并完整读回全部报告和附录，即使成员分析没变；旧标题及旧读回不能代替本次结果。群提案逐字使用当前 summary.md；这些步骤由 Skill 与现有 Audit 承担，未新增服务发布门槛。原独立周报 Agent 子任务、租约/缓存编排和星期日重复调度逻辑退出当前执行路径；历史记录保留。

访问申请页等待申请按钮实际可用；非权限加载壳不能当作已可读，只有听记读取 API 确认可读。Lark 没有默认定时任务 seed。

内部投递、发送状态确认、错误恢复仍是内部机制，不外化为 Cron；催办不自动发送，只由 Derek 点按钮发送。

Task Agent 的 liveness 只认完整的结构化 provider stdout 事件续租（其余见 `docs/architecture.md`）：stderr 和未完成的 stdout 片段不刷新进展时间；原有同 revision 的重复失败上限仍然有效。

### 应用层边界

应用层不审核 Agent 使用的命令、MCP 工具、Skill、读写模式或工具名称，也不维护
`side_effect_state`、`unknown`、`reconciled` 等业务状态。应用层只校验最终 typed result 的形状，
推进 `done`、`failed`、`skipped` 和 `needs_human`（反馈闭环期间任务停留在 `processing`），并保存去重所需的最小外部事实：
`operation`、`target`、provider 稳定结果标识。纯读取不需要 receipt；写入中断时由下一次 Agent turn
按业务 Skill 读取目标状态，服务不启动专门的只读核对回合，也不因“未知工具”阻断执行。

Agent 也不得用嵌套的 `codex mcp list` 或 `codex exec` 子进程结果判断当前父 Agent session 的
MCP 是否注入；这类子进程只说明子 CLI 环境，不是当前 turn 的能力事实。需要 MCP 证据时必须在
当前 Agent session 中直接调用对应 MCP 工具；如果直接调用或 provider 操作失败，才可以把该具体
工具错误作为依赖失败返回。仅自报 `<server>_mcp_not_injected` 属于结果契约错误，会触发修正轮，
不能终结业务任务。

反馈、人工重跑、进程失败和 typed-result 失败都会创建新的 append-only `agent_run`，但不会创建
新的业务 `reply_attempt`。只要原 runtime session 仍可访问，新 run 就向原 session 发送
continuation；新 revision 或 Skill/契约版本表示业务规则/结果版本前进，不表示必须创建新 session。
每个 turn 都记录当前契约哈希作为回执，但哈希变化不能切断上下文。只有 provider 明确返回 session
不存在或认证上下文失效时，才创建新 session。

Agent 返回的错误只是它观察到的现象，含义由服务决定（`app/agent_reported_error.py`）。wire 结果里的
`error_retryable` 与 `error_authorization_required` 不被读取；`error_code` 先统一为小写，服务认识的码
（需要授权或确认、dry run、运行时风险拒绝 `provider_risk_rejected` / `provider_risk_refusal`、可自行恢复的依赖、浏览器工具回报的退订码，以及缺少已声明操作的 `operation_unavailable`、`capability_unavailable`、`write_capability_unavailable`）按服务政策决定是否重试、是否等人；原生拒绝拼写归一到终态服务码 `provider_risk_rejected`，原始拼写保留在 `source_code`，并命中现有历史拒绝重放限制。

Derek 2026-10-25/26：缺少工具本身不是失败理由。若原操作不可执行，但现有信息足以形成真实、有用的回复，Consumer 应生成给请求人的消息候选，说明未完成操作、已有材料和请求人的下一步，并走原有独立 Audit 与投递流程；不能伪称操作成功。只有操作和有用回复都无法真实完成时才报 `operation_unavailable`（提示在 `_CAPABILITY_COMMON_TAIL`）。
其他任何失败码记为 `agent_reported_failure`，走有上限的普通重试（同一 role、generation、revision 连续失败 4 次 turn，即初始调用加三次 retry，
终止为 `failed`，见上文），Agent 原文保存在 `source_code` 供排查。非失败结果（`needs_human`、`no_action` 等）上的码只作为原因标签，不驱动重试
或授权。编排层依赖的服务码（`runtime_*`、`codex_provider_*`、租约与恢复类）只能由服务写入，
Agent 写入时一律按 `agent_reported_failure` 处理。

服务反馈回调的结果格式校验失败属于结果解析失败：保留原始 `feedback_callback_pair_invalid` 在 `detail`，通过 `ResultParseError` 进入现有 `codex_result_invalid` 纠错流程；每次处理最多两个回合，同一角色/代次/修订连续四次失败后终止为 `failed`（首次调用加三次 retry）。校验不能抛出普通 `ValueError` 绕过编排后由调度器无限重新领取。该异常转换不改变反馈链接配对规则、历史来源校验、审核职责或调度器所有权。

**原则：任何更底层观察到的错误码或原文，被归并成更通用的服务码时都不能丢失，必须原样带到 Agent 报错记录里，供事后排查。** 通用化是给重试/授权决策用的分类，不是删除诊断信息的许可。已落实的例子：`agent_reported_failure` 保留 Agent 原文在 `source_code`；Agent 报告的 typed 失败结果保留其必填的 `summary` 在 `reported_summary`（2026-09-28，见下段）；Codex 进程失败保留 stderr 与 JSONL 里的 `error`/`message`/`detail`/`reason` 字段在 `detail`（`_process_failure_detail`，裁剪到 1000 字符、脱敏凭证）；路由执行错误沿 `__cause__` 链找具体解析/校验异常的 `reason`（`_runtime_failure_detail`）；退订浏览器错误保留异常类名和截断消息（见上文退订段落）。新增一处错误归并时必须同样保留来源，不能只留下分类码。

Task Agent 的 Memory 写入边界由提示词约束：可调用 `memory_connector.memory_write` 保存
当前证据支持的持久、重要项目风险与进度/状态更新，注明项目与原始来源，并以来源时间作为
`created_at`，使用 `type="text"`；没有持久项目变化则不写。此行为由 prompt 引导，不是工具层权限隔离。

Task Agent 不直接调用外部 TODO 写入；Task 7 的创建/完成 intent 在 Task 语义事务中排入
`business_task_todo_sync_outbox`，由 dispatcher 按 `business_task_id` 执行。创建仅限正式、开放、
有来源支持的明确负责人、已接受承诺且有来源支持的可解析 `committed_deadline_at` 的 Task；
estimate、requester/external deadline 和 next check 均不能充当镜像期限。外部创建保存 provider ID
再读回；若首次读回失败但 ID 已保存，后续 TODO 状态拉取按该 ID 重试读回并收口链接/outbox；若创建
结果未知且没有 ID，不自动重复调用或排入另一创建键。同一 Task 存在未收口创建 intent 时不会再排新的
创建。`failed` outbox 在有界 `next_attempt_at` 退避后才可再次领取。外部 TODO 状态轮询只按其 Task
链接关闭 Task，写入完成来源证据、事件，并关闭该 Task 的 follow-up；关联 Project 或同聚类 Task 不随之完成。

`maybe_create_dingtalk_todo` 必须提供当前 `business_task_id`；Todo dispatcher adapter
及 Status 中该 adapter 的队列展示只保留当前 BusinessTask Todo outbox。旧 link/outbox 的 schema、已保存状态、来源和
provider 回执保持原样，读取仍供 History、已发送 Todo 和 legacy-project 详情使用。
旧 Work Project、Work Todo、Work Update 保留各自 typed 历史行、reader 和由明确来源清单驱动的 task-semantic-import apply。
Derek 2026-10-20 选择：旧记录无法核验 current Task 身份时仅保留历史，不按公共整数
ID 关联或晋升、不取消或完成外部 Todo、不重发。完成扫描和未知创建回执核对仍只读取
当前 BusinessTask 的链接；旧 `active` 不再触发任何 provider 操作。

**催办由 Derek 点按钮发送**（Derek 2026-09-25：「催办应该变成 UI 上的一个按钮，让用户决定是否要发送催办（点击一键发送），如果后面有新的信息更新了 task，应该取消可催办状态」）：Task 详情页「催办」区列出该 Task 的全部 follow-up；待发送（`draft`/`approved`）和发送失败（`failed`）的每条带一个发送按钮，点击调用 `POST /api/console/tasks/items/{task_id}/follow-ups/{follow_up_id}/send`（带当前 `revision`），由 `send_business_task_follow_up` 当场发送：不看工作时间、不经 Agent 审核，点击就是决定。失败或结果未知的发送保持 `failed` 并把结果留在该行上，不排 Agent 修复；再点一次作为新 revision 发送，原 attempt 不改。Task Agent 把新信息应用到已有 Task 时，在同一事务里用 `cancel_pending_business_task_follow_ups` 撤回该 Task 其余未发出的 follow-up（`cancelled`，原因写明被哪条来源更新），同一来源信号新建的 follow-up 保留，正在发送的不动。

Task 7 的新 follow-up 只从链接来源信号的精确群/单聊目标与明确、可解析 `next_check_at` 创建，
不从 deadline 推导时间或猜收件人；`next_check_at` 只是建议的催办时间，不会到点自动发送。群聊回到精确
来源会话并提及来源证据支持的负责人；单聊发给来源明确指定的负责人账号，原会话 ID 保留用于核对。发送
（仅由上述按钮触发）有独立的 claim、lease、revision、幂等 UUID 和回执记录；发送中的租约过期或网络中断
标为 `unknown`，该 follow-up 显示为 `failed`，不自动重发，也不排 Agent 核查，是否再发由 Derek 再点一次决定。
旧 `follow_up_drafts` 只是历史记录，不会再被发送。

### Task 的来源与证据

Derek 2026-09-25 定的规则。Task Agent 用同一个长期 session 是为了不丢上下文，所以**不禁止它用之前的证据**，也不禁止它通过 `memory_recall` 顺着 provenance 找到原始来源；但每条来源都要能回溯到出处。

Console 的来源读接口分两步保持正文唯一：
`GET /api/console/tasks/projects/{project_id}/evidence?page=N&page_size=M` 只分页返回该 Project
保存的 `BusinessProjectEvidence` 引用，沿用 Store 的“最新窗口优先、窗口内既有顺序”，并返回
total/has_more/next_cursor；`GET /api/console/tasks/signals/{signal_id}` 再按精确 ID 返回完整保存的
`BusinessTaskSignal` 和不可变 source document 原文。长 JSON/原始正文不使用详情页的 2048 字符
投影，也不经过 display normalization。未知 Project/Signal 返回 404，已存在但无证据的 Project
返回空列表 200；读取在同一个 `read_snapshot` 中完成，不更新 Task、Project、Signal 或证据关系。
Project 详情仍只展示原有 20 条有界来源并保留 context 引文 pinned 语义；初次请求只读取这些来源的坐标和元数据。Task、Attention 详情也只返回来源引用，保留各自业务事实、证据角色、原始引文与事件。三类页面的完整原文由用户选择后调用现有 `/api/console/tasks/signals/{signal_id}` 单条读取，慢来源或读取失败不阻塞详情；未读取不显示为“原文不可用”。当前资料、历史修订、原文版本匹配及失败原因含义保持不变。
Task、Attention、Project、历史 Project、History Task／Attempt、Meeting、OA、服务错误和原生会话详情的页面状态均按当前实体身份隔离；Attempt 执行子页还区分 role，通用资源详情包含 endpoint／kind。切换身份会在该次渲染中卸载旧事实、快照、输入、忙碌状态、操作消息和按需原文状态；旧页的初始详情请求及按需原文读取会被取消，其读取回调检查取消状态。已发出的业务操作仍归原实体，其迟到回调不能写入新详情；同一 Task 的操作后刷新继续保留已展示事实。
回复任务详情复用已核验动作记录，按任务当前执行代次区分历史回执，展示执行时的核验结果和时间，不加载平台原始正文，不以任务完成推断外部动作。

Tasks 与 History 列表的结果、总数、分页、快照与错误按完整当前查询归属，搜索、筛选或翻页在当次渲染中隐藏旧查询快照；输入控件不重挂载，搜索焦点保留。同一查询的后台刷新继续展示已有快照，慢请求不被轮询打断。History 图表独立按时间范围归属，列表条件不重取图表；图表读取失败展示该范围的错误，不冒充暂无事件。旧列表行上的业务操作完成后，只刷新原查询，不重启另一查询的读取。独立 Attention 及其嵌入面板的定时刷新不重叠，刷新键变更和卸载会取消旧读取，迟到成功/失败与计数回调不得覆盖新快照；已消失问题的展开状态清除。上述均为前端读取归属，不改变业务执行、授权、审查、恢复或发送策略。

**每个决定引用什么**

| 字段 | 含义 |
| --- | --- |
| `evidence_origin` | `current`（当前 Work Item，默认）、`session`（此前 session 里读到的）、`memory`（Memory provenance 指向的原始来源） |
| `source_ref` | 来源引用；`session` / `memory` 时是**原始来源**的引用 |
| `source_excerpt` | prompt、Skill 和字段说明要求原文中连续的逐字摘录，保留标点、空格和换行；普通 Task 的原有校验仍不检查来源子串，日期证据及 Project assessment / Attention 引文仍按各自既有原文规则校验 |
| `source_link` | 来源有链接就必须给 |
| `source_description` | 没有链接时用文字描述在哪里，例如钉钉消息写“群 + 发送人”；`source_group` 加 `source_person` 也算 |

- 对 `session` / `memory`，链接和描述至少要有一个，否则模型校验拒绝。对 `current`，缺的定位由服务补：URL 引用、听记摘要里的页面链接、或会话加发送人；都没有时记录里仍有 `source_ref`。
- 普通 Task 引文的原有校验仍不检查是不是原文子串，逐字摘录是 Agent 指令，不是新加入的验证器。仍然要求：引文非空；负责人的名字必须出现在负责人引文里；日期证据仍要求是来源子串。Project assessment / Attention 的原文核验按前述独立契约执行。
- `session` / `memory` 只能用于完善已有 Task（`update_fields`）或记录候选。创建正式 Task、晋升、确认接受、身份合并仍要当前 Work Item 的授权与身份元数据；日期证据仍要当前来源和明确说话人。
- 引用的旧证据单独存成一条来源信号：`source_type` 为 `session_provenance` 或 `memory_provenance`，引文作证据文本，链接和描述放 `context_json`（`source_link`、`source_description`），群和人放会话标题与作者名，`cited_while_processing` 记录当时在处理哪个 Work Item。服务无法重读原文，所以这条记录标明的是“引用而非当下观察”。

### 展示型任务建议的领域存储

`RecordTaskSuggestion` 在既有业务 Task 表保存来源支持的建议，本分支 Task Agent 已接入 `TaskDecision.suggestion`，页面按当前 candidate 建议与真实晋升 Task 区分。新建议固定为 open candidate、commitment=none、无 formal_basis，实际 owner 和 deadline 为空；建议人选、理由、职责与事实的真实 Signal 引用仅在 `suggestion_json`。职责证明可以来自先前项目/人员分工，不要求最新风险原文点名，但不能把 Agent 理由当原始来源。建议命令只使用同一领域事务的 Task/Signal/evidence/event/Project link，既有建议 ID 的相同资料不追加事件，实际变化追加 details_changed；无 ID 的原来源重放保留最初任务身份，包括之后已由人类晋升的情况。建议更新省略标题或描述时保留原值，不把默认空字符串当成清空。

无 ID 的重放身份来自原创建或其他已有事件的命令结果，不来自所有 evidence link。后来来源只补证据且资料未变时，不制造变更事件，应用及重放都保留明确 task_id，由 Agent 对已检索事项判断关联。一条来源可支持多个 Task，合并也会复制证据关系，不能据此自动选定唯一任务或合并。

人类明确指派用既有 promotion 在同一 ID 晋升，保留 origin=agent_suggestion 和建议依据，实际 owner 才来自人类指派证明；真实接受、承诺日期与 TODO 资格仍按原生命周期。展示建议不产生 acceptance、follow-up、通知或 TODO outbox；不会因为历史 origin 永久拦住已由人类接受的正式任务。旧任务只增 source/空建议默认列，阶段、承诺、负责人及历史 JSON 不变。
这里复用已有“原始观察／未观察的引用”区分：项目证据、上下文引文及建议的发现/职责/事实来源不接受 `memory_provenance` 或 `session_provenance` 作为原文。并非限制工具权限，也不按正文关键词分类；原有一般候选 Task 使用 memory/session 完善信息的语义不变。

**批处理里的容错**：同一场会议的多个条目在一次提交里应用，一条不成立不应拖垮其余。

- 负责人证据不成立（负责人的名字不在引文里）的更新，只跳过那一条并写明原因。
- 一条只重复 Task 现状的 `update_fields`（标题、状态等都没变，且“unknown”的相关性不算判断）记为跳过，不报错。
- 检索上下文一定包含同一来源此前产生的 Task，不论词面排名，否则 Agent 看不到它们，会把同一件事再记一遍。

### 听记行动项的负责人

**问题**：钉钉从听记抽出的行动项，`executorList` 恒为空，负责人不在行动项里。所以负责人来源现在有两处：转录窗口，和整份会议摘要。

Task Agent 会把负责人证据再结构化为 `owner_kind`（`individual` / `team` / `unknown`）和 `owner_relation`（明确分派、自承诺、会议行动项、仅发言或未知）。只有明确指向单个个人且关系为前三种之一的行动项，才记录为正式 `meeting_action_item` Task，并保持 `assigned_unaccepted`；团队负责人、仅发言或关系不明仍是候选。缺少稳定 ID、日期或完成标准属于后续补充，不会单独把已经明确指派的行动项降级为候选。AI Minutes 行动项不以 `external_todo` 作为正式依据。

**做法**（`app/minutes_todo_context.py`，由 `scan_meeting_todos` 调用）：

1. 入队前读完整份逐字稿，DWS 正序参数使用 `--direction 0`（倒序为 `1`），并自动续读分页；**再读一次这场会议自己的 DingTalk 摘要**（`get_minutes_summary`，`minutes_full_summary` 取其 `result.fullSummary`）。
2. 转录窗口：对每条有有效 `createdTime` 的行动项，截取包含该时刻的那一段及前 6 段、后 4 段，每句写成一行“说话人：内容”放进 `transcript_excerpts`（钉钉的 `sentenceList` 把整段当作一句，所以在句末标点处自己拆句）。
3. 会议摘要：原样整段放进 `meeting_summary`，不做关键词或分节切片——钉钉的摘要经常直接写“行动项：**磊哥**与**周俊杰**负责代码 Review”，但可能出现在整场会议的任何位置，切片会漏掉切片规则没覆盖到的写法。
4. 没有摘录/摘要的情况：`createdTime` 缺失或为 0、超出逐字稿的行动项在转录窗口里没有摘录；逐字稿为空、或摘要为空字符串，对应字段就不放进去。逐字稿读取失败时仍继续读会议摘要，并把 `source_transcript_unavailable=true` 标记交给 Task Agent；Agent 只能基于实际传入的行动项和摘要作判断，不得从缺失转写中推断负责人、承诺或指派。若会议摘要读取失败，才将该会议保留为未入队、未记为已见并由下一轮重读。
5. 去重摘要仍只覆盖行动项本身，所以之后补读逐字稿或摘要不会让处理过的会议重复入队。

**提示词规则**：负责人是对话把事情交给的人或接下的人，不一定是说话人（甲说“你写下来”是指派给被点名的乙）；负责人引文可以来自 `transcript_excerpts` 或 `meeting_summary`，是一句带说话人标签、包含负责人名字的话（可摘取），常常不是决定本身的 `source_excerpt`；钉钉对认不出的说话人给的“发言人 N”是占位标签、团队或部门名（“研发”“算法团队”“Product Marketing”）也不是人，两者都绝不作负责人；转录窗口和摘要都说不清就留空——这是来源本身的边界，不是要去凑一个负责人出来。转写不可用标记存在时，Agent 只能使用实际可读的行动项和会议摘要，不得补造转写证据；没有明确个人负责人时仍不得将行动项升级为正式分派任务。日期仍不从听记取，因为没有可信的说话人到身份映射。

**回填已入库的候选**（已处理过的会议不会被再读到，所以必须回填）：`python -m app.cli backfill-minutes-owners`（`app/minutes_owner_backfill.py`）。

- 先从 Signal 事实只选符合条件的会议 UUID 与候选 Task ID，再按该 UUID 读取当前会议记录，核对响应记录的 UUID；缺失或不符时跳过该会议。只用该真实当前记录重读行动项、逐字稿和会议摘要，组装新的 Work Item，以新的来源引用再入队一次，由 Task Agent 用普通更新路径补负责人；旧库已存正文不能代替当前会议记录。
- 默认只预演；`--apply` 才入队；`--limit N` 取最近的 N 场。
- 转录窗口和摘要至少要有一个能读到才入队；两个都读不到才跳过该会议，`decisions` 里写明原因。
- 来源引用里的摘要覆盖行动项、转录摘录、会议摘要和 `BACKFILL_REVISION`，所以重复运行不会重复入队；改了提示词、引文格式或校验规则后递增这个版本号，才会让上一轮没补上的会议再读一次（2026-09-28 起是 4）。

### 控制台对候选 Task 的操作

Derek 2026-09-25。候选只是没确认的猜测，所以可以在控制台“忽略”，也可以“恢复”。Tasks 页面将“正式任务”和“待确认线索”分成独立视图；“全部任务”保留为诊断入口，可同时查看两种 stage，但不作为正式任务的语义替代。默认关注页仍只展示 CEO 需关注投影，正式项目单独展示。

- Tasks 页“待确认线索”（以及诊断入口“全部任务”）的候选行和候选 Task 详情页有忽略按钮，调用 `POST /api/console/tasks/items/{task_id}/candidate-decision`（`action` 为 `ignore` 或 `restore`，实现在 `app/task_console_actions.py`）。
- 忽略把 Task 状态改为 `cancelled`（阶段仍是 `candidate`），恢复改回 `open`。走普通的 `TaskSemanticService.update_task`，留下与其他变更相同的痕迹：一条 Derek 署名的 `console` 来源信号（`author_kind=human`）、`correction` 证据链接和 `status_changed` 事件。原发现证据不动，什么都不删除。
- 来源引用带上一次的 `updated_at`，同一状态下重复点击返回 409 `not_applicable`，不重复记录。提交后照 Task Agent 的做法重算受影响的关注成员。
- 只有候选可以忽略：正式 Task 有负责人和来源引文，状态只能由证据推动。控制台**不提供**“确认为正式任务”——晋升要求已识别的负责人和来自来源的负责人原话，点击给不出这两样，见 `docs/task-semantic-storage.md`。
- 忽略后的 Task 仍在“全部任务”里（灰显、划线），Task Agent 见到已取消的候选不会自行恢复它。
- `GET /api/console/tasks/all` 另接受 `owner=assigned|unassigned` 和 `sort=updated|created`，非法取值返回 400。
- 候选没有负责人是正常状态，界面不把它当缺口。

## 任务类型

- `okr_review`：指定人员和周期的逐 KR 评审。执行 Agent 按当前业务 Skill 读取实时
  `processed.objectives`/`processed.okrRows`，再生成评审；审核 Agent 审阅并反馈修改，
  修正版通过后才发送。底层读取错误（认证失效、浏览器/profile 锁、周期解析失败等）
  必须原样保留，不能被 `consumer_retry_exhausted` 覆盖。服务入口先复用有效 token；
  缓存过期时使用 OKR 专用 Ego Lite 会话启动无头浏览器刷新，不启动额外可见窗口。
  登录页存在“扫码登录”标签时优先走本机 DingTalk SSO 的该标签、已登录账号头像、
  原生确认和目标组织选择；若导航直接抵达 OKR 入口则接受该导航。当前中文登录页不能用
  英文 `QR Code` 标签匹配；可见的“立即登录”按钮可能被遮罩挡住，因此只有扫码入口缺失时
  才尝试直接账号入口。SSO 选择器/组织缺失和导航错误必须保留实际异常，不能静默吞掉后
  统一报“会话过期”；有限等待超时仍按真实认证/浏览器故障失败，不绕过验证或伪造取数成功。
  该任务的 `StructuredCodexRunner` 使用 `app/schemas/okr_review.schema.json` 声明
  原生输出：外围仍为通用 AgentEnvelope，`domain_payload` 为现有 OKR 模型的完整
  字段，所有 object 具备具体 properties、全部 required 字段和 `additionalProperties: false`。
- 管理者 OKR 周报使用普通 scheduled Agent 与 `ceo-weekly-okr-report` Skill。实时取数按成员执行；评分公式、身份绑定和渲染在 Skill 脚本，来源和发布事实使用既有记录。

## 文档索引

- 总体 A/B 架构：`docs/architecture.md`
- 路由失败和恢复：`docs/runtime-route-recovery.md`
- Runtime 路由、fallback 决策与 429 重试：`docs/architecture.md` 的「Agent 失败重试」与各 Runtime 路由小节，
  实现在 `app/runtime_fallback.py`
- 429 同路线重试在失败 attempt 已观察 session 时续用该 session，并提交 `continue`；冷启动首次返回
  429 也保留从失败 attempt 取得的 session。无 session 时重放原任务输入。细节见
  `docs/runtime-route-recovery.md`。
- Consumer/Audit 反馈设计：`docs/superpowers/specs/2026-08-06-consumer-audit-agent-design.md`
- OKR 领域输入和输出：`docs/superpowers/specs/2026-06-08-okr-review-runner-design.md`
- 当前实现：`app/agent_orchestrator.py`、`app/consumer_agent.py`、`app/audit_agent.py`、`app/okr_review.py`、`app/weekly_okr_report.py`、`app/store.py`
- 系统错误码目录：[`docs/error-catalog.md`](error-catalog.md)
### Production deployment lifecycle

SQLite failure diagnostics identify the waiting operation, not the owner of a cross-process write lock.

Production deployment is serialized at both the repository and service
boundaries. The deployer first waits for the persisted work leases to drain.
This includes valid dispatcher leases before an Agent runtime exists, meeting
preparation, and already-claimed meeting deliveries. Expired or terminal claims
and unclaimed ready-to-send work do not count as active execution.

Omitting `--target-commit` retains the
ordinary current-main deploy path: after the quiet wait it fetches once more and installs the newest
fast-forward `origin/main`, so commits pushed while claims were closed ride this deploy and the sessions
queued behind it find production already current and exit without draining again (a main rewrite that
drops the planned target fails before the stop). `--restart` does not accept a target SHA.

The repository mutex covers the protected-source unlock window as well as
checkout, build, verification, restart and relock; settings-only restart uses
the same mutex. If an interrupted fast-forward leaves only unstaged docs whose
bytes exactly match the fetched target commit, formal deployment stops the
service and takes its backup before restoring those docs to the current HEAD;
the ordinary fast-forward then installs the target. Staged edits, other paths,
or any content mismatch remain a hard local-change refusal.

The Email worker, Audit web, scheduled Email discovery, and scheduled report readers do not scan every historical email row while the service is starting or serving scheduled Email and report work; explicit and offline EmailStore callers retain full durable-row validation by default. Email detail reads use a new per-call read/transaction boundary on current records; reusing an idle connection does not cache record contents or retain a read snapshot.

### Public information and native reply recovery

The fixed Consumer/Audit rules now distinguish established public disclosure
scope from factual support. All-staff public OKRs and ordinary coordination
within their established audience do not require an additional personnel
privacy grant. A privacy refusal must identify concrete nonpublic information
and an audience mismatch. Public visibility still does not support invented
conclusions, dates, commitments, or nonpublic individual assessments. This
contract is included even when a persisted custom Audit Rules template exists.

Native DingTalk replies commit the existing dispatch claim before the provider
call. In Store19.9 the claim timestamp lives in its prepared Action’s
`postfix_dispatch_created_at` slot; the source-shaped claim API is unchanged. After an interrupted call, another invocation of the same prepared
delivery automatically performs read-only reconciliation instead of sending
again. A confirmed match requires exactly one unrecalled message with the
original conversation, quoted trigger, prepared body with the provider's
native mention of the verified trigger sender (rendered whitespace ignored),
and authenticated current sender. Its message ID and readback are
persisted as the normal outbound receipt. Empty, duplicate, mismatched, or
unavailable reads remain inconclusive; a bounded recent-message read cannot
prove absence and never releases the dispatch guard. This is recovery on
invocation, not a new background retry scheduler. A pre-send Audit rejection
does not create a dispatch or bypass authorization. Existing failed generations
without this new boundary still require the formal evidence-based recovery
path; their historical dispatch state is not fabricated.

定时任务列表和运行记录展示已关联回复任务的当前状态。派发成功后，仍以原任务的待执行、执行中、成功或失败为准。失败记录提供原任务链接，包括尚未生成 Attempt 的失败。

### Runtime result failure evidence

自动退订仍由当前 ActionPlan 授权。原信提供一键退订声明且所选链接来自该邮件头时，执行器用只读 IMAP 按原消息读取签名所需的字节。有效的 DKIM 签名必须同时覆盖 List-Unsubscribe 和 List-Unsubscribe-Post。验证通过后，执行器向原链接提交标准的一键退订 POST，无需启动浏览器。任务沿用原来的防重复提交记录和回执。原文和链接不复制到任务输入。无法验证签名时，由现有浏览器流程处理。

Unsubscribe forms execute through the exact native submitter selected by the
audited DOM model. Its selector is included in the control identity alongside
the form association, method, action and successful controls. The browser runs
the provider's submit handlers; the service does not reconstruct a GET or POST
from the form attributes. Completion still
requires the page's terminal readback, not merely a click or HTTP 2xx response.
An HTTP 204 from the exact bound form target and method is an explicit no-content
submission receipt. Native forms wait for browser navigation completion; async
submit handlers remain responsible for their visible terminal readback.
After a native form submission, the browser waits up to the configured browser
session timeout for the submitted control identity or visible text to change.
An unchanged form after that bound is an operation timeout, not evidence of "no
reliable entry" or a reason to manufacture a skipped receipt before an async
handler completes.

Rejected provider responses retain their numeric HTTP status in the
sanitized failure detail when supplied by the executor. Private response URLs and
subscription tokens remain excluded. A rejected response is not a success
receipt and cannot terminalize the unsubscribe as done.

An empty unsubscribe email field uses the original message recipient, not the
connected mailbox login. The direct operation obtains recipients from the
classification's exact account and stable message identity; only one parsed
recipient can be prepared. Missing or ambiguous recipients leave the field
unavailable rather than substituting the primary mailbox. Authentication and
mailbox OTP continue to use the connected account. The prepared recipient is
part of the complete form control digest, so hidden controls, submitter, target,
intent and form association remain checked before native submission. Prefilled
email fields must also match the source recipient; a missing source or different
prefilled address is rejected without submission. User
instructions to retain a subscription must not be recorded as provider opt-out
success or executed through an unsubscribe request.

`cancel-failed-email-unsubscribe` records an explicit principal decision to retain
one subscription. It requires the original task id, action identity, execution
generation and input version. The default previews without writing a decision;
`--apply` uses the configured browser profile's nonblocking lock and an immediate
database transaction. A changed identity or current plan, active dispatcher,
Agent history, unsubscribe claim, effect, step or provider receipt prevents
cancellation and requires reconciliation first. An accepted decision is stored
separately in EmailStore's `email_unsubscribe_cancellations` (schema 50), preserving the original failure and all history,
and the original task becomes `skipped`; no provider receipt is created. Repeat
apply is idempotent. The direct operation rejects the cancelled action, checks
again inside the profile lock before opening a page, and the durable write-claim
entry also rejects it. Missing-provider-receipt repair does not synthesize a
receipt for these principal cancellations. This is not a blanket address-level
unsubscribe policy or authorization to alter other mail actions.

Cancellation preview uses a read-only SQLite connection without constructing
execution stores or migrating schema.
Direct browser execution and result persistence retain the same profile lease,
including reentrant adapter calls that cross the session TTL. Before the first
browser operation, a generation/input-digest-bound execution-pending record is
written in the reply-task store's runtime metadata. Only an actual terminal
receipt clears that exact record. A crash, unconfirmed result or failed receipt
write leaves the record requiring external reconciliation and prevents a false
subscription-retention closure. An explicit retry of a worker-finalized login
or no-entry skip still requires its exact predecessor receipt digest; provider
completion receipts do not permit replay.

Real browser unsubscribe fixtures verify the persisted effect, continuation,
step, claim and receipt fields separately: only the receipt's `entry_url` may
contain the private entry. Returned redacted evidence must not contain it.
Entry reads can load redirects and resources under the existing no-network-
whitelist policy; these GETs are not proof of zero external effects. A discovered
form still returns a continuation without submission or terminal completion
until its control is accepted.

Successful multi-family email training runs use the successful `embedding-mlp`
entry in `family_results` for description optimization. The compatibility
`model_id` field may point at a traditional classifier and does not imply
embedding staged evidence. Classic-only runs complete without description
optimization; missing or corrupt evidence for a successful embedding candidate
still fails closed rather than silently clearing the training run.
Each scheduler cycle performs independent model maintenance before provider
observation, so the initial completion poll does not wait for IMAP inventory
or message reads. Observation failures retain their separate health record.

When a Codex turn produces no typed result or an invalid typed result, the
runtime attempt is recorded with the result-stage failure code
(`codex_result_missing` or `codex_result_invalid`) rather than the generic
`runtime_unclassified` code. This keeps Task Agent retries and Attention
classification tied to the actual failure stage; genuinely unknown execution
exceptions remain fail-closed as `runtime_unclassified`.

Unsubscribe page judgment accepts a terminal parent only when that exact email
action has one of the direct executor's existing retryable skipped receipts.
This lets the authorized direct reread obtain new provider evidence without
rewriting a completed reply task to pending. A successful receipt, missing
receipt, or failed terminal parent does not authorize this runtime operation;
the action plan and browser effect authorization remain unchanged.

Audit web startup does not scan and cache History lists or charts. History
pages are computed when requested. No page-result cache or background page refresh
can reuse another page size or hide a just-committed record.
History builds source-keyed top-level SQL branches explicitly and joins only those branches; nested Attempt provenance queries are never split by SQL text or formatting. Key counts and full page hydration consume the same source projections.
For failed Attempts, the History status projection also follows the owning
AgentRun's stable reply-task ID when the OA scanner has changed the task's
trigger key. Status filters and counts use that projected state; stored Attempt
and execution records are unchanged. A current candidate execution with an
unresolved uncertain receipt remains `uncertain`, even if the task closed;
independently resolved Attempts retain their resolution projection.
Performance evidence is in `docs/console-query-performance.md`.
Health readiness is not evidence that History requests or business actions
have completed; their APIs and provider receipts must still be read back.

History reads do not replay work or change stored status.

DingTalk meeting group searches explicitly request 100 candidates per page,
the provider's supported maximum, while retaining the complete-source check.
A partial response still fails closed;
larger pages do not change recipient ranking or authorize a send.

Worker status reads its local SQLite queue, Email health and component facts
on every request. These facts are not served from the last background payload:
after a worker writes its state, the next status request must reflect it.
External connector authentication probes retain their independent cache.

Typed result parsing preserves malformed or unclosed JSON as a result-stage
invalid-result failure, including its syntax cause. It is not classified as a
missing result. An earlier valid result in the same primary turn remains usable;
no JSON repair or successful external-effect inference is performed.

Manual reruns of scheduled Agent work preserve the original occurrence's
scheduled date, prompt, route, workspace, runtime options and run identity. They
create a new immutable input using the currently selected Skills on that
scheduled-task definition; automatic retries keep using the occurrence's
original pinned Skills. The original run and input remain unchanged. The manual
rerun budget is counted per exact scheduled input digest, so an identical input
still has the existing three-retry cap while a changed selected Skill snapshot
is a new input revision. Missing run, task or Skill material rejects the rerun
without queueing. Consumer, independent Audit, delivery authorization and
receipt gates are unchanged. A missing or invalid scheduled payload is rejected
instead of being rebuilt as a DingTalk message; the original scheduled run is
the authoritative source for explicit recovery.

The approved DingTalk send tool persists its exact prepared body and verified
provider receipt into `sent_replies` as soon as provider verification reports
`sent`, before returning to the Audit turn. A later invalid Audit result cannot
erase this delivery evidence. Pending or ambiguous verification produces no
successful History projection. This records one message's actual effect, not
completion of the whole proposal: the task and external-action completion
ledger still require the existing Audit lifecycle and evidence checks.

### Sensitive Result Classification

The post-process sensitive-result guard raises the same result-parse exception
as other invalid typed output. Rejection is recorded as `codex_result_invalid`
at the result stage, allowing the existing Audit result-correction prompt and
bounded attempt handling to operate. It is not a CLI execution outage. The
credential rejection itself remains unchanged; no unsafe result is accepted and
no content-feedback cycle is consumed by a parse failure.

### Daily Report Source Identity

Reports from previous scheduled runs can share the display title and summary of daily report `handled_today` facts; their completed status is evidence for that historical source only, not the current report's publication or notification.

# Email SQLite Contention Diagnostics

EmailStore and AutoReplyStore report connection contexts lasting at least one second, including
elapsed time and the caller's file, line, and function. This duration includes
lock acquisition, the body, commit, and close; it is not by itself proof of the
write-lock holder or transaction duration. Logs exclude SQL parameters and mail
content. Correlate the caller with the operating system's WAL-lock owner and
the affected run before changing transaction boundaries.

The Web process shares one successfully schema-initialized EmailStore between
registered email routes, Console detail routes and the email learning service.
Email route registration retains its existing initialization error boundary:
an invalid schema or account configuration does not prevent unrelated Console
routes from starting and is not treated as healthy email state. The Attempt DTO
builder queries this initialized store only for
an existing email-channel Attempt's classification and unsubscribe context.
Every request reads current records through an independent transaction boundary on a reusable connection; detail
results are not cached and requests do not repeat the full durable-state scan.

Direct provider-action claims hold BEGIN IMMEDIATE only over classifications
with pending or failed actions, rather than materializing every processed
classification's settled history on each poll. For each selected classification
all sibling plan versions remain visible: an older processing action still
blocks the current plan, dependencies and priority remain unchanged, and the
claim update remains atomic. Fully settled groups cannot yield a claim and are
excluded before rows are materialized. This requires no migration or replay.

A direct-action claim compares the Action owner's own stored `started_at`, read
inside the claim transaction, not the view's projected value. The view reports
a pending Action's `started_at` as NULL. The
status and attempt-count checks are unchanged, and no stored value is rewritten.

Email worker startup does not inventory or rewrite retired direct-v1 unsubscribe tasks. The explicit Email field retirement release preflight refuses a database containing that source; failed and skipped task history remains unchanged at worker startup.

OA History 的历史结果从同一 Attempt 精确引用的原始回执及同 Action 的事实投影读取；旧 provider JSON 和旧 executed-Audit 格式只在显式迁移中解析。缺失的运行、审核及 provider 证明身份保持 NULL，历史采纳结果不能充当当前 verified 执行证明。迁移前比较实际内联正文与引用正文，存在不同的非空本地结果就拒绝，原文和引用均不改动。已归一的当前事实在回退后再次迁移时保持原结论，不按旧正文重新推断成功。

质量检查独立读取回执投影中原有的 success/taskStatus 值，继续使用 SQLite 的 =1 与 upper(...)=COMPLETED 判定，不以 History 的批准结论或 done 状态替代。旧嵌套路径仅由离线来源转换器提取；当前 finalizer 在绑定精确回执的原事务内只投影当前扁平字段。两个字段都属于事实投影结构，NULL 值保留为 NULL；没有历史采纳结果的投影不新增外部执行状态。

# Task Evidence Repair And Retired Anchors

Meeting claims order attempts by the later of `eligible_at` and `available_at`,
with the job ID as the tie-breaker. A due retry is not ordered by the meeting's
original date: otherwise an old external dependency failure can repeatedly
occupy the single meeting consumer and starve pending meetings. The dispatcher
keyset scan and legacy claim path use the same ordering; eligibility, lease
ownership, and external delivery guards are unchanged.

Meeting delivery batches release still-ready claims on both normal completion
and exceptional exit. Cleanup never changes receipts, retry deadlines, attempt counts or terminal status.
Persisted `sent` receipts remain authoritative: recovery resumes only calendar
terminalization, not analysis or chat sending. Transcript-only meetings retain
the existing explicit calendar-skip receipt because no original event exists.

Meeting discovery may refresh a waiting recording, but once a job is queued,
claimed, retrying, ready for delivery or terminal, discovery cannot replace its
persisted source snapshot or participant evidence. Recovery refreshes failed
unsent jobs through the explicit replay lifecycle only when no standard or
sensitive DingTalk outbound is already prepared. A prepared outbound remains
owned by its existing delivery recovery path and cannot be cleared by scheduled
replay. When a meeting summary uses a verified attendee as its direct target,
the Consumer keeps supported ordinary assignments in that summary and leaves
non-attendees out of the separate follow-up candidates. The target correction
shows how to revise an incompatible candidate while preserving the supported
meeting facts. Independent Audit and delivery validate the resulting candidate
through the existing path. A failed roster lookup during rediscovery must not remove
`calendar_evidence` from an already queued job.
Recent-meeting replay uses the same ended-recording metadata contract as
discovery, without requiring the provider status to equal the literal `ended`.

Task Agent validates formal creation and candidate promotion owner citations
before entering its atomic domain transaction. A repairable evidence error is
returned with the rejected candidate and original context, for at most two
correction rounds. Task also supplies a compact correction bound to the native
session that produced the previous candidate. The runtime selects it only when
the actual route resumes that exact session; cold starts and other sessions
receive the complete source, semantic context and correction. Existing route
selection and format-correction policies are unchanged. Friday creates a new
thread on every invocation, so it always receives full repair context even when
a prior thread reference is stored. No domain changes are
committed before validation succeeds. Exhaustion retains a real failed run and
uses the existing work-summary retry policy; it never guesses an owner or
changes a technical failure into `needs_human`. Memory-backed ownership still
requires linked source provenance and an `episode_id`.

Current Work Item Project citations, including nested context and assessment
evidence, use the same exact source identity and contiguous-quote validator
before domain writes and again during atomic apply. Invalid current citations
enter the existing bounded correction rounds with the rejected candidate.
This does not rewrite or normalize quotes; exhaustion remains failed without partial Project or signal writes.

Date source, actor and exact-precision validation uses the same pure validator
before the domain transaction and during apply. Evidence errors enter the same
bounded correction loop; unidentified source actors or invented dates remain
invalid. Each semantic correction has a deterministic runtime operation key
`<task_agent_run_id>:decision_repair.<round>`; the initial turn keeps its run ID.
The router reuses a completed receipt only within that operation, so a changed
correction prompt actually executes a new turn in the shared Task session.
Corrections retain the original active Task run as their parent, not a Project;
input reset, orphan recovery and expired-terminal recovery close their no-effect
runtime attempts just as they close the initial turn. Existing memory and
deadline backfill parent identities are unchanged.

Both Cron-dispatched Work Summary consumption and the manual
`process-work-items` command use the same renewable Task session lease. A
claimed item whose session is busy is returned to the retry queue before any
Agent turn starts. Completion, exceptions and repair rounds remain inside that
lease; serial workers inside one dispatcher do not substitute for cross-process
session ownership.

An inactive `task-agent-project` anchor is a retained retirement decision.
Weekly-report registry rows and Agent Project proposals must not reactivate it
implicitly. The source-backed Task is saved independently, without a Project
link to that retired anchor, and the run records why the Project was not applied.
The general anchor registration conflict checks remain unchanged.

### 已审核来源、执行进度与失败展示

服务捕获的 source_bindings.value 是原始来源数据，不是 Agent 自己写的短引用字段。
日历卡片等来源可能把完整 JSON 放在 reference 中，不套用候选 reference 的
512 字符上限；来源仍接受严格反馈链接、凭据、实际对象/列表嵌套深度、JSON 字符串解码层数
与整个结果编码大小检查。对象结构最多允许 13 层，JSON 文本编码最多允许 12 层，二者分别计数；解码一个结构化来源字段
不会挤占对象结构深度预算。超过任一边界仍按敏感来源处理。13 层对象上限覆盖 OA 表格的普通 classInfo.sections 元数据；凭据名、凭据值和签名 URL 检查不变。
绑定元数据与候选字段仍执行原短字段限制。检查仅使用投影副本，不截断或修改
原来源、candidate digest 或派发前同对象回读比较。

来源快照中的反馈链接在检查副本中按 Markdown 链接和真实 JSON 容器读取；不要求其他参与者使用本人的外发签名、标签或段落格式。仍严格核对当前配置 host/path/query、生成 token、上下链接同一身份与唯一完整配对，额外未配对 URL 或凭据仍拒绝。只移除已核验 URL 的检查副本，不把来源链接当授权或外部动作回执。当前待发送正文仍要求原始严格格式；原 source_bindings、候选 digest、持久化结果与发送前来源回读比较不变，其他来源字段继续接受原有敏感值、深度和大小检查。确定性的来源结果验证失败记录 runtime_result_source_invalid、stage=result、source=service、retryable=false、session_continuable=false；不归为 CLI/provider 失败并反复恢复同一会话。

钉钉派发前复核历史上下文时，以原会话中的历史消息 ID 序列为准；同一 ID 的卡片展示文字变化不会使候选重跑。
钉钉候选的 task_context 来源快照与派发前比较使用同一表示：有消息 ID 的普通历史消息只保存 message_id；当前触发及其原生引用、缺少消息 ID 的记录、附件和其他业务来源保留完整内容，其他渠道不变。Audit 继续读取原任务的完整历史上下文；只有快照实际保存的全文才改为 source_ref，ID-only 历史不生成不存在的正文引用。敏感值、非法链接、深度和大小校验保持原样；触发、引用材料和模型输出中的违规内容仍被拒绝。

Attempt 详情的 system_execution 按 candidate、review、selection 绑定显示当前及历史阶段、声明顺序、未开始动作、失败/不确定状态和 provider 回执。只有 canonical action ledger 中核验成功的动作计为 verified；Audit approve 和用户选择都不能显示为已经执行。

History 的“外部动作”摘要按 receipt 的 `first_agent_run_id` 归属：属于当前 Attempt 所含运行的 verified receipt 才算本轮新产生的效果；本轮继续处理时复用的较早 receipt 单独显示为已复用，不冒充本轮操作或本轮 acting run。时间从 provider 结构化操作记录读取，以 UTC 毫秒精度呈现；Attempt 更新时刻不能替代原始操作时间。此规则只修正只读展示，保留不可变 receipt、原 done 状态和现有幂等复用语义。

失败 Reply task 的 Attention 诊断只读取本对象本 generation 的当前 run，显示原 source_code（无则 code）与明确标为“Agent 说明”的 reported_summary；缺少或坏 JSON 时保留 task error，不将 Agent 自述当作已证实的 provider 拒绝。Attention 按 Reply task 的当前状态计数，不为同一 WeChat task 的 failed delivery 再增加一条投递级记录；delivery 失败仍保留在 Workers 队列、History、Attempt 详情和 Reply attempts queue。History、Attempt 详情和 Reply attempts queue 对微信分别读取本对象当前 generation 最新 delivery：failed/send_unknown 不能被只表示候选完成的 task done 遮蔽。旧 generation 或其他对象的 delivery 不影响当前结果；这些展示不更新任务、投递或授权状态。
独立 Email 退订仍使用原有 direct executor、浏览器步骤和回执。无运行时调用者的旧 Agent continuation driver 已删除；Agent finalizer 不再从历史 Audit 声明触发退订、切换渠道或伪造执行成功。默认 developer prompt 和 OA 规则种子统一为新角色合同；既有自定义规则、managed Skill 配置与 runtime-only Skill 必须在安静的正式发布窗口中逐项发布并记录版本，部署代码本身不会覆盖它们。

Consumer/Audit stage clarification (2026-10-04): `continue_after_execution` means the next stage can run immediately from the verified result. A material-request comment or return ends its request stage with the flag false; only a later source update establishes material arrival and permits a fresh complete candidate. The request receipt cannot replace the material. Audit runner and the frozen model harness share `audit_developer_instructions`, including registered action contracts and exact provider-identity evidence; a project/request ID is not an OA process identifier, and a decision notification does not perform a payment.

角色 MCP 启动参数携带原领取 run 的 execution_generation，启动时与当前任务校验；旧回合不能在 generation 更换后绑定到新一代工件，运行中的既有读写仍逐次检查当前 generation。

真实、未解除的 provider-risk refusal 必须保留 failed 与原始错误码，不能因不重试改为 no_action 完成；Audit 对错误完成候选退回修正。历史同一动作拒绝不允许换键或渠道重放。保留既有历史拒绝与恢复限制，不用关键词推断效果。

### 调度异常的重试上限（2026-10-05）

Derek 要求自动重试统一最多三次 retry（首次调用之外），即最多四次调用。ReplyQueueAdapter 的 handler 异常计入既有任务 attempts，
不再退款或立即重新领取；前三次按共享指数退避延后 60/120/240 秒，第四次原任务记为 failed，
保留原错误、业务对象、执行代和运行历史。ScheduledExecutionQueueAdapter 继承同一规则。
共享上限由 `app.external_retry.MAX_AUTOMATIC_RETRIES` 定义；DWS 瞬时调用、同路由容量重试、
浏览器瞬时失败及其他自动重试默认读取这一上限，配置值不得放大它。
普通主动 release 仍是未执行业务的调度释放，不消费异常预算。Consumer 与 Audit 的已持久化
技术失败分别使用独立的每角色、同执行代、同修订四次尝试预算（每个角色最多三次 retry），调用前检查；
底层 code/source_code 保留，预算耗尽不伪造 needs_human 或业务完成。

DWS 网关自己的 5xx 失败（stderr 里 `error.code=1`、`error.reason=http_<5xx>`）以 `http_<5xx>` 作为错误码，
对消息读取命令按上述共享上限自动重试，用尽后仍标记为可重试的外部依赖故障、不进入 Attention；
消息发送命令没有幂等键时不重试。

## Runtime Context 与 Settings 渲染输入

Codex 适配器先应用角色和线路配置，从该组配置渲染运行上下文，再将输出格式说明和上下文写入最终调用。运行快照直接保存交给执行接口的同一份输入。 角色回合及通用调用遇到 Claude 输入上限时，记录具体错误码和能力失败，结束未提交的尝试。Claude 的原生输出参数与事件解析使用同一份 Schema。Friday 的角色回合提交已装配的角色说明、运行上下文和完整任务输入，使用已有角色输出约定。通用 Friday 调用只在任务指定输出结构时附上 Schema。

后台 Consumer/Audit 在实际 route 和角色工具配置确定后追加动态 Runtime Context；fallback
使用新 route 的模型、thinking、native cwd 和声明目录重新生成。目录来自最终 CLI allowlist 与
role server 描述，仅证明本轮声明的入口，不证明连接/认证/读取成功。资料根目录与任务工件目录
分开显示；Claude 的命令继承进程 cwd，Codex 优先显示明确 `--cd`，未知续会话目录如实标注。
任务、执行代、stage/revision 和后台 scheduled_consumer 绑定来自原任务与真实 invocation，
不按消息 channel、人员或关键词推断。稳定取证原则加入角色指令及契约 hash，动态时间不参与
会话兼容 hash。普通 Consumer 工作、Audit 只读及 SystemExecutor 受控动作边界保持不变。

日历任务先核实相关参与者时区与来源，按会议日期处理夏令时、跨日和不存在/重复的当地时间；
已知工作时段、占用和偏好用于选候选。对方时区未知时保留待确认，先交付本人侧带明确时区的
暂定窗口，不称双方均合适；已知时区也不证明对方空闲。结构化来源字段可投影到环境说明，
文本事实由 Agent 按原材料理解，不把机器时区或钉钉时间戳解析规则当成参与者时区。

Consumer 与 Audit 可以使用只读 `convert_dingtalk_calendar_time` 按 IANA 时区数据库换算时间。

每次 invocation 在现有事件流保存 `runtime.prompt`（准备输入）及适配器正常返回后的
`runtime.prompt.invoked`（适配器调用记录）。前者可能出现在启动失败前，后者也不代表模型已
接收或任务成功；两者不是工具进展、外部动作或 provider receipt。记录完整服务 developer/task
输入、实际 route、run attempt、执行代、修订与来源上下文，并复用已有凭据脱敏。

Settings 的 Prompts/运行输入 使用 `/api/console/settings/prompt-preview` 查看上述输入。
当前预览标注「所选路线的配置预览」，使用当前角色规则和已保存的完整任务输入；无完整上下文
的绑定任务显示不可用，不通过只保留原触发的重建冒充完整。历史预览只读既有事件，标明准备/
调用状态、run/attempt/generation/revision/stage/时间；旧 run 缺输入时不重跑、不写回、不补造。
页面范围限定为服务提交输入，CLI 自建系统/schema/history 不伪造为可见内容。预览不改变配置、
队列或动作事实，不读取外部日历和业务资料；历史指定的 role/task/route 不匹配时明确返回 422。

Prompts 内容标题随当前查看方式显示「模板」或「渲染结果」，与所选 Developer/User/Profile 页签对应；完整运行输入仍位于独立只读「运行输入」页签。

Developer Prompt 只承载适用于所有任务的角色、能力、证据、系统动作、对应路线所需的输出契约及共同工作原则；工作人格仍注入 Consumer 与 Audit，Audit Rules 只进入 Audit。Consumer 使用 Codex 或 Claude 原生输出 Schema 时，服务输入省去重复的完整 Pydantic wire schema 文本；Codex 的原生格式契约本身仍须提供，不能只给指纹；没有原生 schema 的 Friday 路线仍保留该文本，Audit 输入不变。所有 Consumer 路线继续共用不得直接发送对外消息、邮件或执行审批的角色约束；本精简不改变该约束、严格 Pydantic 业务校验、原生 schema、Audit 或 System 执行流程。OA、日历、消息受众、OKR、招聘和文档等专项流程由当前任务选择的 Skill 承载，不再作为全任务 Developer 规则重复注入。User Prompt 是 Consumer 的完整任务模板，必须包含恰好一个 `{{task_context}}`，仅支持普通文本和这个插槽。任务来源、定时要求、stage、反馈、既有回执及 continuation 先由服务组装成完整上下文，再填入插槽；不将旧消息块模板叠加到后台任务。Workbench、独立 WeChat、纯服务命令及 Email 退订保留各自入口和显式指令。

Consumer 和 Audit 每轮 Task 输入均传入当前任务已保存的专项指令，来源为「已保存任务配置」，现有运行输入快照记录该段来源和长度。Audit 不只从候选转述推断任务规则。`task_specific_instructions` 复用 Consumer 已有的精确 Skill 附录分离逻辑；只分离已知的完整末尾附录，不截断正文或按业务关键词改写。生成发现提示不重复预载，自定义 Skill 约定仍在 Skill 段保留。没有专项指令的任务不添加空段；审核权限、规则优先级、反馈和 session 行为不变。

Consumer 准备钉钉单聊候选前，使用触发消息中已有的发送者身份检查 `user_id` 和 `open_dingtalk_id`。已知 ID 填反时，现有结果纠错流程要求 Consumer 更正字段，之后再交给 Audit。

新 Consumer 候选的钉钉日历 `respond_calendar_event` 参数使用 DWS 原生响应值。`ceo-calendar-invite` 根据日程源端的组织者身份区分可响应邀请与本人组织的日程；本人组织的日程保留为真实占用，方案说明冲突。参数错误走现有输出纠正流程，历史候选继续按原文读取。
日历响应执行时在现有 Action 账本按钉钉当前账号和精确日程 ID 保留写入资格，然后读取本人状态。
钉钉单聊任务使用现有别名组织队列和回复上下文。引用附件的来源校验以同一已保存触发消息的钉钉原生会话 ID 为准，继续绑定原消息与资源摘要。
状态已匹配时以只读证据完成；已派发而待核对的写入仅通过读回恢复，同一账号与日程的后续写入须等待。
两个消息可各自回复；改选响应仍须由自己的候选经 Audit 后执行。

Codex Consumer 原生输出在 `decision` 内用 `anyOf` 绑定 `action`、`target`、`payload` 与当前结果允许的人工决策字段。普通结果的人工选项为空，其余人工决策字段为 `null`。`needs_human` 仍要求两到四个适用于同类任务的选项和完整的 `DecisionBasis`。`evidence_refs` 始终位于根字段。恢复为现有 wire 对象后再执行严格校验。
retry 的至少一项权限请求引用由完整 Consumer 合同验证，原生 Schema 不将该根字段重复放入 decision。

System Action Contracts 在 Developer 中提供由 docs/system-action-contracts.md 自动生成的 capability/operation 目录；目录以 provider-neutral 的 `read_system_action_contract` 工具名指向 Runtime Context 中声明的原生入口（Codex 为 `mcp__agent_cli__read_system_action_contract`，Claude 为 `agent_cli.read_system_action_contract`）。该工具保留动作表外的全部原规范正文，只返回选定能力／操作的动作表行；只给 capability 时返回该能力的全部操作。原有角色、identity、payload、target、回执和完成条件保持完整，不返回其他操作的表行。Consumer 提出及 Audit 审查相应操作前必须读取规范；契约指纹仍包含全文。结果 schema 在 prompt 中只去除 title/default 注释，保留字段名、描述、枚举、约束及原有 Pydantic 校验。Codex Consumer 使用当前 Consumer wire model 生成的 general/OA 原生 Schema；Codex Audit 使用当前 Audit wire model 生成的同一原生 Schema，选择、解码和恢复指纹与 OAuth/API 认证方式无关。动态 JSON 对象以键值条目传输，并在严格 Pydantic 校验前无损还原；Audit 的 outcome/feedback 条件与 Consumer wire 分支约束保持不变，revision、digest 和候选字段断言仍由当前 Audit 上下文及既有校验负责。候选字段断言路径不存在时，修正反馈会指出准确路径和该父对象可用的字段名或数组索引，不回显候选字段值；校验和审核标准不变。Claude、Friday 及其他运行时路径不变。配置路线验证状态见 `docs/archive/records/native-consumer-output-validation.md`。

OA 评论调用未提供稳定评论 ID 时，System 在同一次执行中立即只读原实例的正式 detail；摘要 records 只含操作结果，不能证明评论正文。该读回使用调用评论前记录的时间边界，并要求完整 detail 中唯一的 ADD_REMARK、当前本人 ID、完整获批正文和边界后的毫秒时间。若即时读回未能证明唯一匹配，结果仍为 uncertain；后续恢复使用持久动作键和首次动作时间重复同一只读核验，绝不重新评论。旧评论、其他作者、歧义或缺失证据继续保留 uncertain。回执保存原实例、原生操作类型／作者／时间与正文摘要，不编造 commentId、不复制整份审批详情；该读回不授权新的审批决定。

未精简任务的当前配置预览从原任务结构化输入识别冻结 Skill，使用任务内读取入口并标明冻结/当前目录来源；冻结材料不需要在当前安装目录存在。已结算回复输入的冻结正文精简后明确不可用。历史模式只展示选定原生 invocation 保存的服务 Task 正文，不追加任何新入口，也不由当前 Skill 或精简来源记录重建正文。

一次角色 invocation 只读取一次 Developer/User/Profile 正文，供组装、静态指纹与重试共用；Audit 不读取无关 User 模板。实际路线和工具命令确定后，再追加 Runtime Context。静态配置 SHA 写入运行期 runtime.prompt invocation facts，仅作来源回执；原生历史未保存这些元数据时不重建 SHA；Consumer 按 `conversation_id + route` 查找原 session，并要求所选 Skill 合同和当前 Developer 指令合同与保存值一致，否则新建 session；Audit 的独立 session 不与 Consumer 合并。

仓库受跟踪的 `data/prompts/developer_prompt.md` 是通用 Developer 模板，继续保留 Git 版本管理，
与已批准的 `app/defaults/developer_prompt.md` 保持逐字节一致。发布后的生产文件与回执一致
不等于工作树已干净；源码同步不放宽部署器的本地修改检查，也不允许手工重置生产模板。

Prompts 设置读取先返回 Developer/User 的已保存原文；某份模板验证或渲染失败时，仅该份渲染预览为空并返回明确的 `preview_errors`，编辑器仍显示原文供修正。保存仍需通过现有验证，后台角色调用仍严格验证，不自动迁移或覆盖旧模板。

精简只移除重复或已由任务 Skill 承载的流程说明，不改变角色边界、身份与证据规则、完整效果判断、业务结果模型或 Pydantic 校验。Audit 的候选、source_bindings、revision 和 digest 保持完整；只有 provider、object_ref 与来源 value 按排序 JSON 完整相符（保留布尔/数值等 JSON 类型区别）时，Task 中重复的触发正文、raw payload、历史消息正文和材料 reference 指向候选的来源绑定，同一输入内仍能读到完整值。来源不同时两份全文保留。未结算的定时服务命令在 `scheduled_consumer.skill_materials` 冻结完整 managed revision 或 operation snapshot；未结算的通用 Scheduled Agent 在 `scheduled_agent_execution.v1` 顶层保存有序 `skill_names`、`skill_materials` 及其来源，原始 trigger 投影只保留结构化 Skill 身份事实，不再次复制正文。冷启动和续接都从同一未结算持久输入恢复；已结算输入改为来源摘要，冻结正文读取明确不可用。每一轮 Consumer 与 Audit Task 只列当前选中 Skill 的名称、极简用途和按需读取入口。保存输入声明该名称为冻结 Skill 时使用 `agent_cli.read_task_skill(name)`；所选冻结 Skill 的 revision_id/sha256 未变且完整正文仍在同一 session 上下文时，发现提示允许复用已读的确切内容；新会话、来源变化或全文不在上下文时仍准确读取，不新增缓存或本轮读取回执。材料重复、损坏或缺失由精确读取报告技术错误，不得改读当前磁盘版本。没有冻结声明的已选 Skill 使用目录中的实际授权绝对路径调用 `agent_cli.read_skill(path=...)`；Skill 正文引用的其他已安装 Skill 通过 `agent_cli.read_skill(name=...)` 精确读取，不把依赖目录预装进 Task。旧任务的显式 inline Task 约定仍在每轮保留。正文不复制进新 prompt，也不根据任务文字猜测来源。未选择 Skill 时 Task 只给 `agent_cli.read_skill()` 发现入口；无参数调用返回授权目录内的全部 name 和路径，不重复所有用途描述；按主题 `query` 查询返回匹配项的完整 name、用途和路径元数据，均不返回正文，Agent 再按精确 name 或 path 读取。目录查询和 name 解析沿用相同授权根，越界符号链接不会进入元数据，重名明确报错。目录 frontmatter 只提取顶层 name/description，嵌套产品 metadata 不会隐藏可用 Skill。无论有无选中 Skill，显式自定义 Task 约定都继续在每轮 Task 保留；服务生成的发现文字由结构化来源标记识别，不重复注入。新运行事实记录实际入口来源与本轮 `skill_names`；未注入的旧全量目录不再作为 `skill_protocol` 保存。Email 分类、Meeting Alignment 与独立 WeChat 没有任务内读取工具；Email 和 WeChat 保留完整冻结正文。Meeting Alignment 的 Codex 路线在有冻结托管会议 Skill 时保留其完整正文，省去已执行的操作 Skill 正文；其他路线及没有托管会议 Skill 的运行保留完整冻结正文。Email 分类的 Codex 命令按显式内联 Skill 名称，通过原生 skills.config 仅禁用同名安装副本的自动正文注入；本轮服务选定的托管或冻结正文仍完整提交。此配置不重新启用或关闭其他 Skill，不影响 Claude/Friday 的原有单条消息提交，也不改变分类规则、工具权限、路由、审批或会话绑定。会议来源预装配不能代替冻结托管 Skill 中的业务要求，因此 Codex 的精简输入仍包含该 Skill 的完整正文，不能只提交名称提示。Runtime Context 缩短工具说明；Codex CodeMode 的可用工具清单显示原生 `mcp__server__tool` 可调用名称，Claude 保持 `server.tool` 表示法，其他环境事实不变。Task 中的 Skill 调用提示仍使用服务命名空间的 `agent_cli.read_*` 表示法；该提示与清单的区别在 `docs/archive/records/runtime-mcp-tool-name-validation.md` 记录。

Developer 保存先以现有渲染器验证，未知变量或不可渲染内容返回具体错误且不覆盖已保存正文；该检查属于配置格式合同。

低信息简短收口与轻量互动优先用原消息 reaction，避免重复短文字；涉及业务判断、承诺、解释、下一步或正式文字确认时仍用简短文字。已有 principal reaction 通常表示真人已轻量处理。该规则属于共同 Developer 提示，不改变 reaction Action 的输入、审核、执行或回执合同。模板发布仍由 `ci/prompt-template-release.json` 精确 SHA 限定。

配置回执同时记录 Developer 模板原文和渲染后共同原则正文的 SHA；相同模板引用的变量/文件/代码展开改变时，静态契约指纹也改变。静态指纹仍不是 session 身份；历史记录缺正文 SHA 时只显示未记录，不以当前值补造。

固定规则在已保存自定义审核模板前注入。

## DingTalk 临时处理表情

普通钉钉聊天消息被服务接入处理队列后，原消息上添加服务账号的文字表情「处理中」。
日历邀请、合成 service_task 和 dry-run 不添加。成功回复的 provider 回执写入 sent_replies 后，
立即移除这个临时表情；无需回复、失败、转人工以及待处理任务换成新消息时也移除。
待处理和执行中的重试保留表情。表情的添加、移除失败不改变业务任务或回复结果。

ProcessingReaction 在现有 service_state 保存文字表情模板与每条源消息的添加/移除意图；
正常生产和消费 pass 根据现有 reply_tasks 与 sent_replies 清理已结束的源消息，
同一条消息上未确认的同一项操作从 60 秒开始指数退避，最长间隔 15 分钟，重启沿用原重试时间。添加转为移除时立即尝试。退避不改变核验条件或业务结果。只操作本功能记录的源消息与服务账号的「处理中」表情。
对已结束任务的历史移除意图，若添加从未确认，服务按原消息 ID 只读核对原生会话。发现旧会话别名后，
同一原消息的完整表情清单必须可读，且不包含记录对应的表情模板，才在原状态附记
`reconciliation.outcome=confirmed_absent`、任务执行代、消息、真实会话和读回时间。
事务内再次核对任务和原意图；后续启动与移除跳过已对账记录。确认别名后不会向任一会话发送移除请求。
原消息缺失、读回异常或不完整、仍有相应表情均不能结案。
该进度展示不改变 Consumer/Audit 生命周期、发送授权或现有业务效果检查。

Meeting planner 的 `audit_summary` 不是审核回执。分析成功后，服务以独立 model-only Audit（无原生工具或 MCP）调用复核会议来源、群候选、准确收件人、正文与披露范围。会议原文明确把后续工作分配给精确收件人时，这项分工可作为向其分享完成任务所需简要结论和必要背景的依据；无需额外逐字发送指示，也不授权发送无关或敏感内容，职位本身不构成授权。运行器传来的 Codex JSONL 先提取最终 assistant 消息，路由器已规范化的纯 JSON 直接解析，然后对两种输入执行相同结果模型及候选 SHA-256 校验。审核输出绑定候选 SHA-256，并和候选及 Audit session 引用一并保存。只有通过该摘要绑定校验且 `outcome=approve` 的候选可转为 `ready_to_send`。对于无任何发送回执、无活动领取，且因候选与既有收件人绑定冲突而失败的旧任务，最新 Attempt 可以通过明确的 audit-only 恢复入口重新读取会议来源并审核原冻结候选；若上次 Audit 为 `return`，用户明确请求后可用同一入口再次复核。入口要求精确候选 SHA-256，不重新生成候选、不改目标或正文，并在解析前剥离旧审核封套。只有对同一候选的新独立 Audit `approve` 才以 CAS 回到原投递 worker；`return`、`reject`、Audit 错误和候选变化均保留失败且不触发发送。`return` 必须提供 rule/observation/requested_revision，服务持久化反馈并创建新 Meeting run 做最多三轮修订；用尽仍未通过才转入 `needs_human`。`reject` 转人工；格式或结果验证失败按原 Meeting 失败规则处理，外部依赖不可用沿用原退避重试。新投递和人工重排都会检查审核绑定，旧的未审核候选、缺失审核、修改后的候选或错误摘要均不得产生新发送。已经有 provider 回执时的只读效果核实与状态恢复沿用原有回执、正文、收件目标验证，不要求为既成外部效果补造审核。不可变收件人准备绑定、同一投递键、provider 回执和原目标冲突保护保持原样。

生产 dispatcher 为每个已领取的独立会议任务新建运行器及其 DWS 客户端。全局 Agent 容量为 3 或以上时，会议队列最多同时领取两条，给其他队列留出一个全局名额。容量低于 3 时只领取一条。每条领取继续续约自己的 Task 租约，分析和审核分别绑定该任务的 Run，审核通过后的投递仍由原发送 worker 和回执去重链路处理。

Meeting planner RuntimeAttempt 使用 `workload_kind='meeting'` 和准确 Meeting Run 的十进制 ID；独立 Audit 使用 `workload_kind='meeting_audit'` 和同一准确 Run 的十进制 ID。两者在 native `runtime_attempts.parent_id` 上都指向经 `meeting_alignment_runs` provenance 核实的那个 Run；Task ID 或无关 Run 不能代替该 owner。显式 source/native 转换分别保留新 source 的 `meeting_audit` 数字键，同时继续仅在转换器中处理历史 source `meeting` 键加 `:audit` 的记录。失败、启动恢复和回放检查同时覆盖两种 workload。

独立 Meeting Audit 的结果（`MeetingAlignmentAuditResult`）不含 digest：模型只返回 outcome、summary、feedback，Audit 提示词里也不放 digest，没有让模型抄写的字段。Audit 与候选的绑定由服务计算：`persist_audited_meeting_decision` 用被审核候选的 SHA-256 写入 `_service_audit.candidate_sha256`，读取时（`meeting_decision_audit_is_approved`、audit-only 恢复）重新计算并要求相等且结果为 `approve`；候选被改动则绑定失效。绑定保证不变，只是不再依赖模型转录。解析器对结构错误抛 `RoutedResultValidationError`，路由器对同一 Audit 会话执行唯一一次修正轮（`attempt_purpose=result_validation_correction`）；仍错则该次尝试终止为 `runtime_result_validation_failed`，Meeting Task 失败。已存储的旧 Audit 结果若仍带模型抄写的 `candidate_sha256`，读取时必须等于候选 digest，否则按未批准处理。

听记逐字稿明确提供发言人的企业用户 ID 时，会议名册按该 ID 读通讯录并确认同一用户。显示名变化不影响这条匹配。同名发言出现多个 ID、通讯录无法核实该 ID 时保留待核实。逐字稿的 union ID 仍只用于原始证据，不能作为私聊收件人 ID。

会议详情的 HTML 与 JSON 共用运行状态解释。当前会议仍在自动重试时，History 列表、筛选和计数均将最新运行视为待处理。详情另显示已安排的重试时间，保留原始运行状态供诊断。投递进度仍依据消息回执和日历写入结果显示。

控制台状态页的失败总数按当前任务计数。回复任务和执行记录都失败且指向同一渠道、会话和原消息时，汇总只计一次。没有对应当前失败任务的失败执行仍计入总数，各队列和历史保留各自明细。

会议投递循环会自动核对失败会议的主消息及单独发送的普通跟进、敏感私聊。它按原收件人、原正文和各自的钉钉回执逐条核对。当前审核仍有效且全部确认送达后，才补记整场投递结果。仍待更新的原日历沿现有队列继续，已有日历终态直接保留。计划含待办、回执不完整或送达未确认时，保留待核实状态。核对只读取已有消息的回执。

已保存整场发送结果、在待办阶段失败的会议可单独调用 `app.meeting_todo_recovery.recover_meeting_todos`。它复核原审核、每个目标的原正文与回执，并在原会话按发送账号和消息专属反馈链接确认送达。逐项审阅后通过 `active_keys` 指定仍有效的原待办，默认只读。执行时保留已有待办，只有查全本人创建的已完成和未完成列表、确认没有对应待办且没有未知创建记录才补建。每项按钉钉任务 ID 回读标题和执行人。全部核实后才将原日历交回队列，沿用已发送结果，禁止再发群消息或私聊。仍有未核实项时保留失败和已取得的回执。

常规会议投递与恢复按创建者分页，每页 20 条，以原生 `hasMore` 判断结束。相同记录跨页重叠时去重，整页重复、数据不完整或查询失败时停止创建。

Meeting Task 在有界 Audit 反馈轮用完后仍未获批准时，终止为 `needs_human`，原因记为 `meeting_audit_unapproved`。History 显示需要处理及技术详情。控制台重跑要求最新 Run 为 `failed` 或 `retry`，同时通过原任务的重开条件。已准备外发、已有外部回执、活动运行或占用均阻止重开。原 Runs 保留，重跑重新经 Consumer 和独立 Audit。

转录参会名单验证在完整已核实名单中唯一核对 Minutes 创建者，包括创建者为当前账号的情形。稳定身份和显示姓名的冲突须核实，重名歧义保持未确认。已核实创建者保留为参会人，发言核对按逐字稿中的实际发言人进行。

会议总结按明确选中的群 ID 核对群候选。单聊对象和待办执行人有稳定 ID 时，用来源名单确认身份并补全显示名。服务从议题状态和正文结构计算发布原因，有实际待澄清问题时才填写问题。历史候选仍可按原记录复核。

新会议的群正文在对应行动旁用 `<@user_id>` 引用实际账号。服务用会议来源、已核实的待办负责人或通讯录补全显示名和钉钉投递 ID，并绑定到同一审核候选。独立审核从完整原文判断身份、分工和受众，未参会负责人以原文的明确分工为依据。投递按稳定 ID 转成钉钉原生 @，日历备注和通知显示姓名。已审核在途候选继续读取自己的姓名名单和原投递计划。

会议待办的期限源于会议实际约定。规划遇到只有日期、星期或「上班时」等无明确钟点的期限时，在标题保留该期限和「争取」等限定词，`due` 留空。明确钟点用带时区的 ISO 8601 时间。不可用的截止值在独立 Audit 前清空，钉钉投递省略空值。独立 Audit 根据完整逐字稿核对负责人、行动和实际期限，综合标题和结构化日期判断。分工和期限可以出现在不同段落，措辞差异或时区等价无需修订，期限缺失、写错或无依据时要求修订。历史 `source_excerpt` 可读，新候选可省略。现有日程引用只选择当前钉钉日程的事件 ID，服务填入源标题和开始时间后再审核。 规划输出契约只声明实际需要模型填写的字段，所有可见对象字段按原生输出接口的格式声明。

逐字稿的 `unionId` 独立于企业 `user_id` 和 `open_dingtalk_id` 保存。创建者没有企业身份时，可用同一录音内与其姓名唯一对应的 `unionId` 核验说话人；身份冲突不通过核验。该身份不作为消息收件地址，直接投递仍使用独立解析的企业 `user_id`。

定时 Meeting 重放仅重新开启没有结果、也没有已准备钉钉外发动作的失败或 `no_action` 任务。检查使用 Phase 2 TaskBusinessKey 中保存的原生公开投递键，并同时检查主键、`:sensitive` 键和 `:target:` 派生键；准备好的 Action 即使没有 provider 回执也阻止重放。不得从 native Task ID 重建 source key。prepared outbound 仍由原有投递恢复路径处理；重放不能清除后重新分析其既定动作，也不能改变已绑定收件人。

## Meeting Audience Recovery

独立会议路径复用共享消息受众合同。候选级保密历史拒绝保留为明确未知证据，继续读取其他
候选；不当作空讨论、无群或发送许可。群成员完整性和真实群人数独立于会议参会人数。
Agent 依据实际讨论、完整当前名册、稳定身份、当前职责和内容披露范围决定群或明确私聊。
共享群发现对每阶段保留候选的完整成员和近期消息采用固定最多 4 个并行只读调用、每批最多 4 项，按原输入顺序消费结果后执行原筛选与稳定排序；不缩小候选集或改变阈值、完整性、逐项证据、读取计数及错误分类。并发完成顺序不影响同分候选顺序或首个失败；失败后不提交后续批次，等待已启动读取结束，不额外重试、缓存或发送。 DWS 执行边界仅允许原生 `chat group members` 与 `chat message list` 共享固定 4 个读取槽；其余命令及隔离进程命令仍全局排他，须等待已启动读取结束，所有命令继续使用同一启动间隔和原超时、错误处理。
会议群发现的成员重合度用于排序，完整日历名册与转写参会人都先按现有发送可用性和标题规则预选，再读取保留群的完整成员；无标题匹配时仍保留原候选范围。适用成员资格过滤的其他调用继续先核对成员资格，避免被不合格的同名群遮蔽。被标题规则排除的搜索结果不再消耗会议成员接口额度；入选群读取失败仍按原依赖退避，身份、完整名册、讨论和独立审核要求维持原合同。听记回退名单还包含听记列表明确标记的创建者，即使其没有发言；创建者只有经现有目录查找唯一解析为稳定 user_id 才成为可选参会人，无法唯一解析时不推断投递身份。
钉钉群成员的原生只读分页返回 430104 限流时，在现有客户端重试预算内至少等待 10 秒后重读同一群和游标，保留已读页面。预算耗尽后沿用原会议重试流程；群成员变更和消息发送沿用各自的错误处理。
已核验的日历或听记录音名册已用 `user_id` 确认本人但没有 Open ID 时，会议读取复用原 `get-self` 响应中的 Open ID 补全本轮参会人资料。保留名册已有的 ID 以及录音名册原有的完整性判断，同一 Open ID 已属于名册中其他人时不填。群成员匹配仍依据实际完整名册，投递仍经过独立审核。

业务单聊使用来源中的稳定参会人 ID。一对一通话的逐字稿只标出匿名说话人时，普通总结由 Agent 按标题和会议上下文识别对方，通讯录可按姓名或别名给出唯一可投递账号。服务把通讯录姓名、稳定账号和原会议一并交给独立审核进行语义核对。执行使用该账号的稳定 ID，并拒绝发送给本人。
个人私聊仍要求完整日历两人名册。正文同一私聊受众合并发送，不凭 HR 职务扩大披露范围。
计划群不可发送时保留失败，不能自动改投组织者或本人。
恢复前精确核对主消息及敏感消息已准备正文与本次披露范围，不仅检查相同受众分支。
旧 HR 合并正文若含仅适合另一受众的敏感部分，在任何发送之前明确失败；不覆盖正文或伪造送达。
会议准备在现有 `service_state` 的 `meeting_delivery_target:v1` 命名空间原子绑定规范化目标与
原动作正文，发送及复用回执前再次校验目标。新投递键包含规范化目标的 SHA-256 指纹；旧键仅在
其已有目标绑定与本次目标完全一致时复用，因此不同目标不借用原回执。旧 prepared 缺少目标绑定
时不从新决策推断或回填，明确保留未核实失败。重跑和来源恢复门禁同时检查旧键及目标专属键，
防止绕过已准备动作。无需新增表、列或历史数据 apply。
Consumer 的来源身份校验用完本轮修订后，只有原任务仍有自动尝试额度、
没有已准备投递、外部动作或保存的送达结果时，才把准确的拒绝原因写入
`meeting_target_revision`。下一次 Consumer 同时收到这条原因和上一份独立
Audit 的反馈及轮数，形成新候选后仍须独立审核。已有外部动作记录或尝试
额度耗尽时，保留 `meeting_target` 失败及被拒收件人。

Provider 明确返回 `success=false` 的主消息或敏感消息记录真实失败，不继续发送后续部分，
不把缺失的送达回执升级为 `sent`。

`rerun_meeting_alignment_jobs` 是原身份重新分析入口，不是送达重试。事务内要求未保存任何
部分效果、未准备主消息或敏感消息、无已有回执、无锁/活跃 dispatcher 或投递归属，且无活跃
会议/运行时回合。已准备或已部分发送必须沿原回执恢复，不能清空重做候选。历史运行不改写。
这些身份和归属检查不证明模型所写业务理由真实，也不代表会议已迁入通用 Consumer/Audit 引擎。
精确指定 Minutes UUID 时，列表中同一 ID 的重复条目只形成一次来源刷新和恢复结果，不把已排队的恢复误报为失败。重开时清除旧发送候选，但保留有效 Audit `return` 的反馈与反馈轮数，供新 Consumer 继续修订；仍须重新进行独立 Audit。Console 可从最新失败 Meeting Attempt 显式请求重跑；入口确认 Attempt 仍是该 Task 最新运行后，
按精确 Minutes UUID 只读刷新该会议的来源与参会名单，再调用同一受保护重放方法。来源不可用或任务
不再符合重放条件时保持原状态。后续重新进入普通 Meeting 分析和独立 Audit，不直接发送，也不跳过
原有外发回执门禁。

`import-meeting-asr-transcript --job-id ... --input-json ...` 先只读预览目标任务和 ASR 元数据；
带 `--apply` 时，事务再次校验任务仍为未锁定的 `failed`、会议身份和日历参会证据不变、没有
投递回执/部分效果/活跃 dispatcher 或运行时 owner。它把完整 MCP ASR 分段、音频 SHA-256、模型
和完成分块数附加到原 `source_json`，保留已有来源事实与运行历史，并把同一 job 重新排入 `retry`。
分析及投递均从这份持久化 ASR 来源读取；无说话人身份时不把文本归给参会人。ASR 只替代失败的
逐字稿读取，不跳过 Meeting Agent 的内容、目标及受众核验，也不直接发送消息。并发改动、回执或
活动 owner 会使 apply 失败；不得通过再次导入或直接重置任务绕过该门禁。

### 历史反馈链接的来源读取（2026-10-07）

Consumer 捕获的历史来源文本可能合并多条消息；校验器按反馈 token 与 attempt ID 分组，并要求每组各自包含通过配置 host/path、query 字段和评分验证的上下反馈链接。旧链接的触发/回复预览各自仍接受敏感值检查，但文字差异不使当前任务失败；Markdown 来源解析保留 URL 原文，以便只在结果检查副本中移除经过检查的链接。当前待发送正文保持完整 query 的严格配对，来源原文、候选 digest 和执行前来源比较不受影响。

## Storage retention (2026-10-09)

工作汇总输入进入 `done` 或 `skipped` 时，在同一业务投影事务中删除排队正文，只保留来源身份、来源时间、原始正文摘要与字节数、明确的精简标记及既有状态和运行引用。同一来源再次入队不会修改执行中或终态记录，迟到的失败或重试不能重新打开已精简终态；`pending`、`processing`、`failed` 输入保留准确正文供续跑。显式维护命令负责历史终态正文清理，初始化不执行该批处理。History 只显示来源元数据，历史语义导入需要原始证据时明确报告正文不可用。已采纳的业务证据、结果与执行回执不受正文清理影响。

回复任务在既有终态结算条件满足后，将当前输入、输入版本和对应 Attempt 的输入文字改为来源摘要及引用；每份被移除的原文都保留准确 SHA-256 与字节数，Attempt 只绑定内容确实匹配的输入版本。实际完成入口 `finalize_orchestrated_reply_task` 在业务 Attempt、记忆事件和发送回执写入后检查精简；仍有调度租约时延后，在 `ReplyQueueAdapter.complete` 释放租约的同一事务再次检查该任务。其他完成／跳过、回执和人工结算路径也只检查它们刚结算的任务。失败、待人工、更新的输入版本、活动 Agent／调度租约和未结束的微信投递保持完整输入；`done` 最新运行失败且没有既有结算依据时不精简。邮件动作、计划版本、邮箱／消息／线程身份、脱敏退订入口与认证引用继续用于既有回执校验；定时运行与配置引用、冻结 Skill 的版本或路径及摘要留在小型来源记录里。原有不可变输入校验的批量入口以摘要比较，普通消息仍按身份去重；准确的新输入清除精简标记并继续既有代际流程。精简标记不能作为可执行输入；历史重跑和冻结 Skill 缺少准确原文时报告不可用，不从其他副本或当前材料拼造原文。历史批量清理由显式维护执行，状态、业务结果、审查决定与执行回执保持不变。

显式人工重跑已精简的定时 Task 时，只在当前 Task 精确绑定已派发 occurrence 且其规范配置快照仍可读时，从该快照创建新的输入修订。原 occurrence 身份、prompt、日期及时区、runtime 选项保持原样，所选 Skill 使用当前任务配置；不把精简记录恢复成旧可执行正文，不从 Attempt 摘要或业务结果重造输入。缺失或不匹配的 occurrence／任务／触发身份，以及不可用的当前 Skill，均拒绝入队；旧输入、快照、Run、动作键和已验证回执保持原样。普通消息和定时 Agent 共用同一人工重跑指令构建，向 Consumer、独立 Audit 及同轮上下文刷新传入本次反馈、建议正文和既有 Audit 修改要求。重跑仍走既有修订、预算和 System 执行流程，不新增 API、业务专用 scope 或运行路线分支。

定时配置正文存于 `scheduled_task_config_versions`，触发记录以 `snapshot_id` 引用不可变版本。数据库迁移保留运行 ID、状态和已排队输入。

描述优化提案保持产生它时的快照身份与引用证据不变。若提案尚未评估而源快照已被最新数据替代，提案一次性转为 `unavailable`，原因 `description_proposal_source_unavailable`；不反复启动失败的评估，也不把旧证据套到新数据上。下一次基于最新数据的训练可产生新的提案。

Status API 与前端 SystemHealth 解码器均声明 native_delivery_coverage（checked、unavailable）：允许省略或 null；存在时只接受这两个非负整数，仍拒绝未知字段。该字段仅实时计算，不写入质量快照，也不改变质量违规判断。

Codex 原生工具只有开始、没有对应完成记录时，历史详情保留准确范围内的
`item.started` 和实际输入，并按原生顺序展示；不生成结果、退出码或成功回执。
匹配到完成记录时仍只采用对应完成投影，空参数不覆盖开始输入，旧 MCP end
格式的完成结果也不会被开始投影覆盖。这是过程可见性，不证明外部动作发生，
不改变运行终态、审批或重试资格。

服务捕获的 source_bindings 含凭据或未通过签名链接安全边界时，同样按 `runtime_result_source_invalid` 记录（规则见上）。模型自行生成的敏感值仍由原有结果边界拒绝；不通过删除触发、引用材料或模型输出字段来规避凭据检查，也不把该失败改成 needs_human；普通钉钉历史仅保存 ID 的范围见上文来源快照合同。

Task 验收读回在 SQLite 快照内取得准确的原生引用，关闭快照后读取该范围
内运行时实际选择的最后一个 schema 合法候选。验收保留所选候选的原始
字段，不用模型默认值补齐缺失证据，不回退到已移除的 SQL 决定正文。
原生决定缺失或全部候选无效时明确验收失败；业务投影仍以既有 SQLite
应用回执核对。本修复不授权生产语义导入，也不代替真实业务样本验收。

已完成的邮件分类任务不长期保存分类输入正文：`email_agent_classification_tasks.status=done` 在既有租约／代际校验的完成事务内，将 `input_json` 改为明确标记的来源记录，保留原始 JSON 摘要和字节数、去除 `scheduled_consumer` 后的不可变输入摘要、稳定邮件身份、provider locator、配置版本及脱敏退订候选引用。定时配置与 Skill 只保留运行／版本／摘要引用；模型输入、邮件正文和冻结 Skill 正文不再复制。重复发现以既有不可变输入语义核对摘要，不补回正文；内容变化仍按既有错误处理。pending／running／failed 保留完整输入以便恢复，分类结果、任务状态和执行回执保持原样。历史精简由显式维护命令执行，不在初始化时扫描。

稳定 UID 集合查询从索引 `idx_emails_class_account_locator`（account_id、class_folder、uidvalidity、class_status、class_updated_at desc、uid）读取，不再为文件夹和 UIDVALIDITY 过滤回读整张宽表；provider 元数据查询仍读取准确分类行，不使用缓存或重建内容。当前版本缺少该索引视为结构损坏，不在读取中自修复。

精简后的邮件来源记录同时保留业务分类 `category` 和候选来源 `action_parameters.candidate_source`，确保已完成 Attempt 详情的业务显示不变；其他参数正文不复制。日历卡片修订仍只比较呈现正文（精简后使用原文摘要），定时扫描运行 ID 的变化不会重新打开已完成任务。

## Schema publication and failed-start rollback

app.deploy、独立 repository_updater 模块和 CLI repository-updater 命令使用
ExistingSchemaUpgradeStateStore 读取部署状态，避免在 quiet/停止/备份前
构造 AutoReplyStore。数据库 publication 在 checkout 后、dependency/import
验证前捕获旧 schema；在停止窗口迁移后再验证和启动。

遇到不兼容 schema 时不删数据、不尝试旧代码启动。
restart callback 调用前即标记 attempted，使部分 bootstrap 失败也会停止
replacement。bootout 报错只有在原生 launchctl print 明确证明 label 不存在
时接受；权限或其他停止失败仍是错误。

每次新 schema 逆迁的首次上线必须由已更新的 deploy 调用方执行：已运行的旧 Python
updater 不会因为 fast-forward 而获得新 callback。后续更新后的独立 updater
入口也使用相同的停止、数据库 publication 和启动机制。

## Email current plan deduplication

邮件动作的详情、进度统计、失败筛选、控制台队列和 Attention 共用重试资格判断。系统仍会重试时，控制台将该项计入可重试，不计入需人工查看的最终失败。

邮件 Agent 任务首次读取来源失败时，确认为暂时性提供方故障才安排延迟重试。延迟期间保留该次领取的尝试次数。预算耗尽后保留 `email_provider_transient` 和原异常类型。

邮件动作在常规尝试次数用尽后，执行领取、列表筛选、详情和进度计数复用同一判断。提供方读取返回 `ImapMessageUnavailable` 时，移动和移入垃圾箱都保留延迟重试资格。执行队列仍检查到期时间。

原文详情需要重新定位时，当前只读 IMAP adapter 枚举已观察文件夹的 UID，
每批最多 50 条读取 Message-ID 头字段，并按既有域名规范化/完整身份合同唯一匹配；
整个跨文件夹定位受 8 分钟总时限约束，超时沿用外部依赖退避。
不依赖 provider 的 HEADER 索引大小写行为，不读取候选正文；定位后的完整读取继续
核对 UIDVALIDITY、稳定身份及已有原文版本摘要，读取不写数据库或邮箱。
History 的主题搜索与当前状态筛选取交集：已完成动作不会因保留了失败尝试回执而
重新出现在 failed 筛选下。原失败回执仍通过详情查询；不改写历史结果或搜索 SQL。

计划由 `current_action_plan_id` 指向 `email_action_plans` 唯一读取；当前写入不保存重复 JSON。
分页列表一次批量查询相关计划，避免每条分类单独连接/查询。

模型异常归因的存在性查询只查分类主记录，不加载计划，也不表示计划有效。扫描使用的
原已有分类判断和完整读回继续
校验不可变计划；已有分类的计划损坏或版本冲突必须报告持久化冲突，不能误判为尚未落库
而回退到 Agent。对分类元数据漂移的修复不能覆盖或修复被篡改的不可变计划。

## SQLite connection lifecycle

`AutoReplyStore._connect`, `EmailStore._connect`, and mandatory constructor-time schema validation share the idle pool in `app.sqlite_connections`, keeping one idle SQLite connection per database file, opener and thread, because every new connection re-parses the whole schema. On first initialization, schema validation runs under the shared per-file initialization lock before any schema writes, so concurrent constructors cannot inspect a partially created database. Email foreign-key options have separate pool identities; initialization with foreign keys off is never returned as an ordinary connection. Nested or concurrent use in the same thread still opens its own
connection, and a connection is discarded rather than kept when the body
raised, a transaction is still open, `foreign_keys` is no longer on, the
database file was replaced, or the store's `_open_connection` differs. The
"close" time in the slow-context diagnostics is therefore the time to return
the connection to the idle slot. Code that registers functions, handlers or
pragmas on a `_connect` connection must undo them, because the next call in
that thread sees the same connection. A connection going idle releases its
page cache (`pragma shrink_memory`) and keeps only the parsed schema.

Mandatory schema validation has a distinct `mode=ro` opener, never a writer connection. Every call begins and finishes a fresh read transaction, compares the complete actual schema and reads actual Store/Email version markers. Only the connection and parsed SQLite schema are reused, never a validation outcome or version result. DDL, backup restoration into the same file, replacement, nested reads, failures and thread isolation retain their existing behavior. Explicit idle cleanup closes these read-only slots too.

Each Email context retains its own commit/rollback boundary and reads current rows; constructors and schema/durable-row validation still execute normally. The fixed `email_casefold` function, like the Task functions, is initialized once per Email connection and captures no request data. Provider scan membership/account TEMP tables end inside their publication transaction; failed scans roll back and discard the connection, so subsequent generations inherit neither tables nor tombstones. Existing idle cleanup closes Email and ordinary Store slots together; file-descriptor regressions verify a warm read loop stays flat and explicit cleanup returns to its cold count.

> 已移出的历史章节与迁移实施记录（日期化清退日志、Store/Email 各期迁移、Phase4C、Email13/29、Native-source scalar 等）见 [archive/runtime-mechanism-superseded-notes.md](archive/runtime-mechanism-superseded-notes.md)。

## Task2D7B Workbench Turn native execution

Workbench runtime lifecycle and exact readers use canonical decimal `tasks.id` for Turn DTO/API identity. `tasks(kind='workbench_turn')` owns lifecycle status and lease; `workbench_turns(task_id)` owns source-backed Turn control and request fields. Parent archive fencing, create/idempotency, claim, lease renewal, stop, completion, stale recovery, event sequencing, timeline/SSE, artifacts and statistics read or write native owners. Events and artifacts use native Turn Task foreign keys. The executor/runtime-attempt contract is `workload_kind='workbench'` with `workload_key` equal to that canonical Turn Task ID; native trajectory is hydrated from the selected RuntimeAttempt session/range, and no logical Run or duplicate UUID alias is created. The current Turn contract no longer exposes `waiting_confirmation`; the retired confirmation workflow has no current status or API entrypoint. Source artifact event `payload.artifact_id` is the one translated typed reference: migration resolves it through the Task identity map, while inverse consumes explicit source-public identity metadata and checks the artifact's Turn owner. A newly native-created artifact receives a numeric source `legacy_key` from the artifact kind's source rowid allocator; its public UUID remains separate. Other payload members remain unchanged. Feedback Workbench references at public API boundaries are canonical decimal strings; optional empty item associations remain accepted as before.

Workbench 的本地内部最终文本使用通用 `internal_text` 结果格式（`workbench.result.v2`），允许普通文本及 Markdown 中的本机文件／Skill 引用，不再对内部结果施加本地路径拦截。凭据检查、文本类型与固定结果大小上限在编码和读回时继续生效；其他文本 codec 的路径检查及对外审核、授权和发送门禁不变。所有可执行 Workbench 的路线共用该合同，不按运行路线分支，也不改写已有失败运行。最终正文仍由现有原生轨迹／Artifact 所有者提供，不新增 SQLite 正文副本。

### Full document native output delivery

Consumer 通用 Skill 约定只规定独立选择并应用适用 Skill；每轮 Task 发现入口统一决定何时读取，避免通用层的读取措辞与冻结来源复用条件冲突。安装来源和未选择 Skill 的既有读取入口不变，不新增缓存或读取回执。

Consumer/Audit 的原生 `read_dingtalk_messages` 单工具输出限额为30000，用于完整交付已请求的消息字段；该设置冷启动和续会话均保留。不提高全局输出限额，不改变窗口工具、正文或分流/审核规则；长目录与文件读取保持各自现有单工具设置。

`read_dingtalk_messages` 可用 `direct_open_dingtalk_id` 传入触发消息的对方身份；该参数即选择单聊路径，无需同时设置 `single_chat=true`。DWS 通过 `list-direct --open-dingtalk-id` 读取，不把单聊 CID 当作用户身份。显式设置 `single_chat=true` 却未给身份且标题为空时，在服务工具边界明确失败，避免空字符串联系人搜索；标题解析和群聊读取沿用原路径。此变更不增加 Audit 规则或改变消息正文投影。

`agent_cli.read_dingtalk_messages` 只在每条消息顶层字符串与同条 `raw_payload` 直接字符串字段完全相同、且按 FastMCP 实际缩进 JSON 格式放入 `messages` 数组后的模型可见文本更短时，才将重复的原始字段值改为 `null`，增加 `raw_payload_field_refs` 指向仍完整保留的顶层字段。展开引用可恢复原始字段值和键顺序；未重复字段、引用消息、反应、资源、身份、消息数量和顺序、失败结果保持原样。此投影只发生在该工具返回边界，不改变 DWS 查询、其他 MCP 工具、Prompt 或审核策略。

`agent_cli.read_dingtalk_sheet_range` 只在 DWS 成功返回且按 FastMCP 实际缩进 JSON 计算更短时，将各单元格重复的完整 `cellStyles` 对象放进顶层 `sharedCellStyles`，以原字段位置的 `cellStyleRef` 索引引用。原始 JSON 的行列、单元格值、样式内容和键顺序均可还原。失败或较小结果保持原样；不改变 DWS 查询参数、角色工具集、Prompt、session、路由或审批策略。单块输出仍受 Codex 有限大小约束，服务不会把 `success=true` 解释为模型已读完整表格。

OA pending scans carry the complete scheduled Consumer wrapper, including exact frozen Skill materials, into the claimed reply input. Consumer and Audit read those original bodies through read_task_skill; the scanner must not use the Task extraction projection that omits skill_materials. Task extraction sources retain their existing body-free scheduled context. Review deduplication includes a digest of selected OA Skill bodies, so a changed rule schedules one fresh review for a still-pending approver even if DingTalk records are unchanged; it waits for any same-approval review already pending or processing to settle before enqueueing that new revision. An unchanged Skill snapshot stays deduplicated. For org-structure approvals, applicant-correctable missing facts with a valid OA return path use a formal return; comments are reserved for missing return paths or genuine external-party waits, with no added document-format requirement. This changes input delivery and the selected OA policy, not routes or sessions; old inputs are not rebuilt.

OA review round binding (2026-10-15, completed 2026-10-17): when the scheduled OA scanner enqueues a new review input, it reads the current scheduled-task Skill selection again. For each selected managed Skill it resolves the newest registered revision directly from the managed Skill store. A revision missing from the worker's immutable startup snapshot (`managed_revision_not_loaded`) can be materialized for this new trigger; a disabled or otherwise unavailable latest revision stops the scan instead of falling back to older guidance. Selected operation Skills are read from their current authorized files. These exact bodies are frozen in the new OA trigger wrapper. Retries and corrections reuse their existing trigger snapshot; historical inputs and runs are immutable. A binding failure leaves the OA scan unadvanced and records the reason. Approval permissions, business thresholds and action gates do not change.

Service Consumer turns prefer their declared `mcp__agent_cli` tools for DingTalk reads and may use local `dws` commands through shell for source reads when appropriate. The OA Consumer may use the selected OA Skill's `dws oa approval attachment authorize-preview` and same-file read/download steps when native preview permission is missing. Consumer must not use `dws` through shell to send DingTalk messages or email, or to perform OA approve, reject, return, or comment actions; those effects use the reviewed typed-action path. Audit uses declared read tools only and must not use shell or local `dws` commands. OA instance/task identifiers passed to read tools come verbatim from the current pending/detail fields; parameter or response-shape errors trigger source-value verification before a safe same-target read retry, and are not treated as missing applicant evidence. Missing native read capabilities remain explicit dependency failures. `search_dingtalk_documents` publishes `page_size` 1–20 in its native parameter schema; invalid sizes fail argument validation before DWS, while omitted and valid sizes keep the existing query behavior.

The task-bound `read_dingtalk_messages` and `read_dingtalk_messages_in_window` resolve the direct-chat counterparty from the claimed trigger's stable openDingTalkId when given that task's conversation ID. The resolver compares task generation, original message ID and conversation ID before use. The window path calls `read_complete_message_window`, so it returns `complete=true` only after the existing pagination and query-range checks; its messages must still belong to the bound conversation. The declared MCP tool set exposes reads only; Consumer shell use of `dws` is separately limited to reads by the role instructions and must not send messages or email or perform OA actions.

### 日历组织者来源字段

日历短链接中的 `uniqueId` 按来源原样传给 DWS；它是不透明的事件标识，不能在服务侧解码后替换。recurrence 实例标识仍按来源拼接；消息正文与原始 payload 使用同一解析规则，直接 event ID 不变。

日历响应的现有组织者规则沿用钉钉的本人标记。提供方只返回组织者稳定用户 ID 时，系统用它和当前账号 ID 直接核对。同一账号组织的事件不能更改本人的出席状态。原状态已满足请求时，仍只记录实际读回的结果。

日历解析继续生成原有 organizer 显示字符串，同时在 organizer_details 中保留
provider 返回的完整组织者对象。日历事件读取、窗口读取及既有 model_dump 任务输入
因此可看到原始 userId、openDingTalkId、邮箱及其他来源字段，字符串标识和嵌套值
不被改写。来源只有字符串时 details 为空，不根据显示名猜测稳定身份。新增对象是
来源证据，不能冒充接收人核验或授权结果；既有动作、Audit、通知和运行路线不变。

Recorded DingTalk delivery recovery (2026-10-14): startup reconciliation, explicit failed-task completion and protection against failed-run projection all honor the receipt verification state. A recorded receipt with verification.state=ambiguous or failed does not prove delivery and cannot restore done. Positive sent receipts and previously recorded legacy readback receipts keep their existing completion behavior.

Reply startup recovery composes the existing delivery, failed-run, confirmation,
unsubscribe, terminal-attempt, settlement, human-projection, and interrupted-run
reconciliations against the native Task projection.
Email unsubscribe settlement joins the native `email_unsubscribe_receipts`
projection by action identity and reads its source `outcome` field; it does not
infer the domain outcome from a provider result envelope.

Historical terminal Attempt or settlement projections cannot override a current external_action_uncertain/external_action_failed task error. A later verified provider result uses the normal execution completion writer. Original Attempt and settlement history remains unchanged.

When a DingTalk OA `revert_task` dispatch is accepted by the provider but its immediate readback remains pending, System Executor first persists that exact dispatch outcome, then asks the same handler for read-only reconciliation. A verified readback is written to the normal external-action ledger and completes the action without another dispatch. Inconclusive or failed readback leaves the persisted uncertain outcome intact for the existing reconciliation path; it never authorizes replay.

OA return reconciliation binds the saved dispatch to the action key, accepted request digest and operator. It verifies the same provider process, cancellation of the exact original task, a unique return record with the operator and full approved remark, and a distinct task at the approved destination activity. Duplicate or incomplete potential matches leave the action uncertain. Timestamps in earlier receipts and provider records are audit data only. Destination activity history confirms the activity is present in the process. The receipt records that activity ID because repeated visits can create multiple tasks there.

An operator may explicitly stop a current failed `external_action_uncertain` Reply task through
`GET /api/console/reply-tasks/{task_id}` followed by `POST /api/console/reply-tasks/{task_id}/skip` with
the observed `execution_generation` and a non-empty reason. The generation and uncertain failure are checked
again inside the write transaction. The task becomes `skipped`; its external-action error and original Attempt
and Agent runs remain unchanged, and an immutable settlement error records the operator's reason. This records
that no more work should run; it does not report the external action as successful or verified.

Attempt detail and History attention prioritize the current failed task delivery error over historical Agent success summaries or a stored sent-reply row. Uncertain delivery is displayed as unconfirmed, while provider failure is displayed as failed. Historical Agent explanations and original raw receipts remain available as historical evidence.

Attempt detail 的 System Execution 只对当前审核候选，或已有执行记录的历史候选生成投影。过期候选若没有执行记录，仍可作为历史审核证据查看，但不把其中未开始的动作显示为“等待执行”。已有历史执行和 canonical provider receipt 继续只读显示；此投影不改变队列、重试或执行状态。

### 原始触发、当前来源和立项财务口径（2026-10-14）

立项财务 Skill 按本次项目范围、期间和综合口径判断毛利；历史试做行不自动代表当前 POC 或第一曲线项目。先核对成本是否已包含，避免重复计入。实际适用的第一曲线项目综合毛利低于 25% 时，原有特批路径继续适用。修订通过新的托管 Skill revision 发布；历史任务冻结输入不被覆盖。

会议工作人格来源引用（2026-10-14）：Meeting Alignment 每轮只取得一次实际注入的工作人格正文，来源引用为该正文的 `work_profile:sha256:<digest>`；历史来源按该引用回写，完整原生输入可重算摘要。会议结果不再被提示词要求回写本地文件路径。现有 codec 的本地路径和凭据限制不变。

Meeting 的决定默认是 `send`；面试（`skip_interview`，Derek 另行单独处理）和没有可共享信息量的会议（`skip_no_content`，不发一条空话）是两种不发送的决定（Derek，2026-10-28）：它们同样经独立 Audit，通过后任务分别终止为 `skipped` 和 `no_action`，不产生任何外发动作；Audit 认为会议有可共享内容时退回，走与 `send` 相同的有界反馈修订。Meeting Alignment 的业务总结优先发到按相关群讨论和参会人成员匹配选出的群；完整搜索后没有合适群时按下文「会议无合适群时的收件人」选择单聊对象。普通业务内容不要求逐一核验群成员的披露授权。参会名单不完整、无法与群成员匹配时，只要群讨论覆盖同一项目或客户且完整成员名单可读，就可选该群，并把这一缺口记入 audit_summary，不因此拒绝（Derek，2026-10-27）。群近期讨论的主题不必与本次会议议题重合（同一项目的群即对口）；Audit 退回目标时必须从已给候选中指出更合适的群及理由，不能只说证明不足（Derek，2026-10-28）。另外，人员评价、绩效、薪酬、晋升、去留、候选人结论、健康、请假及组织层面裁员/减员/人员优化信息必须从群正文和标题拆出，作为独立私聊发送给身份、当前职责和该内容披露授权均有实时证据的个人。HR 群或高参会人匹配度不构成合并敏感内容的例外；敏感私聊收件人可根据对该敏感讨论的参与、决定或后续工作选择，来源身份必须唯一匹配；本人有依据时可以被明确选择，但不自动兜底。敏感结论或行动缺少独立私聊或收件人依据时，Audit 必须退回现有反馈修订，不能批准省略。Planner 与独立 Audit 均应用此 Meeting 专属规则，覆盖通用受众合同对敏感群消息的条件性许可。

Meeting 的 Codex CLI 每轮显式设置 `project_doc_max_bytes=0`，省去 CLI 自动加载的工作区 `AGENTS.md`；服务装配的会议来源、工作人格、冻结托管 Skill、结果 Schema 与受众校验不变。非 Codex 路线不使用这个 CLI 配置。

Meeting Codex Developer 指令只保留任务特有的 DWS 群与身份只读取证提示；禁止直接对外发消息、邮件和执行审批的行为指令来自所有 Consumer 共用的同一文本。Meeting 只返回决策，由既有服务流程投递。这些指令不是 DWS 或 shell 的强制权限隔离；命令、凭据及投递实现均未改变。

会议 Skill 范围（2026-10-18；2026-10-21 修正）：服务仍保存并组装本轮全部冻结材料。仅 Codex CLI 路线在存在冻结托管会议 Skill 时，使用该完整托管规则构造实际提交输入，并在原生 Skill 目录保留 `dingtalk-chat` 入口供按需调用 DWS 群读取；其他重复 Skill 仍隐藏。服务已完成听记、日历等操作读取后，不再将对应操作 Skill 全文交给会议判断轮。Claude/Friday 及缺少托管会议 Skill 的旧任务保持原输入。原生输出纠错沿本路线的实际输入继续，切换路线时改用目标路线的输入；会议结果、受众和投递契约不变。匿名固定对照及早期校验漏判见 `docs/archive/records/meeting-managed-skill-scope-validation.md`；修正校验后的三轮结果见 `evals/trajectory_optimization/meeting_skill_scope_native.v3.json`。

执行器与邮件移动使用共享外部结果决策。已有回执可补记。已确认未执行且原输入有效时进入原重试，原输入失效时重新处理。结果未确定时保留待核实。

已有外部动作的核验（2026-10-14）：System Executor 对已有 dispatched/uncertain journal 先调用具名处理器只读 reconcile；旧动作造成的来源变化不能阻止读取实际回执。该路径不再次 dispatch。所有尚未派发的新动作仍先检查原审批候选绑定的当前来源，已完成动作的身份和正文冲突检查继续执行。原生发送回执只从明确的发送返回结构读取 send-task 身份，引用的入站消息 ID 不能作为投递凭证。

正式部署的停止完成条件（2026-10-14）：在 bootout 前读取本次 launchd 服务的 supervisor 及其直接服务子进程 PID；停止等待同时要求标签已卸载和这些已知进程已退出，再进入备份、代码切换和数据库发布。沿用现有停止超时，不扫描或清理无关 CLI，也不增加审批步骤。

## Complete inline schema formatting

Claude Consumer additionally passes a compatible `ConsumerAgentWireResult` schema
inline through native CLI `--json-schema`. This projection retains the field
shapes and required fields and removes the unsupported `oneOf`, `allOf` and
`if/then` keywords, but re-expresses the canonical per-action branches
(`action` const with its `target` and `payload` shapes, from `action_contracts`)
as a top-level `anyOf`, so the native schema rejects a wrong target such as a
`reply` with `reply_to_message_id` or a `plan` with a message target. Outcome and
error conditions stay with the unchanged Pydantic wire/business models, which
remain the authoritative validator for every result. The adapter
uses the native result's JSON text through the existing event normalizer and
parser. Audit and other Claude workloads keep their existing command; no route,
tool, Skill, prompt rule, retry or session policy changes.

Email action-family metadata belongs to the shared `actions` table. If its generated Email column, CHECK, collation or attempt parent FK is malformed, the genuine Store schema preflight raises `sqlite3.IntegrityError` before EmailStore's own current-schema validation, even with `validate_rows=False`. The Email Web route's existing exception mapping marks this `sqlite_integrity_error` and keeps Email unavailable. It does not repair the malformed structure or add a retry, recovery or authorization rule.

Service context JSON blocks use compact serialization rather than indentation.
Every original field, nested value, identifier and string whitespace/newline is
preserved; only JSON separator/indentation bytes change. Consumer and Audit share
this renderer. Candidate digest calculation, source binding, business validation,
role/tool boundaries, session reuse and historical saved inputs remain unchanged.
See docs/archive/records/context-json-formatting-validation.md for focused verification and
metadata-only measurements; publication status is recorded there.

### 会议人员方案披露与成员准确率（2026-10-15）

裁员、减员、人员优化的存在、进展、时间、名单复核、交接及替代培养安排本身均属人员敏感信息，没有个人姓名或人数也不得当作普通业务内容。会议总结中的任何人员敏感详情都必须从业务群正文和标题拆出，不再按群成员逐一核验是否可在群中披露；敏感部分只向身份、职责和具体内容披露授权均有实时证据的个人发送，无合适受众时保留未解决事项，不转发本人兜底。普通业务群根据相关群讨论和参会人成员匹配选择，不逐成员审查普通业务内容的披露授权；不为发送而选宽泛群。普通业务内容的审核不要求群讨论时间戳（候选里的 create_time 目前恒为空）和群可发送证明，可发送状态由投递时 `_group_delivery_state` 核验，不可发送则失败且不改投；成员匹配率与历史投递次数仍只是发现线索；HR/管理职务及参会人重合不能单独证明业务归属或个人披露授权。人员匹配采用3/N（匹配参会人数/完整群人数），不再使用参会人召回率。Agent 负责基于证据做敏感分类和个人授权判断，代码不增加关键词过滤或任意比例授权门槛。

会议消息新增 `message_title`，由 Agent 按实际接收受众核验：安全时可沿用会议原题，否则使用中性业务标题。正文首行与推送标题均只取此字段，不再自动拼接可能含人员方案信息的 `source.title`；没有已核验标题的持久化决策使用中性的“会议跟进”。原会议标题仍留在来源记录中用于追溯。

标题合同升级不会改写旧的已准备正文：旧决策未核验标题时采用中性标题；如已有未确认的准备正文与之不符，沿现有正文一致性检查停止，需通过原有重新决策流程生成新版本。已确认的精确回执仍按原动作核对，不重发以获取新标题。

Task Agent 每轮提交 Work Tracking Skill 的绝对路径和 SHA-256（所有可执行 Task 的路线相同）；冷启动读取全文，
续会话只在同版本全文仍在上下文时复用，否则重读。Codex 命令复用现有
`inlined_skill_names` 元数据，由适配器把已有路径筛选和同名隐藏规则合成一份
原生 `skills.config` 数组，避免重复配置键覆盖。仅隐藏同名安装副本的目录项。
其余目录选择、工具权限、输出 schema、路由与 session 绑定保持原样；不修改全局 Skill
或共享 AGENTS 配置。旧版同名入口的修复见 `docs/archive/records/task-inline-skill-once-validation.md`；
当前按需读取的验收与限制见 `docs/archive/records/task-skill-on-demand-validation.md`。

Codex continuation commands retain the caller-selected workspace through the native
global `--cd <workspace>` option before `exec resume`; cold commands are unchanged.
Continuation no longer inherits the service process directory. Workbench inserts
its existing model/MCP timeout options after the located exec/resume command so
global options remain intact. Native session IDs, source, schema, credentials,
permissions and route policy are unchanged. See `docs/archive/records/codex-resume-workspace-validation.md`.
Attempt current failure descriptions use only the latest Agent turn or the persisted final task/execution stop. A later completed turn supersedes earlier technical failures in the current-stop projection; historical runs remain available in the runtime trajectory and are never rewritten. A final Audit return/reject keeps its actual summary, and accepted but unverified System actions retain their uncertain execution diagnosis.

Audit field assertions are first bound to the exact current candidate. Only their sensitivity-check copy reuses the existing strict configured service callback-pair validation; original assertion values, candidate digests and persisted results are unchanged. Other Audit prose, malformed pairs and nonconfigured URLs retain credential detection. Fresh and recovered Audit results use the same check. Audit context identifies the service-prepared DingTalk signature and feedback postfix so Consumer is not asked to remove content the service reattaches.
For business-content judgment, the Audit context also renders each DingTalk message body after removing only the exact terminal service signature and the configured, validated feedback callback pair. The original candidate, destination and digest remain unchanged and visible for exact binding and field assertions; all remaining body text and all normal audience, factual and sensitivity checks still apply. This view does not alter approval or delivery behavior.

Attempt detail resolves a persisted run through its stable reply_task_id; message-key lookup is used only for records without a bound run. Current OA input keys can change while the original run keeps its task identity. Verified execution recovery can therefore project the settled task without rewriting historical Attempts or runs. 

Attempt current stop evidence is scoped to the current task execution generation, including an empty current-run list. Current failure summaries and codes come from that generation's final run, task error or exact current reviewed execution; an approved Audit summary cannot replace a failed or uncertain execution result. Historical run trajectories and execution details retain their identities, while their provider-risk rerun constraints continue to use the original Attempt. A settled done/skipped task has no current stop even if an old Audit returned its candidate.

The OA approval detail endpoint uses the same current-task-generation status projection as History detail for the newest Attempt. It returns the immutable persisted Attempt state separately as `recorded_status`, while older Attempts remain historical rows. This projection does not change the database or external receipts; uncertain current execution evidence is never upgraded to success.
Consumer and Audit both persist a new Codex session selected by the existing runtime retry router within the active run. After an idle timeout, a fresh Audit attempt may replace that run's current session just as Consumer does; each runtime attempt retains its original session, transcript slice and failure. A later Audit proposal revision continues the latest Audit-owned session from the same ReplyTask and execution generation, unless that latest run explicitly marks it noncontinuable. Session ownership comes from the latest native RuntimeAttempt at or before the current revision/Run and must match route name, runtime kind, credential mode and model; it does not depend on an OAuth route name or the historical Run projection. Every CLI-native Audit session event updates that existing projection to preserve the established repeated-invalid-result fresh-session rule, including non-OAuth retries. No Consumer session slot is used. Audit never reads or writes the Consumer conversation session slot. Every revised Audit still receives the current Task, full candidate and revision binding and independently checks current evidence. This changes Audit session continuity only; it does not change route selection, retry budgets, candidate binding, review policy or external execution.

Reply failure cards and counts read the current task. History keeps the original task, runs, attempts and receipts, including after an OA input revision changes its trigger message. Current reviewed human decisions and still-pending OA nodes retain their dedicated projections.

## Consumer purpose output 和有界权限等待

提交到仓库的 Consumer schema 说明与当前模型一致：改变提供方状态的动作使用 `effect=external`，验证与本地草稿使用 `effect=none`。

新 Consumer wire 用 `action`、`reason`、`target`、`payload`、`evidence_refs` 表达业务核心；`evidence_refs` 对每个结果都是必填字段，无可用引用时返回空数组，权限重试必须列出验证访问请求的引用；保留 summary、评分、阶段及长期记忆元数据。purpose 来自当前任务已选择的 OA Skill 或明确 OA 动作上下文，否则使用普通 purpose。schema 和解析器由同一 purpose 动作定义生成，拒绝未知动作、不完整参数及非法 ID 类型。新 Consumer 的任一动作、计划或人工选项均不得包含 OA 驳回；已持久化候选和回执继续按历史证据读取。`plan` 的 payload 是现有完整 ConsumerProposal；直接动作规范化为同样的提案。OA `return` 规范化为 dingtalk-oa/revert_task；它与 Audit 的 return 反馈分属不同协议。OA 请求参数 revert_action 是 REVERT_FOR_APPROVAL 或 REVERT_FOR_RESUBMIT，REDIRECT_PROCESS 是外部操作记录类型。候选追加服务绑定的 purpose_output；旧候选不重写。

OA `request_access` 是普通 Consumer purpose 动作，不进入 Audit。target 必须包含准确流程和文件 ID；同一任务同一文件的权限请求去重，不同文件可分别申请。服务经现有 OA 评论执行器提交只读权限请求，并在同一 `service_state` purpose 记录里持久化 action key、分发时间、状态及回执。恢复时依据该记录精确对账；原回执未确认前不重发。Consumer 请求阶段必须结束当前材料审核；评论送达不证明权限已恢复。只有回执验证成功后才开始权限等待。权限未恢复时 Consumer 输出 `retry`，引用本任务已核验的权限申请回执；retry 同样不进入 Audit、不产生外部写操作，只安排预算内的延后重读。解析准备阶段和编排层均从当前任务已核验的原权限请求核对它确为 request_access，不解析 reason 关键词。兼容迁移前缺少 purpose_output 的旧 OA 候选时，只接受本任务唯一且完全匹配 `material-read-access-block` identity 的已核验评论；其他评论、未知 key、uncertain 回执和其他任务的请求不能充当成功申请。

预算持久化在 service_state，key 绑定 business_object_key（无业务键时绑定 reply task）和 purpose。原已验证请求的动作 dispatch 时间固定 72 小时硬截止；模型不能指定时间、次数或重试间隔，新的 receipt 不能重置已存在预算。Consumer 的回执引用在匹配前只剥离一个已知 `receipt:` 或 `prior_receipt_id=` 标记，随后与已验证动作存储的原始 key 精确比较。Consumer request_access 执行并核验后先等待，再进入后续 Consumer；Consumer retry 按同一 purpose 的预算延后重读。最多启动 3 次后续 Consumer 重读，每次固定间隔 12 小时；旧版本已排队的等待首次加载时同步更新为 12 小时间隔，不清零原次数、reservation 或 deadline。worker/scheduled/email 延后时保留普通 attempt 预算，遵守该延时。

每次实际准备启动后续 Consumer 前用既有 SQLite 短事务预留一次，最多 3 次。所有被请求文件共享一个业务对象和 purpose 预算。key 中不含 native session、proposal revision 或 execution generation；更换它们、重启和任务 attempt 退款都不能清零。预约使用 task/generation/revision/turn 唯一键，重复检查同一预约不重复扣数；进程在预约后退出仍消耗该次预算。到达 3 次或 72 小时后不再安排预算内的文件重读。OA purpose 耗尽预算或权限申请明确失败时，只认领一次收口审阅。Consumer 对被阻塞文件实读一次，能读则照常审阅，仍读不了则采用适用 OA Skill 的审核侧读取阻塞处置。已提交的关键文件仍不可读时保持待审，沿现有人工接手流程并去重已发通知。审批退回须有独立核实的适用依据。收口轮次不得再申请权限或安排重试，候选动作继续经 Audit、执行器和节点读回。相同业务对象的后续重复触发挂靠该轮已完成的 Consumer，进入 `permission_blocked` / `blocked`。没有可关联结果时保留人工处理，外部权限问题不标记为 `failed`。非 OA purpose 保持 `permission_blocked`，Attempt 为 `blocked`，ReplyTask 在 `needs_human` 队列外等待。History 的一次人工重读保留原预算且只用于确认权限已开通。

OA 扫描发现同一待办的新操作记录，或收到已入队的明确复审请求时，新输入可以提前使用一次现有权限重读机会。恢复已保存的处理结果前，先检查队列实际认领的输入。权限等待仍绑定原 OA 节点，沿用同一截止时间、次数和已验证权限请求。相同输入只提前一次。旧文件权限重读次数或期限耗尽后，原节点仍在本人待办且有新证据时，结束旧等待，保留次数、截止时间和回执，按新输入重新审阅。扫描时同样接续此前已入库但未认领的新证据。仅因权限重试耗尽停下的任务适用此恢复，不能唤醒真正等待本人决定的任务。

## Deployment admission and drain (2026-10-20)

`python -m app.deploy` and `--restart` close the database-adjacent admission
flock first, then acquire the drain flock exclusively after already admitted
claim transactions commit. New dispatcher, direct email reply/classifier/provider,
Workbench and meeting delivery/Memory claims take admission nonblocking, acquire
the shared drain flock, and release admission before starting SQLite work; the
shared drain flock spans commit. The short admission turnstile prevents later
claims from starving an exclusive waiter. A closed turnstile yields an empty
claim without changing the source. Existing tasks keep renewing and finishing.
Incoming work is still saved and pending/retry rows stay queued, so deployment
waits for executing work rather than all future work.

The exclusive scope lasts through the existing stopped-service backup, checkout,
build, verification, restart, health and rollback sequence. Success or every
exception/timeout/cancel path closes the descriptor and permits claims again;
process exit also releases flock automatically. No pause bit, new task status or
retry-policy change is introduced. Independent direct email reply/classifier, Workbench and weekly-OKR claims,
processing provider operations count as in-flight even
before a native Agent starts. Processing Email actions are read through the
explicit publication source, including the current common Action status field;
a Store-only database without the Email migration ledger contributes zero Email
actions. Existing quiet timeout, backup and recovery rules remain in force.
Initial installation uses the prior normal quiet path because already running
old code has not loaded the new claim hooks.

### DWS 文档格式核验与字面内容

Consumer共用文档工具继续提交原始Markdown/JSONML工件；已执行写入算写入成功，核验状态独立保留，不因未核验自动重写。当前本机DWS核验按钉钉Markdown的双等号高亮语义处理作者输入，要求完整JSONML证明相同文字、规范化词间边界、高亮范围与颜色，再执行整体内容及表格对齐检查；不全局删除标记或忽略内容差异。需要保留双等号的标识符使用代码格式或转义，说明位于按需读取的dingtalk-doc Skill，不增加通用prompt。DWS源码修复仅提交外部PR，本机版本化发布与自然行为验收分别记录于document-write-recovery-validation.md；无新增写入重试、Audit规则或session机制。

### Current Meeting Run reference contract

会议投递 claim 的两个领取入口使用同一当前写入器，UPSERT 显式限定到已声明的
public identity 唯一索引及其完整 partial predicate，仅更新该 job 的 token。
这样避免为不相关领域生成大量 SQLite 更新分支；原领取事务、CAS、锁、租约、
唯一身份、Audit、授权和重试规则均不变。

Historical Meeting Runs without a native Task keep their original source Job
and Run/RuntimeAttempt/error history. NULL in the optional native Task reference
means unavailable; it does not enqueue or retry the old Job. Non-NULL Task
references use the current Task reader directly in HTML detail, API detail and
session-related history; lookup errors are not silently converted into historical
unavailability.

### 会议无合适群时的收件人（2026-10-28）

会议业务群选择核对该群的实际用途、讨论和行动负责人是否承接整条普通业务总结；同部门、同职务或话题交集不能单独证明这一关系。专项群不因名称相关就承接部门其他工作。有候选承接整场工作时，不得为沿用较窄目标而删去有依据的会议结论。前一轮目标及理由仍须与当前其他候选比较复核，不作为已证实归属。同一项目或客户的群可讨论不同议题；参会名册不完整仍记录缺口，不要求群成员与参会人完全一致。这项规则由 Planner 与独立 Audit 共同应用，不改变敏感私聊、直接收件人、投递或回执机制。

业务会议总结优先发到合适的业务群。完整搜索后没有合适群时，从来源明确的参会人中选择一人单聊；只有一位非当前用户参会人时发给该人，多人时优先选与讨论最相关者。不要求会议明确指派该人负责某项决定或行动。目标仍须绑定稳定 user_id，且不能是当前用户；敏感内容继续按单独的职责和披露授权规则处理。

对这类既有 `needs_human` Meeting，按精确 meeting ID 走 `replay-recent-meetings` 刷新当前听记与日历来源，再进入正常 Consumer 和独立 Audit。该入口保留原 Runs，并在任务锁、活动运行、投递 claim、已准备消息或外部回执存在时拒绝重开。
在同一 Meeting Task 的 Audit 反馈修订中，如果新候选丢失前一轮已读的群目标，下一轮 Consumer 会继续收到该群目标及其原证据，避免正文修订抹掉目标上下文。它仍只是候选；Consumer 重新选择，独立 Audit 和原投递门禁继续生效。


Reviewed Consumer Skill script implementation may live in a private installed package; the public `ci/reviewed-skill-scripts/` catalog pins its entrypoints and complete script-tree digest. Installation alone grants no script entrypoint. See [private script verification](private-skill-script-verification.md). The weekly OKR Skill marks a saved member analysis reusable only when its source digest and the renderer’s member and key-result checks pass. The next Consumer pass regenerates an invalid analysis while preserving valid analyses.

叮当 OKR 的正式评分证据读取使用专用会话中的已认证 API，核实当前账号、目标所属周期和当前评分批次。供应商若明确返回该周期的空批次，读取结果为 `no_current_score_batch`；认证、网络或批次冲突仍保留为实际错误。周报按现有证据和评分规范撰写，并如实注明正式评分缺口。评分写入、原审核和写后对账流程保持原约束。

Reporting policy, scoring, tenant destinations and their executable implementations belong to independently installable organization Skills. The public reporting baselines carry generic discovery/evidence/delivery workflow only; scheduled tasks explicitly select the organization package for normal frozen script binding. Generic report publication preconditions name the generic digest, never the existing company digest.


### 当前投影与退休的 Workbench 确认状态

当前 Task delivery 与 Feedback 投影仅使用现行字段，不接受历史来源变体；历史转换的
字段顺序固定在显式来源投影模块。执行进度只由原生 Consumer Run owner 写入，旧计划
执行造数仅在测试夹具内。Workbench 当前状态为 queued、running、completed、stopped、
failed；已退休确认功能的 waiting_confirmation 不再进入 API 类型、计数或界面状态。
本次不改变原生 CLI 确认、外部授权、审查、回执或恢复策略，也不重解释历史任务状态。


Stored Email classification, feedback and immutable ActionPlan category facts accept
canonical persisted keys including important, subscription and billing; other remains
reserved. New classification, configuration, authorization and plan builders continue
to reject all four reserved keys. Reopening or repairing a stored plan preserves its
identity and its original authorization snapshot, including a NULL snapshot.

### Email 输入与计划字段所有权

email_classification_inputs 只持有 task_id、stable_message_identity、input_json；固定
channel=email 是现有领域合同。完成态 JSON 不再重复 stable_message_identity，保留原
input_sha256、input_bytes、identity_sha256 及来源引用。完成后重新打开 EmailStore 时，
仅 done 且 input_compacted 为 JSON true 的记录使用独立身份 owner；执行中完整输入仍
核对 JSON 身份与独立列，不提供旧格式 fallback。

分类的零值 legacy_processed_without_plan 和计划的零值 legacy_serialization_pre_v16
已退休；新 processed 分类必须有准确当前计划。已完成的 Store28.5→29.1 发布曾检验中性数据与身份并转换三张表；其转换器已退休。
计划的缺失授权快照保留为缺失，不转换成空的 v2 授权。当前显式发布支持精确
Store 2026-10-30.1→2026-12-16.1，运行时只接受当前 Store 2026-12-16.1 声明；不重新连接已关闭的更早自动迁移链。

冻结迁移来源的测试夹具将建表、索引／触发器与来源标记写入置于同一原有事务中，避免逐条 DDL 自动提交及失败时遗留部分 schema。冻结 SQL、行值和迁移／回退断言保持不变；正式 gate 继续完整覆盖，600 秒／2 GB 上限不变。

钉钉文件交付复用已审核候选和 SystemExecutor 动作账本：Consumer 提出当前任务文件名、SHA-256 和唯一收件目标，Audit 只读审核文件与受众；System 复制并核对文件摘要后用原生 DWS `send_file` 发送。原生发送任务先持久化，再查询到成功及消息/会话 ID 才算交付。上传超时不自动重发，恢复只核对已保存的原发送任务；缺少发送身份时保留未确认事实。文件交付不增加公开链接，不更改文件内容或账户信息；正文消息仍使用原有署名与反馈处理。


Frozen task Skill reads are paged for every Consumer/Audit runtime: `read_task_skill(name, offset=0, max_chars=4000)` returns at most 4,000 characters with offset, total_chars and next_offset. Read one page per tool turn and follow next_offset until null; in CodeMode print only that page and end the exec call. Do not loop over pages and concatenate them into one output, which recreates truncation; sha256 continues to identify the full immutable task-frozen body. Each native MCP response has one content block and no duplicate structuredContent. This avoids requiring a long rule body and other tool results to fit in one orchestration output; it changes no task ownership, business policy or approval action. Installed Skill discovery remains unchanged.
# 听记归档中的生成状态

听记同步按 `textGenerationInfo` 的终态区分“未生成”和“生成失败”，不把提供方的状态元数据当作未知摘要结构。终态 `SKIPPED` 表示没有摘要，可归档已取得的逐字稿；终态 `FAILED` 保留提供方原因并计为失败。有逐字稿时保存带失败说明的部分归档，不加入 `archived_ids`，后续仍读取原听记。真正未知的摘要结构继续失败。

已完成、经显式导入的 ai-services ASR 恢复是独立的内部归档来源：`python -m app.minutes_archive_recovery --db <生产库> --archive-dir <AI听记目录> --input-json <恢复包> --audio-file <原音频> --download-receipt <DWS下载回执>` 默认只预览，加 `--apply` 才由归档器写入。恢复包包含原 task_uuid、asr_job_id、audio_duration_seconds、audio_sha256、derived_summary 与实际 done 的 asr_result；不能用受理或处理中结果代替完成。恢复保留原官方全文及生成失败说明，追加明确标记的内部补充摘要、完整 ASR 文本和时间分段，不修改钉钉产物。写入并读回一致后登记该条归档完成；普通同步随后按真实完整归档跳过该条。其他未恢复的生成失败继续按原规则失败。此路径不会触发会议投递或重放业务动作。

摘要只解析一次，再写入归档。读取不完整时不覆盖同路径已有的归档，避免摘要与逐字稿在不同轮次失败时互相抹掉先前可用内容；后续完整读取成功后，才覆盖同一文件并记录完整归档。以上不触发听记重新生成，也不覆盖钉钉官方摘要或逐字稿。

## 发送前参数验证与纠错

DWS 文字发送、原生引用回复和文件发送先调用同一命令的原生 `--dry-run`。只有该发送前阶段明确返回本地参数校验错误，System 才记录 `confirmed_no_effect`，保留完整提供方错误，并把执行结果记录为 `external_action_input_invalid`。实际发送或后续读回阶段的错误、超时、已有回执继续沿用原有核验规则；不凭错误类别推断未发送。

无效果证据与执行失败在同一事务保存，避免中途重启再派发旧参数。Consumer 收到原始错误和本方案已核验动作的回执，依据真实来源修正参数后重新经 Audit；模型技术重试或服务重启后从持久执行结果重建同一反馈。每个任务输入修订沿用最多四次自动尝试，耗尽保留真实失败，不转为人工决策。已完成动作不重新执行，原失败和回执历史保留。

## 定时服务命令的当前 Attention

Console Status 的本人决策行保留与 Attention 一致的稳定 `reminder_id`；该字段不改变提醒状态或业务动作。

基础设施服务命令错误通过原 event_id 精确绑定调度记录；同一调度配置、同一快照 command 仅以最新一次运行作为当前状态。配置版本变化但命令未变时仍是同一轮询任务。旧错误和运行历史原样保留，不被标为成功或已恢复；最新运行失败仍进入 Attention。不同命令、无法绑定来源的错误继续独立显示；command 为空的 Agent 周报等独立业务运行不按调度配置合并。

### 自动摘要超时恢复

`sync_minutes_once_command` 在普通同步后自动调用 `recover_summaries`。摘要首次类型化失败后只重读一次，第二次使用 300 秒读取超时；通用网络重试独立维持原预算。第二次仍为生成失败或可重试读取故障时创建现有 Workbench 任务，由主服务的 Workbench scheduler 认领；未知结构、认证和权限错误仍是真实失败，不扩大成转写权限。

普通同步只有在完整分页结束并能渲染非空官方逐字稿时才将它用于摘要恢复。生成前由服务核对同一听记 ID 的唯一归档与逐字稿逐字一致，并以内容摘要绑定原生 Workbench 轮次；生成后重新核对内容和对应轮次，再追加明确标注的内部补充摘要，保留官方摘要失败和原逐字稿。重复运行复用原轮次，仅在文件写入、读回一致后登记完成。逐字稿缺失或分页不完整时才使用原 ASR 路径。

ASR Agent 的工作文件是本次原始录音及其真实下载回执，操作说明位于 `docs/minutes-asr-recovery.md`。实际 upload job ID 在返回前保存；下一轮优先复用 job。Agent 只返回补充摘要，服务按真实 Workbench turn 的 runtime_attempt 引用直接从统一原生轨迹读取器核对 ASR 调用和 job、完成文本与分段，再用原正式归档器发布。不能用 Agent 声明完成或自写结果文件替代原生工具结果。后台 Turn 尚未完成时服务命令保持未完成；下次同步复用其持久化身份。失败 Turn 使用现有有界自动尝试预算，显式停止不自动重启。

源 cursor 的 `summary_recoveries` 记录原生 task/turn 引用及临时目录。普通 sync 保留扩展元数据；等待 Agent 不持有同步锁，正式发布使用同一锁。已归档源后续同步不再提交，完成后删除临时音频和检查点，保留原生处理历史。文件任务沿用 executor 的附件验证，并向统一路由声明既有本地运行能力；无能力的路由不选中，无运行路线特例。

听记恢复轮次持久声明 AI Services 使用原生 MCP 直调，避免长转写被代码工具的展示输出裁剪；普通 Workbench 轮次沿用默认设置。归档器优先核对原生结构化回执（两种原生字段拼写），仅有残缺预览时继续判失败。已记录为待重试的坏回执不会挡住后续有界轮次；原上传 job 绑定、来源与归档校验保持不变。

### 发布测试的空数据库准备

测试夹具复制的是由真实构造器建立并校验的完整空库。复制成功后，夹具向现有 Store 初始化状态缓存登记该路径，让真实构造器按“已初始化库”进入原有校验；此前每份完整副本仍被当成冷库，反复执行 WAL/锁和初始化准备。实际构造器与生产代码不变，版本、完整结构、外键/约束及业务测试仍执行；新回归验证独立副本隔离、坏版本和额外 DDL 继续拒绝。相同 80 份副本操作测得约 5.95–6.03 秒降至 3.90–4.55 秒；正式 gate 仍保留全部清单、600 秒和 2 GB 上限，不删除或跳过测试。

自动 ASR 的 source metadata 与实际 upload job 身份在原 cursor 中持久保存；上传器在发出字节前核对冻结来源，收到真实响应后先登记到服务，再输出 job ID。归档核验原生调用的 job 必须属于该来源已登记的上传。已有完成产物优先结算，不受新生成预算耗尽阻挡；临时原音频已清理时只读重取，并按冻结 hash 验证后发布，随后再次清理。不会重置预算、修改原运行或新增 ASR 以制造成功。

### Codex 启动工具目录

服务托管的 Codex 调用使用内置 OpenAI provider 且未声明 direct-only MCP 命名空间时，启用原生 Code Mode 的强制工具延后加载和搜索，避免在首个模型请求一次性给出第三方工具的完整定义。显式要求直接调用的命令以及 Consumer/Audit 角色命令，优先保留原有直调和角色工具范围，角色可按模型的原生能力搜索其余工具。需要部署这一模式的 provider 必须能往返 Responses 自定义工具调用；兼容 Responses 普通函数和通过纯文本探测均不足以验证。冷启动对照以首个请求的输入 token 为准，多次工具调用后的整轮累计值另计。

输出 JSON Schema 同样只按原生方式交给 OpenAI 自家的 Responses 服务（与上段 Code Mode 同一判断）（2026-12-10）。其他 OpenAI-compatible provider（如网关后的 vLLM）会把整轮输出都约束成该 schema，模型因此无法调用任何工具：12-09 qwen3.8-27b 的 52 次 Consumer 调用一次工具都没调，直接编出占位结果。这类线路不传 `--output-schema`，由 Codex 适配器把 schema 以文字附在开发者说明末尾；结果照常由服务本地校验，不合格走同一个结果纠错。

通过 `CEO_RUNTIME_<大写名>_APPS=false` 可让任意新增的 Codex 线路使用原生 `features.apps=false`。服务探测、工作台和 Consumer 共用这一线路设置，原生服务 MCP 和现有工具约束照常生效。例如不支持 Code Mode 自定义调用的 Qwen 可以选择这个更小的启动目录，并继续使用普通直接 MCP 调用。

### Automatic error-to-PR continuation

`record_error`, failed plain/orchestrated Attempt persistence and failed Attempt updates enqueue an idempotent `automatic_repair:<source>:<id>` service State record. No historical backfill runs. The normal Workbench scheduler owns an independent coordination thread that advances durable records every ten seconds without blocking ordinary turn dispatch; one coordinator mutex serializes source association and continuation. Workbench parent plus association commit together and deterministic turn request IDs recover a turn created before its checkpoint. Workbench owns task lifecycle, route selection, deployment drain, CLI approval and native trajectory.

The repair handoff includes the current detail API for the source. Attempt sources carry the public Attempt ID and its read-only SQL selector (`record_type = 'reply_attempts'` with the exact `legacy_key`). Physical Action IDs have a separate identity. The Agent checks the source's current state and receipts before diagnosing the original error.

The repair Agent reads the exact source/trajectory, uses an isolated development worktree, writes/runs regression tests and submits a PR. The coordinator reads actual GitHub PR metadata for the stable branch after each terminal turn. Absent PR delivery resumes the same conversation, bounded by the shared four-attempt limit. An explicit stop is not resumed; a concrete non-code or blocked diagnosis is displayed. The repair record's status is separate from native task status and from the original error. PR creation enters ongoing CI/review observation; it never resolves/replays a business action or implies merge/deploy acceptance. Attempt and Service error APIs project both links; their card polls read-only status every five seconds while active. Detailed procedure: [automatic-error-repair.md](automatic-error-repair.md).

Attached open repair PRs now remain under sixty-second GitHub observation after `pr_created` and `checks_passed`. Current-head CheckRun/status failures, unresolved review threads and unhandled review bodies automatically create native turns in the same conversation/session and existing PR. Paginated evidence is head-checked; pending/absent checks wait. Durable feedback intent plus deterministic request IDs recover a created turn across crashes even if GitHub changes. Fingerprint-specific four-attempt counts survive A→B→A feedback changes; exhausted feedback stays visible and watches for new evidence. Green requires completed passing checks and resolved/handled review feedback; later feedback resumes observation. Closed PRs end monitoring. Original error state, Audit and business actions are unchanged.

PR continuation carries the previous typed result plus explicit remaining work (or typed format errors), alongside the remaining current-head GitHub facts. Its fingerprint also includes the actual result JSON Schema, preserving the four-attempt bound per feedback/contract without resetting old counts. Workbench honors the task-requested final output format; it no longer overrides JSON requests with a generic ordinary-text instruction. Provider-session changes during native route fallback do not create a new Workbench conversation. Green PRs now receive a bounded native merge turn in that same conversation: the Agent checks the full diff, confirmed root cause and regression evidence, and merges a deterministic fix to main with native GitHub exact-head matching after refreshing CI/review. Product tradeoffs remain review_required, external blockers merge_blocked. The coordinator records merged only from main-base MERGED plus merge commit/time readback, retaining original business state and the existing release path. Durable merge intent and per-head attempt counts reuse the existing continuation checkpoint; no new route, task kind, Audit rule or business replay is added.

Automatic repair declares a durable per-turn native result contract (initial diagnosis v1 / PR correction v3 / deterministic merge v1), committed atomically with each Workbench turn in existing State. RuntimeRequest restores that declaration; fixed repository schemas, typed parsing, local/structured capability requirements and existing same-session validation correction apply uniformly through native CLI adapters. Commentary alone cannot complete a typed repair turn. Freeform turns retain their declared text contract; no task kind or runtime-route branch is added. Initial and PR correction intents both freeze the original prompt/request ID/contract before creation, preserving recovery when producer code changes. Task bodies do not duplicate the CLI-supplied schema.

### Declared MCP module launch and result error propagation

The existing role `agent_cli` stdio configuration supplies the service source
root as the subprocess's `PYTHONPATH`. Launching the Consumer in its task working
directory no longer makes `python -m app.agent_cli` exit before the MCP handshake.
This only fixes the already-declared server startup; it adds no tools or
credentials and does not change the native CLI's home or its task sandbox.

Native terminal validation completes before business JSON parsing. The common
parser's `ResultParseError` reaches the existing result-failure handler directly;
its safe field diagnostics and `codex_result_invalid` classification feed the
next role attempt's existing correction prompt. Invalid fields remain rejected,
transport/session failures retain their own handler, and the shared four-attempt
ceiling is unchanged. No Audit policy or business replay is introduced.

原生进程结束后的结果编码及既有内容、结构、大小校验仍处于同一个异常处理阶段。编码被拒绝时，原生运行和父运行立即按原错误记录为失败，不能遗留 `running` 阻塞恢复或部署；不将被拒绝结果记为完成，也不改变超时或维护门禁。

### Repeated action schema construction

A release-gate profile of 205 representative tests showed 20,596 repeated JSON
schema builds inside the fixed Consumer action declarations. Their immutable
model schema is now generated once per model and copied for each use; this does
not cache business validation or skip database/schema checks. The full general,
OA and both native output encodings serialize identically before/after. A
regression checks both build reuse and output independence. Sixty repeated
public schema calls measured 0.776–0.818 seconds before and 0.337–0.354 seconds
after; the full release gate must still pass its original 600-second/2-GB limits
with every existing selected test retained.

### Attempt detail refresh after recovery

An already-open Attempt page reads the current detail every ten seconds while
visible, including terminal failures that may be recovered through another
Console client. A pending read finishes before the next automatic read; leaving
the page aborts it and stops the timer. Action readbacks supersede older reads,
so a late poll cannot replace the newer result. Unsaved feedback stays in the
form. Refresh is read-only and never retries a Task or changes an Audit result.
The separately loaded provider Trigger is reread only when its source fields
change, not on every status snapshot.

### SQLite connection-pool helper ownership

Connection-pool helpers are imported from their defining module,
`app.sqlite_connections`. Store itself imports only helpers it calls; tests,
fixtures and validation tools no longer depend on unused facade re-exports.
The existing Ruff check reproduces the former two F401 failures and passes
after the import repair. Pool sharing and test cleanup still use the same
thread-local objects and functions; focused pool/configuration/Email regressions
pass without changing database behavior, assertions or task state.

### 原生进程提前退出

原生进程在接收提示词前关闭标准输入时，执行器继续读完已有 stdout/stderr，并保留原生退出码供现有重试与失败判断使用。写入管道断开本身不覆盖原生错误或完整输出。总时限、无输出时限及业务收据校验沿用原规则。

### Native Claude structured output

Claude CLI 将结构化输出声明作为工具输入。根级组合约束由必填的 `result` 字段包裹，保留其完整条件、定义和引用。收到原生结构化终态后，适配器取出唯一的 `result` 字段，原任务解析器按同一业务结构校验。

A command factory's output-schema declaration reaches Claude CLI through its native inline `--json-schema` argument, using the same default schema as Codex when no explicit path is supplied. The schema is no longer duplicated inside Claude task text. With any service MCP server connected, the Claude Consumer and Audit tool lists include the native `StructuredOutput` tool whenever an output schema is declared. When a schema is declared, successful terminal evidence requires `structured_output`; the adapter serializes that native value for the existing strict caller parser. Ordinary text turns keep their text result. This changes transport/result wiring, not Audit standards, tool permissions, delivery or receipt rules. The full real CLI probe includes the native StructuredOutput tool and its matching result, with no open tool items at completion.

The formal deploy gate uses native pytest `tmp_path_retention_policy=failed`: passing test temporary directories are removed at fixture teardown, while failed test evidence remains available. This avoids repeatedly enumerating directories from already-passed cases as the suite grows. The fixed test manifest, assertions, strict schema validation, 600-second/2-GB process limits, gate-result rule, quiet wait and deployment mutex are unchanged.

Repair selection uses the latest native Workbench turn status. A truly queued/running turn retains the single repair slot, including a turn created before an interrupted checkpoint whose readback is deferred. Once the turn ends, the eligible source that has waited longest is selected. PR polling uses its scheduled readback time, and an entry without a scheduled readback uses its last persisted checkpoint time. Conversation order breaks ties. A stale repair-level running label carries no priority. Existing capacity, retry bounds, stop behavior and frozen-intent recovery are unchanged.


### Agent 轨迹阅读


控制台从 `/runtime-attempts/{id}/trajectory` 以保存的原生调用身份读取 Codex、Claude 和 Friday 轨迹。CLI 只读该调用记录的 `[transcript_start, transcript_end)` JSONL 范围，每页 100 条原生记录，不截断任务正文、工具参数或返回；页面可一次加载全部剩余页，只有读到保存范围末尾才标记完整。工具开始和返回按调用 ID 合并，原生工具错误保留失败状态；终态调用未保存返回的工具标明运行已结束、返回未记录。私有模型思考不作为可见轨迹展示。

Claude CLI 在终态 `result.is_error=true` 中返回、且未归入已有认证/容量/会话分类的提供方错误，运行失败码为 `claude_provider_error`；历史详情以该类型提示用户打开同一调用的原生轨迹查看完整提供方原文。该分类保留既有进程失败类别和路由回退许可，不代表提供方错误已恢复。

Workbench 对 `claude_provider_error` 显示可操作说明：先打开原生轨迹读取提供方完整原因；若提供方提示来源网络受限，检查服务出口网络或代理，不能仅凭该分类要求重新登录。详情不复制或展开原生错误全文，保持原生轨迹为完整诊断来源。

Friday 通过现有 CLI 身份的只读 operation 与 thread trace API 读取，以 operation 的 `scope_id` 定位确切 run，只展示该 run 的事件，不创建或执行新 turn。入口不依赖当前选中的路由；同一业务运行下各原生调用按保存的 `parent_id` 关联并可导航，涵盖 Meeting 的处理与审计调用；独立 operation 按自己的 workload 身份列出调用。原生会话或范围已缺失、远端读取失败时显示不可用原因，不从业务摘要或 SQLite 复制事件重造轨迹。

Attempt 的处理／审计步骤、历史代记录、Task 历史、Meeting 详情和有已保存关联的服务错误都提供原生入口。服务错误只沿原触发身份 → Reply Attempt 保存的 Run → 同代运行关系展示关联调用，不把同一 Task 的其他输入运行猜作当前错误；没有 Agent 调用关系的服务错误明确说明。无 runtime attempt 的已有历史 Codex 会话链接继续保留。

工作台长任务输入和长文本保留短预览，完整正文可展开；终态 JSON 结果直接按字段渲染并完整展示：字符串支持 Markdown，数组显示为列表，对象逐层展开，空值与空集合显式显示；不再折叠字段或把完整结果放进代码框。按 JSON 语法树的原文位置渲染，保留字段顺序、重复键、大整数 ID 和指数写法；原始 JSON 可直接下载，原始格式不丢失。工具调用默认按组折叠。打开分组后，每个调用显示一行名称、参数摘要、状态和耗时；打开调用行后，显示完整输入、返回、调用身份、时间及已记录的原始事件。终态工作台对话将该轮所有原生调用放在同一个工具组，完整轨迹和实时对话将连续工具调用按组展示。终态工作台对话按每个已保存的 runtime_attempt 直接复用原生轨迹读取器，独立按调用 ID 配对工具开始与返回，不再依赖跨运行环境的 SQLite 工具事件数量。对话内只展示工具，任务输入和最终答复沿用原位置；完整轨迹页仍可查看上下文和中间输出。每次调用先读取一页，可继续加载全部剩余页，只有全部读完才将未返回工具标记中止；源缺失时按调用显示不可用原因。执行中的对话保留实时事件流。轨迹页在已加载事件范围内提供类型筛选和全文搜索（包括已配对工具返回），保留原序号和时间；未配对返回独立展示。轨迹读取不更改任务状态、结果合同、路由、审核、发送或恢复流程。

Audit 的业务正文视图复用发送前准备阶段的钉钉正文定位。同一已准备动作的原生正文用实际字段路径表示，例如引用回复的 `payload.content`。视图仍只去除经核验的服务后缀。完整候选、目标、原文与摘要绑定不受此投影影响。

结果保存与原生结果恢复复用调用方既有的类型化敏感值校验；Audit 对精确绑定候选的系统反馈后缀使用同一既有规则，不改写结果正文。正文凭据、非绑定链接、大小和文档字段检查保持不变。

按任务恢复停滞运行。History 的「恢复中断任务」经通用恢复接口提交，按预览绑定任务、执行代和最新 Run。`app.reply_task_recovery` CLI 可在本机执行同一事务。沿用既有停滞阈值，Task 锁、Run、活动原生调用仍有近期推进时拒绝；存在外部动作、执行意图或回执时拒绝。通过后复用正常 requeue，未结束的运行记录真实失败、Task 回到 pending，保留候选和历史，再经原 Consumer→Audit→System 处理；不领取其他任务，不跳过部署静默门禁。

Stalled recovery also refuses live dispatcher owners, unexpired or unparseable Run/runtime leases, and missing dispatcher ownership history. These checks run inside the same immediate transaction as the task/generation transition.

会议敏感私聊（2026-11-09）：普通信息进合适业务群，敏感信息独立私发。身份校验共用精确来源身份解析；普通业务无群单聊仍排除本人，敏感私聊不再一律排除本人。候选以 `sensitive_private_messages` 保存每位收件人的独立正文与披露依据，独立 Audit 审核完整候选。发送前核验全部收件人与预备正文；多位收件人按会议和稳定用户 ID 分配投递键，每条分别存回执。重启或重试复用已保存回执，所有投递完成后才标记发送完成。旧单条候选保留原 Audit 摘要绑定和投递键。不新增任务状态、敏感词运行时分类或历史会议重发。

`ordinary_follow_up_messages` 用于确需单发的普通私聊。群纪要能送达负责人并讲清行动时，由群纪要承接。单发时每位已核实的负责人合并为一条，只传达完成分工所需的信息。未参会的私聊收件人使用原文明确指派和唯一的通讯录身份，发群时用完整群名册核对是否已覆盖。规划选分工段落，服务摘取原文及稳定身份并绑定到本次候选，独立 Audit 核对分工、收件人、必要性与正文。投递前核对所选原文、身份与适用的群名册。普通私聊按原会议和稳定收件人生成投递键，与主总结、敏感私聊分别保存回执。所有已审消息均有送达证据后才结束投递。历史候选的原文引用继续可读。

仅有敏感结论或行动时，Meeting 仍为 `send`，普通 `target=null`、`final_message=""`，只投递 `sensitive_private_messages`，不生成群占位消息，也不使用 `skip_no_content`。单收件人的既有 `:sensitive` 投递键及回执继续有效；日历回写跳过。混合会议的共享日历只使用普通总结正文，即使两部分合并在同一条单聊中。会议 Skill 的安装文件、不可变修订、运行绑定和定时任务引用须通过现有托管 Skill 设置与正式重启流程一起更新。
敏感私聊正文不进入系统通知预览；混合会议的通知只取普通正文，仅敏感会议只提示私聊已发送。

会议普通私聊的生成和独立 Audit 共用执行限制：普通跟进排除当前用户及已核实别名。会议要求同事直接联系本人时，群总结保留会议指定的分工。候选收件人有误时，校验反馈标明字段路径，并在已有有界修订内以校验约束为准。投递阶段如果在准备和派发前发现收件人校验失败，仅在主总结、普通跟进和敏感私聊均没有已准备或已发送证据时，保存明确错误并按现有重试预算回到 Consumer，修订候选重新经独立 Audit。已有准备记录、部分投递或结果未知时保留实际状态和回执。

会议跟进使用钉钉日历和待办，沿会议候选的独立审核与执行流程运行。规划读取相似历史会话的简短摘录和链接。独立 Audit 直接使用本次完整逐字稿、当前群与日程证据及候选。

- **参会身份。** 原钉钉听记的发言人经官方身份转换和企业通讯录核实后纳入实际参会人，补齐邀请名单的遗漏。敏感内容单发，Audit 按具体内容核对实际收件人与分工或职责的关系。
- **分工送达。** 普通交付优先写进能送达负责人的总结，必要时在对应事项旁 @。负责人不在总结受众内时，使用其稳定账号创建待办，即使他没有参会。未参会者的 `delivery` 待办使用 `executor_user_id` 和 `assignment_paragraphs`，服务提取原文并读回目录身份。参会负责人的分工直接核对完整逐字稿，候选可省去重复段落或摘录。已经通过待办交代的同一交付无需另发普通私信。
- **会议和期限。** 已存在的邀请按事件 ID 关联。确需另约且会后日历无匹配时，给有来源依据的组织者创建待办。独立交付和需本人处理的决定各立一条。明确钟点使用带时区的 `due`，日期和星期留在标题。
- **投递与读回。** 首次发出纪要前核对所选原文，首次创建待办前按已审候选的稳定身份确认收件人。已批准的纪要消息回执先保存，再查找或创建待办并读回。提供方返回个人 UID 时，使用通讯录绑定到企业用户 ID。结果未知时查询原动作，恢复时复用已验证回执。历史本人提醒字段继续可读。

钉盘只读预览工具由 MCP 异步入口调用时，在工作线程执行同步的 Ego Lite 标签页捕获，避免阻塞事件循环。每个工具进程仍按节点缓存页面，原登录会话、来源节点、页数／图片上限和临时页面清理保持原样，Consumer 与 Audit 共用相同行为。

钉盘 PDF 只读预览按实际内嵌查看器读取：在页面的 frame 中查找 `.w-page` 文档页，最多等待60秒直到真实文档页出现，不以固定12秒或顶层页面没有旧选择器认定不可读。逐页滚动、30页上限、图片/OCR限制、登录错误和会话清理保持原样；超时仍报告真实读取失败。此路径使用当前账号已获准的可视预览，不修改或绕过原件下载权限。

钉钉公司文档归档检查可通过原角色工具读取确切 Wiki 节点及知识空间：`read_dingtalk_wiki_node` 取原件/父目录元数据，`read_dingtalk_wiki_space` 取空间详情。Consumer 与 Audit 使用相同的只读原生 DWS 入口，保留原始字段和权限错误，不根据分享权限、作者或链接外观生成合规结论，不执行迁移、改权或通知；业务判断由安装的 `company-document-check` Skill 承载。

备份完整性回归的 WAL 造数连接在事务提交后显式关闭，保证测试读取主文件字节前已完成检查点，不依赖垃圾回收触发写回；原来的完整性失败保护、旧备份保留与源文件逐字节不变断言保持。


审批任务遇阻时，系统先读回流程、当前节点和外部结果。对方催促本人不等于需要 handoff。若阻塞来自材料、权限、接口或任务状态冲突，保持审批待处理，并在原请求会话说明已核实的原因和请求人下一步要做的具体动作。只有剩下确实需要本人作业务决定时才转交本人。


钉钉待办搜索遇到分页上限但当前页没有匹配事项时按可重试的空结果继续。已有听记归档的临时摘要读取失败只记录跳过并等待下次刷新，不把定时任务标成失败或转给本人。


Attention 重评会把已完成投影和可重试的历史读取失败留在 History，并从实时本人决策队列移除。当前失败和待决定事项均保留。


运行故障由 Agent 恢复，和本人决定分开显示。

### 撤回消息的提醒收口

定时维护会按提醒绑定的原生消息 ID 只读钉钉。只有同一会话的原消息明确返回已撤回时，才关闭本地提醒并保存来源证据。消息仍可见、读不到、会话不一致或读取失败时保持提醒，不发送消息，也不改写原运行记录和业务任务。
### 历史重评的运行时探针行为

历史消息重评命令使用当前有效的运行时能力快照，先完成原消息读取和任务入队。它不强制运行新的合成探针，避免探针超时阻塞重评入口。服务启动和定时能力刷新仍会执行正常探测，探测失败只影响对应路线的可选性，不改变原任务的业务状态。

Dashboard 顶部 Attention 与 Status 共用当前业务队列。当前失败（含退订和外部依赖）、会议审核耗尽修订后留下的 `needs_human` 和有效本人交接都展示，分组不再按类别或错误措辞隐藏记录。会议按任务只显示一条，摘要先显示会议标题，再显示不同的投递目标，链接最新执行。已恢复或已被后续执行取代的旧尝试留在 History。显示故障不改变审核、重试资格、投递或本人授权。

普通交付待办与普通私聊共用同一候选的 verified_ordinary_assignees。服务从已核实的未参会负责人账号和目标群完整名册计算覆盖情况，优先复用该群已有完整名册，缺失时按群读取一次。空名册不能证明未覆盖。候选变更后不复用旧证据。独立审核仍需核对原文分工、收件人和必要性。
听记称呼与账号名称不一致时，规划阶段结合原分工、业务讨论及历史称呼与 @ 对象核实身份，同音本身不能确定收件人。

会议重跑保留原审核反馈和历史执行记录。若待投递字段已清空，执行 Agent 从同一任务的原生记录读取最近候选，并以最多三份更早的不同摘要为回查线索。历史线索不恢复投递字段、不作为审核结论。新候选仍按当前来源独立审核。

单场失败会议的原 rerun 接口可在 JSON 请求体附 source_message_id。执行 Agent 以此回查钉钉原消息，核对听记称呼与工作上下文。该引用只用于本次来源刷新，不指定收件人、不改变审批或发送条件。批量扫描不引入此引用。

钉钉听记详情只有开始时间和正整数毫秒时长时，发现与执行读取使用同一计算方式补齐结束时间。详情明确返回的结束时间始终优先。会议身份、人员、来源变更核对及独立审核保持原有规则。

指定原消息重跑时保留前版动作、最新审核反馈和原始记录，服务按 ID 回读原消息，将正文、发送人、时间和原生 @ 账号同时交给执行和独立审核作参考，不再叠加多轮旧判断。群内通知能省去重复私聊，群成员仍可承担交付待办。会议普通交付按行动本身的风险判断。执行 Agent 和独立审核从原文判断分工，结合称呼、语音、实际职责和协作关系识别低风险可纠正任务的负责人。唯一核实的通讯录账号可承接转录错名的明确分工，无需另一系统再次指派。群承接实际工作线即可，完整核对目标群名册，无需穷尽无关群。审核退回需说明影响决定的具体歧义。未参会人仅接收必要的普通任务，敏感私聊、权限变更、资金承诺和重复投递规则不变。

按会议 ID 重跑时，使用原任务保存的同一听记列表记录定位，重新读取钉钉详情和日历并审核。只有缺少列表记录时才从近期发现窗口查找。已有投递历史的任务仍禁止整场重跑。

明确按原 ID 重跑未投递的失败或待人工会议时，新一轮保留最近一次审核的修改意见，从零计算修订次数，沿用原上限。批量扫描与自动重试不重置计数，所有投递仍需独立审核通过。
