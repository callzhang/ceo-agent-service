import pytest

from scripts.dingteam_okr_connector_snapshot import collect_objective_snapshot


def test_snapshot_follows_provider_paging_and_checks_member_and_kr_ids():
    roster = {"managers": [{"user_id": "one"}, {"user_id": "two"}]}
    calls = []

    def read(tool, params):
        calls.append((tool, params))
        if tool == "get_user_okr_periods":
            return {"items": [{"name": "2026年4季度", "mainId": "q4"}]}, "period-schema"
        page = params["pageNo"]
        objective = f"objective-{page}"
        return {"pageNo": page, "totalCount": 2, "totalPages": 2, "items": [
            {"id": objective, "owner": roster["managers"][page - 1]["user_id"],
             "krCells": [{"id": f"kr-{page}", "objectiveId": objective}]},
        ]}, "objective-schema"

    snapshot = collect_objective_snapshot(read=read, roster=roster, space_id="1", period_label="2026 Q4")

    assert snapshot["objectiveCount"] == 2
    assert [call[1]["pageNo"] for call in calls[1:]] == [1, 2]
    assert calls[1][1]["userIds"] == ["one", "two"]
    assert [row["owner"] for row in snapshot["objectives"]] == ["one", "two"]


def test_snapshot_rejects_wrong_owner_in_a_provider_result():
    def read(tool, _params):
        if tool == "get_user_okr_periods":
            return {"items": [{"name": "2026年4季度", "mainId": "q4"}]}, "period-schema"
        return {"pageNo": 1, "totalCount": 1, "totalPages": 1, "items": [
            {"id": "objective", "owner": "different-account", "krCells": []},
        ]}, "objective-schema"

    with pytest.raises(ValueError, match="outside the bound roster"):
        collect_objective_snapshot(
            read=read, roster={"managers": [{"user_id": "requested"}]}, space_id="1", period_label="2026 Q4",
        )
