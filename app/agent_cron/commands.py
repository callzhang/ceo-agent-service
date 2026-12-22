"""Deterministic service commands that a scheduled task runs without an Agent.

A service command is an in-process operation of this service (the same
operation the matching ``app.cli`` subcommand performs).  The catalog below is
the only source of command names that a scheduled task may reference; the
running dispatcher binds every catalogued name to its implementation exactly
once at startup.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass
import re
from typing import Literal


SERVICE_COMMAND_EXECUTION_KIND = "service_command"
SERVICE_COMMAND_CONSUMER_CONTEXT_KEY = "scheduled_consumer"
_SKILL_REFERENCE_PATTERN = re.compile(r"\$([A-Za-z0-9][A-Za-z0-9_-]*)")

ServiceCommandChannel = Literal[
    "dingtalk",
    "email",
    "wechat",
    "meeting",
    "work_summary",
]


@dataclass(frozen=True)
class ServiceCommandOption:
    name: str
    display_name: str
    description: str
    channel: ServiceCommandChannel
    """The reply-task channel the command produces; it decides which consumer runs."""
    consumer_prompt_enabled: bool
    """Whether outputs of this trigger are interpreted by a downstream Agent."""


@dataclass(frozen=True)
class ServiceCommandSkillMaterial:
    """Exact Skill protocol block frozen when one scheduled command runs."""

    name: str
    content: str


@dataclass(frozen=True)
class ServiceCommandResult:
    """Persisted summary plus transient counts from the producer itself."""

    summary: str
    producer_counts: tuple[tuple[str, int], ...] | None = None
    complete: bool = False
    # Counts can be unknown for a successful command. Only the producer
    # knows whether it actually ran, regardless of the wording of summary.
    skipped: bool = False

    @classmethod
    def scan(cls, name: str, queued: int | None, **additional: int) -> ServiceCommandResult:
        counts = {"queued": queued, **additional} if queued is not None else additional
        summary = " ".join([name, *(f"{key}={value}" for key, value in counts.items())])
        if queued is None:
            return cls(f"{summary} scan_skipped", skipped=True)
        return cls(summary, tuple(counts.items()), True)

    def __post_init__(self) -> None:
        if not isinstance(self.summary, str):
            raise ValueError("service command summary must be text")
        if self.producer_counts is not None:
            if type(self.producer_counts) is not tuple or any(
                type(item) is not tuple or len(item) != 2
                or not isinstance(item[0], str) or not item[0]
                or type(item[1]) is not int or item[1] < 0
                for item in self.producer_counts
            ):
                raise ValueError("service command producer counts are invalid")
            if len({name for name, _count in self.producer_counts}) != len(self.producer_counts):
                raise ValueError("service command producer count names are duplicated")
        if type(self.complete) is not bool:
            raise ValueError("service command completeness must be boolean")

    @property
    def zero_work(self) -> bool:
        return bool(self.complete and self.producer_counts) and all(
            count == 0 for _, count in self.producer_counts
        )


@dataclass(frozen=True)
class ServiceCommandConsumerContext:
    """Immutable prompt and exact Skill material for outputs of one Cron run."""

    scheduled_task_id: int
    scheduled_task_run_id: int
    prompt: str
    skill_names: tuple[str, ...]
    skill_protocol: str
    skill_materials: tuple[ServiceCommandSkillMaterial, ...] = ()
    skill_protocol_source: Literal["generated_discovery", "explicit_custom"] = (
        "explicit_custom"
    )

    def role_prompt(self) -> str:
        """Carry this task's short frozen-Skill discovery on every role turn."""
        if self.skill_materials:
            return self.prompt + "\n\n" + self.skill_protocol
        return self.prompt

    def materialized_skill_protocol(self) -> str:
        """Return frozen blocks when present, otherwise the saved inline protocol."""
        if not self.skill_materials:
            return self.skill_protocol
        if tuple(material.name for material in self.skill_materials) != self.skill_names:
            raise ValueError(
                "scheduled consumer Skill materials do not match selected Skills"
            )
        return "\n\n".join(material.content for material in self.skill_materials)

    def to_payload(self) -> dict[str, object]:
        payload: dict[str, object] = {
            "schema": "scheduled_consumer.v1",
            "scheduled_task_id": self.scheduled_task_id,
            "scheduled_task_run_id": self.scheduled_task_run_id,
            "prompt": self.prompt,
            "skill_names": list(self.skill_names),
            "skill_protocol": self.skill_protocol,
            "skill_protocol_source": self.skill_protocol_source,
        }
        if self.skill_materials:
            payload["skill_materials"] = [
                {"name": material.name, "content": material.content}
                for material in self.skill_materials
            ]
        return payload

    @classmethod
    def from_payload(cls, value: object) -> ServiceCommandConsumerContext | None:
        if value is None:
            return None
        if (
            not isinstance(value, dict)
            or value.get("schema") != "scheduled_consumer.v1"
        ):
            raise ValueError("scheduled consumer context is invalid")
        task_id = value.get("scheduled_task_id")
        run_id = value.get("scheduled_task_run_id")
        prompt = value.get("prompt")
        skill_names = value.get("skill_names")
        skill_protocol = value.get("skill_protocol")
        skill_protocol_source = value.get(
            "skill_protocol_source", "explicit_custom"
        )
        skill_materials = value.get("skill_materials", [])
        if (
            not isinstance(task_id, int)
            or task_id <= 0
            or not isinstance(run_id, int)
            or run_id <= 0
            or not isinstance(prompt, str)
            or not prompt.strip()
            or not isinstance(skill_names, list)
            or not skill_names
            or any(
                not isinstance(name, str) or not name.strip() for name in skill_names
            )
            or not isinstance(skill_protocol, str)
            or not skill_protocol.strip()
            or skill_protocol_source not in {
                "generated_discovery", "explicit_custom",
            }
            or not isinstance(skill_materials, list)
            or any(
                not isinstance(material, dict)
                or set(material) != {"name", "content"}
                or not isinstance(material["name"], str)
                or not material["name"].strip()
                or not isinstance(material["content"], str)
                or not material["content"].strip()
                for material in skill_materials
            )
        ):
            raise ValueError("scheduled consumer context is invalid")
        return cls(
            scheduled_task_id=task_id,
            scheduled_task_run_id=run_id,
            prompt=prompt,
            skill_names=tuple(skill_names),
            skill_protocol=skill_protocol,
            skill_protocol_source=skill_protocol_source,
            skill_materials=tuple(
                ServiceCommandSkillMaterial(
                    name=material["name"], content=material["content"]
                )
                for material in skill_materials
            ),
        )


_ACTIVE_CONSUMER_CONTEXT: ContextVar[ServiceCommandConsumerContext | None] = ContextVar(
    "scheduled_service_command_consumer_context", default=None
)


def current_service_command_consumer_context() -> ServiceCommandConsumerContext | None:
    return _ACTIVE_CONSUMER_CONTEXT.get()


def consumer_skill_names_from_prompt(prompt: str) -> tuple[str, ...]:
    """Extract unique ``$skill`` names in their semantic prompt order."""
    return tuple(dict.fromkeys(_SKILL_REFERENCE_PATTERN.findall(prompt)))


SERVICE_COMMAND_OPTIONS: tuple[ServiceCommandOption, ...] = (
    ServiceCommandOption(
        name="email-message-check-once",
        display_name="读取新邮件",
        description="读取已配置未分类入口中的新未读邮件；发现后由 Agent 按邮件分类规则判断业务类别和重要性。",
        channel="email",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="produce-once",
        display_name="读取新钉钉消息",
        description="读取新的单聊和群聊 @ 消息；发现后由 Agent 根据最新上下文决定是否回复、表态、澄清或不处理。",
        channel="dingtalk",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="calendar-invites-once",
        display_name="读取新日历邀请",
        description="读取新的钉钉日历邀请；由 Agent 核验邀请详情和日程冲突，决定接受、暂定、拒绝或向邀请人澄清。",
        channel="dingtalk",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="wechat-produce-once",
        display_name="读取新微信消息",
        description="读取已启用好友和群聊 @ 的新消息；仅按已配置范围和发送模式交由 Agent 判断是否回复。",
        channel="wechat",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="scan-meetings-once",
        display_name="读取已结束会议",
        description="读取已结束且会议资料可用的钉钉会议；由 Agent 整理结论、分歧、行动项和必要的会后澄清。",
        channel="meeting",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="scan-oa-approvals",
        display_name="读取待审批 OA",
        description="读取新的或有新处理记录的待审批 OA；由 Agent 审阅材料与审批流水，作出处理或评论补充要求。",
        channel="dingtalk",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="scan-meeting-todos-once",
        display_name="读取会议行动项",
        description="读取钉钉会议中新增或修改的行动项；由 Agent 核验证据，并在 Tasks 中创建或更新需要持续跟进的任务。",
        channel="work_summary",
        consumer_prompt_enabled=True,
    ),
    ServiceCommandOption(
        name="request-minutes-access",
        display_name="申请没有权限的听记",
        description="读取听记管理后台，对本账号读不到的听记逐条在其页面提交查看权限申请，并以页面读回的申请状态为准。",
        channel="work_summary",
        consumer_prompt_enabled=False,
    ),
    ServiceCommandOption(
        name="sync-minutes-once",
        display_name="同步听记到工作区",
        description="归档尚未归档且可访问的钉钉 AI 听记，把可用摘要和逐字稿保存到工作区；权限受限或内容不可读时保留同步状态。",
        channel="work_summary",
        consumer_prompt_enabled=False,
    ),
    ServiceCommandOption(
        name="recover-recent-messages",
        display_name="补查近期钉钉消息",
        description="扩大读取范围，找回常规检查可能遗漏的单聊、群聊 @ 消息和原地更新的日历邀请；发现后由 Agent 按对应规则处理。",
        channel="dingtalk",
        consumer_prompt_enabled=True,
    ),
)


def service_command_option(name: str) -> ServiceCommandOption:
    for option in SERVICE_COMMAND_OPTIONS:
        if option.name == name:
            return option
    raise ValueError(f"service command {name}: service_command_not_registered")


class ServiceCommandRegistry:
    """Bind every catalogued service command to one in-process implementation."""

    def __init__(self, implementations: Mapping[str, Callable[[], ServiceCommandResult]]) -> None:
        expected = {option.name for option in SERVICE_COMMAND_OPTIONS}
        if set(implementations) != expected:
            raise ValueError(
                "service command implementations must match the catalog exactly"
            )
        self._implementations = dict(implementations)

    def run(
        self,
        name: str,
        *,
        consumer_context: ServiceCommandConsumerContext | None = None,
    ) -> str:
        """Run one catalogued command and return its one-line result summary."""
        return self.run_with_result(
            name, consumer_context=consumer_context,
        ).summary

    def run_with_result(
        self,
        name: str,
        *,
        consumer_context: ServiceCommandConsumerContext | None = None,
    ) -> ServiceCommandResult:
        """Return transient producer facts without changing persisted summaries."""
        token = _ACTIVE_CONSUMER_CONTEXT.set(consumer_context)
        try:
            result = self._implementations[service_command_option(name).name]()
            if not isinstance(result, ServiceCommandResult):
                raise TypeError("service command must return a typed result")
            return result
        finally:
            _ACTIVE_CONSUMER_CONTEXT.reset(token)
