# 文档导航

`docs/` 里文档较多。按你的目的从下面挑，不需要从头读。

## 第一次了解这个项目

| 文档 | 读完能知道 |
| --- | --- |
| [../README.md](../README.md) | 它是什么、亮点、快速开始 |
| [use-cases.md](use-cases.md) | 九类真实场景端到端怎么走、哪些事它刻意不做 |
| [product-logic.md](product-logic.md) | 从触发到终态的产品逻辑，Consumer / Audit / System Executor 分工 |
| [user-guide.md](user-guide.md) | 管理者、同事、HR、审批人、运维各自怎么用 |

## 安装与运维

| 文档 | 内容 |
| --- | --- |
| [agent-installation-runbook.md](agent-installation-runbook.md) | 交给本机 Agent 执行的端到端安装流程 |
| [operations-reference.md](operations-reference.md) | 全部配置项、处理规则、运行时路由、控制台页面、发布和测试命令 |
| [recovery-operations.md](recovery-operations.md) | 任务恢复选项与 Attention |
| [quality-inspection.md](quality-inspection.md) | 质量巡检的覆盖范围、阈值和输出契约 |
| [runtime-route-recovery.md](runtime-route-recovery.md) | 运行线路故障的恢复 |
| [error-catalog.md](error-catalog.md) | 错误码目录 |
| [nvwa-work-profile-installation.md](nvwa-work-profile-installation.md) / [work-profile-distillation-tutorial.md](work-profile-distillation-tutorial.md) | 工作画像的准备与蒸馏 |

## 改代码前必读（现行合同）

| 文档 | 内容 |
| --- | --- |
| [architecture.md](architecture.md) | 系统架构与现行合同 |
| [runtime-mechanism.md](runtime-mechanism.md) | 任务生命周期、终态、审核反馈闭环、恢复的细节 |
| [system-action-contracts.md](system-action-contracts.md) | 所有可执行外部动作的注册表与完成证据 |
| [consumer-purpose-output.md](consumer-purpose-output.md) | Consumer 输出字段与权限重试规则 |
| [store-layout.md](store-layout.md) | Store 的连接、事务和领域归属 |
| [agent-claims.md](agent-claims.md) | 多个 Agent 同时改仓库时的文件认领表 |

改了服务行为，在同一个提交里更新 `architecture.md` 和 `runtime-mechanism.md` 对应段落。

## 按渠道与能力

| 主题 | 文档 |
| --- | --- |
| 钉钉消息路由 | [message-routing-rules.md](message-routing-rules.md)、[message-response-window.md](message-response-window.md) |
| DWS 能力 | [dws-capabilities.md](dws-capabilities.md)、[dws-command-inventory.md](dws-command-inventory.md) |
| 钉钉投递核验 | [dingtalk-delivery-verification.md](dingtalk-delivery-verification.md) |
| 邮件 | [email-reading-training-ui.md](email-reading-training-ui.md)、[email-model-training-execution.md](email-model-training-execution.md)、[email-category-config-layout.md](email-category-config-layout.md) |
| 个人微信 | [wechat-channel-operations.md](wechat-channel-operations.md) |
| 任务跟踪 | [task-semantic-storage.md](task-semantic-storage.md) |
| 听记 | [minutes-asr-recovery.md](minutes-asr-recovery.md) |
| 自动修复 | [automatic-error-repair.md](automatic-error-repair.md) |
| Prompt 与审核规则 | [prompt-settings.md](prompt-settings.md)、[audit-task-scope.md](audit-task-scope.md) |

## 设计记录与验收证据

文件名带日期的文档（如 `*-20261029.md`）、`validation/`、`evidence/`、`handoffs/` 和 `superpowers/` 是某次改动的设计、
迁移或验收记录，描述的是当时的状态。`archive/` 存放已被取代的旧章节。判断“现在是什么样”请以上面的现行合同为准。
