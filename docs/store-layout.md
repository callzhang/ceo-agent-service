# Store 的领域归属

`AutoReplyStore` 是服务与控制台复用的入口。领域方法使用同一个 Store 实例，因此共享连接池、读快照和写事务入口。领域模块直接使用各自登记的 Task、Run、Action、Schedule 和 State 数据。跨领域原子操作仍由其原事务入口负责。

## 第一批拆分前的清点

以 `ccef6bd70` 为基线检查类定义和调用方。清点得到 748 个方法，包含 `AutoReplyStore` 的 701 个方法、专业 Run 的 4 个方法和审核候选的 43 个方法。三类之间没有同名定义。静态调用点用于估计影响范围，测试另验证动态调用和跨事务行为。

| 领域 | 数据归属 | 当前入口 |
| --- | --- | --- |
| 工作项与输入 | Task 和 TaskInput | `app/work_summary_store.py` 负责 Work Summary 的输入和状态，其他工作项沿用各自的 Task、来源和内容存储模块 |
| 运行与审核 | Run、独立审核与候选选择 | `app/agent_run_store.py` 负责回复 Agent 的 Run、Attempt 读取与租约、会话写入。`LogicalRunStoreMixin` 和 `ReviewedCandidateStoreMixin` 各自负责专业 Run 和审核候选。结果采纳和跨领域写事务保留在 `AutoReplyStore` |
| 动作与回执 | Action 和不可变回执 | `app/outbound_message_store.py` 负责准备及投递回执。共享动作生命周期和 `app/action_storage.py` 保存业务动作，Store 保留跨任务和动作的事务 |
| 会议 | Meeting Task、结果和 Run | `app/meeting_store.py` 负责查询、领取、释放、修订、回执恢复和结果写入。准备消息和发送回执仍归共享动作存储 |
| 邮件 | 邮件分类、动作计划、账号和观察记录 | `app/email_store.py` 调用独立邮件及动作存储。`app/email_unsubscribe_store.py` 使用共享事务保存原任务的退订执行记录，并按外部回执结算 |
| 调度 | 调度定义、实例、配置快照与执行引用 | `app/scheduled_task_store.py` 负责定义、配置快照、实例写入和查询。跨任务的条件创建和回复派发保留在 `AutoReplyStore` |
| 错误与设置 | Error Action、组件健康和配置 | `app/service_state_store.py` 负责 Error、组件健康和状态读取。跨任务故障结案与状态写入的通用重试仍从 `AutoReplyStore` 进入 |
| 安装向导 | 安装步骤状态和动作日志 | `app/setup_wizard_store.py` 按原接口读写步骤和日志。 |
| 组织缓存 | 人员资料、本人身份和 HR 部门 | `app/org_cache_store.py` 负责通讯录缓存及关联配置。 |
| 运行时 Skill | 配置版本、加载绑定及回执 | `app/runtime_skill_store.py` 使用原 Store 事务核对配置父版本、Skill 版本和加载结果。 |

## 连接和事务

- 查询继续使用调用方已经打开的读快照或显式传入的连接。读取和解释来源在原先的快照边界发生。
- 会议的领取、回执恢复、日历结果写入与重跑保留各自原写事务。
- 调度写入继续在同一事务里核对冻结的配置版本、执行绑定和领取条件。调度查询使用相同的行转换。
- 合并跨领域事务前，先检查失败回滚、重复领取和旧数据库读取。当前版的表结构及索引仍以现有 schema 清单为准。
