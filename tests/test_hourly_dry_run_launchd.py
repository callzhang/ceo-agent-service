from pathlib import Path
import plistlib
import subprocess
import os


REPO_ROOT = Path(__file__).resolve().parents[1]


def test_env_example_sets_default_codex_agent_settings():
    content = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")

    assert "\nCEO_CODEX_MODEL=gpt-6.1-terra\n" in content
    assert "\nCEO_CODEX_MODEL_REASONING_EFFORT=medium\n" in content


def test_local_service_script_runs_single_main_service(tmp_path: Path):
    script = REPO_ROOT / "scripts" / "run-local-service.sh"

    content = script.read_text(encoding="utf-8")

    assert '${HOME}/.local/bin' in content
    assert 'export CODEX_HOME="${CODEX_HOME:-${HOME}/.codex}"' in content
    assert "CEO_CODEX_MODEL" not in content
    assert "CEO_CODEX_MODEL_REASONING_EFFORT" not in content
    assert 'export HOME="${CEO_SERVICE_HOME:-${HOME}}"' in content
    assert 'export PYTHONPATH="${PYTHONPATH:-.}"' in content
    assert "export PYTHONDONTWRITEBYTECODE=1" in content
    assert 'export CEO_CONDA_PREFIX="${CEO_CONDA_PREFIX:-${HOME}/miniforge3}"' in content
    assert 'export CEO_PYTHON="${CEO_PYTHON:-${CEO_CONDA_PREFIX}/bin/python}"' in content
    assert ".venv/bin/python" not in content
    assert 'export CEO_WORKSPACE="${CEO_WORKSPACE:-${HOME}/Documents/memory}"' in content
    assert "DWS_DISABLE_KEYCHAIN" not in content
    assert "DWS_KEYCHAIN_DIR" not in content
    assert 'export CEO_DING_ROBOT_NAME="${CEO_DING_ROBOT_NAME:-磊哥}"' in content
    assert "CEO_PRODUCER_INTERVAL_SECONDS" not in content
    assert "CEO_CONSUMER_POLL_INTERVAL_SECONDS" not in content
    assert "CEO_MEETING_PRODUCER_INTERVAL_SECONDS" not in content
    assert "CEO_MEETING_CONSUMER_POLL_INTERVAL_SECONDS" not in content
    assert "CEO_MEETING_SETTLE_SECONDS" not in content
    assert "CEO_TASK_WORK_ITEM_INTERVAL_SECONDS" not in content
    assert "CEO_TASK_DAILY_INTERVAL_SECONDS" not in content
    assert "CEO_OKR_LIVE_SOURCE_COMMAND" in content
    probe = tmp_path / "print-okr-source"
    probe.write_text('#!/bin/sh\nprintf "%s\\n" "$CEO_OKR_LIVE_SOURCE_COMMAND"\n', encoding="utf-8")
    probe.chmod(0o755)
    result = subprocess.run(
        ["bash", str(script)],
        capture_output=True,
        text=True,
        env={**os.environ, "HOME": str(tmp_path), "CEO_PYTHON": str(probe), "CEO_MAX_BATCHES": "1", "CEO_OKR_LIVE_SOURCE_COMMAND": ""},
        timeout=10,
    )
    assert result.returncode == 0, result.stderr
    assert f"{probe} {REPO_ROOT}/scripts/dingteam_okr_headless_source.py --user-id {{user_id}} --period-label {{period_label}}" in result.stdout
    assert "'{user_id}'" in content
    assert "'{period_label}'" in content
    assert 'if [[ -z "${CEO_OKR_LIVE_SOURCE_COMMAND:-}" ]]' in content
    assert "CEO_PRINCIPAL_NAME" not in content
    assert "CEO_MENTION_ALIASES" not in content
    assert "CEO_ASSISTANT_SIGNATURE" not in content
    assert "service" in content
    assert "--producer-interval-seconds" not in content
    assert "--consumer-poll-interval-seconds" not in content


def test_main_launch_agent_runs_single_keepalive_supervisor():
    plist_path = REPO_ROOT / "launchd" / "com.ceo-agent-service.main.plist"

    with plist_path.open("rb") as file:
        plist = plistlib.load(file)

    assert plist["Label"] == "com.ceo-agent-service.main"
    assert plist["RunAtLoad"] is True
    assert plist["KeepAlive"] is True
    assert "StartInterval" not in plist
    assert plist["StandardOutPath"].endswith("ceo-agent-service-main.out.log")
    assert plist["StandardErrorPath"].endswith("ceo-agent-service-main.err.log")
    # A named script, so macOS Background Items shows "ceo-agent-service"
    # rather than "zsh" for this job.
    assert plist["ProgramArguments"] == ["__SERVICE_ROOT__/scripts/ceo-agent-service"]
    launcher = REPO_ROOT / "scripts" / "ceo-agent-service"
    assert os.access(launcher, os.X_OK)
    command = [None, None, launcher.read_text(encoding="utf-8")]
    assert "app.service_supervisor" in command[2]
    assert "export PYTHONDONTWRITEBYTECODE=1" in command[2]
    assert 'CEO_CONDA_PREFIX="${CEO_CONDA_PREFIX:-${HOME}/miniforge3}"' in command[2]
    assert 'CEO_PYTHON="${CEO_PYTHON:-${CEO_CONDA_PREFIX}/bin/python}"' in command[2]
    assert 'export CODEX_HOME="${CODEX_HOME:-${HOME}/.codex}"' in command[2]
    assert ".venv/bin/python" not in command[2]
    assert "app.cli service" not in command[2]
    assert "--producer-interval-seconds" not in command[2]
    assert "--consumer-poll-interval-seconds" not in command[2]
    assert "CEO_PRODUCER_INTERVAL_SECONDS" not in command[2]
    assert "CEO_CONSUMER_POLL_INTERVAL_SECONDS" not in command[2]
    assert "CEO_MEETING_PRODUCER_INTERVAL_SECONDS" not in command[2]
    assert "CEO_MEETING_CONSUMER_POLL_INTERVAL_SECONDS" not in command[2]
    assert "CEO_MEETING_SETTLE_SECONDS" not in command[2]
    assert "CEO_TASK_WORK_ITEM_INTERVAL_SECONDS" not in command[2]
    assert "CEO_TASK_DAILY_INTERVAL_SECONDS" not in command[2]
    assert "--host" in command[2]
    assert "--port" in command[2]
    assert "CEO_SERVICE_ROOT" in command[2]
    assert "--system-proxy" in command[2]
    assert 'CEO_MAX_BATCHES="${CEO_MAX_BATCHES:-4}"' in command[2]
    assert 'CEO_CONSUMER_WORKERS="${CEO_CONSUMER_WORKERS:-2}"' in command[2]
    assert plist["EnvironmentVariables"]["CEO_TASK_CODEX_TIMEOUT_SECONDS"] == "7200"
    assert plist["EnvironmentVariables"]["CEO_TASK_CODEX_IDLE_TIMEOUT_SECONDS"] == "300"
    assert plist["EnvironmentVariables"].get("CEO_AGENT_RUNTIME_ROUTES", "codex_oauth") == "codex_oauth"
    assert "DWS_DISABLE_KEYCHAIN" not in command[2]
    assert "DWS_KEYCHAIN_DIR" not in command[2]
    assert 'CEO_DING_ROBOT_NAME="${CEO_DING_ROBOT_NAME:-磊哥}"' in command[2]
    assert "CEO_NOT_SEND_MESSAGE=0" in command[2]
    assert "CEO_LIVE_SEND_BLOCKERS_ACCEPTED=1" in command[2]
    assert "CEO_OKR_LIVE_SOURCE_COMMAND" in command[2]
    assert "CEO_CODEX_MODEL" not in command[2]
    assert "CEO_CODEX_MODEL_REASONING_EFFORT" not in command[2]
    assert "dingteam_okr_headless_source.py --user-id " in command[2]
    assert "'{user_id}'" in command[2]
    assert "'{period_label}'" in command[2]
    assert 'if [[ -z "${CEO_OKR_LIVE_SOURCE_COMMAND:-}" ]]' in command[2]
    probe = subprocess.run(
        [
            "zsh",
            "-fc",
            command[2].split("\nexec ", 1)[0]
            + '; print -r -- "$CEO_OKR_LIVE_SOURCE_COMMAND"',
        ],
        check=False,
        capture_output=True,
        text=True,
        env={"HOME": "/tmp/ceo-test-home", "CEO_SERVICE_ROOT": "/tmp"},
    )
    assert probe.returncode == 0, probe.stderr
    assert "--user-id {user_id} --period-label {period_label}" in probe.stdout
    env = plist["EnvironmentVariables"]
    assert "HTTP_PROXY" not in env
    assert "HTTPS_PROXY" not in env
    assert "ALL_PROXY" not in env
    assert "dingokr.dingteam.com" in env["NO_PROXY"]
    # Derek, 2026-09-25: no machine paths in the template. The service root
    # defaults to ~/Services/ceo-agent-service (the production checkout), the
    # conda prefix to ~/miniforge3, both from $HOME inside the command.
    assert not any("/Users/" in value for value in env.values())
    assert "CEO_SERVICE_ROOT" not in env
    assert "CEO_CONDA_PREFIX" not in env
    assert "${HOME:?HOME must be set}/Services/ceo-agent-service" in command[2]
    assert env["PYTHONDONTWRITEBYTECODE"] == "1"
    # The production launchd job must preserve the explicitly enabled WeChat
    # channel. The app-level defaults remain disabled for safety in other runs.
    assert env["CEO_WECHAT_READER_ENABLED"] == "1"
    assert env["CEO_WECHAT_SENDER_ENABLED"] == "1"
    assert env["CEO_WECHAT_SEND_MODE"] == "auto"
    assert "HOME" not in env
    assert "CODEX_HOME" not in env
    assert "DWS_DISABLE_KEYCHAIN" not in env
    assert "DWS_KEYCHAIN_DIR" not in env
    assert "CEO_WORKER_DB" not in env
    assert "CEO_WORKSPACE" not in env
    assert "CEO_WORK_PROFILE_PATH" not in env
    assert "CEO_MENTION_ALIASES" not in env
    assert "CEO_CURRENT_USER_DISPLAY_NAMES" not in env
    assert "CEO_ASSISTANT_SIGNATURE" not in env
    assert "CEO_HANDOFF_ACK" not in env
    assert "CEO_DING_ROBOT_NAME" not in env
    assert "/Users/principal" not in command[2]
    assert "run-reply-producer.sh" not in command[2]
    assert "run-reply-consumer.sh" not in command[2]
    assert "run-audit-web.sh" not in command[2]


def test_hourly_dry_run_install_script_installs_and_kickstarts_launch_agent():
    script = REPO_ROOT / "scripts" / "install-auto-reply-agents.sh"

    content = script.read_text(encoding="utf-8")

    assert "com.ceo-agent-service.main.plist" in content
    assert (
        'plist_names=(\n  "com.ceo-agent-service.main.plist"\n)' in content
    )
    assert '  "com.ceo-agent-service.audit-web.plist"' in content
    assert "com.ceo-agent-service.reply-producer" in content
    assert "com.ceo-agent-service.reply-consumer" in content
    assert "com.ceo-agent-service.audit-web" in content
    assert "PlistBuddy" not in content
    assert "legacy_label_prefix=\"com.$(id -un).ceo-agent-service\"" in content
    assert "${legacy_label_prefix}.reply-producer" in content
    assert "${legacy_label_prefix}.reply-consumer" in content
    assert "${legacy_label_prefix}.audit-web" in content
    assert "${legacy_label_prefix}.hourly-dry-run" in content
    assert "${legacy_label_prefix}.dry-run-consumer" in content
    assert "${legacy_label_prefix}.memory-flush" in content
    assert "launchctl bootout" in content
    assert "launchctl bootstrap" in content
    assert "launchctl kickstart -k" in content
    assert "mkdir -p" in content


def test_dws_auth_env_probe_reproduces_file_keychain_boundary_without_native_keychain():
    script = REPO_ROOT / "scripts" / "check-dws-auth-env.sh"

    content = script.read_text(encoding="utf-8")

    assert "list-unread-conversations" in content
    assert "default-user-auth" in content
    assert "forced-file-keychain" in content
    assert "wrong-file-keychain" not in content
    assert 'repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"' in content
    assert 'keychain_dir="${DWS_KEYCHAIN_DIR:-${repo_root}/data/dws-keychain}"' in content
    assert "DWS_DISABLE_KEYCHAIN=1" in content
    assert "DWS_KEYCHAIN_DIR=\"${keychain_dir}\"" in content
    assert "CEO_SERVICE_HOME" in content
    assert "--include-native-keychain" in content


def test_main_launcher_preserves_configured_okr_source():
    launcher = (REPO_ROOT / "scripts" / "ceo-agent-service").read_text(encoding="utf-8")
    configured_source = "python /configured/ego-source.py --user-id {user_id} --period-label {period_label}"
    probe = subprocess.run(
        ["zsh", "-fc", launcher.split("\nexec ", 1)[0] + '; print -r -- "$CEO_OKR_LIVE_SOURCE_COMMAND"'],
        check=False,
        capture_output=True,
        text=True,
        env={"HOME": "/tmp/ceo-test-home", "CEO_SERVICE_ROOT": "/tmp", "CEO_OKR_LIVE_SOURCE_COMMAND": configured_source},
    )
    assert probe.returncode == 0, probe.stderr
    assert probe.stdout.strip() == configured_source
