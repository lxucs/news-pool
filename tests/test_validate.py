from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable

import pytest
from helpers import (
    id_for,
    prepared_run,
    read_json_file,
    sample_enriched,
    sample_triage,
    write_enriched,
    write_triage,
)

from newsdigest import cli
from newsdigest.pool import load_run, save_run
from newsdigest.validate import (
    Enriched,
    Problem,
    kept_primaries,
    load_context,
    load_enriched,
    require_valid_triage,
    triage_warnings,
)


@pytest.fixture
def run_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    return prepared_run(tmp_path / "p", monkeypatch)


def test_check_accepts_triage_with_bom_and_a_fence(
    run_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    body = json.dumps(sample_triage(run_dir), ensure_ascii=False)
    write_triage(run_dir, f"\ufeff```json\n{body}\n```\n")
    assert cli.main(["check", "--run", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "3 events, 3 kept" in out and "next: leads" in out
    assert not (run_dir / "errors.json").exists()


@pytest.mark.parametrize(
    "mutate, expected",
    [
        (lambda doc: doc["drop"].clear(), "missing; put it in an event's members or in drop"),
        (lambda doc: doc["drop"].append("ffffffffffff"), "unknown id"),
        (lambda doc: doc["drop"].append("3"), "not item positions"),
        (lambda doc: doc["drop"].append(doc["events"][2]["primary"]), "appears 2 times"),
        (
            lambda doc: doc["events"][1].update(primary=doc["events"][0]["primary"]),
            "must be one of the event's members",
        ),
        (lambda doc: doc["events"][0].update(category="科技"), "expected one of: AI, 半导体"),
        (lambda doc: doc["events"][0].update(importance=1.5), "number from 0 to 1"),
        (lambda doc: doc["events"][0].update(sentiment="bullish"), "positive, neutral, negative"),
        (lambda doc: doc["events"][0].update(is_opinion="yes"), "true or false"),
    ],
    ids=[
        "missing",
        "unknown",
        "position",
        "duplicate",
        "primary",
        "category",
        "importance",
        "sentiment",
        "flag",
    ],
)
def test_triage_problems_exit_3_with_located_messages(
    run_dir: Path,
    capsys: pytest.CaptureFixture[str],
    mutate: Callable[[dict[str, Any]], None],
    expected: str,
) -> None:
    doc = sample_triage(run_dir)
    mutate(doc)
    write_triage(run_dir, doc)
    assert cli.main(["check", "--run", str(run_dir)]) == 3
    assert expected in capsys.readouterr().err
    assert read_json_file(run_dir / "errors.json")["count"] >= 1


def _mark_related_only(run_dir: Path, *needles: str) -> None:
    """像 prepare 对只有标题的 Google News 条目那样，把这些条目标成 related_only。"""
    path = run_dir / "triage_input.json"
    doc = read_json_file(path)
    ids = {id_for(run_dir, needle) for needle in needles}
    for item in doc["items"]:
        item["related_only"] = item["id"] in ids
    path.write_text(json.dumps(doc, ensure_ascii=False), encoding="utf-8")


def test_related_only_primary_is_rejected_when_another_member_can_be_primary(
    run_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _mark_related_only(run_dir, "reuters.com")
    write_triage(run_dir, sample_triage(run_dir))
    assert cli.main(["check", "--run", str(run_dir)]) == 3
    err = capsys.readouterr().err
    assert "is related_only" in err and id_for(run_dir, "theverge.com") in err


def test_event_made_only_of_related_only_items_passes_check(run_dir: Path) -> None:
    _mark_related_only(run_dir, "techcrunch.com")  # 没有别的 member 可选：leads 之后自然被丢掉
    write_triage(run_dir, sample_triage(run_dir))
    assert cli.main(["check", "--run", str(run_dir)]) == 0


def test_broken_json_reports_line_and_column(
    run_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_triage(run_dir, '{\n  "events": [],\n  "drop": ["a",]\n}\n')
    assert cli.main(["check", "--run", str(run_dir)]) == 3
    assert "triage.json:3 col" in capsys.readouterr().err


def test_capped_errors_are_saved_in_full_until_check_passes(
    run_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = load_run(run_dir)
    run["settings"]["output"]["max_problems"] = 2
    save_run(run_dir, run)
    write_triage(run_dir, {"events": [], "drop": []})  # 5 个 id 全部缺失
    assert cli.main(["check", "--run", str(run_dir)]) == 3
    err_lines = [
        line for line in capsys.readouterr().err.splitlines() if line.startswith("[nd] error:")
    ]
    assert len(err_lines) == 4  # 2 条问题 + "... and 3 more" + 汇总行
    assert read_json_file(run_dir / "errors.json")["count"] == 5

    write_triage(run_dir, sample_triage(run_dir))
    assert cli.main(["check", "--run", str(run_dir)]) == 0
    assert not (run_dir / "errors.json").exists()


def _enriched(run_dir: Path) -> tuple[Enriched, list[Problem]]:
    write_triage(run_dir, sample_triage(run_dir))
    ctx = load_context(str(run_dir))
    triage = require_valid_triage(ctx)
    return load_enriched(ctx, kept_primaries(ctx, triage))


def test_valid_enriched_normalizes_defaults(run_dir: Path) -> None:
    write_enriched(run_dir, sample_enriched(run_dir))
    enriched, problems = _enriched(run_dir)
    assert problems == []
    row = enriched.rows[id_for(run_dir, "bloomberg.com")]
    assert row["tags"] == [] and row["why_it_matters"] == "" and row["confidence"] == 0.0
    assert row["entities"] == {"companies": [], "people": [], "products": []}
    assert row["synopsis"].startswith("英伟达")


def test_missing_synopsis_is_a_problem(run_dir: Path) -> None:
    rows = sample_enriched(run_dir)
    del rows[0]["synopsis"]
    write_enriched(run_dir, rows)
    _, problems = _enriched(run_dir)
    assert [p.field for p in problems] == ["synopsis"]


def test_english_item_needs_title_zh_and_every_primary_needs_a_line(run_dir: Path) -> None:
    rows = sample_enriched(run_dir)
    del rows[1]["title_zh"]
    write_enriched(run_dir, rows[:2])
    _, problems = _enriched(run_dir)
    messages = [p.format() for p in problems]
    assert any("title_zh" in m for m in messages)
    assert any(id_for(run_dir, "bloomberg.com") in m and "missing" in m for m in messages)


def test_region_must_be_known_or_empty(run_dir: Path) -> None:
    rows = sample_enriched(run_dir)
    rows[0]["region"] = "Asia"
    rows[1]["region"] = ""
    write_enriched(run_dir, rows)
    _, problems = _enriched(run_dir)
    assert [p.field for p in problems] == ["region"]


def test_later_file_supersedes_and_warns(run_dir: Path) -> None:
    rows = sample_enriched(run_dir)
    broken = dict(rows[2], summary="")
    write_enriched(run_dir, rows[:2] + [broken], n=1)
    write_enriched(run_dir, [rows[2]], n=2)
    enriched, problems = _enriched(run_dir)
    assert problems == []
    assert any("superseded by enriched-2.jsonl" in w for w in enriched.warnings)


def test_soft_rules_only_warn(run_dir: Path) -> None:
    rows = sample_enriched(run_dir)
    rows[0]["summary"] = "很长" * 40
    rows[0]["synopsis"] = "长" * 251
    rows[0]["key_points"] = ["只有一条"]
    rows[0]["tags"] = ["一个词表外的标签"]
    write_enriched(run_dir, rows)
    (run_dir / "enriched-fix.jsonl").write_text("{}\n", encoding="utf-8")
    enriched, problems = _enriched(run_dir)
    assert problems == []
    text = "\n".join(enriched.warnings)
    assert "synopsis is 251 chars" in text
    assert "summary is 80 chars" in text and "key_points has 1" in text
    assert "一个词表外的标签(1)" in text and "enriched-fix.jsonl: ignored" in text


@pytest.mark.parametrize(
    "bad_rows, location",
    [
        pytest.param(
            '{"id": "<id>", "summary": "英伟达发布\n', "enriched-1.jsonl:3:", id="truncated-json"
        ),
        pytest.param(
            '["not", "an", "object"]\n{"summary": "no id"}\n',
            "enriched-1.jsonl:3",
            id="invalid-object",
        ),
    ],
)
def test_unusable_lines_identify_missing_primary_then_only_warn_after_correction(
    run_dir: Path, bad_rows: str, location: str
) -> None:
    rows = sample_enriched(run_dir)
    write_enriched(run_dir, rows[:2])
    with (run_dir / "enriched-1.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(bad_rows.replace("<id>", rows[2]["id"]))
    _, problems = _enriched(run_dir)
    (problem,) = problems
    assert problem.id == rows[2]["id"] and "missing" in problem.message
    assert location in problem.format()

    write_enriched(run_dir, [rows[2]], n=2)
    enriched, problems = _enriched(run_dir)
    assert problems == []
    assert len(enriched.rows) == 3
    for line, _ in enumerate(bad_rows.splitlines(), 3):
        assert any(w.startswith(f"enriched-1.jsonl:{line}:") for w in enriched.warnings)


def test_check_warns_about_a_loose_scale_and_a_thin_primary(
    run_dir: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    triage = sample_triage(run_dir)
    reuters, verge = id_for(run_dir, "www.reuters.com"), id_for(run_dir, "theverge.com")
    triage["events"][0]["members"] = [reuters, verge]
    for event in triage["events"]:
        event["importance"] = 0.9
    write_triage(run_dir, triage)
    run = load_run(run_dir)
    run["settings"]["leads"]["min_snippet_chars"] = 50
    save_run(run_dir, run)
    records = {r["id"]: r for r in read_json_file(run_dir / "records.json")}
    records[reuters]["snippet"] = "短"  # primary 只有一个字，同一事件的另一篇有 63 字
    (run_dir / "records.json").write_text(json.dumps(list(records.values())), encoding="utf-8")
    capsys.readouterr()
    assert cli.main(["check", "--run", str(run_dir)]) == 0
    out = capsys.readouterr().out
    assert "3 events have importance >= 0.85; taxonomy.md allows at most 2 per batch" in out
    assert f"events[0].primary {reuters}: has 1 chars of text, member {verge} has 63" in out
    # 素材够了、尺度正常：不提示
    for event in triage["events"]:
        event["importance"] = 0.7
    write_triage(run_dir, triage)
    run["settings"]["leads"]["min_snippet_chars"] = 1
    save_run(run_dir, run)
    ctx = load_context(str(run_dir))
    assert triage_warnings(ctx, require_valid_triage(ctx)) == []
