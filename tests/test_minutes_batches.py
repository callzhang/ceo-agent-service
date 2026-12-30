import json

import pytest

from app.agent_cron.minutes_batches import MinutesBatch


def test_batch_resume_and_rotate(tmp_path):
    archive = tmp_path / "AI听记"
    archive.mkdir()
    for key in "abcdef":
        (archive / f"{key}.md").write_text(f"<!-- row_key: {key} -->")
    root = tmp_path / ".minutes-cosens"
    root.mkdir()
    (root / "baseline.csv").write_text("taskUuid,archive\na,a.md\nb,b.md\nc,c.md\nd,d.md\ne,e.md\n")
    (root / "verified-meetings.jsonl").write_text(
        '{"taskUuid":"a","episode_id":"1","status":"已存在"}\n'
    )
    batch = MinutesBatch(tmp_path, "one")
    rows = batch.prepare(limit=3)
    assert [r["taskUuid"] for r in rows] == ["f", "b", "c"]
    assert MinutesBatch(tmp_path, "one").prepare() == rows
    results = tmp_path / "results.jsonl"
    good = [
        dict(taskUuid=k, status=s, episode_id=e, reason="evidence")
        for k, s, e in (("f", "已存在", "123"), ("b", "无长期内容", ""), ("c", "待核实", "456"))
    ]
    for bad in (good[:2], good + good[:1], [dict(good[0], episode_id=""), *good[1:]],
                [dict(good[0], taskUuid="other"), *good[1:]]):
        results.write_text("\n".join(map(json.dumps, bad)))
        with pytest.raises(ValueError):
            batch.accept(results)
    results.write_text("\n".join(map(json.dumps, good)))
    batch.accept(results)
    more = MinutesBatch(tmp_path, "two").prepare(retry_delay=0)
    assert [r["taskUuid"] for r in more] == ["d", "e", "c"]
    assert more[-1]["episode_id"] == "456"
    assert more[-1]["read_only"]
    assert MinutesBatch(tmp_path, "three").prepare() == []


def test_failed_batch_does_not_hide_backlog(tmp_path):
    (tmp_path / "AI听记").mkdir()
    root = tmp_path / ".minutes-cosens"
    root.mkdir()
    (root / "baseline.csv").write_text("taskUuid,archive\na,a.md\nb,b.md\n")
    first = MinutesBatch(tmp_path, "one").prepare(limit=1)
    assert first[0]["taskUuid"] == "a"
    assert MinutesBatch(tmp_path, "two").prepare()[0]["taskUuid"] == "b"
    assert MinutesBatch(tmp_path, "three").prepare(retry_delay=0)[0]["taskUuid"] == "a"


def test_coexisting_backfill_ledgers(tmp_path):
    (tmp_path / "AI听记").mkdir()
    root = tmp_path / ".minutes-cosens"
    root.mkdir()
    (root / "baseline.csv").write_text("taskUuid,archive\na,a.md\nb,b.md\nc,c.md\n")
    (root / "pending-writes.jsonl").write_text('["a","interrupted"]\n')
    (root / "excluded.jsonl").write_text('["b","one-time"]\n')
    (root / "writes.jsonl").write_text('["c","episode","date",true]\n')
    rows = MinutesBatch(tmp_path, "one").prepare()
    assert [r["taskUuid"] for r in rows] == ["a", "c"]
    assert rows[0]["read_only"]
    assert rows[1]["episode_id"] == "episode"


def test_missing_archive_retains_dingtalk_link_without_exposing_workspace(tmp_path):
    (tmp_path / "AI听记").mkdir()
    root = tmp_path / ".minutes-cosens"
    root.mkdir()
    (root / "baseline.csv").write_text("taskUuid,archive\na,\nb,AI听记/gone.md\n")
    rows = MinutesBatch(tmp_path, "one").prepare()
    assert [row["archive"] for row in rows] == ["", ""]
    assert [row["source_url"] for row in rows] == [
        "https://shanji.dingtalk.com/app/transcribes/a",
        "https://shanji.dingtalk.com/app/transcribes/b",
    ]


def test_batch_input_includes_only_matching_summary(tmp_path):
    from app.agent_cron.minutes_batches import minutes_sources

    p = tmp_path / "AI听记" / "meeting.md"
    p.parent.mkdir()
    p.write_text("<!-- row_key: a -->\n# AI Summary\ndecision\n# Transcript\nprivate transcript")
    rows = [{"taskUuid": "a", "archive": str(p)}, {"taskUuid": "b", "archive": str(p)},
            {"taskUuid": "c", "archive": ""}]
    assert minutes_sources(tmp_path, rows) == {"a": "decision"}
    p.write_text("<!-- row_key: a -->\n# AI Summary\nno transcript boundary")
    assert minutes_sources(tmp_path, rows) == {}


def test_minutes_batch_preserves_lookup_evidence():
    from app.agent_cron.seeds import MINUTES_MEMORY_CONSUMER_PROMPT as prompt

    assert "minutes-sources.json" in prompt
    assert "minutes-lookups.jsonl" in prompt
    assert "recall_id" in prompt


@pytest.mark.parametrize(("marker", "heading"), [
    ("dingtalk-transcript-recovery", "Internal supplementary summary (DingTalk official transcript)"),
    ("ai-services-asr-recovery", "Derived internal summary (based on ai-services ASR)"),
])
def test_internal_summary_without_transcript(tmp_path, marker, heading):
    from app.agent_cron.minutes_batches import minutes_sources

    path = tmp_path / "AI听记" / "sample.md"
    path.parent.mkdir()
    path.write_text("<!-- row_key: a -->\n# AI Summary\n> Summary unavailable: error\n"
                    "# Transcript\nsecret\n\n"
                    f"<!-- {marker} -->\n# {heading}\n\nconfirmed\n"
                    "# Supplemental transcript (ai-services ASR)\nsecret")
    assert minutes_sources(tmp_path, [{"taskUuid": "a", "archive": str(path)}]) == {
        "a": f"# {heading}\n\nconfirmed"
    }


def test_exhausted_source_waits_until_archive_changes(tmp_path):
    path = tmp_path / "AI听记" / "meeting.md"
    path.parent.mkdir()
    path.write_text("<!-- row_key: a -->")
    batch = MinutesBatch(tmp_path, "first")
    batch.prepare()
    results = tmp_path / "results"
    results.write_text(json.dumps(dict(taskUuid="a", status="原始材料不可用",
                                       episode_id="", reason="expired")))
    batch.accept(results)
    assert not MinutesBatch(tmp_path, "next").prepare(retry_delay=0)
    import os
    stamp = batch.manifest.stat().st_mtime + 1
    os.utime(path, (stamp, stamp))
    assert MinutesBatch(tmp_path, "updated").prepare(retry_delay=0)


def test_short_minutes_never_enter_memory_batch(tmp_path):
    archive = tmp_path / "AI听记"
    archive.mkdir()
    (archive / "short.md").write_text("<!-- row_key: short -->")
    (archive / "eligible.md").write_text("<!-- row_key: eligible -->")
    rows = MinutesBatch(tmp_path, "one").prepare(short_ids={"short"})
    assert [row["taskUuid"] for row in rows] == ["eligible"]
