import subprocess
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
import json
from pathlib import Path
from types import SimpleNamespace
from urllib.error import HTTPError
from zoneinfo import ZoneInfo

import pytest

from app.dingtalk_models import (
    CodexAction,
    CodexDecision,
    DingTalkConversation,
    DingTalkMessage,
)
from app import dws_client
from app.dws_client import (
    DWS_AGENT_CODE_ENV,
    DwsClient,
    DwsError,
    DwsMinutesPermissionRequest,
    DwsOaApprovalCandidate,
)
from app.external_retry import is_external_dependency_error

TEST_LOCAL_TZ = ZoneInfo("Asia/Shanghai")


@pytest.mark.parametrize("operation", ["send", "reply", "read"])
def test_local_message_validation_failure_is_bound_to_send_phase(monkeypatch, operation):
    error = {"category": "validation", "code": 3, "message": "Recipient ID not found"}
    monkeypatch.setattr(DwsClient, "_run_cli_process", staticmethod(
        lambda command, **kwargs: subprocess.CompletedProcess(command, 3, json.dumps({"error": error}), "")
    ))
    client = DwsClient(dws_bin="dws")
    with pytest.raises(DwsError) as raised:
        if operation == "send":
            client.send_message(None, "body", user_id="departed-user")
        elif operation == "reply":
            client.reply_message("conversation", "trigger", "sender-open-id", "body")
        else:
            client.run_json(["dws", "chat", "+chat-messages", "--user", "departed-user"])
    assert raised.value.provider_error == error
    assert getattr(raised.value, "pre_action_failure", False) is (operation != "read")


def test_validation_after_actual_send_started_is_not_pre_action_failure(monkeypatch):
    commands = []
    def process(command, **kwargs):
        commands.append(command)
        if "--dry-run" in command:
            return subprocess.CompletedProcess(command, 0, '{"dry_run":true,"executed":false}', "")
        return subprocess.CompletedProcess(command, 3, json.dumps({"error": {
            "category": "validation", "code": 3, "message": "response validation failed",
        }}), "")
    monkeypatch.setattr(DwsClient, "_run_cli_process", staticmethod(process))
    with pytest.raises(DwsError) as raised:
        DwsClient().send_message(None, "body", user_id="user")
    assert len(commands) == 2
    assert raised.value.pre_action_failure is False


def test_backend_parameter_rejection_during_dry_run_is_pre_action_failure(monkeypatch):
    error = {
        "category": "api",
        "code": 1,
        "message": "请求未通过后端参数校验",
        "operation": "tools/call",
        "reason": "invalid_request",
        "server_error_code": "PARAM_ERROR",
        "stage": "tool_validation",
    }
    commands = []

    def process(command, **kwargs):
        commands.append(command)
        return subprocess.CompletedProcess(
            command, 1, json.dumps({"error": error}), ""
        )

    monkeypatch.setattr(dws_client.DwsClient, "_run_cli_process", staticmethod(process))
    with pytest.raises(DwsError) as raised:
        DwsClient().reply_message("conversation", "trigger", "sender", "body")

    assert len(commands) == 1
    assert "--dry-run" in commands[0]
    assert raised.value.pre_action_failure is True


@pytest.fixture(autouse=True)
def disable_dws_process_pacing(monkeypatch):
    monkeypatch.setenv(dws_client.DWS_PROCESS_MIN_INTERVAL_SECONDS_ENV, "0")
    monkeypatch.setattr(dws_client, "_DWS_LAST_PROCESS_START_MONOTONIC", 0.0)


class RecordingDwsClient(DwsClient):
    def __init__(self, payload):
        super().__init__(dws_bin="dws")
        self.payload = payload
        self.commands: list[list[str]] = []

    def run_json(self, command: list[str]):
        self.commands.append(command)
        return self.payload


class SequenceRecordingDwsClient(DwsClient):
    def __init__(self, payloads: list[dict | Exception]):
        super().__init__(dws_bin="dws")
        self.payloads = list(payloads)
        self.commands: list[list[str]] = []

    def run_json(self, command: list[str]):
        self.commands.append(command)
        if "--dry-run" in command:
            return {"dry_run": True, "executed": False}
        payload = self.payloads.pop(0)
        if isinstance(payload, Exception):
            raise payload
        return payload


def make_message(content: str) -> DingTalkMessage:
    return DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=False,
        sender_name="Xiaomin张晓民",
        create_time="2026-05-13 15:16:49",
        content=content,
    )


def test_dingtalk_message_mentions_principal_for_english_name():
    message = make_message("@Alex Chen(明哥) 这个看一下")

    assert message.mentions_principal() is True


def test_dingtalk_message_mentions_principal_for_chinese_name():
    message = make_message("@明哥 这个看一下")

    assert message.mentions_principal() is True


def test_dingtalk_message_mentions_principal_false_for_name_without_at():
    message = make_message("这个要和明哥对一下")

    assert message.mentions_principal() is False


def test_dingtalk_message_mentions_principal_false_for_unrelated_content():
    message = make_message("这个请孙伟看一下")

    assert message.mentions_principal() is False


def test_dingtalk_message_addresses_principal_for_configured_agent_name(monkeypatch):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    message = make_message("@磊哥 帮我看一下")

    assert message.mentions_agent() is True
    assert message.addresses_principal() is True


def test_dingtalk_message_addresses_principal_for_default_robot_name(monkeypatch):
    monkeypatch.delenv("CEO_AGENT_NAMES", raising=False)
    monkeypatch.setenv("CEO_DING_ROBOT_NAME", "磊哥")
    message = make_message("@磊哥 帮我看一下")

    assert message.mentions_agent() is True
    assert message.addresses_principal() is True


def test_dingtalk_message_does_not_address_principal_for_agent_name_without_at(
    monkeypatch,
):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    message = make_message("这个要和磊哥对一下")

    assert message.mentions_agent() is False
    assert message.addresses_principal() is False


def test_codex_action_values_match_output_protocol():
    assert [action.value for action in CodexAction] == [
        "send_reply",
        "ask_clarifying_question",
        "handoff_to_human",
        "no_reply",
        "stop_with_error",
    ]


def test_codex_decision_defaults():
    decision = CodexDecision(action=CodexAction.NO_REPLY)

    assert decision.reply_text == ""
    assert decision.reason == ""
    assert decision.ding_self is False
    assert decision.macos_notify is True
    assert decision.sensitivity_kind == "general"
    assert decision.personnel_subject_user_id is None
    assert decision.candidate_context_known is False
    assert decision.candidate_department_ids == []


def test_dws_client_defaults_to_dws_binary():
    client = DwsClient()

    assert client.dws_bin == "dws"


def test_dws_client_defaults_to_30_second_timeout():
    client = DwsClient()

    assert client.timeout_seconds == 30


def test_list_unread_conversations_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_unread_conversations_command(count=50)

    assert command == [
        "dws",
        "chat",
        "message",
        "list-unread-conversations",
        "--count",
        "50",
        "--format",
        "json",
    ]


def test_list_messages_by_ids_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_messages_by_ids_command(["msg-1", "msg-2"])

    assert command == [
        "dws",
        "chat",
        "message",
        "list-by-ids",
        "--msg-ids",
        "msg-1,msg-2",
        "--format",
        "json",
    ]


def test_list_messages_by_ids_returns_parsed_messages():
    client = RecordingDwsClient(
        {
            "result": {
                "messages": [
                    {
                        "openConversationId": "cid-1",
                        "openMessageId": "msg-1",
                        "sender": "Avery",
                        "senderOpenDingTalkId": "sender-1",
                        "createTime": "2026-05-13 20:25:00",
                        "content": "这个怎么处理？",
                    },
                ]
            }
        }
    )

    messages = client.list_messages_by_ids(["msg-1"])

    assert client.commands == [
        [
            "dws",
            "chat",
            "message",
            "list-by-ids",
            "--msg-ids",
            "msg-1",
            "--format",
            "json",
        ]
    ]
    assert len(messages) == 1
    assert messages[0].open_message_id == "msg-1"
    assert messages[0].conversation_title == ""


def test_create_markdown_doc_command_shape_and_response():
    client = RecordingDwsClient(
        {"result": {"nodeId": "doc-1", "url": "https://alidocs.example/doc-1"}}
    )

    payload = client.create_markdown_doc("CEO回复", "# 标题\n\n正文")

    assert payload["result"]["url"] == "https://alidocs.example/doc-1"
    assert client.commands == [
        [
            "dws",
            "doc",
            "create",
            "--name",
            "CEO回复",
            "--content",
            "# 标题\n\n正文",
            "--content-format",
            "markdown",
            "--format",
            "json",
            "--yes",
        ]
    ]


def test_add_doc_editor_permission_command_shape_and_response():
    client = RecordingDwsClient({"success": True})

    payload = client.add_doc_editor_permission(
        "doc-1",
        ["user-1", "user-1", " user-2 "],
    )

    assert payload == {"success": True}
    assert client.commands == [
        [
            "dws",
            "doc",
            "permission",
            "add",
            "--node",
            "doc-1",
            "--user",
            "user-1,user-2",
            "--role",
            "EDITOR",
            "--format",
            "json",
            "--yes",
        ]
    ]


def test_dws_upgrade_check_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_upgrade_check_command()

    assert command == ["dws", "upgrade", "--check", "--format", "json"]


def test_dws_upgrade_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_upgrade_command()

    assert command == ["dws", "upgrade", "-y", "--format", "json"]


def test_dws_error_marks_exit_code_2_as_login_required():
    error = DwsError("dws command failed with exit code 2", code="2")

    assert error.needs_login is True


def test_dws_error_marks_session_ended_as_login_required():
    error = DwsError(
        "Failed to refresh token: 400 Bad Request: Your session has ended."
    )

    assert error.needs_login is True


def test_dws_error_marks_not_authenticated_reason_as_login_required():
    error = DwsError(
        'dws command failed; stderr={"error.reason":"not_authenticated"}',
        code="not_authenticated",
    )

    assert error.needs_login is True


def test_dws_error_does_not_treat_pat_authorization_as_login_required():
    error = DwsError("PAT requires extra scope", code="PAT_HIGH_RISK_NO_PERMISSION")

    assert error.needs_authorization is True
    assert error.needs_login is False


def test_auth_login_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_auth_login_command()

    assert command == ["dws", "auth", "login"]


def test_auth_status_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_auth_status_command()

    assert command == ["dws", "auth", "status", "--format", "json"]


def test_build_todo_create_command():
    client = DwsClient(dws_bin="dws")

    assert client.build_todo_create_command(
        title="给客户同步验收 ETA",
        executor_user_id="owner-1",
        due="2026-07-01T18:00:00+08:00",
        priority=30,
        description="项目背景",
        tags=["客户交付"],
        participants=[{"user_id": "owner-1", "name": "Alex", "role": "owner"}],
        files=[],
    ) == [
        "dws",
        "todo",
        "task",
        "create",
        "--title",
        "给客户同步验收 ETA",
        "--executors",
        "owner-1",
        "--due",
        "2026-07-01T18:00:00+08:00",
        "--priority",
        "30",
        "--format",
        "json",
        "--yes",
    ]


def test_build_todo_get_and_done_commands():
    client = DwsClient(dws_bin="dws")

    assert client.build_todo_get_command("dt-task-1") == [
        "dws",
        "todo",
        "task",
        "get",
        "--task-id",
        "dt-task-1",
        "--format",
        "json",
    ]
    assert client.build_todo_done_command("dt-task-1", done=True) == [
        "dws",
        "todo",
        "task",
        "done",
        "--task-id",
        "dt-task-1",
        "--status",
        "true",
        "--format",
        "json",
        "--yes",
    ]
    assert client.build_todo_done_command("dt-task-1", done=False) == [
        "dws",
        "todo",
        "task",
        "done",
        "--task-id",
        "dt-task-1",
        "--status",
        "false",
        "--format",
        "json",
        "--yes",
    ]


def test_build_todo_done_command_requires_bool_done():
    client = DwsClient(dws_bin="dws")

    with pytest.raises(ValueError, match="DingTalk todo done must be a bool"):
        client.build_todo_done_command("dt-task-1", done="false")


def test_todo_task_wrappers_return_dict_payloads():
    client = RecordingDwsClient({"result": {"taskId": "dt-task-1"}})

    assert client.create_todo_task(
        title="给客户同步验收 ETA",
        executor_user_id="owner-1",
        due="2026-07-01T18:00:00+08:00",
        priority=30,
        description="项目背景",
        tags=["客户交付"],
        participants=[{"user_id": "owner-1", "name": "Alex", "role": "owner"}],
        files=[],
    ) == {"result": {"taskId": "dt-task-1"}}
    assert client.commands == [
        [
            "dws",
            "todo",
            "task",
            "create",
            "--title",
            "给客户同步验收 ETA",
            "--executors",
            "owner-1",
            "--due",
            "2026-07-01T18:00:00+08:00",
            "--priority",
            "30",
            "--format",
            "json",
            "--yes",
        ]
    ]

    client = RecordingDwsClient({"result": {"taskId": "dt-task-1"}})

    assert client.get_todo_task("dt-task-1") == {"result": {"taskId": "dt-task-1"}}
    assert client.commands == [
        [
            "dws",
            "todo",
            "task",
            "get",
            "--task-id",
            "dt-task-1",
            "--format",
            "json",
        ]
    ]

    client = RecordingDwsClient({"success": True})

    assert client.mark_todo_task_done("dt-task-1", done=True) == {"success": True}
    assert client.commands == [
        [
            "dws",
            "todo",
            "task",
            "done",
            "--task-id",
            "dt-task-1",
            "--status",
            "true",
            "--format",
            "json",
            "--yes",
        ]
    ]


@pytest.mark.parametrize(
    ("method_name", "kwargs", "message"),
    [
        (
            "create_todo_task",
            {
                "title": "给客户同步验收 ETA",
                "executor_user_id": "owner-1",
                "due": "2026-07-01T18:00:00+08:00",
                "priority": 30,
            },
            "invalid todo create response",
        ),
        ("get_todo_task", {"task_id": "dt-task-1"}, "invalid todo get response"),
        (
            "mark_todo_task_done",
            {"task_id": "dt-task-1", "done": True},
            "invalid todo done response",
        ),
    ],
)
def test_todo_task_wrappers_reject_non_dict_payloads(method_name, kwargs, message):
    client = RecordingDwsClient([])

    with pytest.raises(DwsError, match=message):
        getattr(client, method_name)(**kwargs)


def test_run_json_maps_plain_exit_code_2_to_login_required(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=2,
            stdout="",
            stderr="dws command failed with exit code 2",
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as error_info:
        DwsClient().run_json(["dws", "chat", "message", "list"])

    assert error_info.value.code == "2"
    assert error_info.value.needs_login is True


def test_run_json_maps_dotted_error_code_to_login_required(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=(
                '{"error.code":2,'
                '"error.message":"未登录，请先执行 dws auth login",'
                '"error.reason":"not_authenticated"}'
            ),
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as error_info:
        DwsClient().run_json(["dws", "chat", "message", "list"])

    assert error_info.value.code == "2"
    assert error_info.value.needs_login is True


def test_run_json_retries_structured_network_code_one(monkeypatch):
    calls = 0

    def fake_run(command, text, capture_output, check, timeout, env=None):
        nonlocal calls
        calls += 1
        if calls == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=json.dumps(
                    {
                        "error": {
                            "actions": [
                                "Check network, proxy, and DNS settings, then retry the original command",
                                "Verify the MCP service is reachable; if the failure persists, retry later",
                            ],
                            "category": "api",
                            "cause": "Post https://mcp-gw.dingtalk.com/server: EOF",
                            "code": 1,
                        }
                    }
                ),
            )
        return SimpleNamespace(returncode=0, stdout='{"success": true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    result = DwsClient().run_json(
        ["dws", "chat", "message", "search", "--format", "json"]
    )

    assert result == {"success": True}
    assert calls == 2


def test_run_json_keeps_non_network_code_one_as_terminal(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=json.dumps(
                {
                    "error": {
                        "category": "business",
                        "message": "business rule failed",
                        "code": 1,
                    }
                }
            ),
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as error_info:
        DwsClient().run_json(["dws", "contact", "user", "get-self", "--format", "json"])

    assert error_info.value.code == "1"


@pytest.mark.parametrize(
    "command",
    [
        ["dws", "chat", "message", "send", "--uuid", "stable-id"],
        ["dws", "chat", "+messages-send", "--as", "user", "--uuid", "stable-id"],
    ],
)
def test_run_json_retries_unclassified_idempotent_message_send_failure(monkeypatch, command):
    calls = 0

    def fake_run(command, text, capture_output, check, timeout, env=None):
        nonlocal calls
        calls += 1
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="dws process exited before returning a result",
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError) as error_info:
        DwsClient(transient_retry_attempts=1).run_json(
            command
        )

    assert calls == 2
    assert error_info.value.code is None
    assert error_info.value.retryable_external_dependency is True


def test_send_message_treats_dws_idempotency_duplicate_as_confirmed_delivery(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=json.dumps(
                {
                    "error": {
                        "category": "business",
                        "code": 1,
                        "message": "Request is repeated with uuid 'stable-id'.",
                        "reason": "business_error",
                        "server_error_code": "1001",
                    }
                }
            ),
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    result = DwsClient().send_message(
        None,
        "follow up",
        open_dingtalk_id="open-owner-1",
        idempotency_uuid="stable-id",
    )

    assert result == {
        "success": True,
        "idempotency": {
            "state": "duplicate_confirmed",
            "uuid": "stable-id",
        },
    }


def test_verify_message_send_result_keeps_duplicate_acceptance_ambiguous():
    result = DwsClient().verify_message_send_result(
        {
            "success": True,
            "idempotency": {
                "state": "duplicate_confirmed",
                "uuid": "f04f7dd0-d614-4f4f-814c-ec8f65e094e1",
            },
        }
    )

    assert result == {
        "state": "ambiguous",
        "open_task_id": "",
        "status_result": {},
    }


def test_send_message_keeps_other_business_error_terminal(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=json.dumps(
                {
                    "error": {
                        "category": "business",
                        "code": 1,
                        "message": "recipient is invalid",
                        "reason": "business_error",
                        "server_error_code": "1001",
                    }
                }
            ),
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError, match="recipient is invalid"):
        DwsClient().send_message(
            None,
            "follow up",
            open_dingtalk_id="open-owner-1",
            idempotency_uuid="stable-id",
        )


def test_run_json_does_not_pass_app_oauth_env_to_dws_cli(monkeypatch):
    monkeypatch.setenv("DWS_CLIENT_ID", "app-client-id")
    monkeypatch.setenv("DWS_CLIENT_SECRET", "app-client-secret")
    monkeypatch.setenv("DINGTALK_APP_KEY", "app-key")
    monkeypatch.setenv("DINGTALK_APP_SECRET", "app-secret")

    def fake_run(command, text, capture_output, check, timeout, env=None):
        assert env is not None
        assert "DWS_CLIENT_ID" not in env
        assert "DWS_CLIENT_SECRET" not in env
        assert "DINGTALK_APP_KEY" not in env
        assert "DINGTALK_APP_SECRET" not in env
        return SimpleNamespace(returncode=0, stdout='{"success": true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert DwsClient().run_json(["dws", "auth", "status", "--format", "json"]) == {
        "success": True
    }


def test_read_doc_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_read_doc_command(
        "https://alidocs.dingtalk.com/i/nodes/doc123"
    )

    assert command == [
        "dws",
        "doc",
        "read",
        "--node",
        "https://alidocs.dingtalk.com/i/nodes/doc123",
        "--format",
        "json",
    ]


def test_read_sheet_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_read_sheet_command(
        "https://alidocs.dingtalk.com/i/nodes/sheet123"
    )

    assert command == [
        "dws",
        "sheet",
        "+read",
        "--node",
        "https://alidocs.dingtalk.com/i/nodes/sheet123",
        "--format",
        "json",
    ]


def test_search_documents_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_search_documents_command(
        "02_下一步推进建议.md",
        page_size=5,
    )

    assert command == [
        "dws",
        "doc",
        "search",
        "--query",
        "02_下一步推进建议.md",
        "--page-size",
        "5",
        "--format",
        "json",
    ]


def test_download_doc_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_download_doc_command("node-1", "/tmp/doc-download")

    assert command == [
        "dws",
        "doc",
        "download",
        "--node",
        "node-1",
        "--output",
        "/tmp/doc-download",
        "--format",
        "json",
    ]


def test_download_doc_supplies_required_output_path():
    client = RecordingDwsClient(
        {"success": True, "resourceUrl": "https://example.test/a"}
    )

    payload = client.download_doc("node-1")

    assert payload["success"] is True
    command = client.commands[0]
    output_index = command.index("--output") + 1
    assert command[:5] == ["dws", "doc", "download", "--node", "node-1"]
    assert command[output_index]
    assert command[output_index] != "--format"


def test_drive_download_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_drive_download_command(
        "file-1",
        "/tmp/file.pdf",
        space_id="space-1",
    )

    assert command == [
        "dws",
        "drive",
        "download",
        "--node",
        "file-1",
        "--output",
        "/tmp/file.pdf",
        "--format",
        "json",
        "--yes",
        "--space-id",
        "space-1",
    ]


def test_download_drive_file_reads_downloaded_file(tmp_path, monkeypatch):
    output_paths = []

    def fake_temporary_directory(prefix):
        del prefix

        class TemporaryDirectory:
            def __enter__(self):
                path = tmp_path / "download-dir"
                path.mkdir(exist_ok=True)
                return str(path)

            def __exit__(self, exc_type, exc, tb):
                return False

        return TemporaryDirectory()

    def fake_run(*args, **kwargs):
        del kwargs
        command = args[0]
        output_path = Path(command[command.index("--output") + 1])
        output_paths.append(output_path)
        output_path.write_bytes(b"%PDF downloaded")
        return subprocess.CompletedProcess(command, 0, stdout="downloaded", stderr="")

    monkeypatch.setattr(dws_client.tempfile, "TemporaryDirectory", fake_temporary_directory)
    monkeypatch.setattr(dws_client.subprocess, "run", fake_run)
    client = DwsClient(dws_bin="dws")

    data = client.download_drive_file("file-1", file_name="deck.pdf")

    assert data == b"%PDF downloaded"
    assert output_paths == [tmp_path / "download-dir" / "deck.pdf"]


def test_minutes_read_commands_shape():
    client = DwsClient(dws_bin="dws")

    assert client.build_list_minutes_command(limit=20) == [
        "dws",
        "minutes",
        "list",
        "all",
        "--limit",
        "20",
        "--format",
        "json",
    ]
    assert client.build_minutes_info_command("minutes-1") == [
        "dws",
        "minutes",
        "get",
        "info",
        "--id",
        "minutes-1",
        "--format",
        "json",
    ]
    assert client.build_minutes_summary_command("minutes-1") == [
        "dws",
        "minutes",
        "get",
        "summary",
        "--id",
        "minutes-1",
        "--format",
        "json",
    ]
    assert client.build_minutes_todos_command("minutes-1") == [
        "dws",
        "minutes",
        "get",
        "todos",
        "--id",
        "minutes-1",
        "--format",
        "json",
    ]
    assert client.build_minutes_transcription_command("minutes-1") == [
        "dws",
        "minutes",
        "get",
        "transcription",
        "--id",
        "minutes-1",
        "--direction",
        "0",
        "--format",
        "json",
    ]


def test_list_minutes_returns_parsed_items():
    client = RecordingDwsClient(
        {
            "result": {
                "items": [
                    {"id": "minutes-1", "name": "售前知识库周会"},
                    '{"task_uuid": "minutes-2", "title": "产品例会"}',
                    "minutes-3",
                ]
            }
        }
    )

    rows = client.list_minutes(scope="mine", limit=3)

    assert rows == [
        {
            "id": "minutes-1",
            "name": "售前知识库周会",
            "taskUuid": "minutes-1",
            "title": "售前知识库周会",
        },
        {"task_uuid": "minutes-2", "title": "产品例会", "taskUuid": "minutes-2"},
        {"taskUuid": "minutes-3", "title": "minutes-3"},
    ]
    assert client.commands == [
        [
            "dws",
            "minutes",
            "list",
            "mine",
            "--limit",
            "3",
            "--format",
            "json",
        ]
    ]


def test_list_minutes_page_returns_pagination_metadata():
    client = RecordingDwsClient(
        {
            "result": {
                "itemList": [{"uuid": "minutes-1", "title": "周会"}],
                "hasMore": True,
                "nextToken": "token-2",
            }
        }
    )

    page = client.list_minutes_page(
        scope="all",
        limit=1,
        cursor="token-1",
        start="2026-07-07T10:10:00+08:00",
        end="2026-07-14T10:10:00+08:00",
    )

    assert page == {
        "items": [{"uuid": "minutes-1", "title": "周会", "taskUuid": "minutes-1"}],
        "has_more": True,
        "next_token": "token-2",
    }
    assert client.commands == [
        [
            "dws",
            "minutes",
            "list",
            "all",
            "--limit",
            "1",
            "--cursor",
            "token-1",
            "--start",
            "2026-07-07T10:10:00+08:00",
            "--end",
            "2026-07-14T10:10:00+08:00",
            "--format",
            "json",
        ]
    ]


def test_list_minutes_page_discards_live_terminal_residual_token():
    client = RecordingDwsClient(
        {
            "result": {
                "itemList": [{"uuid": "minutes-1", "title": "周会"}],
                "hasMore": False,
                "nextToken": "terminal-residual-token",
            }
        }
    )

    page = client.list_minutes_page()

    assert page["has_more"] is False
    assert page["next_token"] == ""


@pytest.mark.parametrize(
    ("pagination_fields", "expected_has_more"),
    [
        ({}, None),
        ({"hasMore": "false", "nextToken": "token-2"}, "false"),
        ({"hasMore": 0, "nextToken": "token-2"}, 0),
    ],
)
def test_list_minutes_page_preserves_invalid_has_more_for_validation(
    pagination_fields, expected_has_more
):
    client = RecordingDwsClient(
        {
            "result": {
                "itemList": [],
                **pagination_fields,
            }
        }
    )

    page = client.list_minutes_page()

    assert page["has_more"] == expected_has_more


def test_parse_minutes_list_accepts_common_wrappers():
    assert DwsClient.parse_minutes_list(
        {"data": {"records": [{"minutesId": "minutes-1", "title": "周会"}]}}
    ) == [{"minutesId": "minutes-1", "title": "周会", "taskUuid": "minutes-1"}]
    assert DwsClient.parse_minutes_list(
        {"list": [{"taskUuid": "minutes-2", "title": "复盘"}]}
    ) == [{"taskUuid": "minutes-2", "title": "复盘"}]


def test_parse_minutes_list_accepts_live_item_list_shape():
    payload = {
        "result": {
            "itemList": [
                {
                    "uuid": "minutes-1",
                    "title": "吴柯欣 - 招聘专员-2026050701 - 三面",
                    "startTimeISO": "2026-06-07T13:24:06+08:00",
                }
            ]
        }
    }

    assert DwsClient.parse_minutes_list(payload) == [
        {
            "uuid": "minutes-1",
            "title": "吴柯欣 - 招聘专员-2026050701 - 三面",
            "startTimeISO": "2026-06-07T13:24:06+08:00",
            "taskUuid": "minutes-1",
        }
    ]


def test_minutes_transcription_command_shape_with_next_token():
    client = DwsClient(dws_bin="dws")

    command = client.build_minutes_transcription_command(
        "minutes-1",
        next_token="token-2",
    )

    assert command == [
        "dws",
        "minutes",
        "get",
        "transcription",
        "--id",
        "minutes-1",
        "--direction",
        "0",
        "--next-token",
        "token-2",
        "--format",
        "json",
    ]


def test_parse_minutes_transcription_accepts_live_result_nesting():
    payload = {
        "dingOpenErrcode": 0,
        "result": {
            "hasNext": True,
            "nextToken": "page-2",
            "paragraphList": [
                {
                    "nickName": "A",
                    "paragraph": "先全量",
                    "startTime": 1200,
                    "unionId": "union-a",
                }
            ],
        },
        "success": True,
    }

    assert DwsClient.parse_minutes_transcription_paragraphs(payload) == [
        {
            "nickName": "A",
            "paragraph": "先全量",
            "startTime": 1200,
            "unionId": "union-a",
        }
    ]
    assert DwsClient.parse_minutes_next_token(payload) == "page-2"
    assert DwsClient.parse_minutes_transcription_has_next(payload) is True


def test_get_all_minutes_transcription_walks_every_page():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "paragraphList": [{"nickName": "A", "paragraph": "先全量"}],
                    "nextToken": "page-2",
                }
            },
            {
                "result": {
                    "paragraphList": [{"nickName": "B", "paragraph": "先灰度"}],
                }
            },
        ]
    )

    result = client.get_all_minutes_transcription("minutes-1")

    assert [item["paragraph"] for item in result["paragraphs"]] == [
        "先全量",
        "先灰度",
    ]
    assert client.commands == [
        client.build_minutes_transcription_command("minutes-1"),
        client.build_minutes_transcription_command("minutes-1", next_token="page-2"),
    ]


def test_get_all_minutes_transcription_rejects_repeated_token_without_partial_result():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "paragraphList": [{"paragraph": "第一页"}],
                    "nextToken": "same-token",
                }
            },
            {
                "result": {
                    "paragraphList": [{"paragraph": "第二页"}],
                    "nextToken": "same-token",
                }
            },
        ]
    )

    with pytest.raises(DwsError, match="repeated next token"):
        client.get_all_minutes_transcription("minutes-1")


def test_get_all_minutes_transcription_rejects_more_than_100_pages():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "paragraphList": [{"paragraph": f"page-{page}"}],
                    "nextToken": f"token-{page + 1}",
                }
            }
            for page in range(100)
        ]
    )

    with pytest.raises(DwsError, match="exceeded 100 pages"):
        client.get_all_minutes_transcription("minutes-1")

    assert len(client.commands) == 100


@pytest.mark.parametrize(
    "result",
    [
        {
            "hasNext": True,
            "paragraphList": [{"paragraph": "不能当作完整结果"}],
        },
        {
            "hasNext": False,
            "nextToken": "unexpected-token",
            "paragraphList": [{"paragraph": "不能当作完整结果"}],
        },
    ],
)
def test_get_all_minutes_transcription_rejects_contradictory_pagination(result):
    client = SequenceRecordingDwsClient([{"result": result}])

    with pytest.raises(DwsError, match="pagination.*contradictory"):
        client.get_all_minutes_transcription("minutes-1")


def test_get_all_minutes_transcription_accepts_explicit_last_page():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "hasNext": False,
                    "paragraphList": [{"paragraph": "完整末页"}],
                }
            }
        ]
    )

    assert client.get_all_minutes_transcription("minutes-1") == {
        "paragraphs": [{"paragraph": "完整末页"}]
    }


def test_get_resource_download_url_command_uses_chat_download_media():
    client = DwsClient(dws_bin="dws")

    command = client.build_get_resource_download_url_command(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        resource_id="@img-token-1",
        resource_type="mediaId",
        output_path="/tmp/message-image",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "download-media",
        "--type",
        "mediaId",
        "--resource-id",
        "@img-token-1",
        "--message-id",
        "msg-1",
        "--open-conversation-id",
        "cid-1",
        "--output",
        "/tmp/message-image",
        "--format",
        "json",
        "--yes",
        "--timeout",
        "30",
    ]


def test_json_from_mixed_stdout_reads_trailing_json():
    payload = DwsClient._json_from_mixed_stdout(
        "downloadUrl: https://signed.example/image.png\n"
        "导出完成: /tmp/message-image (10 bytes)\n"
        '{"response":{"content":{"result":{"downloadUrl":"https://signed.example/image.png"}}}}'
    )

    assert payload == {
        "response": {
            "content": {
                "result": {"downloadUrl": "https://signed.example/image.png"}
            }
        }
    }


def test_json_from_mixed_stdout_reads_trailing_json_array():
    payload = DwsClient._json_from_mixed_stdout(
        'processed 2 records\n[{"id":1},{"id":2}]'
    )

    assert payload == [{"id": 1}, {"id": 2}]


def test_json_from_mixed_stdout_rejects_partial_json():
    with pytest.raises(DwsError, match="invalid JSON"):
        DwsClient._json_from_mixed_stdout('creating document\n{"success":true')


def test_json_from_mixed_stdout_rejects_text_after_json():
    with pytest.raises(DwsError, match="invalid JSON"):
        DwsClient._json_from_mixed_stdout(
            'creating document\n{"success":true}\nunexpected trailer'
        )


def test_get_resource_download_url_keeps_url_when_dws_download_stage_fails(
    monkeypatch,
):
    calls = []

    def fake_run(*args, **kwargs):
        calls.append((args, kwargs))
        return subprocess.CompletedProcess(
            args=["dws"],
            returncode=5,
            stdout=(
                "downloadUrl: https://signed.example/message-image.png?token=abc\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(
        DwsClient, "_run_cli_process", staticmethod(fake_run)
    )
    client = DwsClient(dws_bin="dws")

    payload = client.get_resource_download_url(
        "cid-1",
        "msg-1",
        "@img-token-1",
        "mediaId",
    )

    assert payload == {
        "downloadUrl": "https://signed.example/message-image.png?token=abc"
    }
    assert calls[0][1]["isolate_process_group"] is True


def test_get_resource_download_url_uses_local_file_when_success_stdout_is_not_json(
    tmp_path, monkeypatch
):
    output_paths = []

    def fake_named_temporary_file(prefix, delete):
        del prefix, delete
        output_path = tmp_path / "message-image"
        output_paths.append(output_path)

        class TemporaryFile:
            name = str(output_path)

            def __enter__(self):
                return self

            def __exit__(self, exc_type, exc, tb):
                return False

        return TemporaryFile()

    def fake_run(*args, **kwargs):
        del args, kwargs
        output_paths[0].write_bytes(b"\x89PNG\r\n\x1a\nimage")
        return subprocess.CompletedProcess(
            args=["dws"],
            returncode=0,
            stdout=(
                "[INFO] [1/2] 获取资源下载链接...\n"
                "[INFO] [2/2] 下载资源到 /tmp/message-image ...\n"
                "[INFO] 下载完成: /tmp/message-image\n"
            ),
            stderr="",
        )

    monkeypatch.setattr(
        dws_client.tempfile,
        "NamedTemporaryFile",
        fake_named_temporary_file,
    )
    monkeypatch.setattr(
        DwsClient, "_run_cli_process", staticmethod(fake_run)
    )
    client = DwsClient(dws_bin="dws")

    payload = client.get_resource_download_url(
        "cid-1",
        "msg-1",
        "@img-token-1",
        "mediaId",
    )

    assert payload == {"localPath": str(tmp_path / "message-image")}


def test_get_resource_download_url_keeps_file_when_dws_reports_secondary_error(
    tmp_path, monkeypatch
):
    output_path = tmp_path / "message-image"

    class TemporaryFile:
        name = str(output_path)

        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, tb):
            return False

    def fake_run(*args, **kwargs):
        del args, kwargs
        output_path.write_bytes(b"valid image bytes")
        return subprocess.CompletedProcess(
            args=["dws"], returncode=5, stdout="", stderr="HTTP 400"
        )

    monkeypatch.setattr(
        dws_client.tempfile, "NamedTemporaryFile", lambda **_: TemporaryFile()
    )
    monkeypatch.setattr(
        DwsClient, "_run_cli_process", staticmethod(fake_run)
    )

    payload = DwsClient(dws_bin="dws").get_resource_download_url(
        "cid-1", "msg-1", "@img-token-1", "mediaId"
    )

    assert payload == {"localPath": str(output_path)}


@pytest.mark.parametrize("payload", [None, b"", b"complete media bytes"])
def test_get_resource_download_url_uses_only_completed_output_after_timeout(
    tmp_path, monkeypatch, payload,
):
    monkeypatch.setattr(dws_client.tempfile, "tempdir", str(tmp_path))
    paths = []

    def timed_out(command, **kwargs):
        assert kwargs["isolate_process_group"] is True
        output = Path(command[command.index("--output") + 1])
        paths.append(output)
        assert not output.exists()
        if payload is not None:
            output.write_bytes(payload)
        raise subprocess.TimeoutExpired(command, 45)

    monkeypatch.setattr(DwsClient, "_run_cli_process", staticmethod(timed_out))
    client = DwsClient(dws_bin="dws")
    if payload:
        result = client.get_resource_download_url("cid-1", "msg-1", "media-1", "mediaId")
        assert result == {"localPath": str(paths[0])}
        assert paths[0].read_bytes() == payload
    else:
        with pytest.raises(subprocess.TimeoutExpired):
            client.get_resource_download_url("cid-1", "msg-1", "media-1", "mediaId")
        assert not paths[0].exists()


def test_download_robot_message_file_command_uses_official_download_api(monkeypatch):
    monkeypatch.setenv("CEO_DING_ROBOT_CODE", "ding-robot-1")
    client = DwsClient(dws_bin="dws")

    command = client.build_download_robot_message_file_command("download-code-1")

    assert command[:4] == [
        "dws",
        "api",
        "POST",
        "/v1.0/robot/messageFiles/download",
    ]
    data_index = command.index("--data")
    assert json.loads(command[data_index + 1]) == {
        "downloadCode": "download-code-1",
        "robotCode": "ding-robot-1",
    }
    assert command[-2:] == ["--format", "json"]


def test_read_agoal_user_objective_list_calls_official_api():
    calls = []

    class ApiRecordingClient(DwsClient):
        def _read_dingtalk_app_access_token(self, config_path=None):
            calls.append(("token", config_path))
            return "access-token-1"

        def _http_json(self, method, url, payload=None, *, headers=None):
            calls.append((method, url, payload, headers))
            return {"content": [{"objectiveId": "objective-1"}]}

    client = ApiRecordingClient()

    payload = client.read_agoal_user_objective_list(
        ding_user_id="ding-user-1",
        objective_rule_id="rule-1",
        period_ids=["period-q2"],
        config_path="/tmp/dingtalk-config",
    )

    assert payload == {"content": [{"objectiveId": "objective-1"}]}
    assert calls == [
        ("token", "/tmp/dingtalk-config"),
        (
            "POST",
            "https://api.dingtalk.com/v1.0/agoal/users/objectiveLists/query",
            {
                "dingUserId": "ding-user-1",
                "objectiveRuleId": "rule-1",
                "periodIds": ["period-q2"],
            },
            {"x-acs-dingtalk-access-token": "access-token-1"},
        ),
    ]


def test_dingtalk_access_token_prefers_dws_client_env(monkeypatch):
    calls = []

    class ApiRecordingClient(DwsClient):
        def _http_json(self, method, url, payload=None, *, headers=None):
            del headers
            calls.append((method, url, payload))
            return {"accessToken": "access-token-1"}

    monkeypatch.setenv("DWS_CLIENT_ID", "ding-env-client")
    monkeypatch.setenv("DWS_CLIENT_SECRET", "secret-env-client")
    monkeypatch.setenv("DINGTALK_APP_KEY", "ding-config-client")
    monkeypatch.setenv("DINGTALK_APP_SECRET", "secret-config-client")

    token = ApiRecordingClient()._read_dingtalk_app_access_token()

    assert token == "access-token-1"
    assert calls == [
        (
            "POST",
            "https://api.dingtalk.com/v1.0/oauth2/accessToken",
            {
                "appKey": "ding-env-client",
                "appSecret": "secret-env-client",
            },
        )
    ]


def test_read_agoal_org_objective_rule_list_calls_official_api():
    calls = []

    class ApiRecordingClient(DwsClient):
        def _read_dingtalk_app_access_token(self, config_path=None):
            calls.append(("token", config_path))
            return "access-token-1"

        def _http_json(self, method, url, payload=None, *, headers=None):
            calls.append((method, url, payload, headers))
            return {"content": [{"objectiveRuleId": "rule-1"}]}

    client = ApiRecordingClient()

    client.read_agoal_org_objective_rule_list()

    assert calls == [
        ("token", None),
        (
            "GET",
            "https://api.dingtalk.com/v1.0/agoal/objectiveRules/lists",
            None,
            {"x-acs-dingtalk-access-token": "access-token-1"},
        ),
    ]


def test_read_agoal_objective_rule_list_calls_official_api():
    calls = []

    class ApiRecordingClient(DwsClient):
        def _read_dingtalk_app_access_token(self, config_path=None):
            calls.append(("token", config_path))
            return "access-token-1"

        def _http_json(self, method, url, payload=None, *, headers=None):
            calls.append((method, url, payload, headers))
            return {"content": {"result": [{"objectiveRuleId": "rule-1"}]}}

    client = ApiRecordingClient()

    payload = client.read_agoal_objective_rule_list(
        page_number=2,
        page_size=50,
        config_path="/tmp/dingtalk-config",
    )

    assert payload == {"content": {"result": [{"objectiveRuleId": "rule-1"}]}}
    assert calls == [
        ("token", "/tmp/dingtalk-config"),
        (
            "GET",
            "https://api.dingtalk.com/v1.0/agoal/objectiveRuleLists/query?pageNumber=2&pageSize=50",
            None,
            {"x-acs-dingtalk-access-token": "access-token-1"},
        ),
    ]


def test_read_agoal_objective_progress_list_calls_official_api():
    calls = []

    class ApiRecordingClient(DwsClient):
        def _read_dingtalk_app_access_token(self, config_path=None):
            calls.append(("token", config_path))
            return "access-token-1"

        def _http_json(self, method, url, payload=None, *, headers=None):
            calls.append((method, url, payload, headers))
            return {"content": {"result": []}}

    client = ApiRecordingClient()

    client.read_agoal_objective_progress_list(
        "objective-1",
        page_number=2,
        page_size=50,
    )

    assert calls == [
        ("token", None),
        (
            "GET",
            "https://api.dingtalk.com/v1.0/agoal/objectives/progresses/lists?objectiveId=objective-1&pageNumber=2&pageSize=50",
            None,
            {"x-acs-dingtalk-access-token": "access-token-1"},
        ),
    ]


def test_http_json_exposes_openapi_http_error(monkeypatch):
    def fake_urlopen(request, timeout):
        del request, timeout
        raise HTTPError(
            url="https://api.dingtalk.com/v1.0/agoal/objectiveRules/lists",
            code=403,
            msg="Forbidden",
            hdrs=None,
            fp=BytesIO(b'{"code":"Forbidden"}'),
        )

    monkeypatch.setattr(dws_client, "urlopen", fake_urlopen)

    with pytest.raises(DwsError, match='HTTP 403 .*Forbidden') as raised:
        DwsClient._http_json(
            "GET",
            "https://api.dingtalk.com/v1.0/agoal/objectiveRules/lists",
        )
    assert raised.value.code == "Forbidden"


def test_build_doc_list_command_uses_read_only_list():
    client = DwsClient(dws_bin="dws")

    assert client.build_doc_list_command(
        workspace_id="space-1", folder_id=None, page_token=""
    ) == [
        "dws",
        "doc",
        "list",
        "--workspace",
        "space-1",
        "--format",
        "json",
    ]


def test_build_doc_info_command_is_read_only():
    client = DwsClient(dws_bin="dws")

    assert client.build_doc_info_command("node-1") == [
        "dws",
        "doc",
        "info",
        "--node",
        "node-1",
        "--format",
        "json",
    ]


def test_build_aitable_read_commands_are_read_only():
    client = DwsClient(dws_bin="dws")

    assert client.build_aitable_base_get_command("base-1") == [
        "dws",
        "aitable",
        "base",
        "get",
        "--base-id",
        "base-1",
        "--format",
        "json",
    ]
    assert client.build_aitable_table_get_command("base-1", ["tbl-1"]) == [
        "dws",
        "aitable",
        "table",
        "get",
        "--base-id",
        "base-1",
        "--table-ids",
        "tbl-1",
        "--format",
        "json",
    ]
    assert client.build_aitable_record_query_command("base-1", "tbl-1", 10) == [
        "dws",
        "aitable",
        "record",
        "query",
        "--base-id",
        "base-1",
        "--table-id",
        "tbl-1",
        "--limit",
        "10",
        "--format",
        "json",
    ]


def test_message_read_commands_do_not_mark_dingtalk_messages_seen():
    client = DwsClient(dws_bin="dws")
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=3,
        last_message_create_at=1778666181403,
    )

    commands = [
        client.build_list_unread_conversations_command(count=50),
        client.build_read_recent_messages_command(conversation, limit=20),
        client.build_read_unread_messages_command(conversation),
    ]

    for command in commands:
        joined = " ".join(command)
        assert "mark" not in joined
        assert "seen" not in joined
        assert "--mark-read" not in command
        assert "--read" not in command


def test_send_message_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="收到（by明哥分身）",
        at_open_dingtalk_ids=["open-1"],
    )

    assert command == [
        "dws",
        "chat",
        "+messages-send",
        "--as",
        "user",
        "--group",
        "cid-1",
        "--title",
        "收到（by明哥分身）",
        "--at-open-dingtalk-ids",
        "open-1",
        "--markdown",
        "<@open-1> 收到（by明哥分身）",
        "--format",
        "json",
        "--yes",
    ]


def test_send_message_command_uses_markdown_for_prepared_outbound_body():
    client = DwsClient(dws_bin="dws")
    body = "## 待办跟踪\n\n反馈：[👍 有帮助](https://feedback.example.com/up)"

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text=body,
        title="待办跟踪",
        idempotency_uuid="f04f7dd0-d614-4f4f-814c-ec8f65e094e1",
    )

    assert command == [
        "dws",
        "chat",
        "+messages-send",
        "--as",
        "user",
        "--group",
        "cid-1",
        "--title",
        "待办跟踪",
        "--uuid",
        "f04f7dd0-d614-4f4f-814c-ec8f65e094e1",
        "--markdown",
        body,
        "--format",
        "json",
        "--yes",
    ]


def test_send_message_command_supports_dws_idempotency_uuid():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="收到（by明哥分身）",
        idempotency_uuid="f04f7dd0-d614-4f4f-814c-ec8f65e094e1",
    )

    assert command[command.index("--uuid") + 1] == (
        "f04f7dd0-d614-4f4f-814c-ec8f65e094e1"
    )


def test_sanitize_command_redacts_all_outbound_message_arguments():
    command = [
        "dws",
        "chat",
        "message",
        "send",
        "--open-dingtalk-id",
        "recipient-open-id",
        "--title",
        "Sensitive title",
        "--uuid",
        "delivery-uuid",
        "--text",
        "Sensitive body and feedback link",
    ]

    assert DwsClient._sanitize_command(command) == (
        "dws chat message send <outbound arguments redacted>"
    )


def test_sanitize_command_redacts_markdown_outbound_message_arguments():
    command = [
        "dws",
        "chat",
        "+messages-send",
        "--as",
        "user",
        "--open-dingtalk-id",
        "recipient-open-id",
        "--title",
        "Sensitive title",
        "--uuid",
        "delivery-uuid",
        "--markdown",
        "Sensitive body and feedback link",
    ]

    assert DwsClient._sanitize_command(command) == (
        "dws chat +messages-send <outbound arguments redacted>"
    )


def test_sanitize_command_redacts_document_body_and_file_arguments():
    command = [
        "dws",
        "doc",
        "+create",
        "--name",
        "Quarterly report",
        "--content",
        "Sensitive report body",
        "--content-file",
        "/private/tmp/report.md",
        "--content=Sensitive inline body",
    ]

    assert DwsClient._sanitize_command(command) == (
        "dws doc +create --name Quarterly report --content <redacted> "
        "--content-file <redacted> --content=<redacted>"
    )


def test_build_mail_reply_command_shape():
    client = DwsClient(dws_bin="dws")

    assert client.build_mail_reply_command(
        mailbox="derek@example.com",
        message_id="mail-1",
        subject="Re: 评奖结果",
        content="确认无误，可以发布。",
    ) == [
        "dws",
        "mail",
        "message",
        "reply",
        "--from",
        "derek@example.com",
        "--id",
        "mail-1",
        "--subject",
        "Re: 评奖结果",
        "--content",
        "确认无误，可以发布。",
        "--format",
        "json",
        "--yes",
    ]


def test_send_message_command_keeps_existing_text_without_injecting_at_placeholder():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="<@open-1> 收到（by明哥分身）",
        at_open_dingtalk_ids=["open-1"],
    )

    assert command == [
        "dws",
        "chat",
        "+messages-send",
        "--as",
        "user",
        "--group",
        "cid-1",
        "--title",
        "收到（by明哥分身）",
        "--at-open-dingtalk-ids",
        "open-1",
        "--markdown",
        "<@open-1> 收到（by明哥分身）",
        "--format",
        "json",
        "--yes",
    ]


def test_send_message_command_does_not_emit_stale_at_users_flag():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="收到（by明哥分身）",
        at_users=["user-1"],
    )

    assert "--at-users" not in command
    assert command[command.index("--markdown") + 1] == "收到（by明哥分身）"


def test_send_message_command_uses_open_dingtalk_id_mentions():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="请同步进展",
        at_open_dingtalk_ids=["open-owner-1"],
    )

    assert "--at-users" not in command
    assert command[command.index("--at-open-dingtalk-ids") + 1] == "open-owner-1"
    assert command[command.index("--markdown") + 1] == "<@open-owner-1> 请同步进展"


def test_send_message_command_adds_placeholders_for_structured_group_mentions():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="请同步进展",
        at_open_dingtalk_ids=["open-owner-1"],
        at_open_dingtalk_names=["磊哥"],
    )

    assert command[command.index("--at-open-dingtalk-ids") + 1] == "open-owner-1"
    assert command[command.index("--markdown") + 1] == "<@open-owner-1> 请同步进展"


def test_send_message_command_does_not_duplicate_existing_open_dingtalk_placeholders():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="<@open-owner-1> 请同步进展",
        at_open_dingtalk_ids=["open-owner-1"],
        at_open_dingtalk_names=["磊哥"],
    )

    assert command[command.index("--markdown") + 1] == "<@open-owner-1> 请同步进展"


def test_send_message_command_does_not_duplicate_mentions_already_in_body():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="@ET(张毅倜) 先出方案；@Roy Han(吴婷) 补材料。",
        at_open_dingtalk_ids=["open-et", "open-roy"],
        at_open_dingtalk_names=["ET", "Roy Han"],
    )

    assert command[command.index("--markdown") + 1] == (
        "<@open-et>(张毅倜) 先出方案；<@open-roy>(吴婷) 补材料。"
    )


def test_send_message_command_does_not_replace_a_longer_visible_name():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="@ETC 先出方案。",
        at_open_dingtalk_ids=["open-et"],
        at_open_dingtalk_names=["ET"],
    )

    assert command[command.index("--markdown") + 1] == "<@open-et> @ETC 先出方案。"


def test_direct_send_message_ignores_open_dingtalk_id_mentions_without_group_at_flag():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id=None,
        text="请同步进展",
        at_open_dingtalk_ids=["open-owner-1"],
        user_id="owner-1",
    )

    assert "--at-open-dingtalk-ids" not in command
    assert command[command.index("--markdown") + 1] == "请同步进展"


def test_send_message_command_supports_title_override():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text=(
            "收到\n\n"
            "反馈：[👍 有帮助](https://feedback.example.com/up)"
            "｜[👎 需改进](https://feedback.example.com/down)"
        ),
        title="收到",
    )

    assert command[command.index("--title") + 1] == "收到"
    assert "https://feedback.example.com/up" in command[command.index("--markdown") + 1]


def test_send_message_command_supports_direct_user_target():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id=None,
        text="收到（by明哥分身）",
        user_id="user-1",
    )

    assert command == [
        "dws",
        "chat",
        "+messages-send",
        "--as",
        "user",
        "--user",
        "user-1",
        "--title",
        "收到（by明哥分身）",
        "--markdown",
        "收到（by明哥分身）",
        "--format",
        "json",
        "--yes",
    ]


def test_oa_approval_action_command_maps_review_action_to_dws_command():
    client = DwsClient(dws_bin="dws")

    approve = client.build_oa_approval_action_command(
        process_instance_id="proc-1",
        task_id="task-1",
        action="通过",
        remark="同意。",
    )
    reject = client.build_oa_approval_action_command(
        process_instance_id="proc-1",
        task_id="task-1",
        action="拒绝",
        remark="材料不符合规则，拒绝。",
    )

    assert approve == [
        "dws",
        "oa",
        "approval",
        "approve",
        "--instance-id",
        "proc-1",
        "--task-id",
        "task-1",
        "--remark",
        "同意。",
        "--format",
        "json",
        "--yes",
    ]
    assert reject == [
        "dws",
        "oa",
        "approval",
        "reject",
        "--instance-id",
        "proc-1",
        "--task-id",
        "task-1",
        "--remark",
        "材料不符合规则，拒绝。",
        "--format",
        "json",
        "--yes",
    ]


def test_oa_approval_action_command_does_not_map_return_to_reject():
    client = DwsClient(dws_bin="dws")

    with pytest.raises(ValueError, match="distinct OA return action"):
        client.build_oa_approval_action_command(
            process_instance_id="proc-1",
            task_id="task-1",
            action="退回",
            remark="请补材料。",
        )


def test_oa_approval_comment_command_uses_stable_oa_comment_command():
    client = DwsClient(dws_bin="dws")

    assert client.build_oa_approval_comment_command(
        process_instance_id="proc-1",
        text="请补充预算来源和项目归属后重新提交。",
    ) == [
        "dws",
        "oa",
        "approval",
        "oa-comments",
        "--instance-id",
        "proc-1",
        "--content",
        "请补充预算来源和项目归属后重新提交。",
        "--format",
        "json",
        "--yes",
    ]


def test_oa_revert_activities_and_revert_task_commands_match_dws_v1_0_52():
    client = DwsClient(dws_bin="dws")

    assert client.build_oa_revert_activities_command("task-1") == [
        "dws", "oa", "approval", "revert-activities",
        "--task-id", "task-1", "--format", "json",
    ]
    assert client.build_oa_revert_task_command(
        process_instance_id="proc-1",
        task_id="task-1",
        target_activity_id="activity-1",
        revert_action="REVERT_FOR_RESUBMIT",
        remark="请补充材料",
    ) == [
        "dws", "oa", "approval", "revert-task",
        "--instance-id", "proc-1",
        "--task-id", "task-1",
        "--target-activity-id", "activity-1",
        "--action", "REVERT_FOR_RESUBMIT",
        "--remark", "请补充材料",
        "--format", "json", "--yes",
    ]


def test_list_pending_oa_approvals_default_page_size_is_dingtalk_maximum():
    command = DwsClient(dws_bin="dws").build_list_pending_oa_approvals_command()

    assert command[command.index("--limit") + 1] == "20"
    assert "--start" not in command
    assert "--end" not in command


def test_list_pending_oa_approvals_command_and_parser():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_pending_oa_approvals_command(
        page=2,
        size=10,
        start="2026-07-20T00:00:00+08:00",
        end="2026-07-27T23:59:59+08:00",
    )
    approvals = DwsClient.parse_pending_oa_approvals(
        {
            "result": {
                "list": [
                    {
                        "processInstanceId": "proc-1",
                        "processInstanceTitle": "刘瑞安提交的录用申请",
                        "processName": "录用申请",
                    }
                ]
            }
        }
    )

    assert command == [
        "dws",
        "oa",
        "approval",
        "list-pending",
        "--start",
        "2026-07-20T00:00:00+08:00",
        "--end",
        "2026-07-27T23:59:59+08:00",
        "--page",
        "2",
        "--limit",
        "10",
        "--format",
        "json",
    ]
    assert approvals == [
        DwsOaApprovalCandidate(
            process_instance_id="proc-1",
            title="刘瑞安提交的录用申请",
            process_name="录用申请",
        )
    ]


def test_list_pending_oa_approvals_normalizes_host_timezone_to_dingtalk_date():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_pending_oa_approvals_command(
        start="2025-10-16T23:07:51-07:00",
        end="2026-10-16T23:07:51-07:00",
    )

    assert command[command.index("--start") + 1] == "2025-10-17T14:07:51+08:00"
    assert command[command.index("--end") + 1] == "2026-10-17T14:07:51+08:00"


def test_parse_pending_oa_approvals_reads_the_values_key_dws_returns():
    """`oa approval list-pending` returns its rows under `result.values`.

    Missing this key made the scanner see an empty pending queue on every run
    while DingTalk still showed the approvals waiting.
    """

    approvals = DwsClient.parse_pending_oa_approvals(
        {
            "errorCode": 0,
            "result": {
                "hasMore": False,
                "values": [
                    {
                        "processInstanceId": "eambfZbMQ6mMEoYWfXTJsg0364",
                        "title": "宋述提交的劳动合同续签申请",
                        "status": "RUNNING",
                        "taskId": "102838815583",
                    }
                ],
            },
        }
    )

    assert approvals == [
        DwsOaApprovalCandidate(
            process_instance_id="eambfZbMQ6mMEoYWfXTJsg0364",
            title="宋述提交的劳动合同续签申请",
            process_name="",
                task_id="102838815583",
        )
    ]


def test_parse_pending_oa_approvals_accepts_process_instance_list():
    approvals = DwsClient.parse_pending_oa_approvals(
        {
            "result": {
                "processInstanceList": [
                    {
                        "processInstanceId": "proc-1",
                        "processInstanceTitle": "郑威格提交的项目立项全流程（第三曲线）",
                        "processName": "项目立项全流程（第三曲线）",
                    }
                ]
            }
        }
    )

    assert approvals == [
        DwsOaApprovalCandidate(
            process_instance_id="proc-1",
            title="郑威格提交的项目立项全流程（第三曲线）",
            process_name="项目立项全流程（第三曲线）",
        )
    ]


def test_reply_message_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_reply_message_command(
        conversation_id="cid-1",
        ref_message_id="msg-1",
        ref_sender_open_dingtalk_id="open-1",
        text="收到（by明哥分身）",
        at_users=["user-1", "user-2"],
    )

    assert command == [
        "dws",
        "chat",
        "+messages-reply",
        "--group",
        "cid-1",
        "--ref-msg-id",
        "msg-1",
        "--ref-sender",
        "open-1",
        "--content",
        "收到（by明哥分身）",
        "--format",
        "json",
        "--yes",
    ]


def test_send_reply_to_trigger_prefers_native_reply_over_group_at_send():
    client = RecordingDwsClient({"success": True})
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="CEO-2 管理群",
        single_chat=False,
        unread_point=1,
    )
    trigger = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="CEO-2 管理群",
        single_chat=False,
        sender_name="Riley",
        sender_open_dingtalk_id="open-lily",
        create_time="2026-06-09 09:00:00",
        content="@Derek Zen(磊哥) 看一下",
    )

    client.send_reply_to_trigger(
        conversation,
        trigger,
        "@ET(张毅倜) 先出方案。",
        at_open_dingtalk_ids=["open-et"],
        at_open_dingtalk_names=["ET"],
    )

    expected = [
        [
            "dws",
            "chat",
            "+messages-reply",
            "--group",
            "cid-1",
            "--ref-msg-id",
            "msg-1",
            "--ref-sender",
            "open-lily",
            "--content",
            " @ET(张毅倜) 先出方案。",
            "--format",
            "json",
            "--yes",
        ]
    ]

    assert client.commands == [[*expected[0], "--dry-run"], expected[0]]


def test_send_reply_to_trigger_chunks_splits_long_text_and_extracts_recall_key():
    client = SequenceRecordingDwsClient(
        [
            {"result": {"processQueryKey": "recall-1"}},
            {"result": {"processQueryKey": "recall-2"}},
        ]
    )
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="CEO-2 管理群",
        single_chat=False,
        unread_point=1,
    )
    trigger = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="CEO-2 管理群",
        single_chat=False,
        sender_name="Riley",
        sender_open_dingtalk_id="open-lily",
        create_time="2026-06-09 09:00:00",
        content="@Derek Zen(磊哥) 看一下",
    )

    result = client.send_reply_to_trigger_chunks(
        conversation,
        trigger,
        "第一段" * 500 + "\n\n" + "第二段" * 500,
        at_users=["user-lily"],
    )

    assert len(result["chunks"]) == 2
    assert result["chunks"][0]["text"].startswith("【1/2】")
    assert DwsClient.extract_recall_key(result) == "recall-1"
    assert len(client.commands) == 4
    assert client.commands[0] == [*client.commands[1], "--dry-run"]
    assert client.commands[2] == [*client.commands[3], "--dry-run"]
    first_text = client.commands[1][client.commands[1].index("--content") + 1]
    second_text = client.commands[3][client.commands[3].index("--content") + 1]
    assert first_text.startswith("【1/2】")
    assert second_text.startswith("【2/2】")
    assert "--at-user-ids" not in client.commands[3]


def test_a_quote_reply_carries_markdown_as_is():
    """Derek, 2026-09-25: a native quote reply renders Markdown in the client.

    The DWS help says personal quote replies are plain text; a test reply in
    Derek's own chat rendered the heading, bold, inline code and both lists.
    So replies stay native quotes and the body goes through unchanged.
    """
    client = DwsClient(dws_bin="dws")
    body = "## 结论\n\n**先出方案**。\n- 张三：周五前\n- 李四：下周一"

    command = client.build_reply_message_command(
        conversation_id="cid-1",
        ref_message_id="msg-1",
        ref_sender_open_dingtalk_id="open-1",
        text=body,
    )

    assert command[2] == "+messages-reply"
    assert command[command.index("--content") + 1] == body


def test_send_message_title_uses_reply_body_after_fake_quote():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id=None,
        text=(
            "> Phina: 请根据这篇大纲来判断，这篇文章是在单纯地讲...\n\n"
            "不算单纯讲道理，它已经有比较清楚的业务场景、痛点拆解和解决路径。"
        ),
        user_id="user-1",
    )

    assert command[command.index("--title") + 1] == (
        "不算单纯讲道理，它已经有比较清楚的业务场景..."
    )


def test_create_doc_comment_command_uses_doc_comment_create():
    client = DwsClient(dws_bin="dws")

    command = client.build_create_doc_comment_command("https://example.com/doc", "处理结果")

    assert command == [
        "dws",
        "doc",
        "comment",
        "create",
        "--node",
        "https://example.com/doc",
        "--content",
        "处理结果",
        "--format",
        "json",
        "--yes",
    ]


def test_send_message_escapes_at_prefixed_title_for_dws_cli():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text=(
            "> 孙伟: 我在本地分支改了\n\n"
            "<@user-1> @孙伟 明白，先把 diff 发出来。"
        ),
        at_users=["user-1"],
    )

    assert command[command.index("--title") + 1] == "回复：@孙伟 明白，先把 diff 发出来。"
    assert command[command.index("--markdown") + 1].startswith("> 孙伟")
    assert "<@user-1> @孙伟" in command[command.index("--markdown") + 1]


def test_send_message_escapes_at_prefixed_text_for_dws_cli():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id="cid-1",
        text="@孙伟 明白，先把 diff 发出来。",
    )

    assert command[command.index("--title") + 1].startswith("回复：@")
    assert command[command.index("--markdown") + 1].startswith(" @")


def test_build_list_all_messages_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_all_messages_command(
        start="2026-06-30 15:00:00",
        end="2026-06-30 15:30:00",
        limit=100,
        cursor="cursor-1",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "list-all",
        "--start",
        "2026-06-30 15:00:00",
        "--end",
        "2026-06-30 15:30:00",
        "--limit",
        "100",
        "--cursor",
        "cursor-1",
        "--format",
        "json",
    ]


def test_build_list_all_messages_command_uses_dws_managed_pagination():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_all_messages_command(
        start="2026-06-30 15:00:00",
        end="2026-06-30 15:30:00",
        limit=100,
        page_all=True,
        page_limit=3,
        page_delay=0,
    )

    assert command[-5:] == [
        "--page-all",
        "--page-limit",
        "3",
        "--page-delay",
        "0",
    ]


def test_build_send_message_by_bot_command_shape():
    client = DwsClient(dws_bin="dws", ding_robot_code="robot-code")

    command = client.build_send_message_by_bot_command(
        text="你好",
        user_ids=["user-1"],
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "send-by-bot",
        "--robot-code",
        "robot-code",
        "--users",
        "user-1",
        "--title",
        "你好",
        "--text",
        "你好",
        "--format",
        "json",
        "--yes",
    ]


def test_send_direct_message_by_bot_uses_short_title():
    class CapturingDwsClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws", ding_robot_code="robot-code")
            self.commands = []

        def run_json(self, command):
            self.commands.append(command)
            return {"success": True}

    client = CapturingDwsClient()

    result = client.send_direct_message_by_bot(
        "user-1",
        "你好，有事你说。\n\n反馈：[👍 有帮助](https://feedback.example.com/up)",
    )

    command = client.commands[0]
    assert result == {"success": True}
    assert command[command.index("--title") + 1] == "回复"
    assert command[command.index("--text") + 1].startswith("你好，有事你说。")


def test_read_robot_direct_messages_filters_configured_bot_chat(monkeypatch):
    monkeypatch.setenv("CEO_AGENT_NAMES", "磊哥")
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)

    class FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return cls(2026, 6, 30, 15, 30, 0, tzinfo=tz)

    monkeypatch.setattr(dws_client, "datetime", FixedDatetime)
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "bots": [
                        {
                            "name": "磊哥",
                            "botOpenDingTalkId": "bot-open-1",
                        }
                    ]
                }
            },
            {
                "result": {
                    "conversationMessagesList": [
                        {
                            "openConversationId": "cid-bot",
                            "singleChat": True,
                            "title": "磊哥",
                            "messages": [
                                {
                                    "openConversationId": "cid-bot",
                                    "openMessageId": "msg-user",
                                    "sender": "磊哥",
                                    "senderOpenDingTalkId": "user-open-1",
                                    "createTime": "2026-06-30 15:29:17",
                                    "content": "hi",
                                },
                                {
                                    "openConversationId": "cid-bot",
                                    "openMessageId": "msg-bot",
                                    "sender": "磊哥",
                                    "senderOpenDingTalkId": "bot-open-1",
                                    "createTime": "2026-06-30 15:29:20",
                                    "content": "bot reply",
                                },
                            ],
                        },
                        {
                            "openConversationId": "cid-other",
                            "singleChat": True,
                            "title": "张静",
                            "messages": [
                                {
                                    "openConversationId": "cid-other",
                                    "openMessageId": "msg-other",
                                    "sender": "磊哥",
                                    "senderOpenDingTalkId": "user-open-1",
                                    "createTime": "2026-06-30 15:29:30",
                                    "content": "普通私聊",
                                }
                            ],
                        },
                    ],
                    "hasMore": False,
                }
            },
        ]
    )

    messages = client.read_robot_direct_messages(lookback_minutes=30)

    assert [message.open_message_id for message in messages] == ["msg-user"]
    assert messages[0].raw_payload["ceo_agent_source"] == "robot_direct"
    assert messages[0].raw_payload["robot_open_dingtalk_ids"] == ["bot-open-1"]
    assert client.commands[0][:5] == ["dws", "chat", "bot", "find", "--query"]
    assert client.commands[1][:4] == ["dws", "chat", "message", "list-all"]
    assert client.commands[1][-5:] == [
        "--page-all",
        "--page-limit",
        "3",
        "--page-delay",
        "0",
    ]


def test_recall_bot_message_command_shape():
    client = DwsClient(dws_bin="dws", ding_robot_code="robot-code")

    command = client.build_recall_bot_message_command(
        conversation_id="cid-1",
        process_query_key="key-1",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "recall-by-bot",
        "--robot-code",
        "robot-code",
        "--group",
        "cid-1",
        "--keys",
        "key-1",
        "--format",
        "json",
        "--yes",
    ]


def test_recall_message_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_recall_message_command(
        conversation_id="cid-1",
        message_id="msg-1",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "recall",
        "--conversation-id",
        "cid-1",
        "--msg-id",
        "msg-1",
        "--format",
        "json",
        "--yes",
    ]


def test_add_message_emoji_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_add_message_emoji_command(
        conversation_id="cid-1",
        message_id="msg-1",
        emoji="👍",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "add-emoji",
        "--group",
        "cid-1",
        "--msg-id",
        "msg-1",
        "--emoji",
        "👍",
        "--format",
        "json",
        "--yes",
    ]


def test_add_message_emoji_command_strips_square_brackets():
    client = DwsClient(dws_bin="dws")

    command = client.build_add_message_emoji_command(
        conversation_id="cid-1",
        message_id="msg-1",
        emoji="[👍]",
    )

    assert command[command.index("--emoji") + 1] == "👍"


def test_add_message_text_emotion_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_add_message_text_emotion_command(
        conversation_id="cid-1",
        message_id="msg-1",
        text="收到",
        emotion_id="emotion-1",
        emotion_name="收到",
        background_id="bg-1",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "add-text-emotion",
        "--group",
        "cid-1",
        "--msg-id",
        "msg-1",
        "--text",
        "收到",
        "--emotion-id",
        "emotion-1",
        "--emotion-name",
        "收到",
        "--background-id",
        "bg-1",
        "--format",
        "json",
        "--yes",
    ]


def test_create_message_text_emotion_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_create_message_text_emotion_command(
        text="我去摇人",
        emotion_name="我去摇人",
        background_id="im_bg_5",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "create-text-emotion",
        "--text",
        "我去摇人",
        "--emotion-name",
        "我去摇人",
        "--background-id",
        "im_bg_5",
        "--format",
        "json",
        "--yes",
    ]


def test_recall_bot_message_requires_robot_code():
    client = DwsClient(dws_bin="dws")

    with pytest.raises(DwsError, match="DING robot code is not configured"):
        client.build_recall_bot_message_command("cid-1", "key-1")


def test_extract_recall_key_from_send_result():
    assert (
        DwsClient.extract_recall_key(
            {"result": {"processQueryKey": "key-1"}}
        )
        == "key-1"
    )
    assert (
        DwsClient.extract_recall_key(
            {"result": {"processQueryKeys": ["key-2"]}}
        )
        == "key-2"
    )
    assert DwsClient.extract_recall_key({"result": {"open_taskId": "task-1"}}) == ""


def test_parse_unread_conversations_response():
    payload = {
        "success": True,
        "result": {
            "conversations": [
                {
                    "openConversationId": "cid-1",
                    "title": "Friday",
                    "singleChat": False,
                    "unreadPoint": 3,
                    "notificationOff": 0,
                    "lastMsgCreateAt": 1778666181403,
                    "userId": "user-1",
                    "openDingTalkId": "open-1",
                }
            ]
        },
    }

    conversations = DwsClient.parse_unread_conversations(payload)

    assert conversations == [
        DingTalkConversation(
            open_conversation_id="cid-1",
            title="Friday",
            single_chat=False,
            unread_point=3,
            notification_off=False,
            last_message_create_at=1778666181403,
            direct_user_id="user-1",
            direct_open_dingtalk_id="open-1",
        )
    ]


def test_parse_document_search_results_response():
    payload = {
        "documents": [
            {
                "nodeId": "node-1",
                "name": "02_下一步推进建议",
                "extension": "md",
                "contentType": "OTHER",
                "nodeType": "file",
                "docUrl": "https://alidocs.dingtalk.com/i/nodes/node-1",
            },
            {"name": "missing node"},
        ]
    }

    results = DwsClient.parse_document_search_results(payload)

    assert len(results) == 1
    assert results[0].node_id == "node-1"
    assert results[0].name == "02_下一步推进建议"
    assert results[0].extension == "md"
    assert results[0].content_type == "OTHER"
    assert results[0].node_type == "file"
    assert results[0].doc_url == "https://alidocs.dingtalk.com/i/nodes/node-1"


def test_parse_messages_response_keeps_quoted_message():
    payload = {
        "success": True,
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-1",
                    "sender": "Xiaomin张晓民",
                    "senderOpenDingTalkId": "sender-1",
                    "senderUserId": "sender-user-1",
                    "msgType": "text",
                    "createTime": "2026-05-13 15:16:49",
                    "content": "@Alex Chen(明哥) 我和孙伟聊下",
                    "atUserIds": ["principal-user-1", "jun-jie-user-1"],
                    "quotedMessage": {
                        "openMessageId": "msg-0",
                        "content": "这个ACL表看一下",
                        "createTime": "2026-05-13 15:15:14",
                        "sender": "null",
                    },
                }
            ]
        },
    }

    messages = DwsClient.parse_messages(
        payload, conversation_title="Friday", single_chat=False
    )

    assert messages[0] == DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=False,
        sender_name="Xiaomin张晓民",
        sender_open_dingtalk_id="sender-1",
        sender_user_id="sender-user-1",
        message_type="text",
        create_time="2026-05-13 15:16:49",
        content="@Alex Chen(明哥) 我和孙伟聊下",
        mentioned_user_ids=["principal-user-1", "jun-jie-user-1"],
        quoted_message_id="msg-0",
        quoted_content="这个ACL表看一下",
        raw_payload=payload["result"]["messages"][0],
    )


def test_calendar_invite_from_message_parses_structured_calendar_payload():
    client = DwsClient(dws_bin="dws")
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="Avery",
        create_time="2026-05-13 15:16:49",
        content="[日程]",
        message_type="calendar",
        raw_payload={
            "calendarEvent": {
                "eventId": "event-1",
                "summary": "客户升级问题决策",
                "start": {"dateTime": "2026-05-14T10:00:00+08:00"},
                "end": {"dateTime": "2026-05-14T11:00:00+08:00"},
                "description": "客户 CEO 会参加，需要 Alex 决策。",
                "organizer": {"displayName": "Avery"},
            }
        },
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.event_id == "event-1"
    assert event.title == "客户升级问题决策"
    assert event.start_time == "2026-05-14T10:00:00+08:00"
    assert event.end_time == "2026-05-14T11:00:00+08:00"
    assert event.description == "客户 CEO 会参加，需要 Alex 决策。"
    assert event.organizer == "Avery"


def test_calendar_invite_from_message_parses_calendar_comments():
    client = DwsClient(dws_bin="dws")
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="Avery",
        create_time="2026-05-13 15:16:49",
        content="[日程]",
        message_type="calendar",
        raw_payload={
            "calendarEvent": {
                "eventId": "event-1",
                "summary": "客户升级问题决策",
                "start": {"dateTime": "2026-05-14T10:00:00+08:00"},
                "end": {"dateTime": "2026-05-14T11:00:00+08:00"},
                "description": "客户 CEO 会参加，需要 Alex 决策。",
                "organizer": {"displayName": "Avery"},
                "commentList": [
                    {
                        "creator": {"displayName": "Avery"},
                        "content": "请会前看完客户升级材料。",
                    },
                    "补充：客户希望当天定方案。",
                ],
            }
        },
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.comments == [
        "Avery: 请会前看完客户升级材料。",
        "补充：客户希望当天定方案。",
    ]


def test_calendar_invite_from_message_accepts_nested_event_without_event_id():
    client = DwsClient(dws_bin="dws")
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="Avery",
        create_time="2026-05-13 15:16:49",
        content="[日程]",
        message_type="calendar",
        raw_payload={
            "schedule": {
                "title": "客户升级问题决策",
                "startTime": "2026-05-14T10:00:00+08:00",
                "endTime": "2026-05-14T11:00:00+08:00",
                "description": "客户 CEO 会参加，需要 Alex 决策。",
            }
        },
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.event_id == ""
    assert event.title == "客户升级问题决策"
    assert event.start_time == "2026-05-14T10:00:00+08:00"
    assert event.end_time == "2026-05-14T11:00:00+08:00"


def test_calendar_invite_from_message_fetches_detail_from_calendar_link():
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "id": "event-1",
                "summary": "国寿Demo思路",
                "start": {"dateTime": "2026-05-30T14:00:00+08:00"},
                "end": {"dateTime": "2026-05-30T15:00:00+08:00"},
                "description": "需要 Alex 参与 Demo 判断。",
                "organizer": {"displayName": "吴婷"},
                "created": 1780045392000,
                "updated": 1780046750260,
                "attendees": [
                    {
                        "displayName": "明哥",
                        "responseStatus": "needsAction",
                        "self": True,
                    }
                ],
                "status": "confirmed",
            },
        }
    )
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="吴婷",
        single_chat=True,
        sender_name="吴婷",
        create_time="2026-05-29 17:26:25",
        content=(
            "好的明哥\n"
            "dingtalk://dingtalkclient/action/open_mini_app?"
            "page=pages%2Fdetail%2Findex%3FuniqueId%3Devent-1%26recurrenceId%3D"
        ),
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.event_id == "event-1"
    assert event.title == "国寿Demo思路"
    assert event.description == "需要 Alex 参与 Demo 判断。"
    assert event.attendees == ["明哥"]
    assert event.self_response_status == "needsAction"
    assert event.status == "confirmed"
    assert event.created_ms == 1780045392000
    assert event.updated_ms == 1780046750260
    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "get",
            "--id",
            "event-1",
            "--format",
            "json",
        ]
    ]


def test_calendar_invite_from_message_uses_recurring_instance_id():
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "id": "event-1_1788931800000",
                "summary": "大模型数据项目站会",
                "start": {"dateTime": "2026-09-09T13:30:00+08:00"},
                "end": {"dateTime": "2026-09-09T14:30:00+08:00"},
            },
        }
    )
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="吴婷",
        single_chat=True,
        sender_name="吴婷",
        create_time="2026-09-08 17:00:00",
        content=(
            "明天站会讨论\n"
            "dingtalk://dingtalkclient/action/open_mini_app?"
            "page=pages%2Fdetail%2Findex%3FuniqueId%3Devent-1"
            "%26recurrenceId%3D1788931800000"
        ),
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.event_id == "event-1_1788931800000"
    assert client.commands[0][5] == "event-1_1788931800000"


def test_calendar_invite_preserves_wrapped_link_unique_id_for_lookup():
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "id": "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09_1792467000000",
                "summary": "Recurring event",
                "start": {"dateTime": "2026-11-19T10:00:00+08:00"},
                "end": {"dateTime": "2026-11-19T10:30:00+08:00"},
            },
        }
    )
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="吴婷",
        single_chat=True,
        sender_name="吴婷",
        create_time="2026-11-11 16:41:45",
        content=(
            "dingtalk://dingtalkclient/action/open_mini_app?"
            "page=pages%2Fdetail%2Findex%3FuniqueId%3D"
            "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09%26recurrenceId%3D1792467000000"
        ),
    )

    event = client.calendar_invite_from_message(message)

    assert event is not None
    assert event.event_id == "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09_1792467000000"
    assert client.commands[0][5] == "djUwYzZvZEFUVTU2Z3dYbjBaZVZEZz09_1792467000000"


def test_get_calendar_event_returns_none_when_detail_is_unavailable():
    class CalendarDetailUnavailableClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")
            self.commands: list[list[str]] = []

        def run_json(self, command: list[str]):
            self.commands.append(command)
            raise DwsError(
                "dws command failed with exit code 1; "
                "command=dws calendar event get --id event-1 --format json; "
                'stderr={"error.code": 1, "error.message": '
                '"business error: success=false"}',
                code="1",
            )

    client = CalendarDetailUnavailableClient()

    assert client.get_calendar_event("event-1") is None
    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "get",
            "--id",
            "event-1",
            "--format",
            "json",
        ]
    ]


def test_get_calendar_event_returns_none_for_missing_event_business_error():
    class CalendarEventMissingClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")
            self.commands: list[list[str]] = []

        def _run_cli_process(self, command: list[str], **_kwargs):
            self.commands.append(command)
            return subprocess.CompletedProcess(
                command,
                1,
                "",
                '{"error.code": 1, "error.message": "Event not exist.", '
                '"error.reason": "business_error"}',
            )

    client = CalendarEventMissingClient()

    assert client.get_calendar_event("event-1") is None
    assert client.commands == [
        ["dws", "calendar", "event", "get", "--id", "event-1", "--format", "json"]
    ]


def test_get_calendar_event_returns_none_for_missing_event_business_error_with_exclamation():
    class CalendarEventMissingClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")

        def _run_cli_process(self, command: list[str], **_kwargs):
            return subprocess.CompletedProcess(
                command,
                1,
                "",
                '{"error.code": 1, "error.message": "Event not exist!", '
                '"error.reason": "business_error"}',
            )

    assert CalendarEventMissingClient().get_calendar_event("event-1") is None


def test_get_calendar_event_returns_none_for_invalid_event_id():
    class InvalidEventIdClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")

        def run_json(self, command: list[str]):
            raise DwsError(
                "dws command failed with exit code 1; "
                "command=dws calendar event get --id event-1 --format json; "
                'code=1; stderr={"error.code": 1, "error.message": '
                '"code: 300014, developerMessage: Invalid EventId.", '
                '"error.reason": "business_error"}',
                code="1",
            )

    assert InvalidEventIdClient().get_calendar_event("event-1") is None


def test_get_calendar_event_returns_none_for_unretrievable_event_322000():
    class UnretrievableEventClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")

        def run_json(self, command: list[str]):
            raise DwsError(
                "dws command failed with exit code 1; "
                "command=dws calendar event get --id event-1_1793863800000 "
                "--format json; "
                'code=1; stderr={"error.code": 1, "error.message": '
                '"code: 322000, developerMessage: 322000", '
                '"error.reason": "business_error"}',
                code="1",
            )

    assert UnretrievableEventClient().get_calendar_event("event-1_1") is None


def test_get_calendar_event_returns_none_for_deleted_event():
    class DeletedEventClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")

        def run_json(self, command: list[str]):
            raise DwsError(
                "dws command failed with exit code 1; "
                "command=dws calendar event get --id event-1 --format json; "
                'code=1; stderr={"error.code": 1, "error.message": '
                '"Event not exist.", "error.reason": "business_error"}',
                code="1",
            )

    assert DeletedEventClient().get_calendar_event("event-1") is None


def test_get_calendar_event_parses_real_nested_result_data_event():
    client = RecordingDwsClient(
        {
            "ok": True,
            "result": {
                "data": {
                    "event": {
                        "eventId": 123456,
                        "summary": "Strategy review",
                        "start": {"dateTime": "2026-07-21T10:00:00+08:00"},
                        "end": {"dateTime": "2026-07-21T11:00:00+08:00"},
                        "selfResponseStatus": "tentative",
                    }
                }
            },
        }
    )

    event = client.get_calendar_event("123456")

    assert event is not None
    assert event.event_id == "123456"
    assert event.self_response_status == "tentative"


def test_calendar_invite_from_message_returns_none_for_unavailable_event_detail():
    class CalendarDetailUnavailableClient(DwsClient):
        def run_json(self, command: list[str]):
            raise DwsError(
                "dws command failed with exit code 1; "
                "command=dws calendar event get --id event-1 --format json; "
                'stderr={"error.code": 1, "error.message": '
                '"business error: success=false"}',
                code="1",
            )

    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="吴婷",
        single_chat=True,
        sender_name="吴婷",
        create_time="2026-05-29 17:26:25",
        content=(
            "好的明哥\n"
            "dingtalk://dingtalkclient/action/open_mini_app?"
            "page=pages%2Fdetail%2Findex%3FuniqueId%3Devent-1%26recurrenceId%3D"
        ),
    )

    assert CalendarDetailUnavailableClient(dws_bin="dws").calendar_invite_from_message(
        message
    ) is None


def test_list_calendar_events_uses_dws_calendar_event_list():
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "events": [
                    {
                        "id": "event-1",
                        "title": "产品周会",
                        "startTime": "2026-05-14T10:30:00+08:00",
                        "endTime": "2026-05-14T11:30:00+08:00",
                        "description": "固定例会",
                    }
                ]
            },
        }
    )

    events = client.list_calendar_events(
        "2026-05-14T10:00:00+08:00",
        "2026-05-14T11:00:00+08:00",
    )

    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "list",
            "--start",
            "2026-05-14T10:00:00+08:00",
            "--end",
            "2026-05-14T11:00:00+08:00",
            "--format",
            "json",
        ]
    ]
    assert len(events) == 1
    assert events[0].event_id == "event-1"
    assert events[0].title == "产品周会"
    assert events[0].description == "固定例会"


def test_list_calendar_events_page_preserves_pagination_metadata():
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "events": [
                    {
                        "id": "event-1",
                        "title": "产品周会",
                        "startTime": "2026-05-14T10:30:00+08:00",
                        "endTime": "2026-05-14T11:30:00+08:00",
                    }
                ],
                "hasMore": True,
                "nextCursor": "cursor-2",
            },
        }
    )

    page = client.list_calendar_events_page(
        start="2026-05-14T10:00:00+08:00",
        end="2026-05-14T12:00:00+08:00",
        limit=50,
        cursor="cursor-1",
    )

    assert page["has_more"] is True
    assert page["next_cursor"] == "cursor-2"
    assert [event.event_id for event in page["events"]] == ["event-1"]
    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "list",
            "--start",
            "2026-05-14T10:00:00+08:00",
            "--end",
            "2026-05-14T12:00:00+08:00",
            "--limit",
            "50",
            "--cursor",
            "cursor-1",
            "--format",
            "json",
        ]
    ]


@pytest.mark.parametrize(
    ("pagination_fields", "expected_has_more"),
    [
        ({}, None),
        ({"hasMore": "false", "nextCursor": "cursor-2"}, "false"),
        ({"hasMore": 0, "nextCursor": "cursor-2"}, 0),
    ],
)
def test_list_calendar_events_page_preserves_invalid_has_more_for_validation(
    pagination_fields, expected_has_more
):
    client = RecordingDwsClient(
        {
            "success": True,
            "result": {
                "events": [],
                **pagination_fields,
            },
        }
    )

    page = client.list_calendar_events_page(
        start="2026-05-14T10:00:00+08:00",
        end="2026-05-14T12:00:00+08:00",
    )

    assert page["has_more"] == expected_has_more


def test_list_calendar_events_page_does_not_fallback_to_top_level_pagination():
    client = RecordingDwsClient(
        {
            "events": [],
            "hasMore": False,
            "nextCursor": "top-level-cursor",
        }
    )

    page = client.list_calendar_events_page(
        start="2026-05-14T10:00:00+08:00",
        end="2026-05-14T12:00:00+08:00",
    )

    assert page["has_more"] is None
    assert page["next_cursor"] is None


def test_parse_calendar_events_preserves_live_attendee_details():
    events = DwsClient.parse_calendar_events(
        {
            "result": {
                "events": [
                    {
                        "id": "event-1",
                        "title": "上线评审",
                        "status": "confirmed",
                        "start": {"dateTime": "2026-07-14T19:45:00+08:00"},
                        "end": {"dateTime": "2026-07-14T21:30:00+08:00"},
                        "attendees": [
                            {
                                "displayName": "Derek",
                                "self": True,
                                "responseStatus": "accepted",
                                "userId": "u-derek",
                                "openDingTalkId": "open-derek",
                            },
                            {
                                "displayName": "A",
                                "self": False,
                                "responseStatus": "accepted",
                            },
                        ],
                    }
                ]
            }
        }
    )

    assert events[0].attendees == ["Derek", "A"]
    assert [detail.model_dump() for detail in events[0].attendee_details] == [
        {
            "display_name": "Derek",
            "is_self": True,
            "response_status": "accepted",
            "user_id": "u-derek",
            "open_dingtalk_id": "open-derek",
        },
        {
            "display_name": "A",
            "is_self": False,
            "response_status": "accepted",
            "user_id": "",
            "open_dingtalk_id": "",
        },
    ]


def test_respond_calendar_event_uses_mcp_calendar_respond():
    client = RecordingDwsClient({"success": True})

    result = client.respond_calendar_event("event-1", "accepted")

    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "respond",
            "--id",
            "event-1",
            "--status",
            "accepted",
            "--format",
            "json",
            "--yes",
        ]
    ]
    assert result == {"success": True}


def test_update_calendar_event_description_uses_calendar_event_update():
    client = RecordingDwsClient({"success": True})

    result = client.update_calendar_event_description("event-1", "会议总结")

    assert client.commands == [
        [
            "dws",
            "calendar",
            "event",
            "update",
            "--id",
            "event-1",
            "--desc",
            "会议总结",
            "--format",
            "json",
        ]
    ]
    assert result == {"success": True}


def test_minutes_permission_request_from_message_parses_structured_payload():
    client = DwsClient(dws_bin="dws")
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="Avery",
        create_time="2026-05-13 15:16:49",
        content="[dingtalk://dingtalkclient/page/flash_minutes_detail?x=1]",
        raw_payload={
            "card": {
                "minutesPermissionRequest": {
                    "uuids": ["minutes-1"],
                    "memberUids": [451416406],
                    "policyId": 3,
                    "roleSubResourceIds": ["OrigContent", "Summary"],
                    "coverPermission": "false",
                }
            }
        },
    )

    request = client.minutes_permission_request_from_message(message)

    assert request == DwsMinutesPermissionRequest(
        uuids=["minutes-1"],
        member_uids=[451416406],
        policy_id=3,
        role_sub_resource_ids=["OrigContent", "Summary"],
        cover_permission=False,
    )


def test_minutes_permission_request_does_not_treat_plain_detail_link_as_request():
    client = DwsClient(dws_bin="dws")
    message = DingTalkMessage(
        open_conversation_id="cid-1",
        open_message_id="msg-1",
        conversation_title="Friday",
        single_chat=True,
        sender_name="Avery",
        create_time="2026-05-13 15:16:49",
        content="[dingtalk://dingtalkclient/page/flash_minutes_detail?minutesId=minutes-1&from=8]",
        raw_payload={
            "content": "[dingtalk://dingtalkclient/page/flash_minutes_detail?minutesId=minutes-1&from=8]"
        },
    )

    assert client.minutes_permission_request_from_message(message) is None


def test_add_minutes_member_permission_uses_canonical_mcp_command():
    client = RecordingDwsClient({"success": True})
    request = DwsMinutesPermissionRequest(
        uuids=["minutes-1"],
        member_uids=[451416406],
        policy_id=3,
        role_sub_resource_ids=["OrigContent", "Summary"],
        cover_permission=False,
    )

    assert client.add_minutes_member_permission(request) == {"success": True}

    assert client.commands == [
        [
            "dws",
            "mcp",
            "minutes",
            "add_member_permission",
            "--uuids",
            "minutes-1",
            "--memberUids",
            "451416406",
            "--policyId",
            "3",
            "--coverPermission",
            "false",
            "--roleSubResourceIds",
            "OrigContent,Summary",
            "--format",
            "json",
            "--yes",
        ]
    ]


def test_build_get_user_profiles_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_get_user_profiles_command(["user-1", "user-2"])

    assert command == [
        "dws",
        "contact",
        "user",
        "get",
        "--ids",
        "user-1,user-2",
        "--format",
        "json",
    ]


def test_parse_user_profiles_response():
    payload = {
        "result": [
            {
                "orgEmployeeModel": {
                    "orgUserId": "user-1",
                    "orgUserName": "张三",
                    "openDingTalkId": "open-1",
                    "orgMasterUserId": "manager-1",
                    "orgMasterDisplayName": "李四",
                    "depts": [
                        {"deptId": "dept-1", "deptName": "产品部"},
                        {"id": "dept-2", "name": "售前解决方案部"},
                    ],
                    "labels": [
                        {"groupName": "职务", "name": "产品负责人"},
                        {"groupName": "岗位", "name": "管理层"},
                    ],
                    "hasSubordinate": True,
                }
            }
        ]
    }

    users = DwsClient.parse_user_profiles(payload)

    assert len(users) == 1
    assert users[0].user_id == "user-1"
    assert users[0].name == "张三"
    assert users[0].open_dingtalk_id == "open-1"
    assert users[0].manager_user_id == "manager-1"
    assert users[0].manager_name == "李四"
    assert users[0].department_ids == {"dept-1", "dept-2"}
    assert users[0].department_names == {"产品部", "售前解决方案部"}
    assert users[0].org_labels == ["职务: 产品负责人", "岗位: 管理层"]
    assert users[0].has_subordinate is True


def test_parse_user_profiles_keeps_search_result_title():
    payload = {
        "result": [
            {
                "userId": "user-1",
                "name": "钱芳",
                "nick": "Avery",
                "openDingTalkId": "open-1",
                "title": "首席人力资源专家兼HRVP",
            }
        ]
    }

    users = DwsClient.parse_user_profiles(payload)

    assert users[0].title == "首席人力资源专家兼HRVP"


def test_get_user_profile_enriches_missing_title_from_contact_search():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": [
                    {
                        "orgEmployeeModel": {
                            "orgUserId": "user-1",
                            "orgUserName": "钱芳",
                        }
                    }
                ]
            },
            {
                "result": [
                    {
                        "userId": "user-1",
                        "name": "钱芳",
                        "title": "首席人力资源专家兼HRVP",
                    }
                ]
            },
        ]
    )

    profile = client.get_user_profile("user-1")

    assert profile.title == "首席人力资源专家兼HRVP"
    assert client.commands == [
        client.build_get_user_profiles_command(["user-1"]),
        client.build_search_user_command("钱芳"),
    ]


def test_dws_error_treats_missing_agent_code_as_authorization_not_login():
    error = DwsError(
        "dws command failed with exit code 4; code=AGENT_CODE_NOT_EXISTS",
        code=DwsError.AGENT_CODE_NOT_EXISTS_CODE,
    )

    assert error.needs_authorization is True
    assert error.needs_login is False


def test_dws_error_treats_keychain_access_token_failure_as_login_required():
    error = DwsError(
        "resolve access token: load from keychain: "
        "read DEK from macOS Keychain: exit status 152",
        code="5",
    )

    assert error.needs_login is True


def test_get_user_profile_keeps_base_profile_when_title_enrichment_needs_agent_code():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": [
                    {
                        "orgEmployeeModel": {
                            "orgUserId": "user-1",
                            "orgUserName": "蔡琳",
                        }
                    }
                ]
            },
            DwsError(
                "dws command failed with exit code 4; code=AGENT_CODE_NOT_EXISTS",
                code=DwsError.AGENT_CODE_NOT_EXISTS_CODE,
            ),
        ]
    )

    profile = client.get_user_profile("user-1")

    assert profile.user_id == "user-1"
    assert profile.name == "蔡琳"
    assert profile.title == ""
    assert client.commands == [
        client.build_get_user_profiles_command(["user-1"]),
        client.build_search_user_command("蔡琳"),
    ]


def test_dws_cli_environment_reuses_the_default_user_pat_scope(monkeypatch):
    monkeypatch.delenv(DWS_AGENT_CODE_ENV, raising=False)
    monkeypatch.delenv("CEO_DWS_AGENT_CODE", raising=False)

    env = DwsClient._cli_environment()

    assert DWS_AGENT_CODE_ENV not in env


def test_dws_cli_environment_preserves_configured_agent_code(monkeypatch):
    monkeypatch.setenv(DWS_AGENT_CODE_ENV, "configured-agent")

    env = DwsClient._cli_environment()

    assert env[DWS_AGENT_CODE_ENV] == "configured-agent"


def test_get_user_profiles_enriches_missing_titles_from_contact_search():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": [
                    {
                        "orgEmployeeModel": {
                            "orgUserId": "user-1",
                            "orgUserName": "钱芳",
                        }
                    },
                    {
                        "orgEmployeeModel": {
                            "orgUserId": "user-2",
                            "orgUserName": "张三",
                            "title": "产品经理",
                        }
                    },
                ]
            },
            {
                "result": [
                    {
                        "userId": "user-1",
                        "name": "钱芳",
                        "title": "首席人力资源专家兼HRVP",
                    }
                ]
            },
        ]
    )

    profiles = client.get_user_profiles(["user-1", "user-2"])

    assert [profile.title for profile in profiles] == [
        "首席人力资源专家兼HRVP",
        "产品经理",
    ]
    assert client.commands == [
        client.build_get_user_profiles_command(["user-1", "user-2"]),
        client.build_search_user_command("钱芳"),
    ]


def test_native_minutes_union_id_uses_official_enterprise_lookup(monkeypatch):
    client = DwsClient()
    responses = {
        "minutes-a": {"errcode": 0, "result": {"userid": "enterprise-a"}},
        "minutes-guest": {"errcode": 60121, "errmsg": "User not found"},
    }
    calls = []

    def read(method, url, payload):
        assert method == "POST"
        assert url.startswith("https://oapi.dingtalk.com/topapi/user/getbyunionid?")
        union_id = payload["unionid"]
        calls.append(union_id)
        return responses[union_id]

    monkeypatch.setattr(client, "_read_dingtalk_app_access_token", lambda: "test-app-token")
    monkeypatch.setattr(client, "_http_json", read)

    assert client.resolve_minutes_speaker_ids(["minutes-a", "minutes-a", "minutes-guest"]) == {
        "minutes-a": "enterprise-a",
    }
    assert calls == ["minutes-a", "minutes-guest"]


def test_resolve_message_sender_uses_sender_user_id_without_search():
    client = RecordingDwsClient(payload={})
    msg = make_message("hi")
    msg.sender_user_id = "sender-user-1"

    assert client.resolve_message_sender(msg) == "sender-user-1"
    assert client.commands == []


def test_resolve_message_sender_matches_unique_open_dingtalk_id():
    payload = {
        "result": [
            {
                "orgEmployeeModel": {
                    "userId": "user-1",
                    "orgUserName": "张三",
                    "openDingTalkId": "open-1",
                }
            },
            {
                "orgEmployeeModel": {
                    "userId": "user-2",
                    "orgUserName": "张三",
                    "openDingTalkId": "open-2",
                }
            },
        ]
    }
    client = RecordingDwsClient(payload)
    msg = make_message("hi")
    msg.sender_user_id = None
    msg.sender_open_dingtalk_id = "open-2"
    msg.sender_name = "张三"

    assert client.resolve_message_sender(msg) == "user-2"


def test_resolve_message_sender_rejects_ambiguous_name_match():
    payload = {
        "result": [
            {"orgEmployeeModel": {"userId": "user-1", "orgUserName": "张三"}},
            {"orgEmployeeModel": {"userId": "user-2", "orgUserName": "张三"}},
        ]
    }
    client = RecordingDwsClient(payload)
    msg = make_message("hi")
    msg.sender_user_id = None
    msg.sender_open_dingtalk_id = None
    msg.sender_name = "张三"

    with pytest.raises(DwsError, match="unique"):
        client.resolve_message_sender(msg)


def test_user_in_manager_chain_follows_direct_managers():
    payloads = [
        {
            "result": [
                {
                    "orgEmployeeModel": {
                        "userId": "subject",
                        "orgMasterUserId": "manager-1",
                    }
                }
            ]
        },
        {
            "result": [
                {
                    "orgEmployeeModel": {
                        "userId": "manager-1",
                        "orgMasterUserId": "manager-2",
                    }
                }
            ]
        },
    ]

    class SequencedDwsClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws")
            self.commands = []

        def run_json(self, command):
            self.commands.append(command)
            return payloads.pop(0)

    client = SequencedDwsClient()

    assert client.user_in_manager_chain("manager-2", "subject") is True


def test_get_user_department_ids_returns_profile_departments():
    payload = {
        "result": [
            {
                "orgEmployeeModel": {
                    "userId": "user-1",
                    "depts": [{"deptId": "dept-1"}],
                }
            }
        ]
    }
    client = RecordingDwsClient(payload)

    assert client.get_user_department_ids("user-1") == {"dept-1"}


def test_get_user_department_ids_errors_when_profile_has_no_departments():
    payload = {
        "result": [
            {
                "orgEmployeeModel": {
                    "userId": "user-1",
                    "depts": [],
                }
            }
        ]
    }
    client = RecordingDwsClient(payload)

    with pytest.raises(DwsError, match="department"):
        client.get_user_department_ids("user-1")


def test_parse_department_ids_accepts_top_level_dept_list():
    payload = {
        "deptList": [
            {"deptId": 59442475, "deptName": "<red>人力资源</red>部"},
            {"deptId": "920067298", "deptName": "<red>人力资源</red>部-行政部"},
        ],
        "hasMore": False,
    }

    assert DwsClient.parse_department_ids(payload) == {"59442475", "920067298"}


def test_list_unread_conversations_high_level_method_uses_command():
    payload = {
        "result": {
            "conversations": [
                {
                    "openConversationId": "cid-1",
                    "title": "Friday",
                    "singleChat": False,
                    "unreadPoint": 3,
                }
            ]
        }
    }
    client = RecordingDwsClient(payload)

    conversations = client.list_unread_conversations(count=50)

    assert client.commands == [
        [
            "dws",
            "chat",
            "message",
            "list-unread-conversations",
            "--count",
            "50",
            "--format",
            "json",
        ]
    ]
    assert conversations[0].open_conversation_id == "cid-1"


def test_read_recent_messages_high_level_method_uses_group_command(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    last_message_create_at = 1778666181403
    expected_time = datetime.fromtimestamp(
        last_message_create_at / 1000,
        tz=TEST_LOCAL_TZ,
    ) + timedelta(seconds=1)
    expected_time = expected_time.strftime(
        "%Y-%m-%d %H:%M:%S",
    )
    payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-1",
                    "sender": "Xiaomin张晓民",
                    "createTime": "2026-05-13 15:16:49",
                    "content": "@Alex Chen(明哥) 看一下",
                }
            ]
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=last_message_create_at,
    )

    messages = client.read_recent_messages(conversation, limit=7)

    assert [message.open_message_id for message in messages] == ["msg-1"]
    assert client.commands == [
        [
            "dws",
            "chat",
            "message",
            "list",
            "--group",
            "cid-1",
            "--time",
            expected_time,
            "--direction",
            "older",
            "--limit",
            "7",
            "--format",
            "json",
        ]
    ]


def test_parse_messages_rejects_null_provider_response():
    with pytest.raises(DwsError, match="message list response must be an object") as exc:
        DwsClient.parse_messages(
            None,
            conversation_title="Friday",
            single_chat=False,
        )

    assert exc.value.code == "dws_message_list_invalid_response"


def test_parse_messages_rejects_null_result_envelope():
    with pytest.raises(DwsError, match="message list result must be an object") as exc:
        DwsClient.parse_messages(
            {"result": None},
            conversation_title="Friday",
            single_chat=False,
        )

    assert exc.value.code == "dws_message_list_invalid_response"


def test_parse_messages_rejects_missing_canonical_messages_array():
    with pytest.raises(DwsError, match="missing its messages array") as exc:
        DwsClient.parse_messages(
            {"contractVersion": "im.message-list.v1"},
            conversation_title="Friday",
            single_chat=False,
        )

    assert exc.value.code == "dws_message_list_invalid_response"


def test_read_unread_messages_rejects_null_without_recent_fallback():
    client = SequenceRecordingDwsClient([None])
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    with pytest.raises(DwsError, match="message list response must be an object") as exc:
        client.read_unread_messages(conversation)

    assert exc.value.code == "dws_message_list_invalid_response"
    assert len(client.commands) == 1


def test_search_conversations_parses_group_results():
    payload = {
        "chats": [
            {
                "openConversationId": "cid-1",
                "name": "【招聘】大模型项目经理/大模型数据解决方案专家",
            }
        ],
        "complete": True,
        "hasMore": False,
    }
    client = RecordingDwsClient(payload)

    conversations = client.search_conversations("大模型项目经理")

    assert client.commands == [
        [
            "dws",
            "chat",
            "+chat-search",
            "--query",
            "大模型项目经理",
            "--limit",
            "100",
            "--page-all",
            "--format",
            "json",
        ]
    ]
    assert conversations[0].open_conversation_id == "cid-1"
    assert conversations[0].title == "【招聘】大模型项目经理/大模型数据解决方案专家"


def test_search_conversations_does_not_treat_partial_results_as_no_group():
    client = RecordingDwsClient(
        {"chats": [], "complete": False, "hasMore": True, "failures": []}
    )

    with pytest.raises(DwsError, match="group search incomplete"):
        client.search_conversations("Friday")


def test_client_conversation_id_uses_conversation_info():
    payload = {
        "result": {
            "conversationInfo": {
                "openConversationId": "cid-open",
                "clientCid": "75217569357",
            }
        }
    }
    client = RecordingDwsClient(payload)

    client_cid = client.client_conversation_id("cid-open")

    assert client.commands == [
        [
            "dws",
            "chat",
            "conversation-info",
            "--group",
            "cid-open",
            "--format",
            "json",
        ]
    ]
    assert client_cid == "75217569357"


def test_get_conversation_info_returns_live_group_evidence():
    payload = {
        "result": {
            "conversationInfo": {
                "openConversationId": "cid-open",
                "title": "项目群",
                "singleChat": False,
                "memberCount": 3,
            }
        }
    }
    client = RecordingDwsClient(payload)

    info = client.get_conversation_info("cid-open")

    assert info["openConversationId"] == "cid-open"
    assert client.commands == [
        [
            "dws",
            "chat",
            "conversation-info",
            "--group",
            "cid-open",
            "--format",
            "json",
        ]
    ]


def test_list_group_member_open_ids_reads_all_pages():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "list": [{"openDingtalkId": "open-a"}],
                    "hasMore": True,
                    "nextCursor": "next-1",
                }
            },
            {
                "result": {
                    "list": [{"openDingtalkId": "open-b"}],
                    "hasMore": False,
                }
            },
        ]
    )

    open_ids = client.list_group_member_open_dingtalk_ids("cid-open")

    assert open_ids == {"open-a", "open-b"}
    assert client.commands == [
        [
            "dws",
            "chat",
            "group",
            "members",
            "--id",
            "cid-open",
            "--cursor",
            "0",
            "--format",
            "json",
        ],
        [
            "dws",
            "chat",
            "group",
            "members",
            "--id",
            "cid-open",
            "--cursor",
            "next-1",
            "--format",
            "json",
        ],
    ]


def test_list_group_member_open_ids_rejects_repeated_cursor():
    client = SequenceRecordingDwsClient(
        [
            {
                "result": {
                    "list": [{"openDingtalkId": "open-a"}],
                    "hasMore": True,
                    "nextCursor": "0",
                }
            }
        ]
    )

    with pytest.raises(DwsError, match="repeated a cursor"):
        client.list_group_member_open_dingtalk_ids("cid-open")


def test_verify_message_send_result_extracts_task_and_queries_status():
    client = SequenceRecordingDwsClient(
        [{"success": True, "result": {"sendStatus": "SUCCESS"}}]
    )

    verified = client.verify_message_send_result(
        {"success": True, "result": {"openTaskId": "task-1"}}
    )

    assert verified == {
        "state": "sent",
        "open_task_id": "task-1",
        "status_result": {"success": True, "result": {"sendStatus": "SUCCESS"}},
    }
    assert client.commands == [
        [
            "dws",
            "chat",
            "message",
            "query-send-status",
            "--open-task-id",
            "task-1",
            "--format",
            "json",
        ]
    ]


def test_verify_message_send_result_preserves_task_when_status_query_errors():
    client = SequenceRecordingDwsClient([DwsError("status query timed out")])

    verified = client.verify_message_send_result(
        {"success": True, "result": {"openTaskId": "task-1"}}
    )

    assert verified == {
        "state": "ambiguous",
        "open_task_id": "task-1",
        "status_result": {},
        "status_error": "status query timed out",
    }
    assert len(client.commands) == 1


def test_verify_message_send_result_without_identifier_is_ambiguous():
    client = SequenceRecordingDwsClient([])

    verified = client.verify_message_send_result({"success": True, "result": {}})

    assert verified == {
        "state": "ambiguous",
        "open_task_id": "",
        "status_result": {},
    }
    assert client.commands == []


def test_verify_message_send_result_explicit_failure_needs_no_task_id():
    client = SequenceRecordingDwsClient([])

    verified = client.verify_message_send_result(
        {"success": False, "errorMsg": "permission denied"}
    )

    assert verified == {
        "state": "failed",
        "open_task_id": "",
        "status_result": {},
    }
    assert client.commands == []


@pytest.mark.parametrize(
    "send_result",
    [
        {"success": False, "result": {"openMessageId": "msg-1"}},
        {"success": False, "result": {"openTaskId": "task-1"}},
    ],
)
def test_verify_message_send_result_failure_overrides_identifiers(send_result):
    client = SequenceRecordingDwsClient([])

    verified = client.verify_message_send_result(send_result)

    assert verified["state"] == "failed"
    assert client.commands == []


def test_read_mentioned_messages_parses_conversation_messages_list(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "conversationMessagesList": [
                {
                    "openConversationId": "cid-1",
                    "singleChat": False,
                    "title": "Friday",
                    "messages": [
                        {
                            "openConversationId": "cid-1",
                            "openMessageId": "msg-1",
                            "sender": "Avery",
                            "senderOpenDingTalkId": "open-1",
                            "createTime": "2026-05-25 13:30:26",
                            "content": "@Alex Chen(明哥) 明哥分身，大模型项目经理需要具备什么能力",
                        }
                    ],
                }
            ]
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=0,
    )

    messages = client.read_mentioned_messages(conversation, limit=100)

    assert client.commands[0][:4] == ["dws", "chat", "message", "list-mentions"]
    assert "--group" in client.commands[0]
    assert client.commands[0][client.commands[0].index("--group") + 1] == "cid-1"
    assert "--start" in client.commands[0]
    assert "--end" in client.commands[0]
    assert client.commands[0][client.commands[0].index("--end") + 2] == "--group"
    assert messages[0].sender_name == "Avery"
    assert messages[0].open_message_id == "msg-1"


def test_parse_messages_skips_malformed_message_payloads():
    payload = {
        "result": {
            "conversationMessagesList": [
                {
                    "openConversationId": "cid-1",
                    "singleChat": False,
                    "title": "Friday",
                    "messages": [
                        {
                            "openConversationId": "cid-1",
                            "sender": "Broken",
                            "createTime": "2026-05-25 13:30:20",
                            "content": "missing message id",
                        },
                        "not-a-message",
                        {
                            "openConversationId": "cid-1",
                            "openMessageId": "msg-1",
                            "sender": "Avery",
                            "senderOpenDingTalkId": "open-1",
                            "createTime": "2026-05-25 13:30:26",
                            "content": "@Alex Chen(明哥) 明哥分身，大模型项目经理需要具备什么能力",
                        },
                    ],
                }
            ]
        }
    }

    messages = DwsClient.parse_messages(
        payload,
        conversation_title="",
        single_chat=False,
    )

    assert [message.open_message_id for message in messages] == ["msg-1"]


def test_read_mentioned_messages_without_conversation_uses_global_mentions(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {"result": {"conversationMessagesList": []}}
    client = RecordingDwsClient(payload)

    client.read_mentioned_messages(limit=100)

    command = client.commands[0]
    assert command[:4] == ["dws", "chat", "message", "list-mentions"]
    assert "--group" not in command
    assert command[command.index("--end") + 2] == "--limit"
    assert command[-6:] == ["--limit", "100", "--cursor", "0", "--format", "json"]


def test_build_read_unread_messages_command_reads_latest_unread_window(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    last_message_create_at = 1778666181403
    expected_time = datetime.fromtimestamp(
        last_message_create_at / 1000,
        tz=TEST_LOCAL_TZ,
    ) + timedelta(seconds=1)
    expected_time = expected_time.strftime(
        "%Y-%m-%d %H:%M:%S",
    )
    client = DwsClient(dws_bin="dws")
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=3,
        last_message_create_at=last_message_create_at,
    )

    command = client.build_read_unread_messages_command(conversation)

    assert command == [
        "dws",
        "chat",
        "message",
        "list",
        "--group",
        "cid-1",
        "--time",
        expected_time,
        "--direction",
        "older",
        "--limit",
        "5",
        "--format",
        "json",
    ]


def test_build_read_unread_messages_command_uses_safe_window_for_single_unread(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    client = DwsClient(dws_bin="dws")
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    command = client.build_read_unread_messages_command(conversation)

    assert command[command.index("--limit") + 1] == "5"


def test_build_read_unread_messages_command_keeps_larger_unread_window(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    client = DwsClient(dws_bin="dws")
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=9,
        last_message_create_at=1778666181403,
    )

    command = client.build_read_unread_messages_command(conversation)

    assert command[command.index("--limit") + 1] == "9"


def test_build_read_recent_messages_command_uses_direct_list_for_single_chat(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    last_message_create_at = 1778666181403
    expected_time = datetime.fromtimestamp(
        last_message_create_at / 1000,
        tz=TEST_LOCAL_TZ,
    ) + timedelta(seconds=1)
    expected_time = expected_time.strftime("%Y-%m-%d %H:%M:%S")
    client = DwsClient(dws_bin="dws")
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Avery",
        single_chat=True,
        unread_point=1,
        last_message_create_at=last_message_create_at,
        direct_user_id="user-1",
    )

    command = client.build_read_recent_messages_command(conversation, limit=20)

    assert command == [
        "dws",
        "chat",
        "message",
        "list-direct",
        "--user",
        "user-1",
        "--time",
        expected_time,
        "--direction",
        "older",
        "--limit",
        "20",
        "--format",
        "json",
    ]


def test_build_list_messages_by_sender_command_uses_sender_and_cursor():
    client = DwsClient(dws_bin="dws")

    command = client.build_list_messages_by_sender_command(
        sender_user_id="principal-user-1",
        start="2025-11-14T00:00:00-08:00",
        end="2026-05-14T23:59:59-07:00",
        limit=100,
        cursor="0",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "list-by-sender",
        "--sender-user-id",
        "principal-user-1",
        "--start",
        "2025-11-14T00:00:00-08:00",
        "--end",
        "2026-05-14T23:59:59-07:00",
        "--limit",
        "100",
        "--cursor",
        "0",
        "--format",
        "json",
    ]


def test_read_unread_messages_reads_latest_window_and_returns_chronological_order(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    last_message_create_at = 1778666181403
    expected_time = datetime.fromtimestamp(
        last_message_create_at / 1000,
        tz=TEST_LOCAL_TZ,
    ) + timedelta(seconds=1)
    expected_time = expected_time.strftime(
        "%Y-%m-%d %H:%M:%S",
    )
    payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-newer",
                    "sender": "Avery",
                    "createTime": "2026-05-13 20:26:00",
                    "content": "好的",
                },
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-older",
                    "sender": "Avery",
                    "createTime": "2026-05-13 20:25:00",
                    "content": "收到",
                },
            ]
        }
    }
    client = SequenceRecordingDwsClient(
        [
            {
                "result": [
                    {
                        "userId": "user-1",
                        "name": "Avery",
                        "openDingTalkId": "open-1",
                    }
                ]
            },
            payload,
        ]
    )
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Avery",
        single_chat=True,
        unread_point=2,
        last_message_create_at=last_message_create_at,
    )

    messages = client.read_unread_messages(conversation)

    assert client.commands == [
        [
            "dws",
            "contact",
            "user",
            "search",
            "--query",
            "Avery",
            "--format",
            "json",
        ],
        [
            "dws",
            "chat",
            "message",
            "list-direct",
            "--user",
            "user-1",
            "--time",
            expected_time,
            "--direction",
            "older",
            "--limit",
            "5",
            "--format",
            "json",
        ]
    ]
    assert [message.open_message_id for message in messages] == [
        "msg-older",
        "msg-newer",
    ]


def test_read_unread_messages_accepts_direct_result_rows(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": [
            {
                "openConversationId": "cid-1",
                "openMessageId": "msg-newer",
                "sender": "Avery Zou",
                "createTime": "2026-05-13 20:26:00",
                "content": "好的",
            },
            {
                "openConversationId": "cid-1",
                "openMessageId": "msg-older",
                "sender": "Avery Zou",
                "createTime": "2026-05-13 20:25:00",
                "content": "收到",
            },
        ]
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=2,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == [
        "msg-older",
        "msg-newer",
    ]


def test_read_unread_messages_accepts_nested_message_rows(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "data": {
                "rows": [
                    {
                        "openConversationId": "cid-1",
                        "openMessageId": "msg-newer",
                        "sender": "Avery Zou",
                        "createTime": "2026-05-13 20:26:00",
                        "content": "好的",
                    }
                ]
            }
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == ["msg-newer"]


def test_read_unread_messages_accepts_deeply_nested_message_rows(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "data": {
                "value": [
                    {
                        "openConversationId": "cid-1",
                        "openMessageId": "msg-newer",
                        "sender": "Avery Zou",
                        "createTime": "2026-05-13 20:26:00",
                        "content": "好的",
                    }
                ]
            }
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == ["msg-newer"]


def test_read_unread_messages_falls_back_to_recent_conversation_window(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    unread_payload = {"result": {"value": {"unexpected": "envelope"}}}
    recent_payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-older",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:25:00",
                    "content": "收到",
                },
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-newer",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:26:00",
                    "content": "好的",
                },
            ]
        }
    }
    client = SequenceRecordingDwsClient([unread_payload, recent_payload])
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == ["msg-newer"]


def test_read_unread_messages_discards_read_overlap_rows(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": f"msg-{index}",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:26:00",
                    "content": f"message {index}",
                }
                for index in range(5, 0, -1)
            ]
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == ["msg-5"]


def test_read_unread_messages_skips_invalid_unread_row_without_promoting_overlap(
    monkeypatch,
):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:26:00",
                    "content": "missing message id",
                },
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-read-overlap",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:25:00",
                    "content": "already read",
                },
            ]
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=1,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert messages == []


def test_read_unread_messages_keeps_valid_rows_beside_invalid_unread_row(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {
        "result": {
            "messages": [
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-newer",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:26:00",
                    "content": "valid unread message",
                },
                {
                    "openConversationId": "cid-1",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:25:30",
                    "content": "unsupported unread row",
                },
                {
                    "openConversationId": "cid-1",
                    "openMessageId": "msg-read-overlap",
                    "sender": "Avery Zou",
                    "createTime": "2026-05-13 20:25:00",
                    "content": "already read",
                },
            ]
        }
    }
    client = RecordingDwsClient(payload)
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Friday",
        single_chat=False,
        unread_point=2,
        last_message_create_at=1778666181403,
    )

    messages = client.read_unread_messages(conversation)

    assert [message.open_message_id for message in messages] == ["msg-newer"]


def test_read_recent_messages_prefers_exact_single_chat_nick_match(monkeypatch):
    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: TEST_LOCAL_TZ)
    payload = {"result": {"messages": []}}
    client = SequenceRecordingDwsClient(
        [
            {
                "result": [
                    {
                        "userId": "principal-user",
                        "name": "Derek Zen",
                        "nick": "磊哥",
                        "openDingTalkId": "open-principal",
                    },
                    {
                        "userId": "assistant-user",
                        "name": "磊哥助理",
                        "nick": "磊哥助理",
                        "openDingTalkId": "open-assistant",
                    },
                ]
            },
            payload,
        ]
    )
    conversation = DingTalkConversation(
        open_conversation_id="cid-direct",
        title="磊哥",
        single_chat=True,
        unread_point=0,
        last_message_create_at=1778666181403,
    )

    assert client.read_recent_messages(conversation, limit=5) == []

    assert client.commands[1][0:6] == [
        "dws",
        "chat",
        "message",
        "list-direct",
        "--user",
        "principal-user",
    ]


def test_read_recent_messages_reports_missing_single_chat_direct_target():
    client = SequenceRecordingDwsClient([{"result": []}])
    conversation = DingTalkConversation(
        open_conversation_id="cid-direct",
        title="张静",
        single_chat=True,
        unread_point=0,
        last_message_create_at=1778666181403,
    )

    with pytest.raises(DwsError) as exc_info:
        client.read_recent_messages(conversation, limit=5)

    assert exc_info.value.code == DwsError.DIRECT_CHAT_TARGET_NOT_FOUND_CODE
    assert client.commands == [
        ["dws", "contact", "user", "search", "--query", "张静", "--format", "json"]
    ]


def test_read_recent_messages_treats_contact_search_business_error_as_missing_target():
    client = SequenceRecordingDwsClient(
        [
            DwsError(
                "dws command failed with exit code 1; "
                "command=dws contact user search --query 吴柯欣 --format json; "
                'code=ERROR; stderr={"error.code":1,'
                '"error.message":"[UNCLASSIFIED] business error: success=false",'
                '"error.reason":"business_error",'
                '"error.server_error_code":"ERROR"}',
                code="ERROR",
            )
        ]
    )
    conversation = DingTalkConversation(
        open_conversation_id="cid-direct",
        title="吴柯欣",
        single_chat=True,
        unread_point=0,
        last_message_create_at=1778666181403,
    )

    with pytest.raises(DwsError) as exc_info:
        client.read_recent_messages(conversation, limit=5)

    assert exc_info.value.code == DwsError.DIRECT_CHAT_TARGET_NOT_FOUND_CODE
    assert client.commands == [
        ["dws", "contact", "user", "search", "--query", "吴柯欣", "--format", "json"]
    ]


def test_message_list_time_uses_dingtalk_message_timezone(monkeypatch):
    monkeypatch.setattr(
        dws_client,
        "_local_time_zone",
        lambda: ZoneInfo("America/Los_Angeles"),
    )

    assert DwsClient._message_list_time(1779061565339) == "2026-05-18 07:46:06"

    monkeypatch.setattr(dws_client, "_local_time_zone", lambda: ZoneInfo("Asia/Shanghai"))

    assert DwsClient._message_list_time(1779061565339) == "2026-05-18 07:46:06"


def test_read_unread_messages_skips_dws_when_unread_point_is_zero():
    client = RecordingDwsClient({"result": {"messages": []}})
    conversation = DingTalkConversation(
        open_conversation_id="cid-1",
        title="Avery",
        single_chat=True,
        unread_point=0,
    )

    assert client.read_unread_messages(conversation) == []
    assert client.commands == []


def test_send_message_high_level_method_uses_command():
    client = RecordingDwsClient({"success": True})

    client.send_message(
        "cid-1",
        "收到（by明哥分身）",
        at_open_dingtalk_ids=["open-1"],
    )

    expected = [
        [
            "dws",
            "chat",
            "+messages-send",
            "--as",
            "user",
            "--group",
            "cid-1",
            "--title",
            "收到（by明哥分身）",
            "--at-open-dingtalk-ids",
            "open-1",
            "--markdown",
            "<@open-1> 收到（by明哥分身）",
            "--format",
            "json",
            "--yes",
        ]
    ]

    assert client.commands == [[*expected[0], "--dry-run"], expected[0]]


def test_build_ding_self_command_shape():
    client = DwsClient(dws_bin="dws")

    with pytest.raises(DwsError, match="DINGTALK_DING_ROBOT_CODE"):
        client.build_ding_self_command(
            receiver_user_id="user-1",
            text="请看一下",
        )


def test_build_search_bots_command_shape():
    client = DwsClient(dws_bin="dws")

    command = client.build_search_bots_command("极简云机器人")

    assert command == [
        "dws",
        "chat",
        "bot",
        "search",
        "--name",
        "极简云机器人",
        "--format",
        "json",
    ]


def test_ding_robot_code_can_resolve_from_robot_name():
    client = RecordingDwsClient(
        {
            "robotList": [
                {
                    "robotCode": "resolved-code",
                    "robotName": "极简云机器人",
                }
            ]
        }
    )
    client.ding_robot_name = "极简云机器人"

    command = client.build_ding_self_command("user-1", "请看一下")

    assert client.commands == [
        [
            "dws",
            "chat",
            "bot",
            "search",
            "--name",
            "极简云机器人",
            "--format",
            "json",
        ]
    ]
    assert command[-4:] == ["--robot-code", "resolved-code", "--format", "json"]
    assert client.ding_robot_code == "resolved-code"


def test_ding_robot_name_requires_exact_single_match():
    client = RecordingDwsClient({"robotList": []})
    client.ding_robot_name = "极简云机器人"

    with pytest.raises(DwsError, match="expected one DingTalk robot"):
        client.build_ding_self_command("user-1", "请看一下")


def test_build_ding_self_command_shape_with_robot_code():
    client = DwsClient(dws_bin="dws", ding_robot_code="robot-code")

    command = client.build_ding_self_command("user-1", "请看一下")

    assert command == [
        "dws",
        "ding",
        "message",
        "send",
        "--users",
        "user-1",
        "--type",
        "app",
        "--content",
        "请看一下",
        "--robot-code",
        "robot-code",
        "--format",
        "json",
    ]


def test_build_ding_self_command_can_include_robot_code():
    client = DwsClient(dws_bin="dws", ding_robot_code="robot-code")

    command = client.build_ding_self_command(
        receiver_user_id="user-1",
        text="请看一下",
    )

    assert command[-4:] == ["--robot-code", "robot-code", "--format", "json"]


def test_ding_self_uses_configured_receiver():
    client = RecordingDwsClient({"success": True})
    client.ding_robot_code = "robot-code"
    client.ding_receiver_user_id = "user-1"

    client.ding_self("请看一下")

    assert client.commands == [
        [
            "dws",
            "ding",
            "message",
            "send",
            "--users",
            "user-1",
            "--type",
            "app",
            "--content",
            "请看一下",
            "--robot-code",
            "robot-code",
            "--format",
            "json",
        ]
    ]


def test_ding_user_uses_explicit_receiver_without_get_self():
    client = RecordingDwsClient({"success": True})
    client.ding_robot_code = "robot-code"

    client.ding_user("user-1", "请看一下")

    assert client.commands == [
        [
            "dws",
            "ding",
            "message",
            "send",
            "--users",
            "user-1",
            "--type",
            "app",
            "--content",
            "请看一下",
            "--robot-code",
            "robot-code",
            "--format",
            "json",
        ]
    ]


def test_get_current_user_id_parses_get_self_response():
    payload = {
        "result": [
            {
                "orgEmployeeModel": {
                    "userId": "self-user-1",
                    "orgUserName": "Alex",
                }
            }
        ]
    }
    client = RecordingDwsClient(payload)

    assert client.get_current_user_id() == "self-user-1"
    assert client.commands == [
        ["dws", "contact", "user", "get-self", "--format", "json"]
    ]


def test_ding_self_uses_current_user_when_receiver_not_configured():
    payloads = [
        {"result": [{"orgEmployeeModel": {"userId": "self-user-1"}}]},
        {"success": True},
    ]

    class SequencedDwsClient(DwsClient):
        def __init__(self):
            super().__init__(dws_bin="dws", ding_robot_code="robot-code")
            self.commands = []

        def run_json(self, command):
            self.commands.append(command)
            return payloads.pop(0)

    client = SequencedDwsClient()

    client.ding_self("请看一下")

    assert client.commands[-1] == [
        "dws",
        "ding",
        "message",
        "send",
        "--users",
        "self-user-1",
        "--type",
        "app",
        "--content",
        "请看一下",
        "--robot-code",
        "robot-code",
        "--format",
        "json",
    ]


def test_is_current_user_message_compares_resolved_sender():
    client = RecordingDwsClient({"result": [{"orgEmployeeModel": {"userId": "self-user-1"}}]})
    msg = make_message("我来处理")
    msg.sender_user_id = "self-user-1"

    assert client.is_current_user_message(msg) is True


def test_is_current_user_message_does_not_use_display_name_without_sender_id():
    client = RecordingDwsClient(
        {"result": [{"orgEmployeeModel": {"userId": "self-user-1", "name": "明哥"}}]}
    )
    msg = make_message("我来处理")
    msg.sender_name = "明哥"
    msg.sender_user_id = None
    msg.sender_open_dingtalk_id = None

    assert client.is_current_user_message(msg) is False
    assert client.commands == []


def test_run_json_raises_dws_error_on_nonzero_exit(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        assert command == ["dws", "probe"]
        assert text is True
        assert capture_output is True
        assert check is False
        assert timeout == 7
        return SimpleNamespace(returncode=1, stdout="", stderr="not logged in")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError, match="exit code 1"):
        DwsClient(timeout_seconds=7, transient_retry_delay_seconds=0).run_json(["dws", "probe"])


@pytest.mark.parametrize("command", [
    ["dws", "probe"],
    ["dws", "chat", "message", "send"],
    ["dws", "chat", "message", "list-all"],
    ["dws", "chat", "group", "members-update"],
])
def test_run_json_serializes_dws_processes_across_client_instances(monkeypatch, command):
    start = threading.Barrier(2)
    state_lock = threading.Lock()
    active = 0
    max_active = 0

    def fake_run(command, text, capture_output, check, timeout, env=None):
        nonlocal active, max_active
        with state_lock:
            active += 1
            max_active = max(max_active, active)
        time.sleep(0.05)
        with state_lock:
            active -= 1
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    def invoke(client):
        start.wait()
        return client.run_json(command)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(invoke, (DwsClient(), DwsClient())))

    assert results == [{"ok": True}, {"ok": True}]
    assert max_active == 1


@pytest.mark.parametrize("path", [
    ("chat", "group", "members"), ("chat", "message", "list"),
])
def test_group_discovery_reads_overlap_across_clients_with_a_fixed_process_bound(monkeypatch, path):
    rendezvous = threading.Barrier(4, timeout=1)
    lock = threading.Lock()
    active = 0
    peak = 0

    def fake_run(command, **kwargs):
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        try:
            rendezvous.wait()
            time.sleep(0.02)
        except threading.BrokenBarrierError:
            pass
        finally:
            with lock:
                active -= 1
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr(dws_client.subprocess, "run", fake_run)
    clients = (DwsClient(), DwsClient())
    with ThreadPoolExecutor(max_workers=8) as pool:
        futures = [pool.submit(clients[i % 2].run_json, ["dws", *path]) for i in range(8)]
        assert [future.result() for future in futures] == [{"ok": True}] * 8
    assert peak == 4
    assert active == 0


def test_other_dws_command_waits_for_concurrent_reads_to_finish(monkeypatch):
    reads_started = threading.Barrier(3, timeout=2)
    release_reads = threading.Event()
    other_requested = threading.Event()
    other_started = threading.Event()

    def fake_run(command, **kwargs):
        if tuple(command[1:]) == ("chat", "group", "members"):
            reads_started.wait()
            assert release_reads.wait(3)
        else:
            other_started.set()
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    def invoke_other():
        other_requested.set()
        return DwsClient().run_json(["dws", "probe"])

    monkeypatch.setattr(dws_client.subprocess, "run", fake_run)
    with ThreadPoolExecutor(max_workers=3) as pool:
        reads = [pool.submit(DwsClient().run_json, ["dws", "chat", "group", "members"]) for _ in range(2)]
        try:
            reads_started.wait()
            other = pool.submit(invoke_other)
            assert other_requested.wait(1)
            assert not other_started.wait(0.05)
        finally:
            release_reads.set()
        assert [future.result() for future in reads] == [{"ok": True}] * 2
        assert other.result() == {"ok": True}
    assert other_started.is_set()


@pytest.mark.parametrize("command", [
    ["dws", "probe"],
    ["dws", "chat", "group", "members"],
    ["dws", "chat", "message", "list"],
])
def test_run_json_paces_dws_process_launches(monkeypatch, command):
    clock = {"now": 100.0}
    sleeps: list[float] = []
    commands: list[list[str]] = []

    def fake_monotonic():
        return clock["now"]

    def fake_sleep(seconds):
        sleeps.append(seconds)
        clock["now"] += seconds

    def fake_run(command, text, capture_output, check, timeout, env=None):
        commands.append(command)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setenv(dws_client.DWS_PROCESS_MIN_INTERVAL_SECONDS_ENV, "2")
    monkeypatch.setattr(dws_client.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(dws_client.time, "sleep", fake_sleep)
    monkeypatch.setattr(dws_client.subprocess, "run", fake_run)

    client = DwsClient()

    assert client.run_json(command) == {"ok": True}
    assert client.run_json(command) == {"ok": True}

    assert commands == [command, command]
    assert sleeps == [2.0]


def test_run_json_uses_per_call_timeout_when_provided(monkeypatch):
    seen_timeouts = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        seen_timeouts.append(timeout)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert DwsClient(timeout_seconds=7).run_json(
        ["dws", "probe"],
        timeout_seconds=120,
    ) == {"ok": True}
    assert seen_timeouts == [120]


def test_run_json_accepts_trailing_json_after_progress_output(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(
            returncode=0,
            stdout='sent via dws\n{"ok":true,"result":{"messageId":"msg-1"}}',
            stderr="",
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert DwsClient().run_json(["dws", "chat", "message", "send"]) == {
        "ok": True,
        "result": {"messageId": "msg-1"},
    }


def test_run_json_extracts_error_code_from_stdout_and_retries_transient_timeout(
    monkeypatch,
):
    calls = []
    sleeps = []
    timeout_payload = (
        '{"error":{"server_error_code":"TIMEOUT_ERROR",'
        '"message":"请求超时。服务响应较慢，请稍后重试"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout=timeout_payload, stderr="1")
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert calls == [
        ["dws", "chat", "message", "list"],
        ["dws", "chat", "message", "list"],
    ]
    assert sleeps == [1.0]


def test_run_json_retries_transient_network_error(monkeypatch):
    calls = []
    sleeps = []
    network_payload = (
        '{"error":{"code":1,"server_error_code":"NETWORK_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=network_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert calls == [
        ["dws", "chat", "message", "list"],
        ["dws", "chat", "message", "list"],
    ]
    assert sleeps == [1.0]


def test_run_json_retries_zero_exit_structured_network_error(monkeypatch):
    calls = []
    sleeps = []
    network_payload = (
        '{"error":{"category":"api","code":1,'
        '"server_error_code":"NETWORK_ERROR","retryable":true,'
        '"message":"分片 10 写入失败: business error"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=0, stdout=network_payload, stderr="")
        return SimpleNamespace(returncode=0, stdout='{"success":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    command = [
        "dws",
        "doc",
        "update",
        "--node",
        "doc-1",
        "--mode",
        "overwrite",
    ]
    assert DwsClient().run_json(command) == {"success": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_does_not_retry_zero_exit_doc_create_error(monkeypatch):
    calls = []
    network_payload = (
        '{"error":{"category":"api","code":1,'
        '"server_error_code":"NETWORK_ERROR","retryable":true,'
        '"message":"create response unavailable"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=network_payload, stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    command = ["dws", "doc", "create", "--name", "report"]
    with pytest.raises(DwsError, match="NETWORK_ERROR"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_prefers_specific_server_error_code_over_generic_nested_code(
    monkeypatch,
):
    calls = []
    timeout_payload = (
        '{"error":{"code":1,"server_error_code":"TIMEOUT_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=timeout_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert len(calls) == 2


def test_run_json_retries_calendar_read_with_flattened_generic_server_error(
    monkeypatch,
):
    calls = []
    sleeps = []
    error_payload = (
        '{"error.code":1,'
        '"error.message":"[UNCLASSIFIED] business error: success=false",'
        '"error.reason":"business_error",'
        '"error.server_error_code":"ERROR"}'
    )
    command = [
        "dws",
        "calendar",
        "event",
        "list",
        "--start",
        "2026-07-27T22:33:29+00:00",
        "--end",
        "2026-07-28T06:47:41+00:00",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=error_payload,
            )
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_retries_message_read_with_flattened_rate_limit_error(
    monkeypatch,
):
    calls = []
    sleeps = []
    error_payload = (
        '{"error.code":1,'
        '"error.message":"[UNCLASSIFIED] business error: success=false",'
        '"error.reason":"business_error",'
        '"error.server_error_code":"RATE_LIMIT_ERROR"}'
    )
    command = [
        "dws",
        "chat",
        "message",
        "list",
        "--group",
        "cid-1",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=error_payload,
            )
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [10.0]


def test_run_json_refreshes_cache_before_retrying_dws_discovery_code(monkeypatch):
    calls = []
    sleeps = []
    timeout_payload = (
        '{"error":{"category":"discovery","code":6,'
        '"cause":"Post \\"https://mcp-gw.dingtalk.com/server/...\\": '
        'net/http: TLS handshake timeout",'
        '"message":"request to DingTalk gateway failed"}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=6, stdout="", stderr=timeout_payload)
        if len(calls) == 2:
            return SimpleNamespace(returncode=0, stdout='{"refreshed":true}', stderr="")
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert calls == [
        ["dws", "chat", "message", "list"],
        ["dws", "cache", "refresh", "--format", "json"],
        ["dws", "chat", "message", "list"],
    ]
    assert sleeps == [1.0]


def test_run_json_still_retries_when_discovery_cache_refresh_times_out(monkeypatch):
    calls = []
    sleeps = []
    timeout_payload = '{"error":{"category":"discovery","code":6}}'

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(returncode=6, stdout="", stderr=timeout_payload)
        if len(calls) == 2:
            raise subprocess.TimeoutExpired(command, timeout)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert calls == [
        ["dws", "chat", "message", "list"],
        ["dws", "cache", "refresh", "--format", "json"],
        ["dws", "chat", "message", "list"],
    ]
    assert sleeps == [1.0]


def test_run_json_retries_doc_read_internal_error(monkeypatch):
    calls = []
    sleeps = []
    internal_error_payload = (
        '{"error":{"code":1,"server_error_code":"internalError",'
        '"message":"文档内容尚未就绪，请稍后重试。","reason":"business_error"}}'
    )
    command = [
        "dws",
        "doc",
        "read",
        "--node",
        "https://alidocs.dingtalk.com/i/nodes/doc123",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=internal_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_does_not_retry_send_internal_error(monkeypatch):
    calls = []
    internal_error_payload = (
        '{"error":{"code":1,"server_error_code":"internalError",'
        '"message":"send failed","reason":"business_error"}}'
    )
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=internal_error_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="internalError"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_does_not_retry_chat_message_send_timeout(monkeypatch):
    calls = []
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        raise subprocess.TimeoutExpired(command_arg, timeout)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="timed out"):
        DwsClient(transient_retry_attempts=2).run_json(command)
    assert calls == [command]


def test_run_json_retries_chat_message_send_timeout_with_uuid(monkeypatch):
    calls = []
    command = [
        "dws",
        "chat",
        "message",
        "send",
        "--group",
        "cid-1",
        "--uuid",
        "f04f7dd0-d614-4f4f-814c-ec8f65e094e1",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command_arg, timeout)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    assert DwsClient(transient_retry_attempts=1).run_json(command) == {"ok": True}
    assert calls == [command, command]


def test_run_json_does_not_retry_chat_message_send_retryable_network_error(
    monkeypatch,
):
    calls = []
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]
    payload = '{"error":{"code":"NETWORK_ERROR","message":"connection reset"}}'

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError):
        DwsClient(transient_retry_attempts=2).run_json(command)
    assert calls == [command]


def test_run_json_leaves_timed_out_mail_update_for_readback(monkeypatch):
    calls = []
    command = ["dws", "mail", "message", "batch-update", "--action", "markRead"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        raise subprocess.TimeoutExpired(command_arg, timeout)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError) as error:
        DwsClient(transient_retry_attempts=2).run_json(command)
    assert isinstance(error.value.__cause__, subprocess.TimeoutExpired)
    assert calls == [command]


def test_run_json_still_retries_read_timeout(monkeypatch):
    calls = []
    command = ["dws", "chat", "message", "list", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            raise subprocess.TimeoutExpired(command_arg, timeout)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    assert DwsClient(transient_retry_attempts=1).run_json(command) == {"ok": True}
    assert calls == [command, command]


def test_group_members_read_retries_throttled_cursor_without_restarting_roster(monkeypatch):
    calls = []
    sleeps = []
    outputs = iter((
        SimpleNamespace(returncode=0, stdout='{"result":{"list":[{"openDingTalkId":"person-a"}],"hasMore":true,"nextCursor":"next"}}', stderr=""),
        SimpleNamespace(
            returncode=1, stdout="",
            stderr='{"error.code":1,"error.message":"操作频繁，请稍后再试",'
                   '"error.reason":"business_error","error.server_error_code":"430104"}',
        ),
        SimpleNamespace(returncode=0, stdout='{"result":{"list":[{"openDingTalkId":"person-b"}],"hasMore":false}}', stderr=""),
    ))

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        return next(outputs)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    client = DwsClient(transient_retry_attempts=1)
    assert client.list_group_member_open_dingtalk_ids("cid-1") == {"person-a", "person-b"}
    assert calls == [
        client.build_group_members_command("cid-1", cursor="0"),
        client.build_group_members_command("cid-1", cursor="next"),
        client.build_group_members_command("cid-1", cursor="next"),
    ]
    assert sleeps == [10.0]


@pytest.mark.parametrize("arguments", [
    ["chat", "group", "members", "add", "--id", "cid-1"],
    ["chat", "message", "send", "--conversation-id", "cid-1", "--uuid", "existing-key"],
])
def test_group_roster_numeric_throttle_does_not_retry_write(monkeypatch, arguments):
    calls = []
    command = ["dws", *arguments]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(
            returncode=1, stdout="",
            stderr='{"error.code":1,"error.message":"含有不合适的内容",'
                   '"error.reason":"business_error","error.server_error_code":"430104"}',
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    sleeps = []
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)
    with pytest.raises(DwsError) as exc:
        DwsClient(transient_retry_attempts=1).run_json(command)
    assert exc.value.code == "430104"
    assert calls == [command]
    assert not sleeps


def test_run_json_retries_current_user_rate_limit_after_provider_wait(monkeypatch):
    calls = []
    sleeps = []
    command = ["dws", "contact", "user", "get-self", "--format", "json"]
    rate_limit = (
        '{"error":{"code":1,"message":"由于当前请求频率过高，'
        '请等待 10 秒后重试。","reason":"rate_limited",'
        '"server_error_code":"RATE_LIMIT_ERROR"}}'
    )

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=rate_limit)
        return SimpleNamespace(returncode=0, stdout='{"result":{"userid":"u1"}}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient(transient_retry_attempts=1).run_json(command) == {
        "result": {"userid": "u1"}
    }
    assert calls == [command, command]
    assert sleeps == [10.0]


def test_run_json_retries_json_null_from_message_list_read(monkeypatch):
    outputs = ["null", '{"result":{"messages":[]}}']
    calls = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout=outputs.pop(0), stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)
    command = ["dws", "chat", "message", "list", "--group", "cid-1"]

    assert DwsClient(transient_retry_attempts=1).run_json(command) == {
        "result": {"messages": []}
    }
    assert calls == [command, command]


def test_run_json_keeps_persistent_json_null_as_provider_failure(monkeypatch):
    calls = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout="null", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    command = ["dws", "chat", "message", "list", "--group", "cid-1"]

    with pytest.raises(DwsError, match="returned JSON null") as exc:
        DwsClient(transient_retry_attempts=0).run_json(command)

    assert exc.value.code == "dws_message_list_invalid_response"
    assert not exc.value.retryable_external_dependency
    assert calls == [command]


def test_run_json_retries_chat_message_list_system_error(monkeypatch):
    calls = []
    sleeps = []
    system_error_payload = (
        '{"error":{"code":1,"server_error_code":"SYSTEM_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "chat",
        "message",
        "list",
        "--group",
        "cid-1",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=system_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_build_search_messages_command_uses_current_query_flag():
    command = DwsClient().build_search_messages_command(
        keyword="@Friday",
        start="2026-08-05T00:00:00+08:00",
        end="2026-08-06T00:00:00+08:00",
        limit=100,
        cursor="0",
    )

    assert command == [
        "dws",
        "chat",
        "message",
        "search",
        "--query",
        "@Friday",
        "--start",
        "2026-08-05T00:00:00+08:00",
        "--end",
        "2026-08-06T00:00:00+08:00",
        "--limit",
        "100",
        "--cursor",
        "0",
        "--format",
        "json",
    ]


@pytest.mark.parametrize("alias", ("@磊哥", "@所有人", "@all"))
def test_read_broadcast_messages_preserves_configured_alias(alias: str):
    client = RecordingDwsClient({"messages": []})

    assert client.read_broadcast_messages((alias,), limit=10, lookback_hours=1) == []
    search_commands = [command for command in client.commands if "search" in command]

    assert len(search_commands) == 1
    assert search_commands[0][search_commands[0].index("--query") + 1] == alias


@pytest.mark.parametrize(
    "command",
    [
        ["dws", "chat", "message", "search", "--query", "@Friday"],
        ["dws", "chat", "message", "list", "--group", "cid-1"],
        ["dws", "minutes", "get", "info", "--id", "minutes-1"],
    ],
)
def test_run_json_retries_prepare_call_tool_error_for_read_commands(
    monkeypatch, command
):
    calls = []
    sleeps = []
    payload = (
        '{"error":{"code":1,"server_error_code":"PREPARE_CALL_TOOL_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_does_not_retry_prepare_call_tool_error_for_mutating_command(
    monkeypatch,
):
    calls = []
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]
    payload = (
        '{"error":{"code":1,"server_error_code":"PREPARE_CALL_TOOL_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="PREPARE_CALL_TOOL_ERROR"):
        DwsClient(transient_retry_attempts=2).run_json(command)
    assert calls == [command]


def test_run_json_retries_chat_message_list_invoke_failure(monkeypatch):
    calls = []
    sleeps = []
    invoke_failure_payload = (
        '{"error":{"code":1,'
        '"server_error_code":"SECURITY_CHECK_INVOKE_FAILED",'
        '"message":"business error","reason":"business_error"}}'
    )
    command = [
        "dws",
        "chat",
        "message",
        "list-all",
        "--start",
        "2026-07-28 15:51:15",
        "--end",
        "2026-07-28 19:51:15",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=1,
                stdout="",
                stderr=invoke_failure_payload,
            )
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_does_not_retry_invoke_failure_for_mutating_command(monkeypatch):
    calls = []
    invoke_failure_payload = (
        '{"error":{"code":1,'
        '"server_error_code":"SECURITY_CHECK_INVOKE_FAILED",'
        '"message":"business error","reason":"business_error"}}'
    )
    command = ["dws", "oa", "process", "approve", "--task-id", "task-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr=invoke_failure_payload,
        )

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="SECURITY_CHECK_INVOKE_FAILED"):
        DwsClient(transient_retry_attempts=2).run_json(command)
    assert calls == [command]


@pytest.mark.parametrize(
    "command",
    [
        [
            "dws",
            "chat",
            "message",
            "list-mentions",
            "--start",
            "2026-07-16T02:23:27.100009+08:00",
            "--end",
            "2026-07-16T06:23:27.100009+08:00",
            "--format",
            "json",
        ],
        [
            "dws",
            "chat",
            "message",
            "search",
            "--query",
            "@所有人",
            "--start",
            "2026-07-16T02:23:33.308564+08:00",
            "--format",
            "json",
        ],
        [
            "dws",
            "chat",
            "message",
            "list-all",
            "--start",
            "2026-07-16 22:23:04",
            "--end",
            "2026-07-17 02:23:04",
            "--format",
            "json",
        ],
    ],
)
def test_run_json_retries_message_read_system_error_commands(monkeypatch, command):
    calls = []
    sleeps = []
    system_error_payload = (
        '{"error":{"code":1,"server_error_code":"SYSTEM_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=system_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_retries_message_list_gateway_http_500(monkeypatch):
    """The gateway's 5xx arrives as generic code 1 with reason http_500.

    10-21 08:07 a group scan read failed once with exactly this payload and
    stayed an Attention error although the next read would have succeeded.
    """
    calls = []
    sleeps = []
    gateway_error = (
        '{"error.code": 1, "error.message": "request to '
        'https://mcp-gw.dingtalk.com returned HTTP 500", '
        '"error.reason": "http_500"}'
    )
    command = [
        "dws", "chat", "message", "list", "--group", "cid-1",
        "--time", "2026-10-21 16:07:07", "--direction", "older",
        "--limit", "50", "--format", "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=gateway_error)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]


def test_run_json_marks_exhausted_gateway_http_500_retryable_for_the_worker(
    monkeypatch,
):
    gateway_error = (
        '{"error.code": 1, "error.message": "request to '
        'https://mcp-gw.dingtalk.com returned HTTP 503", '
        '"error.reason": "http_503"}'
    )
    command = ["dws", "chat", "message", "list", "--group", "cid-1"]

    monkeypatch.setattr(
        "app.dws_client.subprocess.run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=1, stdout="", stderr=gateway_error
        ),
    )
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError) as raised:
        DwsClient().run_json(command)
    assert raised.value.code == "http_503"
    assert raised.value.retryable_external_dependency is True


def test_run_json_does_not_retry_chat_message_send_gateway_http_500(monkeypatch):
    calls = []
    gateway_error = (
        '{"error.code": 1, "error.message": "request to '
        'https://mcp-gw.dingtalk.com returned HTTP 500", '
        '"error.reason": "http_500"}'
    )
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=gateway_error)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_does_not_retry_chat_message_send_system_error(monkeypatch):
    calls = []
    system_error_payload = (
        '{"error":{"code":1,"server_error_code":"SYSTEM_ERROR",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=system_error_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="SYSTEM_ERROR"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_retries_chat_message_list_mentions_token_verified_failed(
    monkeypatch,
):
    calls = []
    sleeps = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "chat",
        "message",
        "list-mentions",
        "--start",
        "2026-06-10T19:00:09.208579-07:00",
        "--end",
        "2026-06-11T19:00:09.208579-07:00",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_retries_chat_message_list_token_verified_failed(monkeypatch):
    calls = []
    sleeps = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "chat",
        "message",
        "list",
        "--group",
        "cid-1",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


@pytest.mark.parametrize(
    "command",
    [
        [
            "dws",
            "chat",
            "message",
            "list-direct",
            "--user",
            "user-1",
            "--time",
            "2026-07-05 09:49:38",
            "--direction",
            "older",
            "--limit",
            "1",
            "--format",
            "json",
        ],
        [
            "dws",
            "contact",
            "user",
            "search",
            "--query",
            "Riley",
            "--format",
            "json",
        ],
        [
            "dws",
            "chat",
            "message",
            "list-all",
            "--start",
            "2026-07-16 22:23:04",
            "--end",
            "2026-07-17 02:23:04",
            "--format",
            "json",
        ],
    ],
)
def test_run_json_retries_read_only_token_verified_failed_commands(
    monkeypatch, command
):
    calls = []
    sleeps = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_retries_calendar_event_get_token_verified_failed(monkeypatch):
    calls = []
    sleeps = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "calendar",
        "event",
        "get",
        "--id",
        "event-1",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_retries_minutes_info_pat_auth_call_failed(monkeypatch):
    calls = []
    sleeps = []
    auth_error_payload = (
        '{"error":{"code":1,"server_error_code":"PAT_AUTH_CALL_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "minutes",
        "get",
        "info",
        "--id",
        "minutes-1",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(returncode=1, stdout="", stderr=auth_error_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(command) == {"ok": True}
    assert calls == [command, command]
    assert sleeps == [1.0]


def test_run_json_does_not_retry_oa_write_pat_auth_call_failed(monkeypatch):
    calls = []
    auth_error_payload = (
        '{"error":{"code":1,"server_error_code":"PAT_AUTH_CALL_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "oa",
        "approval",
        "approve",
        "--instance-id",
        "instance-1",
        "--task-id",
        "task-1",
        "--yes",
        "--format",
        "json",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=auth_error_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError, match="PAT_AUTH_CALL_FAILED"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_does_not_retry_chat_message_send_token_verified_failed(
    monkeypatch,
):
    calls = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = ["dws", "chat", "message", "send", "--group", "cid-1"]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="TOKEN_VERIFIED_FAILED"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_does_not_retry_calendar_event_respond_token_verified_failed(
    monkeypatch,
):
    calls = []
    token_error_payload = (
        '{"error":{"code":1,"server_error_code":"TOKEN_VERIFIED_FAILED",'
        '"message":"business error: success=false","reason":"business_error"}}'
    )
    command = [
        "dws",
        "calendar",
        "event",
        "respond",
        "--id",
        "event-1",
        "--status",
        "accepted",
        "--format",
        "json",
        "--yes",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        return SimpleNamespace(returncode=1, stdout="", stderr=token_error_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="TOKEN_VERIFIED_FAILED"):
        DwsClient().run_json(command)
    assert calls == [command]


def test_run_json_uses_process_exit_code_when_dws_stderr_is_not_json(monkeypatch):
    calls = []
    sleeps = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=6,
                stdout="",
                stderr=(
                    'dws command failed: {"error":{"category":"discovery",'
                    '"code":6,"message":"gateway timeout"}}'
                ),
            )
        if len(calls) == 2:
            return SimpleNamespace(returncode=0, stdout='{"refreshed":true}', stderr="")
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert DwsClient().run_json(["dws", "chat", "message", "list"]) == {"ok": True}
    assert calls == [
        ["dws", "chat", "message", "list"],
        ["dws", "cache", "refresh", "--format", "json"],
        ["dws", "chat", "message", "list"],
    ]
    assert sleeps == [1.0]


def test_run_json_caps_retries_at_three_and_uses_exponential_backoff(monkeypatch):
    calls = []
    sleeps = []
    timeout_payload = '{"error":{"category":"discovery","code":6}}'

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        if len([call for call in calls if call == ["dws", "probe"]]) <= 3:
            return SimpleNamespace(returncode=6, stdout="", stderr=timeout_payload)
        return SimpleNamespace(returncode=0, stdout='{"ok":true}', stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    client = DwsClient(
        transient_retry_attempts=10,
        transient_retry_delay_seconds=0.25,
    )

    assert client.run_json(["dws", "probe"]) == {"ok": True}
    assert [call for call in calls if call == ["dws", "probe"]] == [
        ["dws", "probe"],
        ["dws", "probe"],
        ["dws", "probe"],
        ["dws", "probe"],
    ]
    assert sleeps == [0.25, 0.5, 1.0]


def test_run_json_preserves_retryable_external_failure_after_local_retries(
    monkeypatch,
):
    calls = []
    timeout_payload = '{"error":{"category":"discovery","code":6}}'

    def fake_run(command, text, capture_output, check, timeout, env=None):
        calls.append(command)
        return SimpleNamespace(returncode=6, stdout="", stderr=timeout_payload)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="exit code 6") as excinfo:
        DwsClient(transient_retry_attempts=1).run_json(
            ["dws", "chat", "message", "list"]
        )

    assert is_external_dependency_error(excinfo.value)
    assert len(calls) == 3


def test_run_json_error_includes_sanitized_command_and_output_previews(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(returncode=1, stdout="raw stdout", stderr="raw stderr")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as exc_info:
        DwsClient().run_json(
            ["dws", "chat", "message", "send", "--robot-code", "secret-code"]
        )

    message = str(exc_info.value)
    assert "command=dws chat message send <outbound arguments redacted>" in message
    assert "secret-code" not in message
    assert "stderr=raw stderr" in message
    assert "stdout=raw stdout" in message
    assert "secret-code" not in message


def test_run_json_long_traceback_retains_root_cause(monkeypatch):
    root_cause = "RuntimeError: okr_headless_session_expired: session requires login"
    traceback = (
        "Traceback (most recent call last):\n"
        + '  File "source.py", line 1, in main\n' * 30
        + root_cause
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(returncode=1, stdout="", stderr=traceback)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as exc_info:
        DwsClient(transient_retry_attempts=0).run_json(["python", "source.py"])

    message = str(exc_info.value)
    assert "Traceback (most recent call last):" in message
    assert root_cause in message
    assert len(message.split("stderr=", 1)[1]) <= 403


@pytest.mark.parametrize("limit", [1, 2, 3, 5, 400])
def test_long_output_preview_is_bounded_and_preserves_last_character(limit):
    value = "A" * 1000 + "Z"

    preview = DwsClient._preview(value, limit=limit)

    assert len(preview) <= limit + 3
    assert preview.endswith("Z")


def test_run_json_sanitizes_pat_authorization_error(monkeypatch):
    stderr = (
        '{"code":"PAT_HIGH_RISK_NO_PERMISSION","data":{'
        '"authorizationUrl":"https://open-dev.dingtalk.com/secret",'
        '"requiredScopes":[{"scope":"chat.message:send"}]}}'
    )

    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(returncode=4, stdout="", stderr=stderr)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError) as exc_info:
        DwsClient().run_json(["dws", "chat", "message", "send"])

    error = exc_info.value
    assert error.code == "PAT_HIGH_RISK_NO_PERMISSION"
    assert error.needs_authorization is True
    assert error.required_scopes == ("chat.message:send",)
    assert "PAT_HIGH_RISK_NO_PERMISSION" in str(error)
    assert "authorizationUrl" not in str(error)
    assert "open-dev.dingtalk.com" not in str(error)


def test_start_pat_authorization_grants_service_agent_code(monkeypatch):
    calls = []
    monkeypatch.setenv("DINGTALK_DWS_AGENTCODE", "ceo-agent-service")
    monkeypatch.setenv("CEO_DWS_AGENT_CODE", "ceo-agent-service")

    class FakeProcess:
        pid = 1234

        def poll(self):
            return None

    def fake_popen(command, text, start_new_session, env):
        calls.append(
            {
                "command": command,
                "text": text,
                "start_new_session": start_new_session,
                "env": env,
            }
        )
        return FakeProcess()

    monkeypatch.setattr(dws_client.subprocess, "Popen", fake_popen)

    process = DwsClient(dws_bin="dws-test").start_pat_authorization(
        ["chat.message:list"]
    )

    assert process.pid == 1234
    assert calls[0]["command"] == [
        "dws-test",
        "pat",
        "chmod",
        "chat.message:list",
        "--agentCode",
        "ceo-agent-service",
        "--grant-type",
        "permanent",
        "--yes",
        "--format",
        "json",
    ]
    assert "DINGTALK_DWS_AGENTCODE" not in calls[0]["env"]
    assert "CEO_DWS_AGENT_CODE" not in calls[0]["env"]


def test_start_pat_authorization_reuses_default_user_scope(monkeypatch):
    calls = []
    monkeypatch.delenv(DWS_AGENT_CODE_ENV, raising=False)
    monkeypatch.delenv("CEO_DWS_AGENT_CODE", raising=False)

    class FakeProcess:
        pid = 1234

    def fake_popen(command, text, start_new_session, env):
        calls.append({"command": command, "env": env})
        return FakeProcess()

    monkeypatch.setattr(dws_client.subprocess, "Popen", fake_popen)

    DwsClient(dws_bin="dws-test").start_pat_authorization(["chat.message:list"])

    assert "--agentCode" not in calls[0]["command"]
    assert DWS_AGENT_CODE_ENV not in calls[0]["env"]


def test_run_json_raises_dws_error_on_invalid_json(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        assert timeout == 30
        return SimpleNamespace(returncode=0, stdout="not json", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError, match="invalid JSON"):
        DwsClient().run_json(["dws", "probe"])


def test_run_text_returns_stdout_on_success(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        assert command == ["dws", "upgrade", "-y", "--format", "json"]
        assert text is True
        assert capture_output is True
        assert check is False
        assert timeout == 11
        return SimpleNamespace(returncode=0, stdout="upgraded", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert (
        DwsClient(timeout_seconds=11).run_text(
            ["dws", "upgrade", "-y", "--format", "json"]
        )
        == "upgraded"
    )


def test_run_text_uses_per_call_timeout_when_provided(monkeypatch):
    seen_timeouts = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        seen_timeouts.append(timeout)
        return SimpleNamespace(returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert (
        DwsClient(timeout_seconds=11).run_text(
            ["dws", "upgrade", "-y", "--format", "json"],
            timeout_seconds=180,
        )
        == "ok"
    )
    assert seen_timeouts == [180]


def test_run_text_retries_read_only_download_after_network_eof(monkeypatch):
    calls = []
    sleeps = []
    command = [
        "dws",
        "drive",
        "download",
        "--node",
        "file-1",
        "--output",
        "/tmp/file.xlsx",
    ]

    def fake_run(command_arg, text, capture_output, check, timeout, env=None):
        calls.append(command_arg)
        if len(calls) == 1:
            return SimpleNamespace(
                returncode=5,
                stdout="",
                stderr=(
                    '{"error":{"category":"internal","code":5,'
                    '"message":"Get download URL: EOF"}}'
                ),
            )
        return SimpleNamespace(returncode=0, stdout="downloaded", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    client = DwsClient(
        transient_retry_attempts=1,
        transient_retry_delay_seconds=0.25,
    )

    assert client.run_text(command) == "downloaded"
    assert calls == [command, command]
    assert sleeps == [0.25]


def test_upgrade_uses_longer_process_timeout(monkeypatch):
    seen_timeouts = []

    def fake_run(command, text, capture_output, check, timeout, env=None):
        assert command == ["dws", "upgrade", "-y", "--format", "json"]
        seen_timeouts.append(timeout)
        return SimpleNamespace(returncode=0, stdout="upgraded", stderr="")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    assert DwsClient(timeout_seconds=30).upgrade() == "upgraded"
    assert seen_timeouts == [180]


def test_run_text_raises_dws_error_on_nonzero_exit(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)

    with pytest.raises(DwsError, match="exit code 1"):
        DwsClient().run_text(["dws", "upgrade", "-y"])


def test_run_json_raises_dws_error_on_timeout(monkeypatch):
    def fake_run(command, text, capture_output, check, timeout, env=None):
        raise subprocess.TimeoutExpired(command, timeout)

    monkeypatch.setattr("app.dws_client.subprocess.run", fake_run)
    monkeypatch.setattr("app.dws_client.time.sleep", lambda seconds: None)

    with pytest.raises(DwsError, match="timed out"):
        DwsClient(timeout_seconds=3).run_json(["dws", "probe"])


def test_run_json_kills_isolated_process_group_on_timeout(monkeypatch):
    command = ["python", "headless-source.py"]
    killed = []

    class TimedOutProcess:
        pid = 12345

        def communicate(self, *, timeout):
            raise subprocess.TimeoutExpired(command, timeout)

        def wait(self):
            return 1

    def fake_popen(*args, **kwargs):
        assert args[0] == command
        assert kwargs["start_new_session"] is True
        return TimedOutProcess()

    monkeypatch.setattr("app.dws_client.subprocess.Popen", fake_popen)
    monkeypatch.setattr(
        "app.dws_client.os.killpg",
        lambda pid, sig: killed.append((pid, sig)),
    )

    with pytest.raises(DwsError, match="timed out"):
        DwsClient(timeout_seconds=3, transient_retry_attempts=0).run_json(
            command,
            isolate_process_group=True,
        )

    assert killed == [(12345, dws_client.signal.SIGKILL)]


def test_download_oa_process_attachment_uses_official_download_url(monkeypatch):
    calls = []

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def read(self):
            return b"docx-bytes"

    class FakeClient(DwsClient):
        def _dingtalk_api_json(
            self,
            method,
            path,
            *,
            params=None,
            payload=None,
            config_path=None,
        ):
            calls.append((method, path, params, payload, config_path))
            return {"result": {"downloadUri": "https://signed.example/download"}}

    def fake_urlopen(url, timeout):
        assert url == "https://signed.example/download"
        assert timeout == 90
        return FakeResponse()

    monkeypatch.setattr(dws_client, "urlopen", fake_urlopen)

    data = FakeClient(timeout_seconds=3).download_oa_process_attachment(
        "proc-1",
        "file-1",
    )

    assert data == b"docx-bytes"
    assert calls == [
        (
            "POST",
            "/v1.0/workflow/processInstances/spaces/files/urls/download",
            None,
            {"processInstanceId": "proc-1", "fileId": "file-1"},
            None,
        )
    ]


def test_download_oa_process_attachment_uses_shared_exponential_backoff(
    monkeypatch,
):
    sleeps = []
    calls = []

    class FakeClient(DwsClient):
        def _dingtalk_api_json(
            self,
            method,
            path,
            *,
            params=None,
            payload=None,
            config_path=None,
        ):
            calls.append((method, path))
            if len(calls) < 3:
                raise TimeoutError("temporary download URL failure")
            return {"result": {"downloadUri": "https://signed.example/download"}}

    class FakeResponse:
        def __enter__(self):
            return self

        def __exit__(self, exc_type, exc, traceback):
            return False

        def read(self):
            return b"docx-bytes"

    monkeypatch.setattr(dws_client, "urlopen", lambda url, timeout: FakeResponse())
    monkeypatch.setattr("app.dws_client.time.sleep", sleeps.append)

    assert (
        FakeClient(
            transient_retry_attempts=3,
            transient_retry_delay_seconds=0.25,
        ).download_oa_process_attachment("proc-1", "file-1")
        == b"docx-bytes"
    )
    assert sleeps == [0.25, 0.5]


def test_oa_attachment_download_caps_configured_retries_at_three(monkeypatch):
    calls = []

    class FakeClient(DwsClient):
        def _dingtalk_api_json(
            self,
            method,
            path,
            *,
            params=None,
            payload=None,
            config_path=None,
        ):
            calls.append((method, path))
            raise TimeoutError("temporary download URL failure")

    monkeypatch.setattr("app.dws_client.time.sleep", lambda _seconds: None)
    with pytest.raises(TimeoutError, match="temporary download URL failure"):
        FakeClient(transient_retry_attempts=50).download_oa_process_attachment(
            "proc-1", "file-1",
        )

    assert len(calls) == 4


def test_a_business_error_carries_the_provider_message_and_server_key(
    monkeypatch, tmp_path
) -> None:
    """A per-resource refusal is a generic `code: 1`.

    Only `message` and `server_key` say which resource refused, so the
    exception carries them instead of leaving every caller to re-parse the
    formatted command output.
    """
    payload = json.dumps(
        {
            "error": {
                "category": "api",
                "code": 1,
                "message": "no permission",
                "reason": "business_error",
                "server_key": "minutes",
                "operation": "tools/call",
            }
        }
    )
    monkeypatch.setattr(
        "app.dws_client.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=["dws"], returncode=1, stdout=payload, stderr=""
        ),
    )
    client = DwsClient(dws_bin="dws")

    with pytest.raises(DwsError) as raised:
        client.run_json(["dws", "minutes", "get", "info", "--id", "u1"])

    assert raised.value.business_message == "no permission"
    assert raised.value.server_key == "minutes"
    assert raised.value.needs_authorization is False


def test_a_business_error_after_cli_diagnostics_keeps_provider_identity(
    monkeypatch,
) -> None:
    """DWS diagnostics may precede the JSON error on stderr.

    The Minutes sync uses ``server_key`` and the provider message to tell a
    single inaccessible minute from a broken credential.  Parsing the whole
    stderr as one JSON document dropped those fields whenever the CLI emitted
    a warning first.
    """
    payload = json.dumps(
        {
            "error": {
                "category": "api",
                "code": 1,
                "message": '{"errorCode":"1086","errorMsg":"none"}',
                "reason": "business_error",
                "server_key": "minutes",
                "operation": "tools/call",
            }
        }
    )
    monkeypatch.setattr(
        "app.dws_client.subprocess.run",
        lambda *args, **kwargs: subprocess.CompletedProcess(
            args=["dws"],
            returncode=1,
            stdout="",
            stderr=f"2026/12/24 WARN plugin: descriptor conflict\n{payload}\n",
        ),
    )
    client = DwsClient(dws_bin="dws")

    with pytest.raises(DwsError) as raised:
        client.run_json(["dws", "minutes", "get", "info", "--id", "u1"])

    assert raised.value.code == "1"
    assert not raised.value.retryable_external_dependency
    assert raised.value.business_message == '{"errorCode":"1086","errorMsg":"none"}'
    assert raised.value.server_key == "minutes"


def test_the_push_title_of_a_markdown_message_has_no_markdown_markers():
    client = DwsClient(dws_bin="dws")

    command = client.build_send_message_command(
        conversation_id=None,
        text="> Riley: 看一下\n\n## 结论\n\n**先出方案**。\n\n- 张三：周五前",
        user_id="user-1",
    )

    title = command[command.index("--title") + 1]
    assert "**" not in title and "##" not in title and "- " not in title
    assert title.startswith("结论 先出方案")


@pytest.mark.parametrize('stable_sender', ['principal', 'open-principal'])
def test_parse_current_typed_message_ledger_preserves_exact_original_object(stable_sender):
    from app.dws_client import DwsUserProfile
    row = {'conversationId':'original-cid','messageId':'original-message',
           'sender':'Principal','senderId':stable_sender,
           'createTime':'2026-10-06 09:43:12','text':'Exact approved test body',
           'quotedMessage': {'messageId':'original-trigger','text':'Original trigger'}}
    payload = {'contractVersion':'im.message-list.v1','messages':[row],
               'count':1,'complete':True,'hasMore':False,'failures':[]}
    messages = DwsClient.parse_messages(payload, conversation_title='Self', single_chat=True)
    assert len(messages) == 1
    message = messages[0]
    assert message.open_conversation_id == 'original-cid'
    assert message.open_message_id == 'original-message'
    assert message.content == row['text']
    assert message.quoted_message_id == 'original-trigger'
    assert message.quoted_content == 'Original trigger'
    assert message.raw_payload == row
    client = DwsClient()
    client.get_current_user_id = lambda: 'principal'
    client.search_user_profiles = lambda name: [DwsUserProfile(user_id='principal', name='Principal', open_dingtalk_id='open-principal')]
    assert client.is_current_user_message(message)
    unknown = message.model_copy(update={'raw_payload':dict(row, senderId='someone-else')})
    with pytest.raises(DwsError, match='unique DingTalk sender'):
        client.is_current_user_message(unknown)


def test_recent_group_activity_reads_last_message_times_from_one_chat_list_page():
    from datetime import datetime, timedelta, timezone

    client = DwsClient.__new__(DwsClient)
    client.dws_bin = "dws"
    commands = []
    client.run_json = lambda command, **kwargs: commands.append(command) or {
        "chats": [
            {"openConversationId": "cid-a", "lastMsgCreateAt": "2026-12-11T18:12:37.855+08:00"},
            {"openConversationId": "cid-b", "lastMsgCreateAt": ""},
        ],
        "complete": False,
    }

    activity = client.recent_group_activity()

    assert commands == [["dws", "chat", "+chat-list", "--page-size", "100", "--format", "json"]]
    assert activity == {"cid-a": datetime(2026, 12, 11, 18, 12, 37, 855000, tzinfo=timezone(timedelta(hours=8)))}


def test_todo_executor_uid_requires_an_explicit_enterprise_identity_binding():
    client = RecordingDwsClient({"success": True, "result": [
        {"title": "A", "_searchEvidence": {"identityRefs": [
            {"domain": "contact.userId", "value": "different-id"},
            {"domain": "aisearch.actor", "value": "111"},
        ]}},
        {"title": "A", "_searchEvidence": {"identityRefs": [
            {"domain": "contact.userId", "value": "org-id"},
            {"domain": "aisearch.actor", "value": "222"},
        ]}},
    ]})
    assert client.resolve_todo_executor_uid(user_id="org-id", name="A") == "222"

    client.payload["result"].append({"_searchEvidence": {"identityRefs": [
        {"domain": "contact.userId", "value": "org-id"},
        {"domain": "aisearch.actor", "value": "333"},
    ]}})
    with pytest.raises(DwsError, match="uniquely bind"):
        client.resolve_todo_executor_uid(user_id="org-id", name="A")
