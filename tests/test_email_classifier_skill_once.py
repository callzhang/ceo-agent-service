import json
import tomllib
from types import SimpleNamespace

import pytest

from app.agent_runtime_config import load_runtime_config
from app.claude_runtime_adapter import claude_input_contract
from app.friday_runtime_adapter import friday_turn_text
from app.codex_runtime_adapter import CodexRuntimeAdapter
from app.email_classifier_agent import EmailClassifierRoutedBackend
from tests.runtime_route_env import codex_api_env


@pytest.mark.parametrize("route_name", ["codex_oauth", "codex_api", "qwen_gpu4"])
@pytest.mark.parametrize("session_id", [None, "existing-classifier-session"])
def test_classifier_preserves_managed_skill_and_suppresses_only_native_copy(
    tmp_path, monkeypatch, session_id, route_name
):
    skill_root = tmp_path / "skills"
    unrelated = skill_root / "unrelated" / "SKILL.md"
    unrelated.parent.mkdir(parents=True)
    unrelated.write_text("---\nname: unrelated\ndescription: Unrelated skill\n---\n")
    monkeypatch.setattr(
        "app.business_skills.codex_skill_roots",
        lambda **kwargs: (skill_root, tmp_path / "home-skills", tmp_path / "plugins"),
    )
    manifest = tmp_path / "mcp.json"
    manifest.write_text('{"servers":{}}')
    monkeypatch.setenv("CEO_SERVICE_MCP_CONFIG_PATH", str(manifest))
    recorded = {}

    class Execution:
        def execute(self, **kwargs):
            recorded.update(kwargs)
            return SimpleNamespace(
                value=kwargs["parser"](
                    json.dumps(
                        {
                            "category": "work",
                            "important": False,
                            "certainty": "certain",
                            "confidence": 0.9,
                            "reason": "Source-backed project discussion.",
                            "unsubscribe_candidate_index": None,
                        }
                    )
                )
            )

    prompt = "EXACT MANAGED SKILL AND CURRENT FACTS"
    EmailClassifierRoutedBackend(Execution()).classify(
        prompt=prompt,
        task_id="synthetic",
        allowed_category_keys=("work",),
        unsubscribe_candidates=(),
    )
    cfg = load_runtime_config(
        {
            "CEO_AGENT_RUNTIME_ROUTES": "codex_oauth,codex_api,qwen_gpu4",
            **codex_api_env("test-secret"),
            **codex_api_env(
                "test-gateway-key",
                name="qwen_gpu4",
                model="qwen3.8-27b",
                base_url="http://example.invalid/v1",
            ),
        }
    )
    factory = recorded["command_factory"]
    command, _ = factory.build(
        adapter=CodexRuntimeAdapter(tmp_path, cfg),
        route=next(route for route in cfg.routes if route.name == route_name),
        prompt=prompt,
        session_id=session_id,
    )
    overrides = [value for value in command if value.startswith("skills.config=")]
    assert len(overrides) == 1
    entries = tomllib.loads(overrides[0])["skills"]["config"]
    assert entries == [
        {"path": str(unrelated), "enabled": False},
        {"name": "ceo-email-classifier", "enabled": False},
    ]
    assert recorded["prompt"] == prompt
    assert recorded["conversation_id"] is None
    assert "approval_policy=never" not in command
    assert claude_input_contract(prompt=prompt, developer_instructions=factory.developer_instructions).count(prompt) == 1
    assert friday_turn_text(prompt=prompt, developer_instructions=factory.developer_instructions, output_schema_path=factory.output_schema_path).count(prompt) == 1
