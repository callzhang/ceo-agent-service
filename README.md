# CEO Agent Service

![CEO Agent capabilities](docs/assets/ceo-agent-capabilities.png)

**一位管理者的本地 AI 分身：替你读完钉钉、邮件、审批和会议，把该办的事办掉，把必须由你拍板的事挑出来。**

CEO Agent Service 跑在管理者自己的电脑上。它持续发现钉钉消息、OA 审批、日程邀请、AI 听记、邮件和个人微信里与你有关的事，
交给 Agent 读材料、按你的规则做判断、提出具体动作；另一个 Agent 独立审核后，由系统执行并读回结果。每一次判断依据、
审核意见、外部回执和失败原因都留在本地，可查、可回放、可人工接管。

> 目标不是“随便自动回复”，而是把企业 IM 里能结构化处理的信息流，变成一条**可审计、不重复执行、出错能恢复**的 Agent 工作流。

---

## 它能替你做什么

| 你每天遇到的事 | Agent 怎么处理 | 结果 |
| --- | --- | --- |
| 群里有人 @ 你问意见、私聊发来文档 | 读完整上下文和文档正文，按你的判断习惯起草回复 | 审核通过后以引用回复发回原会话 |
| OA 待审批（出差、录用、合同、付款…） | 读审批详情、附件和现行制度原文，逐条核对 | 同意 / 退回 / 加签缺失的审批人，并在审批里留言说明理由 |
| 日程邀请 | 看会议目的、你是否必要、时间冲突 | 接受、拒绝，或向邀请人追问议程 |
| 会议结束 | 读 AI 听记逐字稿，判断有没有待办、分歧、需解释的观点 | 给最合适的群发「会议跟进」，敏感部分拆成私聊；行动项进入 Tasks |
| 邮箱堆积 | 本地模型分类，拿不准的交给 Agent；需要回复的读完整线程 | 归档、标记、退订营销邮件，必要时起草回复 |
| 事情没人跟进 | 从对话、听记、会议行动项里抽出负责人和期限 | Tasks 控制台集中跟踪，一键发送催办 |
| 每天 / 每周汇报 | 汇总当天处理过的事、管理群成员的 OKR 进度 | 每日总结、CEO 管理周报、OKR 周报按时生成并发布 |
| 个人微信消息 | 读取本机微信消息，走同一套审核 | 生成审核过的回复草稿，本人一键复制发送，系统读回确认 |

更多端到端的真实流程（含它**不做**什么）见 [场景示例](docs/use-cases.md)。

### 三个例子

**例 1：出差审批，按制度判，不按“材料齐不齐”判。**
同事提交一张出差申请。Agent 读到审批单、行程附件，再去读公司当前的差旅制度原文，逐条核对交通标准、住宿标准和事由。
其中一项超标且申请里没有说明，它提出“退回并请补充超标原因”的候选；Audit 独立复核后，系统在钉钉执行退回、在审批里留下
具体原因，并读回审批状态确认已生效。审批流里缺了必需的审批人时，它会加签，而不是直接退回。

**例 2：开完会，跟进消息自动发到对的地方。**
一场 40 分钟的业务会议结束 10 分钟后，Agent 读取听记逐字稿，整理出三条待办和一处分歧。它在你最近活跃的群里挑出成员和话题
最匹配的那个群，以 `【会议跟进】会议标题（时间）` 开头发出总结，把 @ 放在对应任务旁边；涉及个人绩效的一段则拆出来私聊给当事人。
待办同时进入 Tasks，之后谁该交付什么、什么时候到期都能追踪。

**例 3：模型额度用完，工作不中断，也不会重复执行。**
Codex 账号返回额度不足。服务把这类失败记为 `capacity`，暂停这条线路一段时间，同一任务先等待重试，仍不行再在**还没有任何外部写入**
时交给下一条运行线路（如 Claude CLI 或 API 线路）；如果写入已经开始、结果未知，则只做只读核对，绝不换条线路再执行一次。
暂停到期后，首选线路自动恢复使用。

---

## 系统架构

![CEO Agent Service 系统架构](docs/assets/ceo-agent-architecture.png)

消息从六类渠道进入，经发现与调度写入本地队列；Consumer 读材料起草方案，Audit 只读审核，System Executor 执行批准的方案并读回结果；
控制台、质量巡检、自动修复和发布门禁贯穿全程。现行合同见 [architecture.md](docs/architecture.md)。

---

## 亮点

### 1. 三段式执行：起草、审核、执行分离

```mermaid
flowchart LR
    S[钉钉 / OA / 日程 / 听记<br/>邮件 / 微信] --> P[Producer<br/>发现 trigger、去重入队]
    P --> A[Consumer Agent<br/>读材料、按 Skill 判断<br/>提出精确候选]
    A --> B[Audit Agent<br/>只读、独立审核整份候选]
    B -- 需要修改 --> A
    B -- 批准 --> E[System Executor<br/>执行已批准的精确方案]
    E --> R[读回外部结果<br/>保存回执]
    R --> H[History / Attention<br/>可查、可回放]
```

- **Consumer** 负责理解业务：读原始材料、加载业务 Skill、提出带稳定 `action_identity` 的结构化动作。
- **Audit** 用同样的来源独立核对事实、负责人、收件人和内容是否适合该受众，不执行任何动作；有问题就带具体依据退回，最多十轮修订。
- **System Executor** 只执行审核通过、已持久化的精确方案，动作必须在[注册的动作合同](docs/system-action-contracts.md)里，完成以 provider 回执和读回为准，不认模型自述。

### 2. 外部动作“恰好一次”

- 每个外部动作有稳定身份（`external_action_key`），同一 source revision 的同一动作不会发两次；内容改过的新 revision 不受旧结果拦截。
- “明确没执行”和“已开始但结果未知”分开记录：前者可重试，后者只读回核对，绝不盲目重放。
- 任务终态语义固定：`executed` 必须有读回证据；诊断不算完成；外部动作已发生后出问题记 `needs_human`，避免重跑不可逆审批。

### 3. 多运行时路由，按能力选择而不是按线路分叉

- 支持 Codex CLI、Claude CLI 和 Friday Runtime，OAuth 登录与 API Key 线路可以并存，顺序在控制台里配置。
- 失败按 `authentication / capacity / transport / capability / session / result / process` 分类持久化；只有安全的失败才切换线路。
- 线路能做什么只在 [`app/agent_runtime_contracts.py`](app/agent_runtime_contracts.py) 声明一次，任务声明自己需要的能力；业务代码里没有“如果是 Claude 就走另一条路”的分支。
- 直接沿用安装用户本机 CLI 的登录、MCP、插件和 Skill，不复制凭证，不加代理层。

### 4. Skill-first：业务规则写在 Skill 里，不写死在代码里

- 没有关键词路由器。服务只传原始引用、ID 和读取方式；Agent 自己决定读哪个业务 Skill、展开哪些材料。
- 仓库随附 8 个通用业务 Skill（消息分诊、日程邀请、文档审阅、会议工作、邮件、人事沟通、工作跟踪、销售周报），
  OA、面试、OKR 委派给专业 Skill；公司私有规则由独立私有包提供，在控制台搜索安装。
- Skill 有不可变版本、启用绑定和加载回执，改规则不需要改代码或重启。

### 5. 本地优先，管理者的判断方式可以蒸馏

- 队列、审计、回执全部在本地 SQLite；会议记录、审批材料、简历等敏感内容不离开本机。
- 从听记、已发送消息和工作文档蒸馏出「工作画像」，让 Agent 学到你的判断顺序、追问方式和表达习惯；画像不能覆盖硬规则。

### 6. 邮件分类：本地模型 + Agent 兜底 + 持续训练

- 三个模型家族可训练对比：TF-IDF、fastText、语义嵌入 + 字片 + 融合模型。
- 影子模式、按类别晋升门槛、版本对比和趋势图都在控制台里；人工修正会回流成训练数据。
- 退订营销邮件由浏览器自动完成，并把页面结果写进回执。

### 7. 看得见、关得掉、能自愈

- **单一 launchd 服务**：一个 supervisor 托管 worker 与控制台，任一子进程崩溃只重启它自己。
- **Agent Cron**：所有周期性工作都是控制台里可见、可暂停、可手动运行的定时任务（12 个默认任务），没有隐藏的后台循环。
- **质量巡检 + Attention**：fail-closed 地检查队列、陈旧任务、外部投递和近期错误，需要你处理的事按名称列出。
- **自动修复**：服务自身的代码错误会启动修复 Agent，开 PR、等 CI 和 review、通过后合并，全程状态可追踪。

### 8. 发布工程

- 生产跑在独立的只读检出上，只能前进到已推送的 `origin/main` 提交。
- `python -m app.deploy`：等待在途工作排空 → 备份数据库 → 在目标提交的临时副本上跑发布门禁测试 → fast-forward → 校验导入 → 重启 → 等待健康，任一步失败自动回滚。
- 数据库结构发布带可验证的逆向迁移；不匹配的 schema 在任何写入前拒绝。

**规模**：约 27 万行 Python 应用代码、800+ 个测试文件、React 控制台，外加一组 Consumer/Audit 业务评测集（[`evals/`](evals/)）。

---

## 支持的渠道和能力

| 渠道 | 读 | 写（均经审核和读回） |
| --- | --- | --- |
| 钉钉聊天 | 未读会话、@ 消息、广播、机器人单聊、引用消息、图片、文档卡片 | 引用回复、群消息、单聊、表情回应 |
| 钉钉 OA | 待办审批、详情、流水、附件（含仅预览文件） | 同意、退回、转交、加签、评论（拒绝保留给本人） |
| 钉钉日历 | 邀请、冲突、改期 | 接受、拒绝、向组织者追问 |
| 钉钉 AI 听记 | 摘要、逐字稿、行动项；读不到的自动申请权限 | 会议跟进消息、待办 |
| 钉钉文档 / 钉盘 / AI 表格 | 在线文档、文件、表格 | 报告文档 |
| 邮件（IMAP） | 收件箱与文件夹、完整线程 | 打标签、移动/归档、已读、标为重要、退订、回复 |
| 个人微信 | 本机消息（含语音转写） | 审核过的回复草稿（本人发送） |
| 飞书 / Lark（可选） | 文档、消息 | 回复 |
| 纷享销客 CRM（可选） | 客户与销售数据 | 只读，用于销售周报 |

---

## 快速开始

> 新机器推荐让本机 Agent 按 [Agent 安装手册](docs/agent-installation-runbook.md) 完成安装：它会自己执行命令、检查输出，
> 只在需要你扫码登录、点 macOS 权限或决定是否真实发送时打断你。下面是手动步骤的最短路径。

**依赖**：macOS、Python 3.12+、Node.js、已登录的 [`dws`](https://github.com/DingTalk-Real-AI/dingtalk-workspace-cli) 和 Codex CLI；Claude CLI、飞书 CLI 可选。

```bash
# 1. 安装服务和控制台
python -m pip install -e '.[dev]'
npm install --prefix frontend && npm run build:workbench

# 2. 配置
cp .env.example .env        # 至少填写 CEO_WORKSPACE、CEO_MENTION_ALIASES

# 3. 先 dry-run：只记录决策，不发送任何消息
CEO_NOT_SEND_MESSAGE=1 ceo-agent run-once --not-send-message

# 4. 打开控制台
python -m app.cli audit-web --host 127.0.0.1 --port 8765   # http://127.0.0.1:8765/
```

确认 dry-run 的判断符合预期后，再设置 `CEO_NOT_SEND_MESSAGE=0` 和 `CEO_LIVE_SEND_BLOCKERS_ACCEPTED=1` 开启真实发送，
并用 `scripts/install-auto-reply-agents.sh` 安装常驻服务。

最常用的配置：

| 变量 | 作用 |
| --- | --- |
| `CEO_WORKSPACE` | 本地知识库目录（制度、会议记录、岗位画像等），Agent 检索用 |
| `CEO_WORKER_DB` | SQLite 状态库，默认 `~/Library/Application Support/ceo-agent-service/auto-reply.sqlite3` |
| `CEO_NOT_SEND_MESSAGE` | `1` 只记录不发送 |
| `CEO_LIVE_SEND_BLOCKERS_ACCEPTED` | 真实发送的显式确认开关 |
| `CEO_MENTION_ALIASES` / `CEO_AGENT_NAMES` | 群聊里哪些 @ 会触发 Agent |
| `CEO_AGENT_RUNTIME_ROUTES` | 运行线路顺序，如 `codex_oauth,claude_oauth`；可在 Settings → Agent Runtime 配置 |
| `CEO_CONSUMER_WORKERS` | 所有 Agent 队列合计并发，默认 2 |

完整配置表、知识库准备、工作画像蒸馏、运行时路由和故障切换见 [运维与配置参考](docs/operations-reference.md)。

### 控制台

| 页面 | 用途 |
| --- | --- |
| `/` | 工作台：直接给 Agent 派任务，查看流式进度和产物 |
| `/history` | 每一次处理的触发、回复、审核和回执；可按渠道和状态筛选 |
| `/tasks` | 需关注事项、全部任务、正式项目、待发送催办 |
| `/email` | 邮件阅读、分类确认、退订记录、模型训练与晋升 |
| 定时任务 | 所有周期性工作的启停、频率、手动运行 |
| `/settings` | 运行线路、Prompt、Skills、MCP、渠道连接、审核规则、Attention |

---

## 项目结构

```text
app/                 Python 服务：发现、队列、Agent 编排、审核、执行、存储、控制台 API
  agent_cron/        定时任务调度
  dispatcher/        统一 Consumer 派发
  wechat/            个人微信渠道
  defaults/          默认 Prompt 与审核规则模板
frontend/            React + Vite 控制台
ci/shared-skills/    随服务发布的通用 Skill
evals/               Consumer / Audit 业务评测集
tests/               pytest 测试（含发布门禁用例清单）
launchd/             macOS 常驻服务模板
scripts/             安装、诊断、评测脚本
docs/                架构、运行机制、操作手册
```

## 开发与测试

```bash
python -m pytest tests/test_worker.py -q       # 只跑覆盖你改动的测试文件
npm run test:workbench                         # 前端测试
python -m app.cli quality-check --db "$CEO_WORKER_DB"   # 检查队列和通道
```

- 每个测试进程有固定的 2 GB 内存和 10 分钟上限，超出即终止并报出测试名；广覆盖回归由 GitHub Quality CI 分片执行。
- 改了服务行为，同一个提交里更新对应文档（`docs/architecture.md`、`docs/runtime-mechanism.md`）。
- 多个 Agent 会同时在本仓库工作，动手前请读 [AGENTS.md](AGENTS.md) 和 [认领表](docs/agent-claims.md)。

## 文档

从 [文档导航](docs/README.md) 开始。最常用的几篇：

- [场景示例](docs/use-cases.md)：它能解决什么问题，端到端是怎么走的
- [使用指南](docs/user-guide.md)：管理者、同事、HR、审批人、运维分别怎么用
- [产品逻辑](docs/product-logic.md)：从触发到终态，A/B 审核与系统执行
- [架构](docs/architecture.md) / [运行机制](docs/runtime-mechanism.md)：现行合同，改代码前必读
- [运维与配置参考](docs/operations-reference.md)：配置项、命令、发布与测试细节

## 安全与开源部署

- 默认本地优先：钉钉认证、CLI 会话、SQLite、语料、工作画像和业务材料都不进 Git。
- 回复不得暴露本地路径、session id、token、cookie、签名 URL 或工具原始输出。
- 开源部署前请替换 `launchd/*.plist` 中的个人路径与身份配置，确认没有提交 `.env`、数据库、日志或导出材料。
- 漏洞报告见 [SECURITY.md](SECURITY.md)，贡献方式见 [CONTRIBUTING.md](CONTRIBUTING.md)。

## License

MIT
