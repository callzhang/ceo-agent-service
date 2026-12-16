"""Read live Dingteam OKR data through an already-authenticated Ego Lite tab."""

from __future__ import annotations

import argparse
import fcntl
import json
from pathlib import Path
import shutil
import subprocess
import sys
from datetime import UTC, datetime
from urllib.parse import parse_qs, urlsplit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.okr_review import OkrLiveSourceError  # noqa: E402 - direct script entry

RECEIPT_PREFIX = "CEO_OKR_EGO_RESULT "
READER = Path(__file__).with_name("dingteam_okr_ego_reader.mjs")
OWNED_TAB = READER.with_name("ego_owned_tab.mjs")


def _dingteam():
    from scripts import dingteam_okr_headless_source
    return dingteam_okr_headless_source


def _provider_data(envelope: dict) -> dict:
    if not isinstance(envelope, dict) or type(envelope.get("code")) is not int:
        raise ValueError("Dingteam read has no provider status")
    if envelope["code"] != 0:
        raise RuntimeError(f"Dingteam read failed: code={envelope['code']}")
    if not isinstance(envelope.get("data"), dict):
        raise ValueError("Dingteam read has no provider body")
    return envelope["data"]


def _complete_list(responses: list[dict]) -> list[dict]:
    if not isinstance(responses, list) or not responses:
        raise ValueError("Dingteam result has no pages")
    pages = [_provider_data(item) for item in responses]
    count = pages[0].get("totalCount")
    if type(count) is not int or count < 0:
        raise ValueError("Dingteam result has no validated record count")
    records = []
    for index, page in enumerate(pages, 1):
        total = page.get("totalPages")
        if (
            page.get("pageNo") != index or type(total) is not int
            or (total != len(pages) and not (total == count == 0 and index == 1))
            or page.get("totalCount") != count or page.get("nextCursor") or page.get("hasMore")
            or not isinstance(page.get("list"), list)
            or any(not isinstance(row, dict) for row in page["list"])
        ):
            raise ValueError("Dingteam pagination was incomplete")
        records.extend(page["list"])
    if len(records) != count:
        raise ValueError("Dingteam pagination count did not match")
    return records


def _named_records(rows: list[dict], key: str) -> dict[str, dict]:
    if not isinstance(rows, list):
        raise ValueError("Dingteam records are missing")
    by_id = {}
    for row in rows:
        identity = row.get(key) if isinstance(row, dict) else None
        if not isinstance(identity, str) or not identity or identity in by_id:
            raise ValueError("Dingteam records have missing or duplicate IDs")
        by_id[identity] = row
    return by_id


def _comment_records(responses: list[dict], direct) -> list[dict]:
    records = []
    for raw in _complete_list(responses):
        text = direct.comment_text(raw.get("richTextContent"))
        if raw.get("type") != 5 or not text:
            continue
        kr = raw.get("krInfo") or {}
        creator = raw.get("creator") or {}
        records.append({
            "createAt": raw.get("createAt"),
            "author": creator.get("name") or creator.get("userName") or "",
            "text": text,
            "krId": kr.get("krId") or "",
            "krName": kr.get("name") or "",
        })
    return records


def assemble_live_okr(raw: dict, *, user_id: str, period_label: str) -> dict:
    if not isinstance(raw, dict) or raw.get("userId") != user_id:
        raise ValueError("Dingteam source member does not match the request")
    direct = _dingteam().browser.direct
    periods = direct.validated_personal_periods(raw.get("periods"))
    expected = direct.normalized_period(period_label)
    matching = [item for item in periods if direct.normalized_period(item["name"]) == expected]
    now = datetime.now(UTC).isoformat()
    identity = {"userId": user_id, "periodLabel": period_label, "periods": periods}
    if not matching:
        return {
            **identity, "source": {"system": "Dingteam personal-period API", "capturedAt": now},
            "availability": {"status": "goals_not_established", "periodsComplete": True, "providerCode": 0},
        }
    if len(matching) != 1:
        raise ValueError("Dingteam matched more than one period")
    objectives = _named_records(_complete_list(raw.get("objectives")), "id")
    evidence = _named_records(raw.get("evidence"), "objectiveId")
    if objectives.keys() != evidence.keys():
        raise ValueError("Dingteam objective evidence is incomplete")
    processed = []
    rows = []
    details = []
    histories = []
    for objective_id, objective in objectives.items():
        evidence_row = evidence[objective_id]
        comments = _comment_records(evidence_row.get("comments"), direct)
        kr_cells = _named_records(objective.get("krCells"), "id")
        kr_evidence = _named_records(evidence_row.get("keyResults"), "krId")
        if kr_cells.keys() != kr_evidence.keys():
            raise ValueError("Dingteam key-result evidence is incomplete")
        title = objective.get("name") or direct.text_from_rich_text(objective.get("nameRichText"))
        weight = objective.get("weight", "")
        progress = direct.progress_percent(objective.get("progress"))
        discussion = direct.aggregate_comments([item for item in comments if not item["krId"] and not item["krName"]])
        base_row = {
            "objectiveId": objective_id, "objectiveTitle": title,
            "objectiveWeight": weight, "objectiveProgress": progress,
        }
        rows.append({
            **base_row, "level": "O", "krId": "", "krTitle": "", "krWeight": "",
            "krProgress": "", "krDetailsUpdatesAggregated": discussion,
        })
        keys = []
        for kr_id, kr in kr_cells.items():
            detail = _provider_data(kr_evidence[kr_id].get("detail"))
            history = _provider_data(kr_evidence[kr_id].get("history"))
            if kr.get("objectiveId") != objective_id or detail.get("id") != kr_id or not isinstance(history.get("histories"), list):
                raise ValueError("Dingteam key-result readback does not match")
            kr_title = (detail.get("content") or kr.get("content") or direct.text_from_rich_text(detail.get("contentRichText"))).strip()
            matched_comments = [item for item in comments if item["krId"] == kr_id]
            if not matched_comments:
                labels = {direct._kr_match_key(kr_title), direct._kr_match_key(kr.get("content"))}
                matched_comments = [
                    item for item in comments if not item["krId"] and item["krName"]
                    and direct._kr_match_key(item["krName"]) in labels
                ]
            changes = direct._merge_updates(
                direct.aggregate_history(history["histories"]),
                direct.aggregate_comments(matched_comments),
            )
            kr_weight = detail.get("weight", kr.get("weight", ""))
            kr_progress = direct.progress_percent(detail.get("progress", kr.get("progress")))
            deadline = detail.get("deadline", kr.get("deadline"))
            keys.append({
                "keyResultId": kr_id, "title": kr_title, "weight": kr_weight,
                "progress": kr_progress, "deadline": deadline, "progressUpdatesAggregated": changes,
            })
            rows.append({
                **base_row, "level": "KR", "krId": kr_id, "krTitle": kr_title,
                "krWeight": kr_weight, "krProgress": kr_progress,
                "krDeadline": deadline, "krDetailsUpdatesAggregated": changes,
            })
            details.append({"objectiveId": objective_id, "keyResultId": kr_id, "payload": detail})
            histories.append({"objectiveId": objective_id, "keyResultId": kr_id, "payload": kr_evidence[kr_id]["history"]})
        processed.append({
            "objectiveId": objective_id, "title": title, "weight": weight, "progress": progress,
            "owner": objective.get("owner", ""), "ownerName": objective.get("ownerName", ""),
            "objectiveCommentsAggregated": discussion, "keyResults": keys,
        })
    return {
        **identity,
        "source": {
            "system": "叮当OKR Dingteam Web (direct API)", "transport": "ego_lite",
            "objectiveListReceipt": {"providerCode": 0, "complete": True, "count": len(objectives)},
            "appId": direct.DINGTEAM_APP_ID, "suiteId": direct.DINGTEAM_SUITE_ID, "capturedAt": now,
        },
        "period": matching[0], "objectiveList": list(objectives.values()),
        "objectiveDetails": details, "objectiveProgressHistories": histories,
        "processed": {"objectives": processed, "okrRows": rows},
    }


def _collect(user_id: str, period_label: str) -> dict:
    binary = shutil.which("ego-browser") or str(Path.home() / ".local/bin/ego-browser")
    browser = _dingteam().browser
    entry = urlsplit(browser.ENTRY_URL)
    tenant = parse_qs(entry.query)
    options = {
        "userId": user_id,
        "entryUrl": browser.ENTRY_URL, "tabModule": str(OWNED_TAB),
        "loginModule": str(READER.with_name("dingteam_okr_login.mjs")), "period": browser.direct.normalized_period(period_label),
        "origin": f"{entry.scheme}://{entry.netloc}", "pagePath": entry.path,
        "tenant": {key: tenant[key][0] for key in ("corpid", "appid", "suiteid")},
    }
    script = "const config = " + json.dumps(options) + ";\n" + READER.read_text(encoding="utf-8")
    result = subprocess.run(
        [binary, "nodejs"], input=script, capture_output=True, text=True,
        timeout=145, check=False,
    )
    # The CLI routes embedded Node output to stderr in noninteractive
    # subprocesses. Read only the typed frame and keep its contents private.
    lines = [
        line.removeprefix(RECEIPT_PREFIX)
        for output in (result.stdout, result.stderr)
        for line in output.splitlines()
        if line.startswith(RECEIPT_PREFIX)
    ]
    if result.returncode != 0 or len(lines) != 1:
        raise RuntimeError("Ego Lite did not return a complete OKR source receipt")
    raw = json.loads(lines[0])
    if not isinstance(raw, dict):
        raise ValueError("Ego Lite did not return an OKR source object")
    if raw.get("failureCode") == "okr_ego_login_required":
        raise OkrLiveSourceError(
            scope="shared", code="okr_ego_login_required",
            detail="请在 Ego Lite 恢复叮当 OKR 网页登录，再继续读取 OKR。",
            user_id=user_id, period_label=period_label,
        )
    if "failure" in raw:
        raise RuntimeError(f"Ego Lite OKR source failed: {raw['failure']}")
    return raw


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--user-id", required=True)
    parser.add_argument("--period-label", required=True)
    args = parser.parse_args()
    dingteam = _dingteam()
    try:
        # The same tab and DevTools event queue serve every member.
        from app.email_ego_session import ego_workspace_lock

        with ego_workspace_lock() as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            raw = _collect(args.user_id, args.period_label)
        result = assemble_live_okr(raw, user_id=args.user_id, period_label=args.period_label)
    except OkrLiveSourceError as error:
        result = dingteam._source_failure(
            error, user_id=error.user_id, period_label=error.period_label,
            scope=error.scope, code=error.code,
        )
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError, KeyError) as error:
        result = dingteam._source_failure(
            error, user_id=args.user_id, period_label=args.period_label,
            scope="shared", code="okr_ego_source_unavailable",
        )
    print(json.dumps(result, ensure_ascii=False), flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
