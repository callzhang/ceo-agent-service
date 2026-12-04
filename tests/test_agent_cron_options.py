from __future__ import annotations

from datetime import UTC, datetime, timedelta
import hashlib
from pathlib import Path

import pytest

from app.agent_cron.options import (
    ScheduledTaskOptionService,
    ScheduledTaskOptionUnavailableError,
)
from app.agent_runtime_contracts import (
    PROBE_VERIFIED_RUNTIME_CAPABILITIES,
    RuntimeCapabilitySnapshot,
    RuntimeFailure,
    RuntimeFailureClass,
)
from app.managed_skills import RuntimeSkillSnapshot
from app.skill_files import SkillFileService
from app.store import AutoReplyStore
from tests.runtime_route_env import claude_api_env


NOW = datetime(2026, 9, 8, 12, 0, tzinfo=UTC)
MANAGED_V1 = """---
name: ceo-test
description: First revision
metadata:
  managed_by: ceo-agent-service
---

# First
"""
MANAGED_V2 = MANAGED_V1.replace("First revision", "Second revision").replace(
    "# First", "# Second"
)


def _snapshot(
    route_name: str,
    *,
    healthy: bool,
    failure: RuntimeFailure | None = None,
    capabilities: frozenset[str] = PROBE_VERIFIED_RUNTIME_CAPABILITIES,
    checked_at: datetime = NOW,
    expires_at: datetime | None = None,
) -> RuntimeCapabilitySnapshot:
    return RuntimeCapabilitySnapshot(
        route_name=route_name,
        capabilities=capabilities,
        healthy=healthy,
        checked_at=checked_at.isoformat(),
        expires_at=(expires_at or NOW + timedelta(minutes=5)).isoformat(),
        failure=failure,
    )


def _runtime_environment() -> dict[str, str]:
    return {
        "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,claude_api",
        **claude_api_env("secret"),
        "CEO_CODEX_MODEL": "gpt-5.6-sol",
        "CEO_CLAUDE_MODEL": "sonnet",
    }


def _service(
    tmp_path: Path,
    *,
    snapshots: dict[str, RuntimeCapabilitySnapshot] | None = None,
    operation_root: Path | None = None,
    runtime_skill_snapshot: RuntimeSkillSnapshot | None = None,
    store: AutoReplyStore | None = None,
) -> ScheduledTaskOptionService:
    return ScheduledTaskOptionService(
        store=store or AutoReplyStore(tmp_path / "options.sqlite3"),
        environment=_runtime_environment(),
        runtime_snapshots=snapshots or {},
        operation_skill_files=SkillFileService(
            operation_root or tmp_path / "operation-skills"
        ),
        runtime_skill_snapshot=runtime_skill_snapshot,
        now=lambda: NOW,
    )


def test_runtime_options_include_only_configured_routes_and_keep_unhealthy_reason(
    tmp_path: Path,
) -> None:
    service = _service(
        tmp_path,
        snapshots={
            "codex_oauth": _snapshot("codex_oauth", healthy=True),
            "claude_api": _snapshot(
                "claude_api",
                healthy=False,
                failure=RuntimeFailure(
                    failure_class=RuntimeFailureClass.AUTHENTICATION,
                    code="credential_rejected",
                    detail="provider detail must not become an option reason",
                ),
            ),
            "friday_runtime": _snapshot("friday_runtime", healthy=True),
        },
    )

    options = service.list_runtime_options()

    assert [option.route_name for option in options] == ["codex_oauth", "claude_api"]
    assert options[0].available is True
    assert options[0].unavailable_reason is None
    assert options[0].runtime_kind == "codex_cli"
    assert options[0].model == "gpt-5.6-sol"
    assert options[1].available is False
    assert options[1].unavailable_reason == "snapshot_unhealthy"


def test_saved_route_is_the_first_choice_and_fallback_keeps_the_run_available(
    tmp_path: Path,
) -> None:
    service = _service(
        tmp_path,
        snapshots={
            "codex_oauth": _snapshot("codex_oauth", healthy=True),
            "claude_api": _snapshot("claude_api", healthy=False),
        },
    )

    assert service.resolve_runtime_route("codex_oauth").name == "codex_oauth"
    # The saved route is unhealthy, but the run can fall back to codex_oauth,
    # so the saved route still resolves as the one tried first.
    assert service.resolve_runtime_route("claude_api").name == "claude_api"
    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="friday_runtime: runtime_not_configured",
    ):
        service.resolve_runtime_route("friday_runtime")


def test_run_is_unavailable_only_when_no_route_in_the_fallback_order_can_take_it(
    tmp_path: Path,
) -> None:
    service = _service(
        tmp_path,
        snapshots={
            "codex_oauth": _snapshot("codex_oauth", healthy=False),
            "claude_api": _snapshot("claude_api", healthy=False),
        },
    )

    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="claude_api: snapshot_unhealthy; runtime route codex_oauth: snapshot_unhealthy",
    ):
        service.resolve_runtime_route("claude_api")


@pytest.mark.parametrize(
    ("snapshot", "reason"),
    [
        (
            _snapshot(
                "codex_oauth",
                healthy=True,
                capabilities=frozenset({"structured_output"}),
            ),
            "missing_capabilities:local_schema_validation",
        ),
        (
            _snapshot(
                "codex_oauth",
                healthy=True,
                expires_at=NOW,
            ),
            "snapshot_expired",
        ),
        (
            _snapshot(
                "codex_oauth",
                healthy=True,
                checked_at=NOW + timedelta(seconds=1),
            ),
            "snapshot_invalid",
        ),
    ],
)
def test_runtime_options_require_scheduled_agent_capabilities_and_current_health(
    tmp_path: Path,
    snapshot: RuntimeCapabilitySnapshot,
    reason: str,
) -> None:
    service = _service(tmp_path, snapshots={"codex_oauth": snapshot})

    option = service.list_runtime_options()[0]

    assert option.available is False
    assert option.unavailable_reason == reason


def test_runtime_options_preserve_route_pause_reason(tmp_path: Path) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    store.open_runtime_route_pause("codex_oauth", "capacity_exhausted", "2099-01-01T00:00:00Z")
    service = _service(
        tmp_path,
        store=store,
        snapshots={"codex_oauth": _snapshot("codex_oauth", healthy=True)},
    )

    option = service.list_runtime_options()[0]

    assert option.available is False
    assert option.unavailable_reason == "paused:capacity_exhausted"


def test_managed_options_list_every_immutable_revision_and_exact_load_state(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    enabled_skill = store.create_managed_skill("ceo-test", "CEO Test")
    first = store.create_managed_skill_revision(
        enabled_skill.id, MANAGED_V1, source="settings"
    )
    second = store.create_managed_skill_revision(
        enabled_skill.id, MANAGED_V2, source="settings"
    )
    disabled_skill = store.create_managed_skill("ceo-disabled", "Disabled")
    disabled_revision = store.create_managed_skill_revision(
        disabled_skill.id,
        MANAGED_V1.replace("ceo-test", "ceo-disabled"),
        source="settings",
    )
    config = store.create_runtime_skill_config(
        [
            {
                "skill_id": enabled_skill.id,
                "revision_id": first.id,
                "enabled": True,
                "load_order": 0,
                "purpose": "test",
            },
            {
                "skill_id": disabled_skill.id,
                "revision_id": disabled_revision.id,
                "enabled": False,
                "load_order": 1,
                "purpose": "test",
            },
        ],
        expected_parent_id=None,
    )
    store.record_runtime_skill_load(
        config.id,
        pid=123,
        loaded={enabled_skill.id: first.sha256},
    )
    service = ScheduledTaskOptionService(
        store=store,
        environment=_runtime_environment(),
        runtime_snapshots={},
        operation_skill_files=SkillFileService(tmp_path / "operation-skills"),
        runtime_skill_snapshot=RuntimeSkillSnapshot(
            config_id=config.id,
            revisions=(first,),
        ),
        now=lambda: NOW,
    )

    options = service.list_managed_skill_options()

    assert [option.name for option in options] == ["ceo-test", "ceo-disabled"]
    revisions = options[0].revisions
    assert [(item.revision_id, item.revision_number) for item in revisions] == [
        (first.id, 1),
        (second.id, 2),
    ]
    assert revisions[0].available is True
    assert revisions[0].unavailable_reason is None
    assert revisions[0].sha256 == first.sha256
    assert revisions[0].source == "settings"
    assert revisions[1].available is False
    assert revisions[1].unavailable_reason == "managed_revision_not_loaded"
    assert options[1].revisions[0].available is False
    assert options[1].revisions[0].unavailable_reason == "managed_skill_disabled"
    assert service.resolve_managed_skill_revision(
        skill_id=enabled_skill.id,
        revision_id=second.id,
        skill_name=enabled_skill.name,
    ) == second
    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match=f"managed revision {disabled_revision.id}: managed_skill_disabled",
    ):
        service.resolve_managed_skill_revision(
            skill_id=disabled_skill.id,
            revision_id=disabled_revision.id,
            skill_name=disabled_skill.name,
        )


def test_managed_availability_uses_injected_process_snapshot_not_database_active(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    skill = store.create_managed_skill("ceo-test", "CEO Test")
    first = store.create_managed_skill_revision(skill.id, MANAGED_V1, source="settings")
    second = store.create_managed_skill_revision(skill.id, MANAGED_V2, source="settings")
    first_config = store.create_runtime_skill_config(
        {skill.id: first.id}, expected_parent_id=None
    )
    store.record_runtime_skill_load(
        first_config.id, pid=123, loaded={skill.id: first.sha256}
    )
    process_snapshot = RuntimeSkillSnapshot(first_config.id, (first,))
    second_config = store.create_runtime_skill_config(
        {skill.id: second.id}, expected_parent_id=first_config.id
    )
    store.record_runtime_skill_load(
        second_config.id, pid=456, loaded={skill.id: second.sha256}
    )
    service = _service(
        tmp_path,
        store=store,
        runtime_skill_snapshot=process_snapshot,
    )

    revisions = service.list_managed_skill_options()[0].revisions

    assert revisions[0].available is True
    assert revisions[1].available is False
    assert revisions[1].unavailable_reason == "managed_revision_not_loaded"
    assert service.resolve_managed_skill_revision(
        skill_id=skill.id,
        revision_id=first.id,
        skill_name=skill.name,
    ) == first


def test_managed_revision_is_unavailable_without_current_process_snapshot(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    skill = store.create_managed_skill("ceo-test", "CEO Test")
    revision = store.create_managed_skill_revision(skill.id, MANAGED_V1, source="settings")
    config = store.create_runtime_skill_config({skill.id: revision.id}, expected_parent_id=None)
    store.record_runtime_skill_load(config.id, pid=123, loaded={skill.id: revision.sha256})
    service = _service(tmp_path, store=store, runtime_skill_snapshot=None)

    option = service.list_managed_skill_options()[0].revisions[0]

    assert option.available is False
    assert option.unavailable_reason == "runtime_skill_snapshot_missing"
    assert service.resolve_managed_skill_revision(
        skill_id=skill.id,
        revision_id=revision.id,
        skill_name=skill.name,
    ) == revision


def test_resolves_exact_persisted_revision_for_frozen_scheduled_execution(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    skill = store.create_managed_skill("ceo-test", "CEO Test")
    revision = store.create_managed_skill_revision(
        skill.id, MANAGED_V1, source="settings"
    )
    service = _service(tmp_path, store=store, runtime_skill_snapshot=None)

    resolved = service.resolve_managed_skill_revision(
        skill_id=skill.id,
        revision_id=revision.id,
        skill_name=skill.name,
    )

    assert resolved == revision


def test_frozen_resolution_still_rejects_explicitly_disabled_revision_without_snapshot(
    tmp_path: Path,
) -> None:
    store = AutoReplyStore(tmp_path / "options.sqlite3")
    skill = store.create_managed_skill("ceo-test", "CEO Test")
    revision = store.create_managed_skill_revision(
        skill.id, MANAGED_V1, source="settings"
    )
    store.create_runtime_skill_config(
        [
            {
                "skill_id": skill.id,
                "revision_id": revision.id,
                "enabled": False,
                "load_order": 0,
                "purpose": "test",
            }
        ],
        expected_parent_id=None,
    )
    service = _service(tmp_path, store=store, runtime_skill_snapshot=None)

    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match=f"managed revision {revision.id}: managed_skill_disabled",
    ):
        service.resolve_managed_skill_revision(
            skill_id=skill.id,
            revision_id=revision.id,
            skill_name=skill.name,
        )


def test_managed_revision_resolution_rejects_missing_or_disabled_exact_revision(
    tmp_path: Path,
) -> None:
    service = _service(tmp_path)

    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="managed revision 88: managed_revision_missing",
    ):
        service.resolve_managed_skill_revision(
            skill_id=77,
            revision_id=88,
            skill_name="ceo-missing",
        )


def test_operation_options_report_source_summary_hash_and_invalid_availability(
    tmp_path: Path,
) -> None:
    root = tmp_path / "operation-skills"
    valid = root / "dingtalk-chat" / "SKILL.md"
    valid.parent.mkdir(parents=True)
    content = """---
name: dingtalk-chat
description: >-
  Read and send
  DingTalk messages
metadata:
  category: product
  requires:
    bins:
      - dws
---

# DingTalk Chat
"""
    valid.write_text(content, encoding="utf-8")
    invalid = root / "broken" / "SKILL.md"
    invalid.parent.mkdir(parents=True)
    invalid.write_text("not frontmatter", encoding="utf-8")
    lark = root / "lark-im" / "SKILL.md"
    lark.parent.mkdir(parents=True)
    lark.write_text(
        """---
name: lark-im
description: |
  Read Lark messages.
  Send a reply.
metadata:
  requires:
    apps:
      - lark
---
# Lark IM
""",
        encoding="utf-8",
    )
    service = _service(tmp_path, operation_root=root)

    options = service.list_operation_skill_options()

    assert [option.name for option in options] == ["broken", "dingtalk-chat", "lark-im"]
    assert options[0].available is False
    assert options[0].unavailable_reason == "operation_skill_invalid"
    assert options[1].available is True
    assert options[1].unavailable_reason is None
    assert options[1].content_summary == "Read and send DingTalk messages"
    assert options[1].source == str(valid)
    assert options[1].sha256 == hashlib.sha256(content.encode("utf-8")).hexdigest()
    assert service.resolve_operation_skill("dingtalk-chat").sha256 == options[1].sha256
    assert options[2].content_summary == "Read Lark messages.\nSend a reply."


def test_operation_catalog_excludes_service_managed_skill_files(tmp_path: Path) -> None:
    root = tmp_path / "operation-skills"
    managed = root / "ceo-test" / "SKILL.md"
    managed.parent.mkdir(parents=True)
    managed.write_text(MANAGED_V1, encoding="utf-8")
    operation = root / "dingtalk-minutes" / "SKILL.md"
    operation.parent.mkdir(parents=True)
    operation.write_text(
        """---
name: dingtalk-minutes
description: Read meeting minutes
metadata:
  category: product
---
# Minutes
""",
        encoding="utf-8",
    )
    service = _service(tmp_path, operation_root=root)

    options = service.list_operation_skill_options()

    assert [option.name for option in options] == ["dingtalk-minutes"]
    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="operation_skill_unavailable",
    ):
        service.resolve_operation_skill("ceo-test")


def test_operation_skill_accepts_standard_frontmatter_without_metadata(
    tmp_path: Path,
) -> None:
    root = tmp_path / "operation-skills"
    path = root / "agent-browser-core" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        """---
name: agent-browser-core
description: OpenClaw skill for browser automation.
---
# Agent Browser Skill
""",
        encoding="utf-8",
    )
    service = _service(tmp_path, operation_root=root)

    option = service.list_operation_skill_options()[0]

    assert option.name == "agent-browser-core"
    assert option.available is True
    assert option.content_summary == "OpenClaw skill for browser automation."


@pytest.mark.parametrize(
    ("directory_name", "public_name"),
    (
        ("nuwa", "huashu-nuwa"),
        ("stardust-sre", "production-devops-sre"),
    ),
)
def test_operation_catalog_uses_frontmatter_name_as_public_identity(
    tmp_path: Path,
    directory_name: str,
    public_name: str,
) -> None:
    root = tmp_path / "operation-skills"
    path = root / directory_name / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(
        f"---\nname: {public_name}\ndescription: Aliased operation Skill\n---\n# Skill\n",
        encoding="utf-8",
    )
    service = _service(tmp_path, operation_root=root)

    option = service.list_operation_skill_options()[0]

    assert option.name == public_name
    assert option.source == str(path)
    assert service.resolve_operation_skill(public_name).path == path
    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="operation_skill_unavailable",
    ):
        service.resolve_operation_skill(directory_name)


def test_duplicate_operation_public_name_is_one_stable_unavailable_choice(
    tmp_path: Path,
) -> None:
    root = tmp_path / "operation-skills"
    paths = []
    for directory_name in ("first", "second"):
        path = root / directory_name / "SKILL.md"
        path.parent.mkdir(parents=True)
        path.write_text(
            "---\nname: shared-name\ndescription: Duplicate\n---\n# Skill\n",
            encoding="utf-8",
        )
        paths.append(path)
    service = _service(tmp_path, operation_root=root)

    options = service.list_operation_skill_options()

    assert len(options) == 1
    assert options[0].name == "shared-name"
    assert options[0].available is False
    assert options[0].unavailable_reason == "operation_skill_name_conflict"
    assert options[0].source == ";".join(str(path) for path in paths)
    with pytest.raises(
        ScheduledTaskOptionUnavailableError,
        match="operation_skill_name_conflict",
    ):
        service.resolve_operation_skill("shared-name")


def test_operation_catalog_does_not_follow_symlinks_or_treat_names_as_paths(
    tmp_path: Path,
) -> None:
    root = tmp_path / "operation-skills"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "SKILL.md").write_text(
        "---\nname: escaped\ndescription: Outside\n---\n# Skill\n",
        encoding="utf-8",
    )
    root.mkdir()
    (root / "alias").symlink_to(outside, target_is_directory=True)
    service = _service(tmp_path, operation_root=root)

    assert service.list_operation_skill_options() == ()
    for supplied_name in ("escaped", "alias", "../outside"):
        with pytest.raises(
            ScheduledTaskOptionUnavailableError,
            match="operation_skill_unavailable",
        ):
            service.resolve_operation_skill(supplied_name)


@pytest.mark.parametrize(
    "frontmatter",
    (
        "- name\n- description\n",
        "name: broken\ndescription: Broken\nmetadata: scalar\n",
        "name: true\ndescription: Broken\nmetadata: {}\n",
        "name: broken\ndescription: 42\nmetadata: {}\n",
    ),
)
def test_operation_skill_requires_typed_standard_frontmatter(
    tmp_path: Path, frontmatter: str
) -> None:
    root = tmp_path / "operation-skills"
    path = root / "broken" / "SKILL.md"
    path.parent.mkdir(parents=True)
    path.write_text(f"---\n{frontmatter}---\n# Broken\n", encoding="utf-8")

    option = _service(tmp_path, operation_root=root).list_operation_skill_options()[0]

    assert option.name == "broken"
    assert option.available is False
    assert option.unavailable_reason == "operation_skill_invalid"


def test_service_command_catalog_exposes_only_editable_trigger_metadata(
    tmp_path: Path,
) -> None:
    options = _service(tmp_path).list_service_command_options()

    assert [option.name for option in options] == [
        "email-message-check-once",
        "produce-once",
        "calendar-invites-once",
        "wechat-produce-once",
        "scan-meetings-once",
        "scan-oa-approvals",
        "scan-meeting-todos-once",
        "sync-chrome-cookies",
        "request-minutes-access",
        "sync-minutes-once",
        "recover-recent-messages",
    ]
    assert all(option.description for option in options)
    # request-minutes-access and sync-minutes-once run to completion in this
    # process, so neither hands anything to a downstream Consumer Agent.
    assert [option.consumer_prompt_enabled for option in options] == [
        True,
        True,
        True,
        True,
        True,
        True,
        True,
        False,
        False,
        False,
        True,
    ]
    assert all(not hasattr(option, "downstream") for option in options)


@pytest.mark.parametrize("attempts_exhausted", [False, True])
def test_claimed_scheduled_execution_does_not_skip_during_runtime_probe_outage(
    tmp_path, monkeypatch, attempts_exhausted,
):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from app.agent_cron import consumer as module

    options = _service(
        tmp_path,
        snapshots={
            "codex_oauth": _snapshot(
                "codex_oauth", healthy=True,
                checked_at=NOW - timedelta(minutes=10),
                expires_at=NOW - timedelta(minutes=5),
            ),
            "claude_api": _snapshot("claude_api", healthy=False),
        },
    )
    task = SimpleNamespace(
        id=42, execution_generation="current-generation", channel="scheduled",
        status="processing", trigger_message_json="{}", conversation_id="scheduled:1",
        conversation_title="Weekly report", trigger_message_id="trigger-1",
        trigger_sender="schedule", trigger_text="weekly report",
        attempts=module.MAX_REPLY_TASK_ATTEMPTS if attempts_exhausted else 1,
    )
    store = Mock(spec=AutoReplyStore)
    store.get_reply_task.return_value = task
    store.get_reply_task_for_execution.return_value = task
    store.get_scheduled_task_run_for_reply_execution.return_value = SimpleNamespace(
        dispatch_status="dispatched", event_id="event-1", scheduled_task_id=1,
        snapshot=SimpleNamespace(name="Weekly report"),
    )
    built = SimpleNamespace(
        context=SimpleNamespace(trigger_raw_payload={"skills": []}),
        route=options.runtime_config.routes[0], workspace=tmp_path,
    )
    monkeypatch.setattr(
        module.ScheduledAgentContext, "from_execution_json", lambda *_, **__: built
    )
    monkeypatch.setattr("app.task_artifacts.cleanup_terminal_task_artifacts", Mock())
    orchestrator = Mock()
    notify = Mock()
    consumer = module.ScheduledAgentConsumer(
        store=store, option_service=options, orchestrator_factory=orchestrator,
        now=lambda: NOW, notification_sender=notify,
    )
    guard = Mock(spec=module.ClaimGuard, token=SimpleNamespace(owner="dispatcher", generation=1))

    consumer(SimpleNamespace(source_id=str(task.id)), guard)

    store.skip_scheduled_reply_task.assert_not_called()
    orchestrator.assert_not_called()
    if attempts_exhausted:
        store.defer_reply_task.assert_not_called()
        failure = store.finalize_reply_task_without_run.call_args.kwargs
        assert failure["task_status"] == "failed"
        assert failure["expected_execution_generation"] == task.execution_generation
        assert "snapshot_expired" in failure["audit_summary"]
        notify.assert_called_once()
    else:
        store.finalize_reply_task_without_run.assert_not_called()
        retry = store.defer_reply_task.call_args.kwargs
        assert retry == {
            "expected_execution_generation": task.execution_generation,
            "available_at": "2026-09-08 12:01:00",
            "refund_attempt": False,
        }
        notify.assert_not_called()
