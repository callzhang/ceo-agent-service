from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[1]


def _read(name: str) -> str:
    return (ROOT / name).read_text(encoding="utf-8")


def _markdown_section(document: str, heading: str) -> str:
    lines = document.splitlines()
    assert heading in lines, f"missing Markdown heading: {heading}"

    heading_prefix = heading.split(" ", 1)[0]
    assert heading_prefix and set(heading_prefix) == {"#"}
    heading_level = len(heading_prefix)
    start = lines.index(heading)
    end = len(lines)
    active_fence: str | None = None

    for index in range(start + 1, len(lines)):
        candidate = lines[index].lstrip()

        if active_fence is not None:
            fence_character = active_fence[0]
            fence_length = len(candidate) - len(candidate.lstrip(fence_character))
            if fence_length >= len(active_fence) and not candidate[fence_length:].strip():
                active_fence = None
            continue

        fence_character = candidate[:1]
        if fence_character in {"`", "~"}:
            fence_length = len(candidate) - len(candidate.lstrip(fence_character))
            if fence_length >= 3:
                active_fence = fence_character * fence_length
                continue

        if " " not in candidate:
            continue
        prefix = candidate.split(" ", 1)[0]
        if prefix and set(prefix) == {"#"} and len(prefix) <= heading_level:
            end = index
            break

    return "\n".join(lines[start:end])


def _assert_attachment_content_is_inaccessible(section: str) -> None:
    semantic_section = "".join(section.split())
    assert "任何组件都不得下载、打开、OCR、解析、总结或推断附件正文" in semantic_section


def test_markdown_section_keeps_nested_headings_and_stops_at_same_level() -> None:
    document = """### Email
before
#### Nested
nested content
### Next
outside
"""

    section = _markdown_section(document, "### Email")

    assert "#### Nested" in section
    assert "nested content" in section
    assert "### Next" not in section
    assert "outside" not in section


def test_markdown_section_stops_at_higher_level_heading() -> None:
    document = """### Email
inside
## Higher
outside
"""

    section = _markdown_section(document, "### Email")

    assert "inside" in section
    assert "## Higher" not in section
    assert "outside" not in section


@pytest.mark.parametrize("fence", ("```", "~~~"))
def test_markdown_section_ignores_heading_lines_inside_fences(fence: str) -> None:
    document = f"""### Email
before
{fence}text
### Fenced example heading
{fence}
after
### Next
outside
"""

    section = _markdown_section(document, "### Email")

    assert "### Fenced example heading" in section
    assert "after" in section
    assert "### Next" not in section
    assert "outside" not in section


def test_attachment_policy_rejects_reversed_permission_polarity() -> None:
    reversed_policy = (
        "附件是 metadata-only，没有 image/content material；"
        "任何组件都可以下载、打开、OCR、解析、总结或推断附件正文。"
    )

    with pytest.raises(AssertionError):
        _assert_attachment_content_is_inaccessible(reversed_policy)


def test_readme_describes_user_owned_codex_environment() -> None:
    readme = _read("README.md")

    assert "关闭桌面插件、浏览器能力、会话记忆和无关 MCP" not in readme
    assert "直接来自用户的 Codex 安装" in readme
    assert "CEO_REPOSITORY_UPGRADE_DISABLED" in readme


def test_cron_docs_list_all_default_seeds() -> None:
    from app.agent_cron.seeds import RETIRED_CHROME_COOKIES_MIGRATION_KEY, SCHEDULED_TASK_DEFAULTS

    runtime = _read("docs/runtime-mechanism.md")
    readme = _read("README.md")
    assert len(SCHEDULED_TASK_DEFAULTS) == 12
    assert sum(bool(seed.command) for seed in SCHEDULED_TASK_DEFAULTS) == 9
    assert RETIRED_CHROME_COOKIES_MIGRATION_KEY not in {seed.migration_key for seed in SCHEDULED_TASK_DEFAULTS}
    required = (
        "12 个", "邮件", "钉钉消息", "钉钉日历邀请", "会议", "OA",
        "会议行动项", "每周 OKR", "AI 听记同步", "20:00", "Asia/Shanghai",
        # The hourly recent-message recovery is its own seeded service command
        # now, so both documents have to name it rather than describe an
        # interval hidden inside the per-minute check.
        "恢复近期 DingTalk 消息",
    )
    for document in (runtime, readme):
        for value in required:
            assert value in document


def test_current_docs_describe_content_first_meeting_audience_boundary() -> None:
    architecture = _read("docs/architecture.md")
    reliability = _read("docs/reply-worker-reliability.md")
    readme = _read("README.md")

    for document in (architecture, reliability, readme):
        assert "日历只用于" in document or "日历仅用于" in document
        assert "业务内容" in document
        assert "完整日历" in document
        assert "个人、非业务" in document
        # a4f7f80a "fix(meeting): allow organizer direct fallback" deliberately
        # withdrew the never-DM-the-creator rule and shipped the fallback in
        # app/meeting_alignment_delivery.py. It updated architecture.md and
        # reply-worker-reliability.md and missed README.md and this test, so
        # the contract kept asserting a policy the service no longer follows.
        assert "绝不私信会议创建人" not in document
        assert "组织者" in document

    assert "多个合理群不是人工选择条件" in architecture
    assert "多个合理群由 Agent 决定" in reliability
    assert "多个合理群时由 Agent 选择" in readme


def test_current_docs_describe_upgrade_backup_and_mcp_boundary() -> None:
    architecture = _read("docs/architecture.md")
    inventory = _read("docs/dws-command-inventory.md")

    assert "MCP 配置不由该流程探测、禁用或覆盖" in architecture
    assert "只保留一个最新的已验证日备份" in architecture
    # The current CLI survey retains the capability-reference boundary under
    # its live-catalog heading; this test must describe that current document.
    assert "not a runtime command allowlist" in inventory
    assert "## Live Command Catalog" in inventory
    assert "Current practical allowlist" not in inventory


def test_current_email_docs_describe_audited_v2_boundary() -> None:
    architecture = _read("docs/architecture.md")
    runtime = _read("docs/runtime-mechanism.md")
    classifier = _read("docs/superpowers/specs/2026-08-29-email-classifier-design.md")

    email_sections = (
        _markdown_section(architecture, "### Email Agent task 映射"),
        _markdown_section(runtime, "### Email task 的运行边界"),
    )

    for section in email_sections:
        semantic_section = "".join(section.split())

        assert "Email folder classifier 与 audited-v2 lifecycle 已合入 `main`" in section
        assert "独立 Email worker 已启用" in section
        assert "通过真实 IMAP 可逆验证" in section
        assert "SMTP 与自动回复仍禁用" in section
        assert "实际 launchd 仍运行 main checkout" not in section
        assert "尚未部署" not in section
        assert "未在生产启用" not in section
        assert "email_unsubscribe_consumer_direct_v1" not in section
        assert "Consumer-direct" not in section

        assert "`label`、`mark_read`、`archive`、`move`、`trash`" in section
        assert "不创建 CEO Agent task，也不创建 Consumer/Audit run" in section
        assert "`auto_reply`、SMTP 和 `mailto` 发送全部禁用" in section

        assert "`email_unsubscribe_audited_v2`" in section
        # 退订走一次调用的直连路径：不再有 proposal/acceptance 仪式、
        # effect digest 链、claim 租约或 continuation。
        assert "退订不做结构化审核" in section
        assert "`unsubscribe_email(task_id)`" in section
        assert "一次调用完成整件事" in section
        assert "ActionPlan" in section
        assert "幂等性使用动作级 receipt" in section
        assert "reused_receipt" in section
        assert "mail_action_result_json" in section
        assert "不再读取页面" in section
        assert "只会把它原样返回" not in section
        assert "`email_unsubscribe_receipts`" in section
        assert "不会重复退订" in section
        assert "continuation" in section
        assert "不再升级为 needs_human" in section
        assert "Consumer A 是只读" not in section
        assert "不重放已接受的operationprefix" not in semantic_section

        assert "附件" in section
        assert "metadata-only" in section
        assert "没有image/contentmaterial" in semantic_section
        _assert_attachment_content_is_inaccessible(section)
        assert "附件正文" in section or "附件内容" in section

        assert "`email_unsubscribe_consumer_direct_v1` 是目标生命周期" not in section

    assert "当前配置和 runtime 禁用 `auto_reply`" in classifier
    assert "Email 页面、分类和已授权的确定性 IMAP 动作已在本机 launchd runtime 启用" in classifier
    assert "audited-v2 生命周期现已合入 `main`" in classifier
    assert "旧的 Consumer-direct 退订方案已经废弃" in classifier


def test_email_design_and_historical_docs_point_to_approved_audited_v2() -> None:
    classifier = _read("docs/superpowers/specs/2026-08-29-email-classifier-design.md")
    unsubscribe_spec = _read(
        "docs/superpowers/specs/2026-08-30-email-unsubscribe-branch-integration-design.md"
    )
    progress = _read(
        "docs/superpowers/specs/2026-08-31-email-integration-main-progress.md"
    )
    approved_design = _read(
        "docs/superpowers/specs/2026-09-02-email-ceo-agent-audited-fusion-design.md"
    )

    status_lines = [line for line in approved_design.splitlines() if line.startswith("状态：")]
    assert status_lines == [
        "状态：实现完成并通过开发/loopback 验证；production-disabled，等待分阶段受控验收"
    ]
    assert "`email_unsubscribe_audited_v2`" in approved_design
    assert "move-to-Trash" in approved_design

    approved_design_path = "2026-09-02-email-ceo-agent-audited-fusion-design.md"
    assert approved_design_path in classifier
    assert approved_design_path in unsubscribe_spec
    assert approved_design_path in progress
    assert "历史实现记录" in unsubscribe_spec
    assert "不是新任务的可执行目标" in unsubscribe_spec


def test_unsubscribe_spec_reports_reviewed_branch_implementation_state() -> None:
    unsubscribe_spec = _read(
        "docs/superpowers/specs/2026-08-30-email-unsubscribe-branch-integration-design.md"
    )

    assert "written review complete" in unsubscribe_spec
    assert "`codex/email-integration-main`" in unsubscribe_spec
    assert "The Email worker selects the Consumer-direct lifecycle" in unsubscribe_spec
    assert "## 2. Implementation Truth as of 2026-08-30" in unsubscribe_spec
    assert "the then-defined production" in unsubscribe_spec
    assert "target was Consumer-direct" in unsubscribe_spec
    assert "## 2. Current Truth" not in unsubscribe_spec
    assert "the production path defined" not in unsubscribe_spec
    assert "here is Consumer-direct" not in unsubscribe_spec
    assert "still expects Audit-accepted operations" not in unsubscribe_spec


def test_email_activation_design_reports_audited_v2_production_disabled_state() -> None:
    activation = _read(
        "docs/superpowers/specs/2026-08-31-email-ceo-agent-activation-design.md"
    )

    assert "`email_unsubscribe_audited_v2`" in activation
    assert "Consumer A 只提出" in activation
    assert "Audit Agent B 是唯一" in activation
    assert "receipt-bound continuation" in activation
    assert "Consumer-direct" not in activation
    assert "跳过 Audit" not in activation

    assert "已快进合并到本地 `main`" in activation
    assert "生产 launchd 已重载" in activation
    assert "`waiting_configuration / missing_model`" in activation
    assert "没有执行真实邮箱写操作" in activation
    assert "等待合并到 `main`" not in activation
    assert "等待生产 launchd 重载和 API 回读" not in activation
