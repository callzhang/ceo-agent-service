from types import SimpleNamespace

import pytest

from app.store import AutoReplyStore
from app.wechat import cli
from app.wechat.models import WechatMessage


class RecordingReader:
    def __init__(self, self_user_id: str):
        self.self_user_id = self_user_id
        self.read_account = None

    def read_messages(self, account, **kwargs):
        del kwargs
        self.read_account = account
        return [
            WechatMessage(
                account_id=account.account_id,
                conversation_id="filehelper",
                message_id="m1",
                sender_id=self.self_user_id,
                sender_display_name="Derek",
                conversation_type="direct",
                direction="outbound",
                sent_at="2026-07-20T10:00:00+08:00",
                kind="text",
                text="hello",
                source_version=account.app_version,
            )
        ]


def _args(db):
    return SimpleNamespace(
        db=str(db), target_id="filehelper", type="direct", limit=100,
        include_text=False,
    )


def test_status_reports_the_ready_account_the_reader_syncs(tmp_path, monkeypatch, capsys):
    class Reader:
        def sync_account_state(self, store):
            store.upsert_wechat_read_state(
                account_id="acct-1", account_dir="", db_dir="",
                app_version="messenger-connector 1.0", self_user_id="wxid_self",
                capability_status="ready",
            )

    monkeypatch.setattr(cli, "_reader", lambda **kwargs: Reader())

    assert cli.cmd_status(SimpleNamespace(db=str(tmp_path / "worker.sqlite3"))) == 0
    assert "acct-1: ready self=wxid_self" in capsys.readouterr().out


def test_status_refuses_when_sync_leaves_no_ready_account(tmp_path, monkeypatch, capsys):
    class Reader:
        def sync_account_state(self, store):
            del store

    monkeypatch.setattr(cli, "_reader", lambda **kwargs: Reader())

    assert cli.cmd_status(SimpleNamespace(db=str(tmp_path / "worker.sqlite3"))) == 1
    assert "no ready WeChat account found" in capsys.readouterr().out


def test_read_recent_uses_persisted_ready_account_self_id(tmp_path, monkeypatch):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="self-1", capability_status="ready",
    )
    built_with = []
    reader = RecordingReader("self-1")

    def build_reader():
        built_with.append(True)
        return reader

    monkeypatch.setattr(cli, "_reader", build_reader)

    assert cli.cmd_read_recent(_args(db)) == 0
    assert built_with == [True]
    assert reader.read_account.self_user_id == "self-1"


def test_read_recent_detects_missing_self_id_for_unique_ready_account(
    tmp_path, monkeypatch,
):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="", capability_status="ready",
    )
    detector = SimpleNamespace(detect_self_username=lambda account: "self-1")
    reader = RecordingReader("self-1")
    built_with = []

    readers = iter((detector, reader))

    def build_reader():
        built_with.append(True)
        return next(readers)

    monkeypatch.setattr(cli, "_reader", build_reader)

    assert cli.cmd_read_recent(_args(db)) == 0
    assert built_with == [True, True]
    assert reader.read_account.self_user_id == "self-1"
    assert AutoReplyStore(db).get_wechat_read_state("acct-1")["self_user_id"] == "self-1"


def test_read_recent_refuses_to_guess_direction_without_self_id(
    tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="", capability_status="ready",
    )
    detector = SimpleNamespace(detect_self_username=lambda account: "")
    monkeypatch.setattr(cli, "_reader", lambda *, self_username="": detector)

    assert cli.cmd_read_recent(_args(db)) == 1
    assert "cannot determine current WeChat user" in capsys.readouterr().out


def test_read_recent_refuses_zero_persisted_ready_accounts(
    tmp_path, monkeypatch, capsys,
):
    monkeypatch.setattr(
        cli, "_reader", lambda **kwargs: (_ for _ in ()).throw(AssertionError("no read")),
    )

    assert cli.cmd_read_recent(_args(tmp_path / "worker.sqlite3")) == 1
    assert "exactly one persisted ready" in capsys.readouterr().out


def test_read_recent_refuses_blocked_persisted_account(tmp_path, monkeypatch, capsys):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="self-1", capability_status="blocked",
    )
    monkeypatch.setattr(
        cli, "_reader", lambda **kwargs: (_ for _ in ()).throw(AssertionError("no read")),
    )

    assert cli.cmd_read_recent(_args(db)) == 1
    assert "exactly one persisted ready" in capsys.readouterr().out


def test_read_recent_refuses_multiple_persisted_ready_accounts(
    tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    for account_id in ("acct-1", "acct-2"):
        store.upsert_wechat_read_state(
            account_id=account_id, account_dir=f"/{account_id}",
            db_dir=f"/{account_id}/db_storage", app_version="4.1.10",
            self_user_id=f"self-{account_id}", capability_status="ready",
        )
    monkeypatch.setattr(
        cli, "_reader", lambda **kwargs: (_ for _ in ()).throw(AssertionError("no read")),
    )

    assert cli.cmd_read_recent(_args(db)) == 1
    assert "exactly one persisted ready" in capsys.readouterr().out


@pytest.mark.parametrize("command", ["approve", "reject", "retry-absent"])
def test_historical_send_commands_are_no_longer_exposed(command):
    with pytest.raises(SystemExit) as error:
        cli.build_parser().parse_args([command, "--id", "107"])
    assert error.value.code == 2


def test_read_recent_parser_accepts_db_path():
    parser = cli.build_parser()
    args = parser.parse_args([
        "read-recent", "--db", "/tmp/w.sqlite3", "--target-id", "filehelper",
    ])
    assert args.db == "/tmp/w.sqlite3"


def test_produce_once_builds_direction_aware_reader(tmp_path, monkeypatch):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="self-1", capability_status="ready",
    )
    reader = object()
    built_with = []
    captured = []
    monkeypatch.setattr(
        cli, "_reader",
        lambda: built_with.append(True) or reader,
    )
    monkeypatch.setattr(
        cli.service, "run_produce_once",
        lambda store, used_reader, account, *, self_user_id: captured.append(
            (used_reader, account.self_user_id, self_user_id)
        ) or 0,
    )

    assert cli.cmd_produce_once(SimpleNamespace(db=str(db))) == 0
    assert built_with == [True]
    assert captured == [(reader, "self-1", "self-1")]


@pytest.mark.parametrize("command", [cli.cmd_produce_once])
def test_automatic_once_commands_reject_ready_account_without_self_id(
    command, tmp_path, monkeypatch, capsys,
):
    db = tmp_path / "worker.sqlite3"
    store = AutoReplyStore(db)
    store.upsert_wechat_read_state(
        account_id="acct-1", account_dir="/account", db_dir="/account/db_storage",
        app_version="4.1.10", self_user_id="", capability_status="ready",
    )
    monkeypatch.setattr(
        cli, "_reader", lambda **kwargs: (_ for _ in ()).throw(AssertionError("no read")),
    )

    assert command(SimpleNamespace(db=str(db))) == 1
    assert "no single ready account" in capsys.readouterr().out


def test_reader_errors_print_one_line_instead_of_a_traceback(tmp_path, monkeypatch, capsys):
    from app.wechat.reader_ipc import ReaderIpcError

    class RefusingReader:
        def sync_account_state(self, store):
            del store
            raise ReaderIpcError(
                "CEO WeChat Reader runs code version unstamped but this service expects 5c13bccbf8bef27b; "
                "rebuild and reinstall the Reader app.",
                code="reader_version_mismatch",
            )

    monkeypatch.setattr(cli, "_reader", lambda: RefusingReader())

    code = cli.main(["status", "--db", str(tmp_path / "worker.sqlite3")])

    out = capsys.readouterr().out
    assert code == 1
    assert out.count("\n") == 1
    assert out.startswith("WeChat Reader error (reader_version_mismatch): ")
    assert "rebuild and reinstall" in out
    assert "Traceback" not in out
