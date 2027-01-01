"""Adapt valid scripted Consumer results to Codex native output format."""

from __future__ import annotations

import json
import tomllib

from jsonschema import Draft202012Validator

from app.agent_wire_contracts import consumer_wire_model
from app.codex_runner import output_schema_instructions
from app.native_agent_output import (
    CONSUMER_DECISION_FIELDS,
    _JSON_VALUE_SCHEMA,
    _consumer_action_branches,
    _matches,
    _resolve,
    native_output_schema,
    native_output_schema_path,
)


def _encode(value, node: dict, definitions: dict):
    node = _resolve(node, definitions)
    if not node:
        node = _JSON_VALUE_SCHEMA
    if "anyOf" in node:
        branch = next((part for part in node["anyOf"]
                       if _matches(value, part, definitions)), None)
        if branch is None:
            return value
        return _encode(value, branch, definitions)
    if node.get("type") == "object" and isinstance(value, dict):
        additional = node.get("additionalProperties")
        if isinstance(additional, dict):
            return {"entries": [
                {"key": key, "value": _encode(item, additional, definitions)}
                for key, item in value.items()
            ]}
        properties = node.get("properties", {})
        return {key: _encode(item, properties[key], definitions)
                if key in properties else item for key, item in value.items()}
    if node.get("type") == "array" and isinstance(value, list):
        return [_encode(item, node["items"], definitions) for item in value]
    return value


def native_consumer_stream_for_command(stdout: str, command: list[str]) -> str:
    """Convert valid legacy fixtures; leave malformed fixtures untouched."""
    if "--output-schema" in command:
        path = command[command.index("--output-schema") + 1]
        purpose = next((name for name in ("general", "oa")
                        if path == str(native_output_schema_path("consumer", purpose=name))), None)
    else:
        # OpenAI-compatible routes receive the schema in their instructions.
        instructions = "".join(
            tomllib.loads(part)["developer_instructions"]
            for part in command if part.startswith("developer_instructions=")
        )
        purpose = next((name for name in ("oa", "general")
                        if output_schema_instructions(
                            native_output_schema_path("consumer", purpose=name)) in instructions), None)
    if purpose is None:
        return stdout
    model = consumer_wire_model(purpose)
    native_schema = native_output_schema("consumer", purpose=purpose)
    validator = Draft202012Validator(native_schema)
    schema = model.model_json_schema()
    encoded_lines = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
            item = event.get("item") if isinstance(event, dict) else None
            if (event.get("type") == "item.completed" and isinstance(item, dict)
                    and item.get("type") == "agent_message"):
                value = json.loads(item["text"])
                if isinstance(value, dict) and not validator.is_valid(value):
                    value = model.model_validate(value).model_dump(mode="json")
                    root = _resolve(schema, schema["$defs"])
                    branch = next(part for part in _consumer_action_branches(root)
                                  if part["properties"]["action"]["const"] == value["action"])
                    encoded = {key: _encode(val, root["properties"][key], schema["$defs"])
                               for key, val in value.items()
                               if key in native_schema["properties"]}
                    decision_fields = next(
                        part["properties"] for part in native_schema["properties"]["decision"]["anyOf"]
                        if part["properties"]["action"]["enum"] == [value["action"]])
                    encoded["decision"] = {
                        **{key: _encode(value[key], root["properties"][key], schema["$defs"])
                           for key in decision_fields if key not in CONSUMER_DECISION_FIELDS[:3]},
                        "action": value["action"],
                        "target": _encode(value["target"], branch["properties"]["target"],
                                          schema["$defs"]),
                        "payload": _encode(value["payload"], branch["properties"]["payload"],
                                           schema["$defs"]),
                    }
                    item["text"] = json.dumps(encoded, ensure_ascii=False)
                    line = json.dumps(event, ensure_ascii=False)
        except (ValueError, TypeError, KeyError, AttributeError):
            pass
        encoded_lines.append(line)
    return "\n".join(encoded_lines)
