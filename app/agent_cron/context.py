from __future__ import annotations

from dataclasses import dataclass, replace
import json
from pathlib import Path
from typing import Literal, Protocol

from app.agent_context import AgentTaskContext
from app.agent_cron.commands import (
    ServiceCommandConsumerContext,
    ServiceCommandSkillMaterial,
)
from app.agent_cron.models import ScheduledTaskRun
from app.agent_cron.models import ScheduledTask, ScheduledTaskSkillRef
from app.agent_runtime_contracts import RuntimeKind, RuntimeRoute
from app.managed_skills import ManagedSkillRevision
from app.skill_files import SkillDocument


class ScheduledContextOptions(Protocol):
    def resolve_runtime_route(
        self,
        route_name: str,
        *,
        required_capabilities: frozenset[str] = frozenset(),
    ) -> RuntimeRoute: ...

    def resolve_managed_skill_revision(
        self, *, skill_id: int, revision_id: int, skill_name: str
    ) -> ManagedSkillRevision: ...

    def resolve_operation_skill(self, name: str) -> SkillDocument: ...

    def list_managed_skill_options(self): ...


def validate_scheduled_execution_availability(
    options: ScheduledContextOptions, built: ScheduledAgentContext
) -> None:
    """Validate saved identities without rebuilding any saved execution content."""
    required = built.context.trigger_raw_payload.get(
        "required_runtime_capabilities", []
    )
    if not isinstance(required, list) or any(
        not isinstance(item, str) or not item for item in required
    ):
        raise ValueError("scheduled execution runtime requirements are invalid")
    current_route = options.resolve_runtime_route(
        built.route.name,
        required_capabilities=frozenset(required),
    )
    if (
        current_route.runtime_kind != built.route.runtime_kind
        or current_route.credential_mode != built.route.credential_mode
    ):
        raise ValueError("scheduled runtime route identity changed")
    if not built.workspace.is_dir():
        raise ValueError("scheduled task working directory is unavailable")
    skills = built.context.trigger_raw_payload.get("skills")
    if not isinstance(skills, list):
        raise ValueError("scheduled execution skill identities are invalid")
    for fact in skills:
        if not isinstance(fact, dict):
            raise ValueError("scheduled execution skill identity is invalid")
        if fact.get("source") == "managed":
            revision = options.resolve_managed_skill_revision(
                skill_id=int(fact["skill_id"]),
                revision_id=int(fact["revision_id"]),
                skill_name=str(fact["name"]),
            )
            if revision.sha256 != fact.get("sha256"):
                raise ValueError("scheduled managed revision identity changed")
        elif fact.get("source") == "operation":
            # Public operation Skill content is immutable in this execution fact;
            # only its installed name remains an execution availability condition.
            options.resolve_operation_skill(str(fact["name"]))
        else:
            raise ValueError("scheduled execution skill source is invalid")


@dataclass(frozen=True)
class ScheduledAgentContext:
    context: AgentTaskContext
    route: RuntimeRoute
    workspace: Path
    reasoning_effort: str
    skill_protocol: str
    skill_names: tuple[str, ...] = ()
    skill_materials: tuple[ServiceCommandSkillMaterial, ...] = ()
    skill_protocol_source: Literal["generated_discovery", "explicit_custom"] = (
        "explicit_custom"
    )

    def to_execution_json(self) -> str:
        payload = {
            "schema": "scheduled_agent_execution.v1",
            "context": {
                "conversation_id": self.context.conversation_id,
                "conversation_title": self.context.conversation_title,
                "single_chat": self.context.single_chat,
                "trigger_message_id": self.context.trigger_message_id,
                "trigger_sender": self.context.trigger_sender,
                "trigger_text": self.context.trigger_text,
                "trigger_create_time": self.context.trigger_create_time,
                "trigger_raw_payload": self.context.trigger_raw_payload,
            },
            "route": self.route.model_dump(mode="json"),
            "workspace": str(self.workspace),
            "reasoning_effort": self.reasoning_effort,
            "skill_protocol": self.skill_protocol,
            "skill_names": list(self.skill_names),
            "skill_materials": [
                {"name": material.name, "content": material.content}
                for material in self.skill_materials
            ],
            "skill_protocol_source": self.skill_protocol_source,
        }
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))

    @classmethod
    def from_execution_json(
        cls, value: str, *, reply_task_id: int
    ) -> ScheduledAgentContext:
        try:
            payload = json.loads(value)
            if payload.get("schema") != "scheduled_agent_execution.v1":
                raise ValueError("scheduled execution context schema is invalid")
            saved = payload["context"]
            has_structured_skill_state = any(
                field in payload
                for field in (
                    "skill_names",
                    "skill_materials",
                    "skill_protocol_source",
                )
            )
            skill_names = payload.get("skill_names", [])
            skill_materials = payload.get("skill_materials", [])
            skill_protocol_source = payload.get(
                "skill_protocol_source", "explicit_custom"
            )
            if (
                not isinstance(skill_names, list)
                or any(
                    not isinstance(name, str) or not name.strip()
                    for name in skill_names
                )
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
                or skill_protocol_source not in {
                    "generated_discovery", "explicit_custom",
                }
            ):
                raise ValueError("scheduled execution Skill context is invalid")
            materials = tuple(
                ServiceCommandSkillMaterial(
                    name=material["name"], content=material["content"],
                )
                for material in skill_materials
            )
            names = tuple(skill_names)
            if (
                has_structured_skill_state
                and tuple(material.name for material in materials) != names
            ):
                raise ValueError("scheduled execution Skill materials do not match")
            context = AgentTaskContext(
                task_id=reply_task_id,
                channel="scheduled",
                conversation_id=saved["conversation_id"],
                conversation_title=saved["conversation_title"],
                single_chat=bool(saved["single_chat"]),
                trigger_message_id=saved["trigger_message_id"],
                trigger_sender=saved["trigger_sender"],
                trigger_text=saved["trigger_text"],
                trigger_create_time=saved["trigger_create_time"],
                messages=(), materials=(), prior_receipts=(),
                trigger_raw_payload=saved["trigger_raw_payload"],
                skill_protocol_override=payload["skill_protocol"],
                skill_protocol_source=skill_protocol_source,
                skill_names=names,
            )
            return cls(
                context=context,
                route=RuntimeRoute.model_validate(payload["route"]),
                workspace=Path(payload["workspace"]),
                reasoning_effort=payload["reasoning_effort"],
                skill_protocol=payload["skill_protocol"],
                skill_names=names,
                skill_materials=materials,
                skill_protocol_source=skill_protocol_source,
            )
        except (KeyError, TypeError, json.JSONDecodeError) as exc:
            raise ValueError("scheduled execution context is invalid") from exc


class ScheduledAgentContextBuilder:
    """Materialize only the immutable run snapshot's structured references."""

    def __init__(self, options: ScheduledContextOptions) -> None:
        self._options = options

    def refresh_oa_review_context(
        self,
        prior: ServiceCommandConsumerContext,
        scheduled_task: ScheduledTask,
    ) -> ServiceCommandConsumerContext:
        """Bind the current selected OA Skills for a newly discovered review.

        This only creates a new immutable input snapshot. Existing trigger
        payloads and retries continue to use the material they already carry.
        """
        if (
            scheduled_task.id != prior.scheduled_task_id
            or scheduled_task.command != "scan-oa-approvals"
        ):
            raise ValueError("OA review Skill refresh does not match its task")

        managed_options = {
            item.skill_id: item
            for item in self._options.list_managed_skill_options()
        }
        current_refs: list[ScheduledTaskSkillRef] = []
        for ref in scheduled_task.skill_refs:
            if ref.skill_source != "managed":
                current_refs.append(ref)
                continue
            option = managed_options.get(ref.managed_skill_id)
            if option is None or option.name != ref.skill_name:
                raise ValueError(
                    f"selected OA managed Skill is unavailable: {ref.skill_name}"
                )
            revisions = tuple(option.revisions)
            if not revisions:
                raise ValueError(
                    f"selected OA managed Skill has no available revision: {ref.skill_name}"
                )
            latest = max(revisions, key=lambda item: item.revision_number)
            # The OA scanner's process snapshot is immutable for the lifetime
            # of the worker. A newer registered Skill revision is therefore
            # often reported as `managed_revision_not_loaded`, even though
            # this new review input can materialize it directly from the
            # managed Skill store. Do not fall back to an older loaded body.
            unavailable_reason = getattr(latest, "unavailable_reason", None)
            if not latest.available and unavailable_reason != "managed_revision_not_loaded":
                raise ValueError(
                    "selected OA managed Skill latest revision is unavailable: "
                    f"{ref.skill_name} ({unavailable_reason or 'unknown reason'})"
                )
            current_refs.append(
                ScheduledTaskSkillRef(
                    skill_source="managed",
                    skill_name=ref.skill_name,
                    managed_skill_id=ref.managed_skill_id,
                    managed_revision_id=latest.revision_id,
                    position=ref.position,
                    scheduled_task_id=ref.scheduled_task_id,
                )
            )

        protocols, _skill_facts = self._materialize_skills(tuple(current_refs))
        skill_names = tuple(ref.skill_name for ref in current_refs)
        selected = ", ".join(f"`{name}`" for name in skill_names)
        protocol = (
            f"Selected frozen task Skills: {selected}. Before applying or "
            "reviewing an applicable selected Skill, call "
            "`agent_cli.read_task_skill(name)` to read its exact task-bound "
            "content. You must read each applicable selected Skill before "
            "deciding or reviewing the task."
        )
        return ServiceCommandConsumerContext(
            scheduled_task_id=prior.scheduled_task_id,
            scheduled_task_run_id=prior.scheduled_task_run_id,
            prompt=scheduled_task.prompt,
            skill_names=skill_names,
            skill_protocol=protocol,
            skill_materials=tuple(
                ServiceCommandSkillMaterial(name=name, content=content)
                for name, content in zip(skill_names, protocols, strict=True)
            ),
            skill_protocol_source="generated_discovery",
        )

    def refresh_manual_rerun_context(
        self,
        prior: ScheduledAgentContext,
        run: ScheduledTaskRun,
        scheduled_task: ScheduledTask,
    ) -> ScheduledAgentContext:
        """Create a new manual-rerun input with the task's current selected Skills.

        The occurrence snapshot remains authoritative for its prompt, date,
        route, workspace and runtime options. Except for the retired minutes provider, only Skill refs come
        from the current scheduled-task definition; `run` and prior input are
        immutable historical records.
        """
        trigger = prior.context.trigger_raw_payload
        if (
            type(trigger.get("scheduled_task_id")) is not int
            or trigger["scheduled_task_id"] != run.snapshot.task_id
            or run.snapshot.task_id != scheduled_task.id
            or type(trigger.get("scheduled_task_run_id")) is not int
            or trigger["scheduled_task_run_id"] != run.id
            or trigger.get("scheduled_for") != run.scheduled_for.isoformat()
            or prior.context.conversation_id != f"scheduled-task-run:{run.id}"
            or prior.context.trigger_message_id != run.event_id
        ):
            raise ValueError("scheduled manual rerun identity does not match its occurrence")
        if run.execution_kind and (
            run.execution_kind != "reply_task"
            or run.execution_id != str(prior.context.task_id)
        ):
            raise ValueError("scheduled manual rerun is not bound to this Reply task")
        from app.agent_cron.seeds import (
            MINUTES_MEMORY_CONSUMER_PROMPT, MINUTES_MEMORY_MIGRATION_KEY, RETIRED_MINUTES_PROMPTS,
        )

        snapshot = run.snapshot
        if (
            scheduled_task.migration_key == MINUTES_MEMORY_MIGRATION_KEY
            and snapshot.prompt in RETIRED_MINUTES_PROMPTS
            and scheduled_task.prompt == MINUTES_MEMORY_CONSUMER_PROMPT
        ):
            snapshot = replace(
                snapshot, prompt=scheduled_task.prompt,
                required_runtime_capabilities_json=json.dumps(sorted(
                    set(snapshot.required_runtime_capabilities) | set(scheduled_task.required_runtime_capabilities)
                )),
            )
        refreshed_run = replace(
            run,
            snapshot=replace(snapshot, skill_refs=scheduled_task.skill_refs),
        )
        return self.build(refreshed_run, reply_task_id=prior.context.task_id)

    def build_consumer_context(
        self, run: ScheduledTaskRun
    ) -> ServiceCommandConsumerContext | None:
        snapshot = run.snapshot
        if not snapshot.prompt and not snapshot.skill_refs:
            return None
        protocols, _skill_facts = self._materialize_skills(snapshot.skill_refs)
        skill_names = tuple(ref.skill_name for ref in snapshot.skill_refs)
        selected = ", ".join(f"`{name}`" for name in skill_names)
        return ServiceCommandConsumerContext(
            scheduled_task_id=snapshot.task_id,
            scheduled_task_run_id=run.id,
            prompt=snapshot.prompt,
            skill_names=skill_names,
            skill_protocol=(
                f"Selected frozen task Skills: {selected}. Before applying or "
                "reviewing an applicable selected Skill, call "
                "`agent_cli.read_task_skill(name)` to read its exact task-bound "
                "content. You must read each applicable selected Skill before "
                "deciding or reviewing the task."
            ),
            skill_protocol_source="generated_discovery",
            skill_materials=tuple(
                ServiceCommandSkillMaterial(name=name, content=content)
                for name, content in zip(skill_names, protocols, strict=True)
            ),
        )

    def _materialize_skills(self, refs):
        protocols: list[str] = []
        skill_facts: list[dict[str, object]] = []
        for ref in refs:
            if ref.skill_source == "managed":
                assert ref.managed_skill_id is not None
                assert ref.managed_revision_id is not None
                revision = self._options.resolve_managed_skill_revision(
                    skill_id=ref.managed_skill_id,
                    revision_id=ref.managed_revision_id,
                    skill_name=ref.skill_name,
                )
                protocols.append(
                    f"## Managed Skill: {ref.skill_name}\n"
                    f"revision_id: {revision.id}\nsha256: {revision.sha256}\n\n"
                    f"{revision.content}"
                )
                skill_facts.append(
                    {
                        "source": "managed",
                        "name": ref.skill_name,
                        "skill_id": revision.skill_id,
                        "revision_id": revision.id,
                        "sha256": revision.sha256,
                    }
                )
            else:
                document = self._options.resolve_operation_skill(ref.skill_name)
                source = str(document.path.resolve())
                protocols.append(
                    f"## Operation Skill: {ref.skill_name}\n"
                    f"source: {source}\nsha256: {document.sha256}\n\n"
                    f"{document.content}"
                )
                skill_facts.append(
                    {
                        "source": "operation",
                        "name": ref.skill_name,
                        "path": source,
                        "sha256": document.sha256,
                    }
                )
        return protocols, skill_facts

    def build(
        self, run: ScheduledTaskRun, *, reply_task_id: int
    ) -> ScheduledAgentContext:
        snapshot = run.snapshot
        route = self._options.resolve_runtime_route(
            snapshot.runtime_id,
            required_capabilities=frozenset(
                snapshot.required_runtime_capabilities
            ),
        )
        runtime_options = snapshot.runtime_options
        model = runtime_options.get("model")
        if model is not None:
            if not isinstance(model, str) or not model.strip():
                raise ValueError("scheduled task runtime model must be nonempty")
            route = route.model_copy(update={"model": model.strip()})
        effort = runtime_options.get(
            "reasoning_effort", runtime_options.get("thinking", "")
        )
        if not isinstance(effort, str):
            raise ValueError("scheduled task reasoning effort must be text")
        if effort.strip() and route.runtime_kind is not RuntimeKind.CODEX_CLI:
            raise ValueError(
                f"scheduled task runtime {route.runtime_kind.value} "
                "does not support reasoning effort"
            )
        unknown = set(runtime_options) - {"model", "reasoning_effort", "thinking"}
        if unknown:
            raise ValueError(
                "scheduled task runtime options are unsupported: "
                + ", ".join(sorted(unknown))
            )
        workspace = Path(snapshot.working_directory).expanduser().resolve()
        if not workspace.is_dir():
            raise ValueError("scheduled task working directory is unavailable")

        protocols, skill_facts = self._materialize_skills(snapshot.skill_refs)
        skill_names = tuple(ref.skill_name for ref in snapshot.skill_refs)
        skill_materials = tuple(
            ServiceCommandSkillMaterial(name=name, content=content)
            for name, content in zip(skill_names, protocols, strict=True)
        )
        from app.business_skills import render_task_skill_discovery

        skill_protocol = render_task_skill_discovery(
            skill_names,
            catalog=(),
            frozen_names=skill_names,
        )

        context = AgentTaskContext(
            task_id=reply_task_id,
            channel="scheduled",
            conversation_id=f"scheduled-task-run:{run.id}",
            conversation_title=snapshot.name,
            single_chat=False,
            trigger_message_id=run.event_id,
            trigger_sender="Agent Cron",
            trigger_text=snapshot.prompt,
            trigger_create_time=run.scheduled_for.isoformat(),
            messages=(),
            materials=(),
            prior_receipts=(),
            trigger_raw_payload={
                "schema": "scheduled_agent_trigger.v1",
                "scheduled_task_id": snapshot.task_id,
                "scheduled_task_version": snapshot.task_version,
                "scheduled_task_run_id": run.id,
                "trigger_kind": run.trigger_kind,
                "scheduled_for": run.scheduled_for.isoformat(),
                "required_runtime_capabilities": list(
                    snapshot.required_runtime_capabilities
                ),
                "skills": skill_facts,
            },
            skill_protocol_override=skill_protocol,
            skill_protocol_source="generated_discovery",
            skill_names=skill_names,
        )
        return ScheduledAgentContext(
            context=context,
            route=route,
            workspace=workspace,
            reasoning_effort=effort.strip(),
            skill_protocol=skill_protocol,
            skill_names=skill_names,
            skill_materials=skill_materials,
            skill_protocol_source="generated_discovery",
        )
