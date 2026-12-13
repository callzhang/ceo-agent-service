import copy
import json
import sys
from types import SimpleNamespace

import pytest

from app import email_ego_session
from app.okr_review import DwsLiveOkrSource
from app.weekly_okr_report import ManagerIdentity, collect_weekly_okr_member
from scripts import dingteam_okr_ego_source as source


@pytest.fixture(autouse=True)
def formatting_contract(monkeypatch):
    # The Skill installed in production owns text formatting. CI exercises
    # the new browser evidence contract independently of the local Skill catalog.
    def periods(value):
        if value["code"] != 0:
            raise RuntimeError("provider refused the period list")
        return value["data"]["list"]

    formatter = SimpleNamespace(
        validated_personal_periods=periods,
        normalized_period=lambda label: {"2026年4季度": "2026q4", "2026 Q4": "2026q4"}[label],
        comment_text=lambda value: json.loads(value)[0]["text"],
        aggregate_comments=lambda comments: "\n".join(row["text"] for row in comments),
        aggregate_history=lambda rows: "",
        _kr_match_key=lambda label: label,
        _merge_updates=lambda history, comments: comments or history,
        progress_percent=lambda value: value,
        text_from_rich_text=lambda value: value or "",
        DINGTEAM_APP_ID="app",
        DINGTEAM_SUITE_ID="suite",
    )
    monkeypatch.setattr(source, "_dingteam", lambda: SimpleNamespace(browser=SimpleNamespace(
        direct=formatter,
        ENTRY_URL="https://dingokr.dingteam.com/okr?corpid=org&appid=app&suiteid=suite",
    )))


def envelope(data):
    return {"code": 0, "data": data}


def page(rows, *, number=1, pages=1, count=None):
    return envelope({
        "pageNo": number, "totalPages": pages,
        "totalCount": len(rows) if count is None else count, "list": rows,
    })


@pytest.fixture
def captured():
    return {
        "userId": "member-1",
        "periods": envelope({"list": [{"name": "2026年4季度", "okrId": "q4"}]}),
        "objectives": [page([{
            "id": "o1", "name": "Ship", "weight": 50, "progress": 0.5,
            "krCells": [{"id": "kr1", "objectiveId": "o1", "content": "Pilot"}],
        }])],
        "evidence": [{
            "objectiveId": "o1",
            "comments": [
                page([], pages=2, count=1),
                page([{
                    "type": 5, "richTextContent": json.dumps([{"text": "Pilot now live"}]),
                    "krInfo": {"krId": "kr1"}, "creator": {"name": "Member"},
                }], number=2, pages=2, count=1),
            ],
            "keyResults": [{
                "krId": "kr1",
                "detail": envelope({"id": "kr1", "content": "Pilot", "weight": 100, "progress": 0.5}),
                "history": envelope({"histories": []}),
            }],
        }],
    }


def test_ego_receipt_flows_through_normal_weekly_member_contract(captured):
    class LiveSource:
        def fetch_user_okr(self, *, user_id, period_label):
            return source.assemble_live_okr(captured, user_id=user_id, period_label=period_label)

    result = collect_weekly_okr_member(
        source=LiveSource(), manager=ManagerIdentity("Member", "Manager", "member-1", "open-1"),
        period_label="2026 Q4",
    )
    assert result["sourceOutcome"]["kind"] == "collected"
    live = result["liveOkr"]
    assert live["source"]["objectiveListReceipt"] == {"providerCode": 0, "complete": True, "count": 1}
    assert live["processed"]["okrRows"][1]["krId"] == "kr1"
    assert "Pilot now live" in live["processed"]["okrRows"][1]["krDetailsUpdatesAggregated"]


@pytest.mark.parametrize("change", ["foreign_member", "missing_comment_page", "foreign_detail", "missing_history", "provider_failure"])
def test_ego_receipt_rejects_wrong_identity_or_missing_evidence(captured, change):
    raw = copy.deepcopy(captured)
    objective = raw["evidence"][0]
    if change == "foreign_member":
        raw["userId"] = "other"
    elif change == "missing_comment_page":
        objective["comments"].pop()
    elif change == "foreign_detail":
        objective["keyResults"][0]["detail"]["data"]["id"] = "other"
    elif change == "missing_history":
        objective["keyResults"][0]["history"]["data"] = {}
    else:
        raw["objectives"][0]["code"] = 103
    with pytest.raises((ValueError, RuntimeError)):
        source.assemble_live_okr(raw, user_id="member-1", period_label="2026 Q4")


def test_only_verified_period_list_can_establish_absence(captured):
    raw = {"userId": "member-1", "periods": envelope({"list": []})}
    result = source.assemble_live_okr(raw, user_id="member-1", period_label="2026 Q4")
    assert result["availability"] == {
        "status": "goals_not_established", "periodsComplete": True, "providerCode": 0,
    }
    raw["periods"]["code"] = 103
    with pytest.raises(RuntimeError):
        source.assemble_live_okr(raw, user_id="member-1", period_label="2026 Q4")


@pytest.mark.parametrize("channel", ["stdout", "stderr"])
def test_collect_accepts_typed_frame_from_noninteractive_sdk(monkeypatch, captured, channel):
    reply = {"stdout": "", "stderr": ""}
    reply[channel] = "other diagnostic\n" + source.RECEIPT_PREFIX + json.dumps(captured) + "\n"
    def run(command, **kwargs):
        assert command[-1] == "nodejs"
        assert "spaceId" not in kwargs["input"]
        assert kwargs["capture_output"]
        return SimpleNamespace(returncode=0, **reply)

    monkeypatch.setattr(source.subprocess, "run", run)
    assert source._collect("member-1", "2026 Q4") == captured


def test_ego_login_failure_reaches_weekly_member_as_a_shared_source_failure(monkeypatch, capsys, tmp_path):
    config = source._dingteam()

    def source_failure(error, *, user_id, period_label, scope, code):
        return {
            "userId": user_id, "periodLabel": period_label,
            "failure": {"scope": scope, "code": code, "detail": str(error)},
        }

    config._source_failure = source_failure
    monkeypatch.setattr(source, "_dingteam", lambda: config)
    monkeypatch.setattr(email_ego_session, "ego_workspace_lock", lambda: (tmp_path / "ego.lock").open("w"))
    browser_result = {
        "failureCode": "okr_ego_login_required",
        "failure": "Continue Dingteam OKR sign-in in the existing Ego Lite window",
    }
    monkeypatch.setattr(source.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(
        returncode=0, stdout="", stderr=source.RECEIPT_PREFIX + json.dumps(browser_result),
    ))
    monkeypatch.setattr(sys, "argv", ["ego-source", "--user-id", "member-1", "--period-label", "2026 Q4"])
    assert source.main() == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["failure"]["code"] == "okr_ego_login_required"
    assert payload["failure"]["scope"] == "shared"

    result = collect_weekly_okr_member(
        source=DwsLiveOkrSource(
            dws=SimpleNamespace(run_json=lambda *args, **kwargs: payload),
            command_template=["weekly-source", "{user_id}", "{period_label}"],
        ),
        manager=ManagerIdentity("Member", "Manager", "member-1", "open-1"),
        period_label="2026 Q4",
    )
    assert result["sourceOutcome"]["kind"] == "source_failed"
    assert result["sourceOutcome"]["scope"] == "shared"
    assert "okr_ego_login_required" in result["sourceOutcome"]["evidence"]
    assert "liveOkr" not in result
    assert "availabilityReceipt" not in result
