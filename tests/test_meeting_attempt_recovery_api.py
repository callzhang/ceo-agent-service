from tests.test_console_web_api import _client
from app.store import AutoReplyStore


def test_meeting_history_rerun_refreshes_source_only_for_latest_attempt(
    tmp_path, monkeypatch
):
    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    task_id = store.upsert_meeting_alignment_job(
        meeting_id="meeting-history-rerun",
        title="项目验收会",
        source_json='{"summary":"核对验收标准"}',
        participants_json="[]",
        ended_at="2026-10-22T10:00:00Z",
        eligible_at="2026-10-22T10:05:00Z",
        status="failed",
    )
    earlier_run = store.create_professional_run(task_id, status="failed", error="old")
    latest_run = store.create_professional_run(task_id, status="failed", error="latest")
    calls = []

    def refresh_source(store_arg, dws, *, now, limit, meeting_id, feature_registry, source_message_id):
        assert source_message_id is None
        calls.append((store_arg, dws, limit, meeting_id))
        return [{"outcome": "queued", "job_id": task_id, "meeting_id": meeting_id}]

    class FakeDws:
        pass

    monkeypatch.setattr(
        "app.web_api.registration.queue_recent_meeting_alignment_replay",
        refresh_source,
        raising=False,
    )
    monkeypatch.setattr("app.audit_web.DwsClient", lambda **_kwargs: FakeDws())

    with _client(tmp_path) as client:
        stale = client.post(f"/api/console/meeting-attempts/{earlier_run}/rerun")
        accepted = client.post(f"/api/console/meeting-attempts/{latest_run}/rerun")

    assert stale.status_code == 409
    assert stale.json()["code"] == "attempt_not_latest"
    assert accepted.status_code == 200
    assert len(calls) == 1
    assert calls[0][0].path == store.path
    assert calls[0][2:] == (1, "meeting-history-rerun")
    assert store.get_meeting_alignment_job(task_id).status == "failed"


def test_exact_meeting_history_rerun_accepts_duplicate_native_rows(tmp_path, monkeypatch):
    from tests.test_meeting_alignment import FakeDws, ended_meeting, NOW

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    meeting = ended_meeting()
    task_id = store.upsert_meeting_alignment_job(
        meeting_id=meeting["taskUuid"], title="Meeting", source_json="{}",
        participants_json="[]", ended_at=meeting["endTimeISO"],
        eligible_at=NOW.isoformat(), status="failed",
    )
    run_id = store.create_professional_run(task_id, status="failed", error="original failure")
    dws = FakeDws(minutes_pages={"": {
        "items": [meeting, dict(meeting)], "has_more": False, "next_token": "",
    }})
    monkeypatch.setattr("app.audit_web.DwsClient", lambda **_kwargs: dws)

    with _client(tmp_path) as client:
        response = client.post(f"/api/console/meeting-attempts/{run_id}/rerun",
                               json={"source_message_id": "msgLookup=="})

    assert response.status_code == 200
    assert response.json()["ok"] is True
    assert store.get_meeting_alignment_job(task_id).status == "pending"
    import json
    source = json.loads(store.get_meeting_alignment_job(task_id).source_json)
    assert source["source_message_id"] == "msgLookup=="
    assert dws.info_calls == [meeting["taskUuid"]]
    assert store.list_meeting_alignment_runs(task_id)[0].id == run_id
    assert store.get_meeting_alignment_run(run_id).status == "failed"


def test_exact_history_rerun_refreshes_by_saved_id_outside_discovery_window(tmp_path, monkeypatch):
    import json
    from tests.test_meeting_alignment import FakeDws, ended_meeting, NOW

    store = AutoReplyStore(tmp_path / "worker.sqlite3")
    meeting = ended_meeting()
    mid = meeting["taskUuid"]
    task_id = store.upsert_meeting_alignment_job(
        meeting_id=mid, title="Meeting", source_json=json.dumps({"minutes_list_item": meeting}),
        participants_json="[]", ended_at=meeting["endTimeISO"],
        eligible_at=NOW.isoformat(), status="failed",
    )
    run_id = store.create_professional_run(task_id, status="failed", error="failed")
    dws = FakeDws(minutes_pages={"": {"items": [], "has_more": False}}, info={mid: meeting})
    monkeypatch.setattr("app.audit_web.DwsClient", lambda **_kwargs: dws)
    with _client(tmp_path) as client:
        response = client.post(f"/api/console/meeting-attempts/{run_id}/rerun")
    assert response.status_code == 200
    assert not dws.minutes_calls
    assert dws.info_calls == [mid]
    assert store.get_meeting_alignment_job(task_id).status == "pending"
    assert store.get_meeting_alignment_run(run_id).status == "failed"
