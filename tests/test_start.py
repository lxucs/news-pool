from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

import pytest
from helpers import CST, pin_clock, started_run, update_profile, write_coverage

from newsdigest import cli, runs
from newsdigest.config import (
    CATEGORIES_FILE,
    TIERS_FILE,
    load_categories,
    load_tiers,
    resource_path,
)
from newsdigest.paths import example_profiles
from newsdigest.pool import load_run

NOW = datetime(2026, 10, 21, 8, 30, 15, tzinfo=CST)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch, NOW)


def test_init_creates_the_pool_once_and_preserves_the_user_profile(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    command = ["init", "--pool", str(pool)]
    assert cli.main(command) == 0
    config = pool / "profile" / "config.json"
    assert config.is_file() and (pool / "items").is_dir() and (pool / "runs").is_dir()
    lines = capsys.readouterr().out.splitlines()
    assert any(line.startswith("[nd] pool: ") for line in lines[:-1])
    assert lines[-1].startswith("[nd] next: tailor `interests` and `queries`")
    assert "config.json" in lines[-1] and lines[-1].endswith("then start")

    config.write_text('{"interests": "mine"}', encoding="utf-8")
    assert cli.main(command) == 0
    assert "mine" in config.read_text(encoding="utf-8")
    out = capsys.readouterr().out
    assert "left unchanged" in out and out.splitlines()[-1] == "[nd] next: status"


def test_init_rejects_an_unknown_example(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool), "--example", "nope"]) == 1
    err = capsys.readouterr().err
    assert "'nope'" in err and "ai-zh" in err and "finance-zh" in err
    assert not pool.exists()


@pytest.mark.parametrize("name", sorted(example_profiles()))
def test_every_example_profile_starts_a_daily_run(
    tmp_path: Path, name: str, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool), "--example", name]) == 0
    assert f"from the example {name}" in capsys.readouterr().out
    profile = pool / "profile"
    load_categories(resource_path(profile, CATEGORIES_FILE))
    load_tiers(resource_path(profile, TIERS_FILE))
    assert cli.main(["start", "--pool", str(pool)]) == 0
    (run_dir,) = (pool / "runs").iterdir()
    run = load_run(run_dir)
    assert run["profile"] == name and run["kind"] == "daily"
    assert run["sources"] and run["queries"]


def test_daily_start_uses_profile_sources_and_first_run_window(tmp_path: Path) -> None:
    run_dir = started_run(tmp_path / "p", "--model", "test-model")
    run = load_run(run_dir)
    assert run_dir.name == "20261021-083015"
    assert (run["kind"], run["status"], run["stage"]) == ("daily", "started", "started")
    assert list(run["sources"]) == [
        "aihot",
        "qbitai",
        "aiera",
        "leiphone",
        "geekpark",
        "zhidx",
        "gnews",
    ]
    assert run["sources"]["qbitai"]["start"] == (NOW - timedelta(hours=24)).isoformat()
    assert run["sources"]["qbitai"]["limit"] == 10 and run["sources"]["gnews"]["limit"] == 10
    assert run["sources"]["gnews"]["queries"] == run["queries"] == ["AI 大模型", "智能体"]
    assert "queries" not in run["sources"]["qbitai"]
    assert run["window_gaps"] == {} and run["warnings"] == []
    assert run["criterion"].startswith("AI 大模型")
    assert run["model"] == "test-model"
    assert set(run["resources"]) == {
        "feeds.json",
        "tags.txt",
        "source_tiers.json",
        "categories.json",
    }
    assert run["settings"]["min_importance"] == 0.35


@pytest.mark.parametrize(
    "argv, queries, criterion",
    [
        (["--focus", "只看芯片"], ["AI 大模型", "智能体"], "只看芯片"),
        (["--query", "a", "--query", "b"], ["a", "b"], "a、b"),
        (["--query", "Sora", "--focus", "Sora 新闻"], ["Sora"], "Sora 新闻"),
    ],
)
def test_adhoc_queries_and_criterion(
    pool: Path, argv: list[str], queries: list[str], criterion: str
) -> None:
    run = load_run(started_run(pool, "--only", "qbitai,hn", *argv))
    assert list(run["sources"]) == ["qbitai", "hn"]
    assert (run["kind"], run["queries"], run["criterion"]) == ("adhoc", queries, criterion)


@pytest.mark.parametrize(
    "argv, message",
    [
        (["--only", "nope"], "unknown source 'nope' in --only"),
        (["--skip", "typo"], "unknown source 'typo' in --skip"),
        (["--since", "yesterday"], "cannot parse --since"),
        (["--hours", "5", "--since", "2026-10-20"], "not allowed with"),
        (["--hours", "0"], "--hours must be greater than 0"),
    ],
)
def test_start_usage_errors(
    pool: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    assert cli.main(["start", "--pool", str(pool), *argv]) == 1
    assert message in capsys.readouterr().err


def test_start_without_profile_points_to_init(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["start", "--pool", str(tmp_path / "empty")]) == 1
    err = capsys.readouterr().err
    assert "nd.py init --example" in err and "ai-zh" in err and "ask the user" in err


def test_search_sources_need_queries(pool: Path, capsys: pytest.CaptureFixture[str]) -> None:
    update_profile(pool, queries=[])
    assert cli.main(["start"]) == 1
    assert "need queries" in capsys.readouterr().err


def test_unknown_profile_source_blocks_start_but_sources_lists_alternatives(
    pool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    update_profile(pool, sources=["rss", "nope"])
    assert cli.main(["start"]) == 1
    err = capsys.readouterr().err
    assert "unknown source 'nope' in the profile's `sources` (config.json)" in err
    assert "nd.py sources" in err
    assert cli.main(["sources"]) == 0
    out = capsys.readouterr().out
    assert "warning" in out and "'nope'" in out and "config.json" in out
    assert "qbitai" in out and "量子位" in out and "gdelt" in out and "groups:" in out


def test_daily_run_after_a_long_break_warns_about_the_gap(
    pool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    last = NOW - timedelta(days=20)
    write_coverage(pool, last, "qbitai", "gnews")
    capsys.readouterr()
    run_dir = started_run(pool)
    out = capsys.readouterr().out
    run = load_run(run_dir)
    cut = NOW - timedelta(hours=72)
    assert run["window_gaps"] == {
        sid: {"start": last.isoformat(), "end": cut.isoformat()} for sid in ("qbitai", "gnews")
    }
    (warning,) = run["warnings"]
    assert f"[nd] warning: {warning}" in out
    assert warning.startswith("window gap: qbitai, gnews covered until 2026-10-01T08:30:15+08:00")
    assert "start --since 2026-10-01T08:30:15+08:00 --until 2026-10-18T08:30:15+08:00" in warning
    # 来源的时间窗被截到 72 小时，条数上限也跟着放大 3 倍
    assert run["sources"]["qbitai"]["limit"] == 30 and run["sources"]["aihot"]["limit"] == 10
    assert "long window: limits raised up to x3 for this run only" in out
    assert "per_source_limit 10 -> 30, per_query_limit 10 -> 30" in out
    # 临时运行不推进覆盖终点，也就留不下缺口
    adhoc = load_run(started_run(pool, "--focus", "芯片"))
    assert adhoc["window_gaps"] == {} and adhoc["warnings"] == []


def test_backfill_run_over_a_past_range_scales_limits_without_a_gap(
    pool: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write_coverage(pool, NOW - timedelta(hours=1), "qbitai")
    capsys.readouterr()
    run = load_run(
        started_run(pool, "--since", "2026-10-01T08:00+08:00", "--until", "2026-10-18T08:00+08:00")
    )
    out = capsys.readouterr().out
    assert run["kind"] == "daily" and run["window_gaps"] == {}
    assert run["sources"]["qbitai"]["end"] == "2026-10-18T08:00:00+08:00"
    assert run["sources"]["qbitai"]["limit"] == 70  # 17 天，最多放大 7 倍
    assert "(limit 70)" in out and "at most x7" in out


def test_query_overrides_source_settings_but_focus_does_not(pool: Path) -> None:
    update_profile(pool, hn={"queries": ["LLM", "AI agent"]})
    # 同时验证 --skip 对展开的 rss 分组生效。
    sources = ("--only", "rss, hn, gnews ,,", "--skip", "rss")
    run = load_run(started_run(pool, *sources, "--focus", "芯片"))
    assert list(run["sources"]) == ["hn", "gnews"]
    assert run["sources"]["hn"]["queries"] == ["LLM", "AI agent"]
    assert run["sources"]["gnews"]["queries"] == ["AI 大模型", "智能体"]
    run = load_run(started_run(pool, *sources, "--query", "Sora"))
    assert run["sources"]["hn"]["queries"] == run["sources"]["gnews"]["queries"] == ["Sora"]


def test_start_that_cannot_write_run_json_leaves_no_empty_directory(
    pool: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def denied(run_dir: Path, run: dict) -> None:
        raise PermissionError(13, "Permission denied", str(run_dir / "run.json"))

    monkeypatch.setattr(runs, "save_run", denied)
    assert cli.main(["start", "--pool", str(pool)]) == 1
    err = capsys.readouterr().err
    assert "permission denied:" in err and "run.json" in err and "must be writable" in err
    assert "skill bug" not in err and not list((pool / "runs").iterdir())
