import pytest

from app.dws_client import DwsClient, DwsError


def test_creator_inventory_reads_both_states_and_final_page(monkeypatch):
    dws = DwsClient()

    def run(cmd):
        page = int(cmd[cmd.index("--page") + 1])
        status = cmd[cmd.index("--status") + 1]
        assert cmd[cmd.index("--size") + 1] == "20"
        return {
            "success": True,
            "result": {
                "page": page,
                "hasMore": page == 1,
                "todoCards": [{"taskId": status + str(page), "subject": "title"}],
            },
        }

    monkeypatch.setattr(dws, "run_json", run)
    assert {x["taskId"] for x in dws.list_created_todos()} == {
        "true1",
        "true2",
        "false1",
        "false2",
    }


@pytest.mark.parametrize(
    "bad",
    [
        {},
        {"hasMore": False, "page": 2, "todoCards": [{}]},
        {"hasMore": True, "page": 2, "todoCards": [{"taskId": "1", "subject": "x"}]},
    ],
)
def test_partial_search_cannot_authorize_creation(monkeypatch, bad):
    dws = DwsClient()

    def run(cmd):
        if "+search" in cmd:
            raise DwsError("未耗尽待办分页")
        return {
            "success": True,
            "result": bad
            if cmd[cmd.index("--page") + 1] != "1"
            else {
                "page": 1,
                "hasMore": True,
                "todoCards": [{"taskId": "1", "subject": "x"}],
            },
        }

    monkeypatch.setattr(dws, "run_json", run)
    with pytest.raises(DwsError):
        dws.search_todo_tasks("absent")


@pytest.mark.parametrize(
    "case", ["success", "stale", "missing", "changed", "uncertain", "existing"]
)
def test_resume_only_verified_original_follow_up(tmp_path, case):
    import json
    from types import SimpleNamespace
    from app.meeting_alignment_models import (
        MeetingAlignmentAuditResult,
        MeetingFollowUpTodo,
        persist_audited_meeting_decision,
    )
    from app.meeting_alignment_delivery import MeetingDeliveryResult
    from app.meeting_follow_up import meeting_todo_key
    from app.meeting_todo_recovery import recover_meeting_todos
    from app.store import AutoReplyStore
    from test_meeting_alignment_delivery import send_decision

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    jid = store.upsert_meeting_alignment_job(
        meeting_id="meeting",
        title="Meeting",
        participants_json="[]",
        source_json="{}",
        ended_at="2026-10-12 00:00:00",
        eligible_at="2026-10-12 00:10:00",
        status="failed",
    )
    todo = MeetingFollowUpTodo(
        kind="delivery", title="original", executor_user_id="u-a"
    )
    decision = send_decision(target="direct", mention_names=[]).model_copy(
        update={"follow_up_todos": [todo]}
    )
    raw = persist_audited_meeting_decision(
        decision,
        MeetingAlignmentAuditResult(
            outcome="approve", summary="Reviewed", feedback=None
        ),
        audit_session_id="audit",
    )
    key = store.resolve_meeting_alignment_delivery_key(
        store.get_meeting_delivery_key(jid),
        target_kind="user",
        target_id="u-a",
    )
    prepared = store.prepare_meeting_alignment_message(
        delivery_key=key,
        body=decision.final_message,
        original_text="",
        target_kind="user",
        target_id="u-a",
        feedback_base_url="https://example.org",
    )
    receipt = {"result": {"openTaskId": "original"}}
    store.record_outbound_postfix_receipt(
        "dingtalk", key, receipt, operation="send_message"
    )
    saved = MeetingDeliveryResult(
        target_kind="direct",
        target_id="u-a",
        target_title="A",
        resolved_mentions=[],
        unresolved_mention_names=[],
        send_result=receipt,
        message_text=prepared.final_body,
    )
    store.update_meeting_alignment_job(
        jid,
        decision_json=raw,
        target_kind="direct",
        target_id="u-a",
        final_message=prepared.final_body,
        send_result_json=saved.model_dump_json(),
        error=json.dumps({"kind": "meeting_todo"}),
    )
    key = meeting_todo_key(jid, todo)
    if case == "uncertain":
        store.claim_meeting_todo_creation(key)
    created = []
    card = {"taskId": "one", "subject": "original", "executorIds": ["u-a"]}

    class Provider:
        def get_current_user_profile(self):
            return SimpleNamespace(open_dingtalk_id="me")

        def read_complete_message_window(self, con, *args):
            assert con.direct_user_id == "u-a"
            return (
                []
                if case == "missing"
                else [
                    SimpleNamespace(
                        open_message_id="mid",
                        sender_open_dingtalk_id="me",
                        content=prepared.final_body,
                    )
                ]
            )

        def list_created_todos(self):
            if case == "changed":
                store.update_meeting_alignment_job(jid, source_json='{"changed":true}')
            return [card] if case == "existing" else []

        def create_todo_task(self, **kwargs):
            created.append(kwargs["title"])
            return card

        def get_todo_task(self, tid):
            assert tid == "one"
            return card

    def resume():
        return recover_meeting_todos(
            store,
            Provider(),
            jid,
            active_keys=set() if case == "stale" else {key},
            apply=True,
        )

    if case in {"changed", "missing", "uncertain"}:
        with pytest.raises((DwsError, ValueError)):
            resume()
    else:
        assert resume()["queued"] == (case != "stale")
    assert created == (["original"] if case == "success" else [])
    job = store.get_meeting_alignment_job(jid)
    assert job.send_result_json == saved.model_dump_json()
    assert job.status == (
        "ready_to_send" if case in {"success", "existing"} else "failed"
    )
