"""Select bounded minutes work and retain independent, audited checkpoints."""
from __future__ import annotations

import csv
import json
from pathlib import Path
import re
import time

from app.minutes_sync import MINUTES_ARCHIVE_DIRECTORY, MINUTES_SOURCE_URL_PREFIX

VERIFIED = {"已存在", "补写已验证"}
COMPLETE = VERIFIED | {"无长期内容"}
UNAVAILABLE = "原始材料不可用"
OUTCOMES = COMPLETE | {UNAVAILABLE, "来源缺失", "待核实", "失败"}
ROW_KEY = re.compile(rb"<!--\s*row_key:\s*([^\s>]+)\s*-->")


def _save(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(rows, ensure_ascii=False), encoding="utf-8")
    temp.replace(path)


def _inventory(workspace: Path) -> dict[str, str]:
    archive = workspace / MINUTES_ARCHIVE_DIRECTORY
    if not archive.is_dir():
        raise FileNotFoundError(archive)
    records = {}
    baseline = workspace / ".minutes-cosens" / "baseline.csv"
    if baseline.exists():
        with baseline.open(encoding="utf-8-sig", newline="") as stream:
            for row in csv.DictReader(stream):
                records[row["taskUuid"]] = row["archive"]
    for path in sorted(archive.rglob("*.md")):
        with path.open("rb") as stream:
            match = ROW_KEY.search(stream.read(512))
        if match:
            records[match[1].decode()] = str(path.relative_to(workspace))
    return records


def _supplementary_summary(supplement: str) -> str:
    for marker, heading in (
        ("dingtalk-transcript-recovery", "# Internal supplementary summary (DingTalk official transcript)"),
        ("ai-services-asr-recovery", "# Derived internal summary (based on ai-services ASR)"),
    ):
        _, found, body = supplement.partition(f"<!-- {marker} -->\n{heading}\n")
        content = body.partition("\n# Supplemental transcript (ai-services ASR)")[0].strip()
        if found and content:
            return f"{heading}\n\n{content}"
    return ""


def minutes_sources(workspace: Path, rows: list[dict]) -> dict[str, str]:
    """Return the batch's official or recovered summary sections without transcript material."""
    archive = (workspace / MINUTES_ARCHIVE_DIRECTORY).resolve()
    sources = {}
    for row in rows:
        if not row.get("archive"):
            continue
        path = Path(row["archive"]).resolve()
        if not path.is_relative_to(archive) or not path.is_file():
            continue
        with path.open("rb") as stream:
            header = stream.read(512)
            match = ROW_KEY.search(header)
            if not match or match[1].decode() != row["taskUuid"]:
                continue
            stream.seek(0)
            summary = []
            for line in stream:
                if line.rstrip() == b"# AI Summary":
                    break
            for line in stream:
                if line.rstrip() == b"# Transcript":
                    text = b"".join(summary).decode().strip()
                    if not text or text.startswith((
                        "> Summary unavailable:", "Recording content too short, no smart summary generated",
                    )):
                        text = _supplementary_summary(stream.read().decode())
                    if text:
                        sources[row["taskUuid"]] = text
                    break
                summary.append(line)
    return sources


class MinutesBatch:
    def __init__(self, workspace: Path, generation: str):
        self.workspace = workspace
        self.root = workspace / ".minutes-cosens"
        self.directory = self.root / "batches" / generation
        self.manifest = self.directory / "manifest.json"

    def prepare(self, *, limit: int = 8, retry_delay: int = 3600,
                short_ids: set[str] | None = None) -> list[dict]:
        if self.manifest.exists():
            return json.loads(self.manifest.read_text())
        records = _inventory(self.workspace)
        completed = set(short_ids or ())
        attempts = {}
        unavailable = {}
        episodes = {}
        verified = self.root / "verified-meetings.jsonl"
        if verified.exists():
            for line in verified.read_text().splitlines():
                row = json.loads(line)
                if row["status"] in VERIFIED and row.get("episode_id"):
                    completed.add(row["taskUuid"])
        pending = self.root / "pending-writes.jsonl"
        uncertain = set()
        if pending.exists():
            uncertain = {json.loads(line)[0] for line in pending.read_text().splitlines()}
        excluded = self.root / "excluded.jsonl"
        if excluded.exists():
            for line in excluded.read_text().splitlines():
                key, reason = json.loads(line)
                if reason:
                    completed.add(key)
        writes = self.root / "writes.jsonl"
        if writes.exists():
            for line in writes.read_text().splitlines():
                key, episode, *_ = json.loads(line)
                episodes[key] = episode
        for manifest in sorted(self.directory.parent.glob("*/manifest.json"),
                               key=lambda path: path.stat().st_mtime):
            stamp = manifest.stat().st_mtime
            for item in json.loads(manifest.read_text()):
                attempts[item["taskUuid"]] = stamp
                unavailable.pop(item["taskUuid"], None)
            accepted = manifest.with_name("accepted.json")
            if accepted.exists():
                for row in json.loads(accepted.read_text()):
                    key = row["taskUuid"]
                    if row["status"] == UNAVAILABLE:
                        unavailable[key] = stamp
                    if row["status"] in COMPLETE:
                        completed.add(key)
                    if row["episode_id"]:
                        episodes[key] = row["episode_id"]
        now = time.time()
        deferred = set()
        for key, stamp in unavailable.items():
            if key not in records or now - stamp >= 30 * 86400:
                continue
            path = self.workspace / records[key]
            if not path.is_file() or path.stat().st_mtime <= stamp:
                deferred.add(key)
        cutoff = now - retry_delay
        eligible = [k for k in records if k not in completed and k not in deferred
                    and attempts.get(k, 0) <= cutoff]
        # Reserve one slot for recent additions and keep FIFO progress on old work.
        eligible.sort(key=lambda k: attempts.get(k, 0))
        if limit > 1 and len(eligible) > limit:
            fresh = [k for k in eligible if k not in attempts]
            retries = [k for k in eligible if k in attempts]
            if fresh:
                eligible = [fresh[-1], *fresh[:-1], *retries]
            if retries and len(fresh) >= limit:
                eligible.insert(limit - 1, retries[0])
        rows = []
        for key in eligible[:limit]:
            path = self.workspace / records[key]
            rows.append({
                "taskUuid": key,
                "archive": str(path) if path.is_file() else "",
                "source_url": MINUTES_SOURCE_URL_PREFIX + key,
                "episode_id": episodes.get(key, ""),
                "retry": key in attempts,
                "read_only": key in uncertain or bool(episodes.get(key)),
            })
        if rows:
            _save(self.manifest, rows)
        return rows

    def accept(self, results: Path) -> None:
        expected = {r["taskUuid"] for r in json.loads(self.manifest.read_text())}
        rows = []
        for line in results.read_text(encoding="utf-8-sig").splitlines():
            row = json.loads(line)
            if (not isinstance(row, dict)
                    or not all(isinstance(row.get(k), str) for k in
                               ("taskUuid", "status", "episode_id", "reason"))
                    or row["taskUuid"] not in expected or row["status"] not in OUTCOMES
                    or not row["reason"].strip()
                    or (row["status"] in VERIFIED and not row["episode_id"].strip())):
                raise ValueError("Invalid minutes result")
            expected.remove(row["taskUuid"])
            rows.append(row)
        if expected or not rows:
            raise ValueError("Incomplete minutes batch")
        _save(self.directory / "accepted.json", rows)
