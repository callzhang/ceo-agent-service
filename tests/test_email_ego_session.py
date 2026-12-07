import os

from app.email_ego_session import EgoEmailSession


def test_child_session_keeps_the_private_entry_out_of_process_arguments(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "app.email_ego_session.ego_workspace_lock",
        lambda _space_id: (tmp_path / "workspace.lock").open("a"),
    )
    runner = tmp_path / "simulate-ego"
    runner.write_text(r"""#!/usr/bin/env python3
import json, re, socket, sys
assert "synthetic-private-token" not in " ".join(sys.argv)
settings = json.loads(re.search(r"const sessionConfig = (\{[^\n]+\});", sys.argv[-1]).group(1))
with socket.socket(socket.AF_UNIX) as link:
    link.connect(settings["socketPath"])
    with link.makefile("rwb") as frames:
        for line in frames:
            message = json.loads(line)
            if message["op"] == "open":
                assert message["entry"].endswith("synthetic-private-token")
                response = {"ok": True, "value": "opened"}
            elif message["op"] == "dispatchNavigation":
                response = {"ok": True, "value": "scheduled"}
            else:
                assert message["op"] == "close"
                response = {"ok": True}
            frames.write(json.dumps(response).encode() + b"\n")
            frames.flush()
            if message["op"] == "close":
                break
""")
    os.chmod(runner, 0o700)
    url = "https://newsletter.example/optout?ref=synthetic-private-token"
    with EgoEmailSession(space_id=7, entry=url, executable=runner, timeout=5) as session:
        assert session.dispatch_navigation(url) == "scheduled"
        endpoint = session.endpoint
        assert endpoint.is_socket()
    assert not endpoint.exists()
    assert not endpoint.parent.exists()
