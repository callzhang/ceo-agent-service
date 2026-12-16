"""Collect Dingteam goals and key results through the published DingTalk connector."""

from __future__ import annotations

import argparse
from datetime import UTC, datetime
from functools import partial
import json
from pathlib import Path
import subprocess
import sys
from typing import Any, Callable

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.okr_review import _explicit_okr_quarter  # noqa: E402

CONNECTOR_ID = 10030
PAGE_SIZE = 20
ReadConnector = Callable[[str, dict[str, Any]], tuple[dict[str, Any], str]]


def read_dws_connector(tool: str, params: dict[str, Any], *, binary: str) -> tuple[dict[str, Any], str]:
    if tool not in {"get_user_okr_periods", "get_objective_list_by_period"}:
        raise ValueError("The DingTalk OKR snapshot only reads periods and objectives")
    arguments = json.dumps(params, ensure_ascii=False, separators=(",", ":"))
    command = [binary, "mcp", "published", "invoke", str(CONNECTOR_ID), tool, "--params", arguments]

    def run(mode: str) -> dict:
        result = subprocess.run([*command, mode, "--format", "json"], capture_output=True, text=True, timeout=40)
        if result.returncode != 0:
            raise ValueError(f"DingTalk OKR connector {tool} exited with {result.returncode}")
        response = json.loads(result.stdout)
        if not isinstance(response, dict) or response.get("tool") != tool:
            raise ValueError(f"DingTalk OKR connector returned an invalid result for {tool}")
        return response

    preview = run("--dry-run")
    if str(preview.get("mcpId")) != str(CONNECTOR_ID):
        raise ValueError("DingTalk OKR preview changed the connector")
    if preview.get("arguments") != params or preview.get("executed") is not False:
        raise ValueError("DingTalk OKR preview changed the read parameters")
    response = run("--yes")
    result = response.get("result") or {}
    digest = response.get("inputSchemaDigest")
    data = result.get("structuredContent")
    if (response.get("inputSchemaValidation") != "fresh_core_subset_snapshot"
            or not isinstance(digest, str) or not digest
            or result.get("isError") is not False or not isinstance(data, dict)):
        raise ValueError(f"DingTalk OKR connector did not verify {tool}")
    return data, digest


def collect_objective_snapshot(
    *, read: ReadConnector, roster: dict[str, Any], space_id: str, period_label: str,
) -> dict[str, Any]:
    """Keep an exact, paginated snapshot for the supplied roster and quarter."""
    managers = roster["managers"]
    user_ids = [manager["user_id"] for manager in managers]
    owners = set(user_ids)
    if not user_ids or len(user_ids) != len(owners) or not all(isinstance(i, str) and i.strip() for i in user_ids):
        raise ValueError("OKR roster has blank or duplicate user IDs")
    quarter = _explicit_okr_quarter(period_label)
    if quarter is None or quarter[0] is None:
        raise ValueError("The requested OKR period must specify the year and quarter")
    quarters, period_schema = read("get_user_okr_periods", {"spaceId": space_id, "type": 2, "menu": 1})
    matches = [item for item in quarters["items"] if _explicit_okr_quarter(item.get("name") or "") == quarter]
    if len(matches) != 1 or not isinstance(matches[0].get("mainId"), str) or not matches[0]["mainId"].strip():
        raise ValueError("DingTalk OKR did not return exactly one matching quarter")
    period = matches[0]
    params = {"spaceId": space_id, "periodId": period["mainId"], "type": 0, "userIds": user_ids, "pageSize": PAGE_SIZE}
    records = {}
    receipts = []
    total = pages = None
    page = 1
    while pages is None or page <= pages:
        payload, schema_digest = read("get_objective_list_by_period", {**params, "pageNo": page})
        if page == 1:
            total, pages = payload.get("totalCount"), payload.get("totalPages")
            if type(total) is not int or total < 0 or type(pages) is not int or pages < 0:
                raise ValueError("DingTalk OKR returned invalid objective totals")
        rows = payload.get("items")
        if (payload.get("pageNo") != page or payload.get("totalCount") != total
                or payload.get("totalPages") != pages or not isinstance(rows, list)
                or len(rows) > PAGE_SIZE or (not rows and total != 0)
                or pages > 100):
            raise ValueError("DingTalk OKR objective paging was incomplete")
        for row in rows:
            owner = row.get("owner")
            user_id = owner.get("userId") if isinstance(owner, dict) else owner
            objective_id, key_results = row.get("id"), row.get("krCells")
            if (user_id not in owners or not isinstance(objective_id, str) or not objective_id
                    or objective_id in records or not isinstance(key_results, list)):
                raise ValueError("DingTalk OKR returned an objective outside the bound roster or page")
            kr_ids = [kr.get("id") for kr in key_results if kr.get("objectiveId") == objective_id]
            if (len(kr_ids) != len(key_results) or len(set(kr_ids)) != len(kr_ids)
                    or not all(isinstance(kr_id, str) and kr_id for kr_id in kr_ids)):
                raise ValueError("DingTalk OKR returned invalid key result identities")
            records[objective_id] = row
        receipts.append({"page": page, "count": len(rows), "inputSchemaDigest": schema_digest})
        page += 1
    if len(records) != total:
        raise ValueError("DingTalk OKR objective count disagrees with the completed page set")
    return {
        "source": "DingTalk published Dingteam OKR connector", "capturedAt": datetime.now(UTC).isoformat(),
        "spaceId": space_id, "period": period, "periodInputSchemaDigest": period_schema,
        "roster": roster, "objectiveCount": total, "pageReceipts": receipts, "objectives": list(records.values()),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--roster-json", type=Path, required=True)
    parser.add_argument("--space-id", required=True)
    parser.add_argument("--period-label", required=True)
    parser.add_argument("--dws", default="dws")
    args = parser.parse_args()
    snapshot = collect_objective_snapshot(
        read=partial(read_dws_connector, binary=args.dws),
        roster=json.loads(args.roster_json.read_text(encoding="utf-8")),
        space_id=args.space_id, period_label=args.period_label,
    )
    print(json.dumps(snapshot, ensure_ascii=False))


if __name__ == "__main__":
    main()
