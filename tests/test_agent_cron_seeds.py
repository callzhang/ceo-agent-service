from __future__ import annotations

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
import shlex
import subprocess
import sys

import pytest

from app.cli import build_parser
from app.agent_cron.commands import (
    SERVICE_COMMAND_EXECUTION_KIND,
    ServiceCommandRegistry,
)
from tests.scheduled_command_results import unknown_service_result
from app.agent_cron.models import ScheduledTaskSkillRef
from app.agent_cron.options import ScheduledTaskOptionService
from app.agent_cron.consumer import ScheduledTaskTriggerConsumer
from app.agent_cron.scheduler import (
    AgentCronScheduler,
    ExecutionTerminalResolverRegistry,
)
from app.agent_cron.seeds import (
    DINGTALK_MESSAGE_LEGACY_CONSUMER_PROMPT,
    seed_scheduled_tasks,
)
from app.agent_runtime_contracts import (
    LOCAL_SERVICE_RUNTIME_CAPABILITIES,
    PROBE_VERIFIED_RUNTIME_CAPABILITIES,
    RuntimeCapabilitySnapshot,
)
from app.managed_skills import (
    RuntimeSkillSnapshot,
    import_repository_managed_skills,
)
from app.skill_files import SkillFileService
from app.dispatcher.adapters import ScheduledTaskQueueAdapter
from app.dispatcher.models import ClaimGuard
from app.store import AutoReplyStore
from tests.runtime_route_env import claude_api_env


NOW = datetime(2026, 9, 8, 19, 0, tzinfo=UTC)


def _task_by_key(tasks: tuple, migration_key: str):
    return next(task for task in tasks if task.migration_key == migration_key)


def _cli_command(store: AutoReplyStore, working_directory: Path, command: str) -> str:
    service_root = Path(__file__).resolve().parents[1]
    return (
        f"cd {shlex.quote(str(service_root))} && "
        f"{shlex.quote(str(Path(sys.executable).resolve()))} -m app.cli {command} "
        f"--db {shlex.quote(str(store.path.resolve()))} "
        f"--workspace {shlex.quote(str(working_directory.resolve()))}"
    )


def _wechat_cli_command(store: AutoReplyStore) -> str:
    service_root = Path(__file__).resolve().parents[1]
    return (
        f"cd {shlex.quote(str(service_root))} && "
        f"{shlex.quote(str(Path(sys.executable).resolve()))} -m app.wechat.cli "
        f"produce-once --db {shlex.quote(str(store.path.resolve()))}"
    )


def _snapshot(route_name: str, *, healthy: bool) -> RuntimeCapabilitySnapshot:
    return RuntimeCapabilitySnapshot(
        route_name=route_name,
        capabilities=(
            PROBE_VERIFIED_RUNTIME_CAPABILITIES
            | (
                frozenset()
                if route_name == "friday_runtime"
                else LOCAL_SERVICE_RUNTIME_CAPABILITIES
            )
        ),
        healthy=healthy,
        checked_at=NOW.isoformat(),
        expires_at=(NOW + timedelta(minutes=5)).isoformat(),
    )


def _options(
    tmp_path: Path,
    store: AutoReplyStore,
    *,
    healthy_routes: set[str],
    operation_skills: tuple[str, ...] = (),
    runtime_routes: tuple[str, ...] = ("claude_api", "codex_oauth"),
) -> ScheduledTaskOptionService:
    import_repository_managed_skills(store)
    skill = store.get_managed_skill_by_name("ceo-minutes-sync")
    assert skill is not None
    config = store.get_pending_or_active_runtime_skill_config()
    assert config is not None
    revisions = tuple(
        revision
        for binding in store.list_runtime_skill_bindings(config.id)
        if (revision := store.get_managed_skill_revision(binding.revision_id))
        is not None
    )
    operation_root = tmp_path / "operation-skills"
    required_operation_skills = {
        "dingtalk-chat",
        "dingtang-okr-review",
        "dingtalk-minutes",
        "dingtalk-wiki",
        "dingtalk-doc",
        "dingtalk-calendar",
        "dingtalk-oa-approval",
        "stardust-oa-finance-review",
        "stardust-oa-project-review",
        "stardust-oa-contract-review",
        "stardust-oa-people-review",
        "stardust-oa-attendance-travel-review",
        "stardust-oa-cloud-resource-review",
        *operation_skills,
    }
    for name in required_operation_skills:
        path = operation_root / name / "SKILL.md"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            f"---\nname: {name}\ndescription: Test operation Skill {name}\n---\n\n# {name}\n",
            encoding="utf-8",
        )
    environment = {
        "CEO_AGENT_RUNTIME_ROUTES": ",".join(runtime_routes),
        **claude_api_env("test-secret"),
        "CEO_CLAUDE_MODEL": "sonnet",
        "CEO_CODEX_MODEL": "gpt-5.6-sol",
    }
    if "friday_runtime" in runtime_routes:
        environment.update(
            {
                "CEO_FRIDAY_RUNTIME_PROJECT_ID": "project-1",
                "CEO_FRIDAY_RUNTIME_AUTH_DISABLED": "1",
            }
        )
    return ScheduledTaskOptionService(
        store=store,
        environment=environment,
        runtime_snapshots={
            route: _snapshot(route, healthy=route in healthy_routes)
            for route in runtime_routes
        },
        operation_skill_files=SkillFileService(operation_root),
        runtime_skill_snapshot=RuntimeSkillSnapshot(config.id, revisions),
        now=lambda: NOW,
    )


FIXED_DISCOVERY_KEYS = frozenset(
    {
        "email-message-check-v1",
        "dingtalk-meeting-check-v1",
        "dingtalk-oa-check-v1",
        "work-source-scan-daily-v1",
    }
)


READABLE_BUILTIN_COPY = {
    "ceo-daily-report-daily-v1": (
        "发送 CEO 每日总结",
        "每晚汇总当天会议、Tasks 变化、已处理和待处理事项及群消息，发布 CEO 每日总结文档，并通过已审核的本人账号单聊发送要点和链接。",
    ),
    "ceo-weekly-report-saturday-v1": (
        "准备 CEO 管理周报",
        "读取本周听记、群消息和各业务线报告，将 CEO 判断、公司经营指标和新增跟踪事项直接写入目标管理层周会文档，并读回核验。",
    ),
    "ceo-minutes-access-daily-v1": (
        "申请读不到的钉钉 AI 听记",
        "读取听记管理后台，对本账号读不到的听记逐条在其页面提交查看权限申请；对方同意后由听记下载任务归档。需要组织管理员身份和一份已登录的后台会话。",
    ),
    "email-message-check-v1": (
        "分类新邮件",
        "发现已配置未分类入口中的新未读邮件后，由 Agent 按邮件分类规则判断业务类别和重要性；分类结果再由现有执行队列按邮箱策略处理。",
    ),
    "dingtalk-message-check-v1": (
        "处理新的钉钉消息",
        "发现新的单聊或群聊 @ 消息后，由 Agent 读取最新上下文，决定回复、表态、澄清或不处理。",
    ),
    "dingtalk-calendar-invite-check-v1": (
        "处理新的钉钉日历邀请",
        "发现新的会议邀请后，由 Agent 读取最新邀请和日程冲突，决定接受、暂定、拒绝或向邀请人澄清；执行后核验日历状态。",
    ),
    "dingtalk-meeting-check-v1": (
        "同步会议结论与管理者视角",
        "会议结束且听记可用后，由 Agent 总结关键结论、分歧和行动项，确保管理者观点被准确传达；发现未对齐时发送会后澄清。",
    ),
    "dingtalk-oa-check-v1": (
        "处理新的钉钉 OA 审批",
        "发现新的或有新处理记录的待审批 OA 后，由 Agent 读取完整材料与审批流水，判断同意、拒绝或评论补充要求，并在执行后核验结果。",
    ),
    "work-source-scan-daily-v1": (
        "将会议行动项整理到 Tasks",
        "发现钉钉会议中新增或修改的行动项后，由 Agent 核验任务内容、负责人证据、截止时间和现有 Tasks，创建或更新需要持续跟进的任务；不因参会或发言推断负责人。",
    ),
    "weekly-okr-report-sunday-v1": (
        "生成并发送每周 OKR 管理周报",
        "读取所有管理者的实时 OKR，由 Agent 结合工作证据分析进展、风险、领导力和文化表现，生成周报并发布到管理知识库和 CEO-2 管理群。",
    ),
    "ceo-minutes-sync-daily-v1": (
        "下载新增的钉钉 AI 听记",
        "发现尚未归档且可访问的钉钉 AI 听记后，读取可用的摘要和逐字稿并归档到工作区；权限受限或内容不可读时保留同步状态，待后续检查。",
    ),
    "ceo-minutes-memory-daily-v1": (
        "整理会议纪要并写入长期记忆",
        "读取本地 AI听记 目录中的全部历史和新增钉钉 AI 听记摘要，逐条按 taskUuid 对账；只把尚未进入长期记忆且有长期价值的会议结论、决定和稳定事实交给 Agent 写入，逐字稿留在本地归档。",
    ),
    "dingtalk-message-recovery-v1": (
        "补查遗漏的钉钉消息和日历更新",
        "扩大读取范围，找回常规检查遗漏的单聊、群聊 @ 消息和原地更新的日历邀请；发现后由 Agent 按对应的消息或日程规则处理。",
    ),
}


def test_seed_uses_readable_copy_for_every_builtin_task(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "readable-copy.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=(
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
        ),
    )

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )

    assert {
        task.migration_key: (task.name, task.description) for task in tasks
    } == READABLE_BUILTIN_COPY


@pytest.mark.parametrize(
    ("name", "description", "expected_name", "expected_description"),
    [
        (
            "每天同步 AI 听记",
            "同步 AI 听记的摘要、逐字稿和归档游标到工作区。",
            "下载新增的钉钉 AI 听记",
            "发现尚未归档且可访问的钉钉 AI 听记后，读取可用的摘要和逐字稿并归档到工作区；权限受限或内容不可读时保留同步状态，待后续检查。",
        ),
        (
            "我的听记归档",
            "同步 AI 听记的摘要、逐字稿和归档游标到工作区。",
            "我的听记归档",
            "发现尚未归档且可访问的钉钉 AI 听记后，读取可用的摘要和逐字稿并归档到工作区；权限受限或内容不可读时保留同步状态，待后续检查。",
        ),
        (
            "每天同步 AI 听记",
            "仅同步指定项目的听记。",
            "下载新增的钉钉 AI 听记",
            "仅同步指定项目的听记。",
        ),
    ],
)
def test_reseed_upgrades_each_untouched_default_copy_field_independently(
    tmp_path: Path,
    name: str,
    description: str,
    expected_name: str,
    expected_description: str,
) -> None:
    store = AutoReplyStore(tmp_path / "legacy-minutes-copy.sqlite3")
    original = store.create_scheduled_task(
        migration_key="ceo-minutes-sync-daily-v1",
        name=name,
        description=description,
        command="sync-minutes-once",
        cron_expression="0 17 4 * * *",
        timezone_name="America/Los_Angeles",
        enabled=False,
        now=NOW,
    )
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    reseeded = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "ceo-minutes-sync-daily-v1",
    )

    assert reseeded.id == original.id
    assert (reseeded.name, reseeded.description) == (
        expected_name,
        expected_description,
    )
    assert reseeded.cron_expression == original.cron_expression
    assert reseeded.timezone_name == original.timezone_name
    assert reseeded.command == original.command
    assert reseeded.prompt == original.prompt
    assert reseeded.skill_refs == original.skill_refs
    assert reseeded.runtime_id == original.runtime_id
    assert reseeded.runtime_options == original.runtime_options
    assert reseeded.enabled is original.enabled


@pytest.mark.parametrize("runtime_id", ("codex_oauth", "claude_api"))
def test_fixed_discovery_seeds_do_not_require_an_agent_runtime(
    tmp_path: Path, runtime_id: str
) -> None:
    store = AutoReplyStore(tmp_path / f"local-{runtime_id}.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={runtime_id},
        runtime_routes=(runtime_id,),
        operation_skills=(
            "dingtalk-chat",
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
            "ceo-weekly-report",
            "dingtang-okr-review",
        ),
    )

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    producers = tuple(
        task for task in tasks if task.migration_key in FIXED_DISCOVERY_KEYS
    )

    assert len(producers) == 4
    assert not any(task.enabled for task in producers)
    assert all(task.command for task in producers)
    assert all(task.runtime_id == "" for task in producers)
    assert all(task.required_runtime_capabilities == () for task in producers)


def test_friday_only_still_creates_fixed_discovery_seeds(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "friday-only.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"friday_runtime"},
        runtime_routes=("friday_runtime",),
        operation_skills=(
            "dingtalk-chat",
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
            "ceo-weekly-report",
            "dingtang-okr-review",
        ),
    )

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    producers = tuple(
        task for task in tasks if task.migration_key in FIXED_DISCOVERY_KEYS
    )

    assert len(producers) == 4
    assert not any(task.enabled for task in producers)
    assert all(task.command for task in producers)
    assert all(task.runtime_id == "" for task in producers)


def test_reseeding_preserves_user_edits_when_adopting_a_legacy_fixed_check(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "friday-reseed.sqlite3")
    operation_skills = (
        "dingtalk-chat",
        "dingtalk-minutes",
        "dingtalk-calendar",
        "dingtalk-oa-approval",
        "ceo-weekly-report",
        "dingtang-okr-review",
    )
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth", "friday_runtime"},
        runtime_routes=("codex_oauth", "friday_runtime"),
        operation_skills=operation_skills,
    )
    original = store.create_scheduled_task(
        migration_key="dingtalk-oa-check-v1",
        name="我的 OA producer",
        prompt="保留我的精确执行描述",
        cron_expression="0 0 * * * *",
        timezone_name="Asia/Shanghai",
        runtime_id="friday_runtime",
        runtime_options={"model": "default"},
        required_runtime_capabilities=(),
        working_directory=str(tmp_path),
        enabled=False,
        now=NOW,
    )
    original = store.set_scheduled_task_enabled(
        original.id, enabled=False, expected_version=original.version, now=NOW
    )

    repeated = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path / "different",
            now=NOW + timedelta(minutes=2),
        ),
        "dingtalk-oa-check-v1",
    )

    assert repeated.name == original.name
    assert "$dingtalk-oa-approval" in repeated.prompt
    assert "$stardust-oa-finance-review" in repeated.prompt
    assert "$stardust-oa-project-review" in repeated.prompt
    assert "$stardust-oa-contract-review" in repeated.prompt
    assert "$stardust-oa-people-review" in repeated.prompt
    assert "$stardust-oa-attendance-travel-review" in repeated.prompt
    assert "$stardust-oa-cloud-resource-review" in repeated.prompt
    assert "审批判断和动作映射使用通用 OA Skill 与适用业务 Skill" in repeated.prompt
    assert "rule_coverage" not in repeated.prompt
    assert "needs_human" not in repeated.prompt
    assert [ref.skill_name for ref in repeated.skill_refs] == [
        "dingtalk-oa-approval",
        "stardust-oa-finance-review",
        "stardust-oa-project-review",
        "stardust-oa-contract-review",
        "stardust-oa-people-review",
        "stardust-oa-attendance-travel-review",
        "stardust-oa-cloud-resource-review",
    ]
    assert repeated.runtime_id == ""
    assert repeated.command == "scan-oa-approvals"
    assert repeated.enabled is False
    assert repeated.version == original.version + 1
    assert repeated.required_runtime_capabilities == ()


def test_oa_seed_binds_generic_and_stardust_finance_review_skills(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "oa-finance-skill.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("stardust-oa-finance-review",),
    )

    task = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW,
        ),
        "dingtalk-oa-check-v1",
    )

    assert "$dingtalk-oa-approval" in task.prompt
    assert "$stardust-oa-finance-review" in task.prompt
    assert "$stardust-oa-project-review" in task.prompt
    assert "$stardust-oa-contract-review" in task.prompt
    assert "$stardust-oa-people-review" in task.prompt
    assert "$stardust-oa-attendance-travel-review" in task.prompt
    assert "$stardust-oa-cloud-resource-review" in task.prompt
    assert "审批判断和动作映射使用通用 OA Skill 与适用业务 Skill" in task.prompt
    assert [ref.skill_name for ref in task.skill_refs] == [
        "dingtalk-oa-approval",
        "stardust-oa-finance-review",
        "stardust-oa-project-review",
        "stardust-oa-contract-review",
        "stardust-oa-people-review",
        "stardust-oa-attendance-travel-review",
        "stardust-oa-cloud-resource-review",
    ]


def test_startup_seed_leaves_deleted_legacy_fixed_check_unchanged(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "deleted-legacy-producer.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-oa-approval",),
    )
    original = store.create_scheduled_task(
        migration_key="dingtalk-oa-check-v1",
        name="用户删除的旧 OA 任务",
        prompt="保留用户修改后的旧 Prompt",
        cron_expression="0 0 * * * *",
        timezone_name="Asia/Shanghai",
        runtime_id="legacy-user-runtime",
        runtime_options={"model": "legacy-user-model"},
        required_runtime_capabilities=(),
        working_directory=str(tmp_path),
        enabled=True,
        now=NOW,
    )
    deleted = store.delete_scheduled_task(
        original.id,
        expected_version=original.version,
        now=NOW + timedelta(minutes=2),
    )
    seeded = seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path / "startup",
        now=NOW + timedelta(minutes=3),
    )

    after = store.list_scheduled_tasks(include_deleted=True)
    preserved = _task_by_key(after, "dingtalk-oa-check-v1")
    assert preserved == deleted
    assert preserved.deleted_at == NOW + timedelta(minutes=2)
    assert preserved.required_runtime_capabilities == ()
    assert preserved.name == original.name
    assert preserved.prompt == original.prompt
    assert preserved.runtime_id == original.runtime_id
    assert preserved.runtime_options == original.runtime_options
    assert preserved.skill_refs == original.skill_refs
    assert _task_by_key(seeded, "dingtalk-oa-check-v1") == deleted
    assert all(
        task.migration_key != "dingtalk-oa-check-v1"
        for task in store.list_scheduled_tasks()
    )


def test_startup_seed_adopts_active_legacy_fixed_check(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "active-legacy-producer.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-oa-approval",),
    )
    original = store.create_scheduled_task(
        migration_key="dingtalk-oa-check-v1",
        name="用户保留的旧 OA 任务",
        prompt="旧 Prompt",
        cron_expression="0 0 * * * *",
        timezone_name="Asia/Shanghai",
        runtime_id="codex_oauth",
        runtime_options={"model": "gpt-5.6-sol"},
        required_runtime_capabilities=(),
        working_directory=str(tmp_path),
        enabled=True,
        now=NOW,
    )

    seeded = seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path / "startup",
        now=NOW + timedelta(minutes=2),
    )

    updated = _task_by_key(seeded, "dingtalk-oa-check-v1")
    assert updated.id == original.id
    assert updated.version == original.version + 1
    assert updated.name == original.name
    assert updated.deleted_at is None
    assert updated.command == "scan-oa-approvals"
    assert updated.required_runtime_capabilities == ()


def test_seed_creates_dingtalk_message_check_every_minute(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "dingtalk-message.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-chat",),
    )

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )

    task = next(
        item for item in tasks if item.migration_key == "dingtalk-message-check-v1"
    )
    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "dingtalk-message-check-v1"
    ]
    assert task.cron_expression == "0 * * * * *"
    assert task.timezone_name == "Asia/Shanghai"
    assert task.command == "produce-once"
    assert task.enabled is False
    assert all(
        skill_name in task.prompt
        for skill_name in (
            "$ceo-message-triage",
            "$dingtalk-chat",
        )
    )
    assert task.runtime_id == ""
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-message-triage",
        "dingtalk-chat",
    ]
    assert task.runtime_options == {} and task.required_runtime_capabilities == ()
    assert task.working_directory == ""


def test_seed_creates_email_discovery_trigger_with_only_classifier_skill(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "email-message.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    task = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "email-message-check-v1",
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "email-message-check-v1"
    ]
    assert task.command == "email-message-check-once"
    assert task.cron_expression == "0 * * * * *"
    assert task.timezone_name == "Asia/Shanghai"
    assert task.enabled is False
    assert "$ceo-email-classifier" in task.prompt
    assert [ref.skill_name for ref in task.skill_refs] == ["ceo-email-classifier"]
    assert task.runtime_id == ""
    assert task.runtime_options == {}
    assert task.required_runtime_capabilities == ()
    assert task.working_directory == ""


def test_seed_creates_calendar_invitation_trigger_separately_from_messages(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "calendar-invitation.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-chat", "dingtalk-calendar"),
    )

    task = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "dingtalk-calendar-invite-check-v1",
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "dingtalk-calendar-invite-check-v1"
    ]
    assert task.command == "calendar-invites-once"
    assert task.cron_expression == "10 * * * * *"
    assert task.timezone_name == "Asia/Shanghai"
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-calendar-invite",
        "dingtalk-calendar",
        "dingtalk-chat",
    ]
    assert all(
        skill_name in task.prompt
        for skill_name in (
            "$ceo-calendar-invite",
            "$dingtalk-calendar",
            "$dingtalk-chat",
        )
    )
    assert "$ceo-message-triage" not in task.prompt


def test_seed_replaces_only_the_exact_old_message_consumer_configuration(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "calendar-prompt-migration.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-chat", "dingtalk-calendar"),
    )
    initial = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    message = _task_by_key(initial, "dingtalk-message-check-v1")
    recovery = _task_by_key(initial, "dingtalk-message-recovery-v1")
    old_default = store.update_scheduled_task(
        message.id,
        expected_version=message.version,
        name="检查 DingTalk 消息",
        description="增量检查 DingTalk 消息，并将新消息送入统一处理队列。",
        prompt=DINGTALK_MESSAGE_LEGACY_CONSUMER_PROMPT,
        skill_refs=tuple(
            replace(ref, scheduled_task_id=0) for ref in recovery.skill_refs
        ),
        now=NOW + timedelta(minutes=1),
    )

    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=2),
        ),
        "dingtalk-message-check-v1",
    )

    assert migrated.id == old_default.id
    assert migrated.prompt != DINGTALK_MESSAGE_LEGACY_CONSUMER_PROMPT
    assert [ref.skill_name for ref in migrated.skill_refs] == [
        "ceo-message-triage",
        "dingtalk-chat",
    ]
    assert "$ceo-calendar-invite" not in migrated.prompt


def _legacy_message_agent_task(
    store, options, tmp_path, *, migration_key="dingtalk-message-check-v1", enabled=True
):
    dingtalk_chat = next(
        item
        for item in options.list_operation_skill_options()
        if item.name == "dingtalk-chat"
    )
    assert dingtalk_chat.available
    return store.create_scheduled_task(
        migration_key=migration_key,
        name="用户改名的消息检查",
        prompt=(
            "使用 $dingtalk-chat 理解现有消息发现边界。只执行一次确定性 producer 命令："
            f"`{_cli_command(store, tmp_path, 'produce-once')}`。"
        ),
        cron_expression="0 */2 * * * *",
        timezone_name="Asia/Shanghai",
        runtime_id="codex_oauth",
        runtime_options={"model": "gpt-5.6-sol"},
        required_runtime_capabilities=sorted(LOCAL_SERVICE_RUNTIME_CAPABILITIES),
        working_directory=str(tmp_path),
        skill_refs=(
            ScheduledTaskSkillRef(
                skill_source="operation", skill_name="dingtalk-chat", position=0
            ),
        ),
        enabled=enabled,
        now=NOW,
    )


def test_startup_seed_moves_legacy_agent_message_check_to_the_service_command(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "legacy-message-agent.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-chat",),
    )
    legacy = _legacy_message_agent_task(store, options, tmp_path, enabled=False)

    seeded = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=1),
        ),
        "dingtalk-message-check-v1",
    )

    assert seeded.id == legacy.id
    assert seeded.version == legacy.version + 1
    assert seeded.command == "produce-once"
    assert all(
        skill_name in seeded.prompt
        for skill_name in (
            "$ceo-message-triage",
            "$dingtalk-chat",
        )
    )
    assert seeded.runtime_id == ""
    assert [ref.skill_name for ref in seeded.skill_refs] == [
        "ceo-message-triage",
        "dingtalk-chat",
    ]
    assert seeded.required_runtime_capabilities == ()
    assert seeded.working_directory == ""
    assert seeded.name == legacy.name
    assert seeded.cron_expression == "0 */2 * * * *"
    # Seeding never switches a task on: the legacy task was paused, and the
    # command form keeps it paused (Derek, 2026-09-23).
    assert seeded.enabled is False
    assert store.list_scheduled_tasks(include_deleted=True).count(seeded) == 1
    again = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=2),
        ),
        "dingtalk-message-check-v1",
    )
    assert again == seeded


def test_startup_seed_leaves_deleted_legacy_message_check_unchanged(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "deleted-message-agent.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-chat",),
    )
    legacy = _legacy_message_agent_task(store, options, tmp_path)
    deleted = store.delete_scheduled_task(
        legacy.id, expected_version=legacy.version, now=NOW + timedelta(minutes=1)
    )

    seeded = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=2),
        ),
        "dingtalk-message-check-v1",
    )

    assert seeded == deleted
    assert seeded.command == "" and seeded.prompt == legacy.prompt
    assert all(
        task.migration_key != "dingtalk-message-check-v1"
        for task in store.list_scheduled_tasks()
    )


def test_seed_creates_meeting_check_with_fixed_ten_minute_eligibility(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "meeting.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-minutes", "dingtalk-calendar"),
    )

    task = next(
        item
        for item in seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        )
        if item.migration_key == "dingtalk-meeting-check-v1"
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "dingtalk-meeting-check-v1"
    ]
    assert task.cron_expression == "0 */10 * * * *"
    assert task.command == "scan-meetings-once"
    assert "$ceo-meeting-work" in task.prompt
    assert "$dingtalk-minutes" in task.prompt
    assert "$dingtalk-calendar" in task.prompt
    assert task.runtime_id == ""
    assert task.runtime_options == {}
    assert task.required_runtime_capabilities == ()
    assert task.working_directory == ""
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-meeting-work",
        "dingtalk-minutes",
        "dingtalk-calendar",
    ]
    assert task.enabled is False


def test_every_fixed_discovery_check_is_a_service_command(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "fixed-checks.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes=set(),
        operation_skills=(
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
        ),
    )

    tasks = seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path,
        now=NOW,
    )

    expected_commands = {
        "email-message-check-v1": "email-message-check-once",
        "dingtalk-message-check-v1": "produce-once",
        "dingtalk-calendar-invite-check-v1": "calendar-invites-once",
        "dingtalk-message-recovery-v1": "recover-recent-messages",
        "dingtalk-meeting-check-v1": "scan-meetings-once",
        "dingtalk-oa-check-v1": "scan-oa-approvals",
        "work-source-scan-daily-v1": "scan-meeting-todos-once",
    }
    expected_skills = {
        "email-message-check-v1": ["ceo-email-classifier"],
        "dingtalk-message-check-v1": [
            "ceo-message-triage",
            "dingtalk-chat",
        ],
        "dingtalk-calendar-invite-check-v1": [
            "ceo-calendar-invite",
            "dingtalk-calendar",
            "dingtalk-chat",
        ],
        "dingtalk-message-recovery-v1": [
            "ceo-message-triage",
            "ceo-calendar-invite",
            "dingtalk-chat",
            "dingtalk-calendar",
        ],
        "dingtalk-meeting-check-v1": [
            "ceo-meeting-work",
            "dingtalk-minutes",
            "dingtalk-calendar",
        ],
        "dingtalk-oa-check-v1": [
            "dingtalk-oa-approval",
            "stardust-oa-finance-review",
            "stardust-oa-project-review",
            "stardust-oa-contract-review",
            "stardust-oa-people-review",
            "stardust-oa-attendance-travel-review",
            "stardust-oa-cloud-resource-review",
        ],
        "work-source-scan-daily-v1": [
            "ceo-meeting-work",
            "ceo-work-tracking",
            "dingtalk-minutes",
        ],
    }
    for migration_key, command in expected_commands.items():
        task = _task_by_key(tasks, migration_key)
        assert task.command == command
        assert task.prompt
        assert task.runtime_id == ""
        assert task.runtime_options == {}
        assert task.required_runtime_capabilities == ()
        assert task.working_directory == ""
        assert [ref.skill_name for ref in task.skill_refs] == expected_skills[
            migration_key
        ]
        assert task.enabled is False

    # The three report tasks use Agent judgment; discovery uses service commands.
    weekly_report = _task_by_key(tasks, "ceo-weekly-report-saturday-v1")
    daily_report = _task_by_key(tasks, "ceo-daily-report-daily-v1")
    assert all(
        task.command
        for task in tasks
        if task.migration_key
        not in {
            weekly_report.migration_key,
            daily_report.migration_key,
            "weekly-okr-report-sunday-v1",
            "ceo-minutes-memory-daily-v1",
        }
    )
    assert daily_report.command == "" and daily_report.runtime_id
    assert daily_report.cron_expression == "0 0 6 * * *"
    assert daily_report.timezone_name == "America/Los_Angeles"
    assert daily_report.enabled is False
    assert [ref.skill_name for ref in daily_report.skill_refs] == [
        "ceo-daily-report",
        "dingtalk-chat",
        "dingtalk-minutes",
        "dingtalk-wiki",
        "dingtalk-doc",
    ]
    assert "read_service_activity" in daily_report.prompt
    assert weekly_report.command == "" and weekly_report.runtime_id
    assert weekly_report.cron_expression == "0 0 12 * * 6"
    assert weekly_report.timezone_name == "America/Los_Angeles"
    assert "read_scheduled_context" in weekly_report.prompt
    assert [ref.skill_name for ref in weekly_report.skill_refs] == [
        "ceo-weekly-report",
        "dingtalk-minutes",
        "dingtalk-chat",
        "dingtalk-wiki",
        "dingtalk-doc",
    ]
    minutes = _task_by_key(tasks, "ceo-minutes-sync-daily-v1")
    assert minutes.command == "sync-minutes-once"
    assert minutes.skill_refs == ()
    okr = _task_by_key(tasks, "weekly-okr-report-sunday-v1")
    assert okr.command == "" and okr.runtime_id
    assert okr.skill_refs[0].skill_name == "ceo-weekly-okr-report"


def test_seed_deletes_the_retired_wechat_message_task(tmp_path: Path) -> None:
    """Derek, 2026-12-03: the built-in WeChat channel is offline.

    Production held an enabled 处理已授权会话的新微信消息
    (``wechat-message-check-v1``, command ``wechat-produce-once``, every five
    minutes). Seeding no longer creates it and soft-deletes the existing one,
    so it never fires again and its runs stay as history.
    """
    store = AutoReplyStore(tmp_path / "retired-wechat.sqlite3")
    retired = store.create_scheduled_task(
        migration_key="wechat-message-check-v1",
        name="处理已授权会话的新微信消息",
        command="wechat-produce-once",
        cron_expression="0 */5 * * * *",
        timezone_name="Asia/Shanghai",
        enabled=True,
        now=NOW,
    )
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path,
        now=NOW + timedelta(minutes=1),
    )

    assert "wechat-message-check-v1" not in {task.migration_key for task in tasks}
    assert all(
        task.command != "wechat-produce-once" for task in store.list_scheduled_tasks()
    )
    deleted = store.get_scheduled_task(retired.id, include_deleted=True)
    assert deleted is not None
    assert deleted.deleted_at is not None


def test_seed_creates_ten_minute_oa_check_with_real_operation_skill(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "oa.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-oa-approval",),
    )

    task = next(
        item
        for item in seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        )
        if item.migration_key == "dingtalk-oa-check-v1"
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "dingtalk-oa-check-v1"
    ]
    assert task.cron_expression == "0 */10 * * * *"
    assert task.command == "scan-oa-approvals"
    assert "$dingtalk-oa-approval" in task.prompt
    assert "$stardust-oa-finance-review" in task.prompt
    assert task.runtime_id == ""
    assert task.runtime_options == {}
    assert task.required_runtime_capabilities == ()
    assert task.working_directory == ""
    assert [ref.skill_name for ref in task.skill_refs] == [
        "dingtalk-oa-approval",
        "stardust-oa-finance-review",
        "stardust-oa-project-review",
        "stardust-oa-contract-review",
        "stardust-oa-people-review",
        "stardust-oa-attendance-travel-review",
        "stardust-oa-cloud-resource-review",
    ]
    assert task.enabled is False


def test_reseed_renames_untouched_oa_default_so_the_approval_task_is_discoverable(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "oa-readable-name.sqlite3")
    original = store.create_scheduled_task(
        migration_key="dingtalk-oa-check-v1",
        name="审阅新的或有进展的钉钉 OA",
        description="发现新的或有新处理记录的待审批 OA 后，由 Agent 读取完整材料与审批流水，判断同意、拒绝或评论补充要求，并在执行后核验结果。",
        prompt="",
        command="scan-oa-approvals",
        cron_expression="0 0 * * * *",
        timezone_name="Asia/Shanghai",
        enabled=True,
        now=NOW,
    )
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-oa-approval",),
    )

    reseeded = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=1),
        ),
        "dingtalk-oa-check-v1",
    )

    assert reseeded.id == original.id
    assert reseeded.name == "处理新的钉钉 OA 审批"
    assert reseeded.description == original.description
    assert reseeded.command == "scan-oa-approvals"
    assert "$dingtalk-oa-approval" in reseeded.prompt
    assert "$stardust-oa-finance-review" in reseeded.prompt
    assert [ref.skill_name for ref in reseeded.skill_refs] == [
        "dingtalk-oa-approval",
        "stardust-oa-finance-review",
        "stardust-oa-project-review",
        "stardust-oa-contract-review",
        "stardust-oa-people-review",
        "stardust-oa-attendance-travel-review",
        "stardust-oa-cloud-resource-review",
    ]


def test_seed_creates_daily_work_source_scan(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "work-source.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-minutes",),
    )

    task = next(
        item
        for item in seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        )
        if item.migration_key == "work-source-scan-daily-v1"
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "work-source-scan-daily-v1"
    ]
    assert task.cron_expression == "0 0 0 * * *"
    assert task.command == "scan-meeting-todos-once"
    assert "$ceo-meeting-work" in task.prompt
    assert "$ceo-work-tracking" in task.prompt
    assert task.runtime_id == ""
    assert task.runtime_options == {}
    assert task.required_runtime_capabilities == ()
    assert task.working_directory == ""
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-meeting-work",
        "ceo-work-tracking",
        "dingtalk-minutes",
    ]
    assert task.enabled is False


def test_reseed_migrates_workspace_scan_to_meeting_todos_in_place(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "work-source-migration.sqlite3")
    original = store.create_scheduled_task(
        migration_key="work-source-scan-daily-v1",
        name="整理工作区中的新工作记录",
        description="发现工作区中新建或修改的 Markdown、文本文件后，由 Agent 判断其中是否有值得持续跟进的承诺，并按证据创建或更新项目、TODO 和跟进。",
        prompt="",
        command="scan-work-sources-once",
        cron_expression="0 15 1 * * *",
        timezone_name="Asia/Shanghai",
        enabled=True,
        now=NOW,
    )
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-minutes",),
    )

    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW + timedelta(minutes=1),
        ),
        "work-source-scan-daily-v1",
    )

    assert migrated.id == original.id
    assert migrated.name == "将会议行动项整理到 Tasks"
    assert migrated.description == READABLE_BUILTIN_COPY["work-source-scan-daily-v1"][1]
    assert migrated.command == "scan-meeting-todos-once"
    assert migrated.cron_expression == "0 15 1 * * *"
    assert [ref.skill_name for ref in migrated.skill_refs] == [
        "ceo-meeting-work",
        "ceo-work-tracking",
        "dingtalk-minutes",
    ]


def test_seed_creates_hourly_recent_message_recovery_at_half_past(
    tmp_path: Path,
) -> None:
    """The recovery runs on its own hourly schedule, offset from the OA check.

    The whole point of splitting it out of the every-minute produce-once pass
    is that it runs on a schedule of its own; nothing else pins that schedule,
    so a change to the cron would otherwise go unnoticed.
    """
    store = AutoReplyStore(tmp_path / "recovery.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    task = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "dingtalk-message-recovery-v1",
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "dingtalk-message-recovery-v1"
    ]
    assert task.command == "recover-recent-messages"
    assert task.cron_expression == "0 30 * * * *"
    assert task.timezone_name == "Asia/Shanghai"
    assert task.enabled is False
    assert all(
        skill_name in task.prompt
        for skill_name in (
            "$ceo-message-triage",
            "$dingtalk-chat",
            "$ceo-calendar-invite",
            "$dingtalk-calendar",
        )
    )
    assert task.runtime_id == ""
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-message-triage",
        "ceo-calendar-invite",
        "dingtalk-chat",
        "dingtalk-calendar",
    ]


def test_seed_creates_sunday_evening_weekly_okr_task(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "weekly.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=("ceo-weekly-report", "dingtang-okr-review"),
    )

    task = next(
        item
        for item in seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        )
        if item.migration_key == "weekly-okr-report-sunday-v1"
    )

    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "weekly-okr-report-sunday-v1"
    ]
    assert task.cron_expression == "0 0 3 * * 0"
    assert task.timezone_name == "America/Los_Angeles"
    assert task.command == ""
    assert "$ceo-weekly-okr-report" in task.prompt
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-weekly-okr-report",
        "dingtang-okr-review",
        "dingtalk-chat",
        "dingtalk-wiki",
        "dingtalk-doc",
    ]
    assert task.runtime_id == "codex_oauth"
    assert task.enabled is False


@pytest.mark.parametrize(
    ("migration_key", "old_cron", "old_timezone", "new_cron"),
    [
        (
            "ceo-daily-report-daily-v1",
            "0 0 21 * * *",
            "Asia/Shanghai",
            "0 0 6 * * *",
        ),
        (
            "weekly-okr-report-sunday-v1",
            "0 0 18 * * 0",
            "Asia/Shanghai",
            "0 0 3 * * 0",
        ),
    ],
)
def test_seed_migrates_only_exact_report_schedule_preserving_task_and_run(
    tmp_path: Path,
    migration_key: str,
    old_cron: str,
    old_timezone: str,
    new_cron: str,
) -> None:
    from app.agent_cron import seeds

    store = AutoReplyStore(tmp_path / f"{migration_key}.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    default = next(
        item for item in seeds.SCHEDULED_TASK_DEFAULTS if item.migration_key == migration_key
    )
    copy = seeds.SCHEDULED_TASK_DEFAULT_COPY[migration_key]
    original = store.create_scheduled_task(
        migration_key=migration_key,
        name=copy.name,
        description=copy.description,
        prompt="my saved report instructions",
        cron_expression=old_cron,
        timezone_name=old_timezone,
        runtime_id="codex_oauth",
        skill_refs=seeds._consumer_skill_refs(
            options, managed=default.managed, operation=default.operation
        ),
        enabled=True,
        now=NOW,
    )
    run = store.create_scheduled_task_run(
        original.id, trigger_kind="manual", scheduled_for=NOW, now=NOW
    )

    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        migration_key,
    )

    assert migrated.id == original.id
    assert migrated.version == original.version + 1
    assert migrated.cron_expression == new_cron
    assert migrated.timezone_name == "America/Los_Angeles"
    assert migrated.enabled is True
    assert migrated.prompt == original.prompt
    assert migrated.skill_refs == original.skill_refs
    assert store.get_scheduled_task_run(run.id) == run
    assert _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        migration_key,
    ) == migrated


@pytest.mark.parametrize(
    ("migration_key", "custom_cron", "timezone_name"),
    [
        ("ceo-daily-report-daily-v1", "0 30 21 * * *", "Asia/Shanghai"),
        ("weekly-okr-report-sunday-v1", "0 30 18 * * 0", "Asia/Shanghai"),
        ("ceo-daily-report-daily-v1", "0 0 21 * * *", "America/Los_Angeles"),
        ("weekly-okr-report-sunday-v1", "0 0 18 * * 0", "UTC"),
    ],
)
def test_seed_preserves_custom_report_schedule(
    tmp_path: Path, migration_key: str, custom_cron: str, timezone_name: str
) -> None:
    from app.agent_cron import seeds

    store = AutoReplyStore(tmp_path / f"custom-{migration_key}.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    default = next(
        item for item in seeds.SCHEDULED_TASK_DEFAULTS if item.migration_key == migration_key
    )
    copy = seeds.SCHEDULED_TASK_DEFAULT_COPY[migration_key]
    original = store.create_scheduled_task(
        migration_key=migration_key,
        name=copy.name,
        description=copy.description,
        prompt="my saved report instructions",
        cron_expression=custom_cron,
        timezone_name=timezone_name,
        runtime_id="codex_oauth",
        skill_refs=seeds._consumer_skill_refs(
            options, managed=default.managed, operation=default.operation
        ),
        enabled=True,
        now=NOW,
    )

    seeded = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        migration_key,
    )

    assert seeded == original


def test_seed_creates_minutes_memory_agent_after_archive(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "minutes-memory.sqlite3")
    options = _options(
        tmp_path, store, healthy_routes={"codex_oauth"},
        operation_skills=("dingtalk-minutes",),
    )

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    task = _task_by_key(tasks, "ceo-minutes-memory-daily-v1")
    assert (task.name, task.description) == READABLE_BUILTIN_COPY[
        "ceo-minutes-memory-daily-v1"
    ]
    assert task.cron_expression == "0 */10 * * * *"
    assert "minutes-batch.json" in task.prompt
    assert "正文末尾" in task.prompt
    assert task.command == ""
    assert "$dingtalk-minutes" in task.prompt
    assert "codex_apps.cosens.memory_write" in task.prompt
    assert "cosens_memory" in task.required_runtime_capabilities
    assert "codex_apps.cosens.memory_recall" in task.prompt
    assert "逐字稿只留在本地" in task.prompt
    assert "全部历史和新增" in task.prompt
    assert "按同一 taskUuid" in task.prompt
    assert [ref.skill_name for ref in task.skill_refs] == [
        "ceo-minutes-sync", "dingtalk-minutes"
    ]
    assert task.runtime_id == "codex_oauth"

    from app.agent_cron.seeds import RETIRED_MINUTES_PROMPTS
    store.set_scheduled_task_enabled(task.id, expected_version=task.version, enabled=True, now=NOW)
    for old in (*RETIRED_MINUTES_PROMPTS, "custom"):
        existing = store.get_scheduled_task(task.id)
        store.update_scheduled_task(task.id, expected_version=existing.version,
                                    prompt=old, cron_expression="0 10 20 * * *", now=NOW)
        migrated = _task_by_key(seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ), task.migration_key)
        assert migrated.id == task.id and migrated.enabled
        assert migrated.cron_expression == ("0 10 20 * * *" if old == "custom" else task.cron_expression)
        assert migrated.prompt == ("custom" if old == "custom" else task.prompt)
        assert "memory_connector" not in migrated.prompt


def test_proactive_seeds_do_not_include_lark_default(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "no-lark.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )

    assert all("lark" not in (task.migration_key or "").lower() for task in tasks)
    assert all(store.list_scheduled_task_runs(task.id) == () for task in tasks)


def test_non_wechat_seed_commands_are_registered_one_shot_cli_entries(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "commands.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=(
            "dingtalk-chat",
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
            "ceo-weekly-report",
            "dingtang-okr-review",
        ),
    )
    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    message_check = _task_by_key(tasks, "dingtalk-message-check-v1")
    assert message_check.command == "produce-once"
    assert (
        build_parser()
        .parse_args(
            ["produce-once", "--db", str(store.path), "--workspace", str(tmp_path)]
        )
        .command
        == "produce-once"
    )
    expected = {
        "dingtalk-message-recovery-v1": "recover-recent-messages",
        "dingtalk-meeting-check-v1": "scan-meetings-once",
        "dingtalk-oa-check-v1": "scan-oa-approvals",
        "work-source-scan-daily-v1": "scan-meeting-todos-once",
    }

    for migration_key, command_name in expected.items():
        task = _task_by_key(tasks, migration_key)
        if task.command:
            assert task.command == command_name
            continue
        prompt = task.prompt
        command = prompt.split("`", 2)[1]
        argv = shlex.split(command)
        assert "--dry-run" not in argv
        assert "--not-send-message" not in argv
        assert argv[:3] == ["cd", str(Path(__file__).resolve().parents[1]), "&&"]
        assert argv[3:6] == [str(Path(sys.executable).resolve()), "-m", "app.cli"]
        parsed = build_parser().parse_args(argv[6:])
        assert parsed.command == command_name
        assert Path(parsed.db) == store.path.resolve()
        assert Path(parsed.workspace) == tmp_path.resolve()


def test_seeded_python_entrypoint_is_executable_from_business_workspace(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "commands.sqlite3")
    for command, expected_usage in (
        (_cli_command(store, tmp_path, "produce-once"), "usage: ceo-agent"),
        (_wechat_cli_command(store), "usage:"),
    ):
        prefix, separator, _business_args = command.partition(" produce-once ")
        assert separator
        probe = subprocess.run(
            f"{prefix} --help",
            cwd=tmp_path,
            env={"PATH": "/usr/bin:/bin"},
            shell=True,
            text=True,
            capture_output=True,
            check=False,
        )

        assert probe.returncode == 0, probe.stderr
        assert expected_usage in probe.stdout


def test_proactive_cron_triggers_create_snapshotted_business_inputs(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "dispatch.sqlite3")
    options = _options(
        tmp_path,
        store,
        healthy_routes={"codex_oauth"},
        operation_skills=(
            "dingtalk-chat",
            "dingtalk-minutes",
            "dingtalk-calendar",
            "dingtalk-oa-approval",
            "ceo-weekly-report",
            "dingtang-okr-review",
        ),
    )
    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    # Seeds start paused (Derek, 2026-09-23); switch them on to exercise dispatch.
    tasks = tuple(
        store.set_scheduled_task_enabled(
            task.id, enabled=True, expected_version=task.version, now=NOW
        )
        for task in tasks
    )
    assert all(task.enabled for task in tasks)
    scheduler = AgentCronScheduler(
        store=store,
        option_service=options,
        terminal_resolver=ExecutionTerminalResolverRegistry({}),
    )
    scheduler.start(NOW)
    due_at = NOW + timedelta(days=8)

    assert scheduler.tick(due_at) == len(tasks)
    adapter = ScheduledTaskQueueAdapter(store, owner_alive=lambda _pid: False)
    produced: list[str] = []
    consumer = ScheduledTaskTriggerConsumer(
        store=store,
        option_service=options,
        now=lambda: due_at,
        commands=ServiceCommandRegistry(
            {
                "email-message-check-once": (
                    lambda: (
                        unknown_service_result(
                            produced.append("email-message-check-once") or "discovered=0"
                        )
                    )
                ),
                "produce-once": lambda: unknown_service_result(
                    produced.append("produce-once") or "queued=0"
                ),
                "calendar-invites-once": (
                    lambda: unknown_service_result(
                        produced.append("calendar-invites-once") or "queued=0"
                    )
                ),
                "recover-recent-messages": (
                    lambda: unknown_service_result(
                        produced.append("recover-recent-messages") or "queued=0"
                    )
                ),
                # Still in the command catalog until the WeChat code is
                # removed; no seeded task runs it any more.
                "wechat-produce-once": (
                    lambda: unknown_service_result(
                        produced.append("wechat-produce-once") or "queued=0"
                    )
                ),
                "scan-meetings-once": (
                    lambda: unknown_service_result(
                        produced.append("scan-meetings-once") or "queued=0"
                    )
                ),
                "scan-oa-approvals": (
                    lambda: unknown_service_result(
                        produced.append("scan-oa-approvals") or "queued=0"
                    )
                ),
                "scan-meeting-todos-once": (
                    lambda: unknown_service_result(
                        produced.append("scan-meeting-todos-once") or "queued=0"
                    )
                ),
                "request-minutes-access": (
                    lambda: unknown_service_result(
                        produced.append("request-minutes-access") or "requested=0"
                    )
                ),
                "sync-minutes-once": (
                    lambda: unknown_service_result(
                        produced.append("sync-minutes-once") or "queued=0"
                    )
                ),
            }
        ),
    )
    for _task in tasks:
        envelope = adapter.claim(
            due_at,
            owner="seed-dispatch",
            owner_pid=42,
            lease=timedelta(minutes=5),
        )
        assert envelope is not None
        guard = ClaimGuard(adapter=adapter, envelope=envelope, owner="seed-dispatch")
        consumer(envelope, guard)
    assert sorted(produced) == [
        "calendar-invites-once",
        "email-message-check-once",
        "produce-once",
        "recover-recent-messages",
        "request-minutes-access",
        "scan-meeting-todos-once",
        "scan-meetings-once",
        "scan-oa-approvals",
        "sync-minutes-once",
    ]
    for task in tasks:
        runs = store.list_scheduled_task_runs(task.id)
        assert len(runs) == 1
        run = runs[0]
        dispatched = store.get_scheduled_task_run(run.id)
        assert dispatched is not None
        assert dispatched.dispatch_status == "dispatched"
        if task.command:
            assert dispatched.execution_kind == SERVICE_COMMAND_EXECUTION_KIND
            assert dispatched.execution_id == task.command
            continue
        reply = store.get_reply_task(int(dispatched.execution_id))
        assert reply is not None
        assert reply.channel == "scheduled"
        assert reply.trigger_text == task.prompt
        assert task.name in reply.trigger_message_json
    # Reports use standard scheduled Agent inputs; discovery stays in process.
    reports = {
        _task_by_key(tasks, "ceo-weekly-report-saturday-v1").prompt,
        _task_by_key(tasks, "ceo-daily-report-daily-v1").prompt,
        _task_by_key(tasks, "weekly-okr-report-sunday-v1").prompt,
        _task_by_key(tasks, "ceo-minutes-memory-daily-v1").prompt,
    }
    scheduled = store.list_reply_tasks(channel="scheduled")
    assert sorted(task.trigger_text for task in scheduled) == sorted(reports)


def test_seed_is_idempotent_and_preserves_user_edits(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "idempotent.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    original = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "ceo-minutes-sync-daily-v1",
    )
    edited = store.update_scheduled_task(
        original.id,
        expected_version=original.version,
        name="我修改后的听记同步",
        cron_expression="0 30 21 * * *",
        now=NOW + timedelta(minutes=1),
    )

    repeated = seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path / "different",
        now=NOW + timedelta(minutes=2),
    )

    assert _task_by_key(repeated, "ceo-minutes-sync-daily-v1") == edited
    assert (
        _task_by_key(store.list_scheduled_tasks(), "ceo-minutes-sync-daily-v1")
        == edited
    )


def test_seed_migrates_legacy_daily_report_delivery_prompt(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "daily-report-prompt.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    seeded = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    daily = _task_by_key(seeded, "ceo-daily-report-daily-v1")
    # Use the production-era prompt verbatim, then seed again as an upgrade.
    legacy = (
        "按 $ceo-daily-report 生成 CEO 每日总结。"
        "先运行 `/Users/derek/miniforge3/bin/python -m app.cli daily-report-facts "
        "--scheduled-run <本次触发的 scheduled_task_run_id>` 取得报告窗口和服务记录的事实，"
        "再用 $dingtalk-chat 扫描窗口内全部群消息，按需用 $dingtalk-minutes 补读会议摘要；"
        "写成报告后用 $dingtalk-wiki 与 $dingtalk-doc 发布到钉钉文档并读回核对，"
        "最后由机器人单聊把要点和文档链接发给 Derek。"
        "某个来源读不到时写进覆盖说明，照常发布，不要向 Derek 追问材料。"
    )
    legacy = store.update_scheduled_task(
        daily.id, expected_version=daily.version, prompt=legacy, now=NOW
    )
    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "ceo-daily-report-daily-v1",
    )
    assert migrated.version == legacy.version + 1
    assert "read_service_activity" in migrated.prompt
    assert "机器人单聊" not in migrated.prompt


def test_seed_migrates_only_exact_previous_daily_report_skill_sequence(
    tmp_path: Path,
) -> None:
    from app.agent_cron.seeds import (
        _daily_report_prompt_before_conditional_minutes,
        daily_report_prompt,
    )

    store = AutoReplyStore(tmp_path / "daily-report-minutes-sequence.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    seeded = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    daily = _task_by_key(seeded, "ceo-daily-report-daily-v1")
    previous = store.update_scheduled_task(
        daily.id,
        expected_version=daily.version,
        prompt=_daily_report_prompt_before_conditional_minutes(),
        now=NOW,
    )

    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "ceo-daily-report-daily-v1",
    )

    assert migrated.version == previous.version + 1
    assert migrated.prompt == daily_report_prompt()
    assert migrated.prompt.index("read_service_activity") < migrated.prompt.index(
        "dingtalk-minutes"
    )
    assert "仅在会议管理细节仍缺失" in migrated.prompt

    custom = store.update_scheduled_task(
        migrated.id,
        expected_version=migrated.version,
        prompt=migrated.prompt + " operator-customized",
        now=NOW,
    )
    reseeded = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "ceo-daily-report-daily-v1",
    )
    assert reseeded == custom


def test_seeds_no_longer_depend_on_runtime_health(tmp_path: Path) -> None:
    """An unhealthy fleet does not alter the configured seed state."""
    store = AutoReplyStore(tmp_path / "disabled.sqlite3")
    options = _options(tmp_path, store, healthy_routes=set())

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )

    assert len(tasks) == 13
    agent_tasks = {
        "ceo-weekly-report-saturday-v1",
        "ceo-daily-report-daily-v1",
        "weekly-okr-report-sunday-v1",
        "ceo-minutes-memory-daily-v1",
    }
    for task in tasks:
        assert task.enabled is False
        if task.migration_key in agent_tasks:
            continue
        assert task.command, task.migration_key
        if task.command in {
            "sync-minutes-once",
            "request-minutes-access",
        }:
            assert task.prompt == "" and task.skill_refs == ()
        else:
            assert task.prompt and task.skill_refs
        assert task.runtime_id == ""
        assert store.list_scheduled_task_runs(task.id) == ()


@pytest.mark.parametrize(
    ("migration_key", "command", "name"),
    [
        ("follow-up-delivery-v1", "process-follow-ups", "投递到期的跟进事项"),
        ("chrome-cookie-copy-daily-v1", "sync-chrome-cookies", "同步 Chrome 登录态"),
    ],
)
def test_seed_retires_builtin_tasks_without_removing_history(
    tmp_path: Path, migration_key: str, command: str, name: str
) -> None:
    store = AutoReplyStore(tmp_path / "retired-follow-up.sqlite3")
    retired = store.create_scheduled_task(
        migration_key=migration_key,
        name=name,
        command=command,
        cron_expression="0 */5 * * * *",
        timezone_name="Asia/Shanghai",
        enabled=False,
        now=NOW,
    )
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})

    tasks = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    seed_scheduled_tasks(
        store=store,
        options=options,
        working_directory=tmp_path,
        now=NOW + timedelta(minutes=1),
    )

    assert migration_key not in {task.migration_key for task in tasks}
    assert all(
        task.command != command for task in store.list_scheduled_tasks()
    )
    deleted = store.get_scheduled_task(retired.id, include_deleted=True)
    assert deleted is not None
    assert deleted.deleted_at is not None
    assert deleted.enabled is False


def test_the_default_oa_prompt_names_no_document_and_no_personal_rule() -> None:
    """Derek, 2026-09-23: rules live only in Skills, and this repository is public.

    The default named a background principles document the agent must not read,
    and carried Derek's own approval rules. Those belong in his scheduled task,
    not in every install's default.
    """
    from app.agent_cron.seeds import OA_CONSUMER_PROMPT

    assert ".md" not in OA_CONSUMER_PROMPT
    assert "Derek" not in OA_CONSUMER_PROMPT
    assert "rule_coverage" not in OA_CONSUMER_PROMPT
    assert "needs_human" not in OA_CONSUMER_PROMPT


def test_oa_seed_migrates_only_the_known_stale_prompt_and_preserves_custom_edits(
    tmp_path: Path,
) -> None:
    from app.agent_cron.seeds import (
        LEGACY_OA_CONSUMER_PROMPT_20261017,
        OA_CONSUMER_PROMPT,
    )

    store = AutoReplyStore(tmp_path / "oa-prompt-migration.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    seeded = seed_scheduled_tasks(
        store=store, options=options, working_directory=tmp_path, now=NOW
    )
    oa = _task_by_key(seeded, "dingtalk-oa-check-v1")
    legacy = store.update_scheduled_task(
        oa.id,
        expected_version=oa.version,
        prompt=LEGACY_OA_CONSUMER_PROMPT_20261017,
        now=NOW + timedelta(minutes=1),
    )

    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "dingtalk-oa-check-v1",
    )
    assert migrated.prompt == OA_CONSUMER_PROMPT
    assert migrated.version == legacy.version + 1

    custom = store.update_scheduled_task(
        migrated.id,
        expected_version=migrated.version,
        prompt="A newer administrator-authored OA instruction. "
        + " ".join(f"${ref.skill_name}" for ref in migrated.skill_refs),
        now=NOW + timedelta(minutes=2),
    )
    preserved = _task_by_key(
        seed_scheduled_tasks(
            store=store, options=options, working_directory=tmp_path, now=NOW
        ),
        "dingtalk-oa-check-v1",
    )
    assert preserved == custom


@pytest.mark.parametrize(
    "migration_key,skill",
    [
        ("ceo-weekly-report-saturday-v1", "ceo-weekly-report"),
        ("ceo-daily-report-daily-v1", "ceo-daily-report"),
    ],
)
def test_report_seeds_use_generic_context_readers(tmp_path, migration_key, skill):
    store = AutoReplyStore(tmp_path / "generic-report.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    task = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW,
        ),
        migration_key,
    )
    assert f"${skill}" in task.prompt
    assert "read_scheduled_context" in task.prompt
    assert "read_service_activity" in task.prompt
    assert "-m app.cli" not in task.prompt


@pytest.mark.parametrize(
    "custom_prompt",
    ["", "我的 OKR 周报补充要求，使用 $dingtalk-chat"],
    ids=["default", "custom"],
)
def test_okr_seed_migrates_default_command_without_rewriting_custom_configuration(
    tmp_path,
    custom_prompt,
):
    store = AutoReplyStore(tmp_path / "okr-migration.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    original = store.create_scheduled_task(
        migration_key="weekly-okr-report-sunday-v1",
        name="我的 OKR 周报",
        description="自定义用途说明",
        command="weekly-okr-report",
        prompt=custom_prompt,
        skill_refs=(
            ScheduledTaskSkillRef(
                skill_source="operation",
                skill_name="dingtalk-chat",
                position=0,
            ),
        )
        if custom_prompt
        else (),
        cron_expression="0 30 17 * * 1",
        timezone_name="America/Los_Angeles",
        enabled=True,
        now=NOW,
    )
    run = store.create_scheduled_task_run(
        original.id,
        trigger_kind="manual",
        scheduled_for=NOW,
        now=NOW,
    )
    seeded = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW,
        ),
        "weekly-okr-report-sunday-v1",
    )
    assert seeded.id == original.id
    assert seeded.name == original.name
    assert seeded.description == original.description
    assert seeded.cron_expression == original.cron_expression
    assert seeded.timezone_name == original.timezone_name
    assert seeded.enabled is True
    assert store.get_scheduled_task_run(run.id) == run
    assert seeded.command == ""
    assert seeded.runtime_id == "codex_oauth"
    if custom_prompt:
        assert seeded.prompt == original.prompt
        assert seeded.skill_refs == original.skill_refs
    else:
        assert "$ceo-weekly-okr-report" in seeded.prompt
        assert [ref.skill_name for ref in seeded.skill_refs] == [
            "ceo-weekly-okr-report",
            "dingtang-okr-review",
            "dingtalk-chat",
            "dingtalk-wiki",
            "dingtalk-doc",
        ]
    repeated = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW,
        ),
        "weekly-okr-report-sunday-v1",
    )
    assert repeated == seeded


@pytest.mark.parametrize(
    "migration_key,old_prompt",
    [
        ("ceo-weekly-report-saturday-v1", "_legacy_weekly_report_prompt_20261019"),
        ("ceo-daily-report-daily-v1", "_legacy_daily_report_prompt_20261019"),
    ],
)
def test_report_seed_migrates_exact_default_prompt_and_copy_preserving_run(
    tmp_path,
    migration_key,
    old_prompt,
):
    from app.agent_cron import seeds

    store = AutoReplyStore(tmp_path / "report-prompt-migration.sqlite3")
    options = _options(tmp_path, store, healthy_routes={"codex_oauth"})
    copy = seeds.SCHEDULED_TASK_DEFAULT_COPY[migration_key]
    default = next(
        item
        for item in seeds.SCHEDULED_TASK_DEFAULTS
        if item.migration_key == migration_key
    )
    original = store.create_scheduled_task(
        migration_key=migration_key,
        name=copy.old_name,
        description=copy.old_description,
        prompt=getattr(seeds, old_prompt)(),
        skill_refs=seeds._consumer_skill_refs(
            options,
            managed=default.managed,
            operation=default.operation,
        ),
        runtime_id="codex_oauth",
        cron_expression="0 30 17 * * 1",
        timezone_name="America/Los_Angeles",
        enabled=True,
        now=NOW,
    )
    run = store.create_scheduled_task_run(
        original.id,
        trigger_kind="manual",
        scheduled_for=NOW,
        now=NOW,
    )
    migrated = _task_by_key(
        seed_scheduled_tasks(
            store=store,
            options=options,
            working_directory=tmp_path,
            now=NOW,
        ),
        migration_key,
    )
    assert migrated.id == original.id
    assert migrated.description == copy.description
    assert "read_scheduled_context" in migrated.prompt
    assert migrated.enabled is True
    assert migrated.cron_expression == original.cron_expression
    assert migrated.timezone_name == original.timezone_name
    assert migrated.skill_refs == original.skill_refs
    assert store.get_scheduled_task_run(run.id) == run
    edited = store.update_scheduled_task(
        migrated.id,
        expected_version=migrated.version,
        prompt="我的报告要求",
        description="我的报告说明",
        now=NOW,
    )
    assert (
        _task_by_key(
            seed_scheduled_tasks(
                store=store,
                options=options,
                working_directory=tmp_path,
                now=NOW,
            ),
            migration_key,
        )
        == edited
    )


def test_scheduled_terminal_run_uses_current_finalizer_signature(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import create_autospec
    from app.agent_cron import consumer as module
    import app.task_artifacts

    task = SimpleNamespace(id=1, execution_generation='generation', channel='scheduled',
        status='processing', trigger_message_json='{}', conversation_id='c',
        conversation_title='title', trigger_message_id='m', trigger_sender='s', trigger_text='input',
        manual_rerun_attempt_id=0)
    run = SimpleNamespace(id=7, tool_events=[], codex_session_id='', transcript_start_line=0,
                          transcript_end_line=0, snapshot=SimpleNamespace(name="Check"))
    result = SimpleNamespace(status='no_action', error=SimpleNamespace(code=''), final_run_id=7,
                             summary='done', consumer_result=None)
    store = SimpleNamespace(get_reply_task=lambda _: task,
        get_reply_task_for_execution=lambda *_: task,
        get_scheduled_task_run_for_reply_execution=lambda _: SimpleNamespace(dispatch_status='dispatched', snapshot=run.snapshot),
        get_agent_run=lambda _: run)
    store.finalize_orchestrated_reply_task = create_autospec(
        AutoReplyStore.finalize_orchestrated_reply_task.__get__(store, AutoReplyStore))
    from dataclasses import dataclass

    @dataclass(frozen=True)
    class Context:
        trigger_text: str = ""
        manual_rerun: object = None

    @dataclass(frozen=True)
    class Built:
        context: Context

    built = Built(context=Context())
    monkeypatch.setattr(module.ScheduledAgentContext, 'from_execution_json', lambda *args, **kwargs: built)
    monkeypatch.setattr(module, 'validate_scheduled_execution_availability', lambda *_: None)
    monkeypatch.setattr(app.task_artifacts, 'cleanup_terminal_task_artifacts', lambda *_: None)
    guard = SimpleNamespace(assert_current=lambda _: None)
    orchestrator = SimpleNamespace(process=lambda *args, **kwargs: result)
    consumer = module.ScheduledAgentConsumer(store=store, option_service=None,
        orchestrator_factory=lambda _: orchestrator, now=lambda: NOW)
    consumer(SimpleNamespace(source_id='1'), guard)
    assert store.finalize_orchestrated_reply_task.call_args.kwargs['audit_summary'] == 'done'
    assert store.finalize_orchestrated_reply_task.call_args.kwargs['channel'] == 'scheduled'


def test_queued_minutes_batch_keeps_manifest_after_prompt_upgrade():
    from app.agent_cron.seeds import (
        MINUTES_BATCH_PROMPTS, MINUTES_MEMORY_CONSUMER_PROMPT, RETIRED_MINUTES_PROMPTS,
    )
    assert MINUTES_MEMORY_CONSUMER_PROMPT in MINUTES_BATCH_PROMPTS
    assert all((prompt in MINUTES_BATCH_PROMPTS) == ("minutes-batch.json" in prompt)
               for prompt in RETIRED_MINUTES_PROMPTS)
