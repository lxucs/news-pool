from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from helpers import pin_clock, started_run, write_run

from newsdigest import cli, runs
from newsdigest.config import (
    CATEGORIES_FILE,
    TIERS_FILE,
    load_categories,
    load_tiers,
    resource_path,
)
from newsdigest.paths import example_profiles

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 10, 21, 8, 30, 15, tzinfo=CST)


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch, NOW)


def _run(run_dir: Path) -> dict:
    return json.loads((run_dir / "run.json").read_text(encoding="utf-8"))


def test_init_copies_example_profile_once(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    config = pool / "profile" / "config.json"
    assert config.is_file() and (pool / "items").is_dir() and (pool / "runs").is_dir()
    config.write_text('{"interests": "mine"}', encoding="utf-8")
    assert cli.main(["init", "--pool", str(pool)]) == 0
    assert "mine" in config.read_text(encoding="utf-8")
    assert "left unchanged" in capsys.readouterr().out


def test_init_copies_the_named_example(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool), "--example", "finance-zh"]) == 0
    config = json.loads((pool / "profile" / "config.json").read_text(encoding="utf-8"))
    assert config["name"] == "finance-zh"
    assert "from the example finance-zh" in capsys.readouterr().out


def test_init_rejects_an_unknown_example(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool), "--example", "nope"]) == 1
    err = capsys.readouterr().err
    assert "'nope'" in err and "ai-zh" in err and "finance-zh" in err
    assert not pool.exists()


@pytest.mark.parametrize("name", sorted(example_profiles()))
def test_every_example_profile_starts_a_daily_run(tmp_path: Path, name: str) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool), "--example", name]) == 0
    profile = pool / "profile"
    load_categories(resource_path(profile, CATEGORIES_FILE))
    load_tiers(resource_path(profile, TIERS_FILE))
    assert cli.main(["start", "--pool", str(pool)]) == 0
    (run_dir,) = (pool / "runs").iterdir()
    run = _run(run_dir)
    assert run["profile"] == name and run["kind"] == "daily"
    assert run["sources"] and run["queries"]


def test_daily_start_uses_profile_sources_and_first_run_window(tmp_path: Path) -> None:
    run_dir = started_run(tmp_path / "p", "--model", "test-model")
    run = _run(run_dir)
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
    assert run["sources"]["gnews"]["queries"] == ["AI 大模型", "智能体"]
    assert "queries" not in run["sources"]["qbitai"]
    assert run["window_gaps"] == {} and run["warnings"] == []
    assert run["queries"] == ["AI 大模型", "智能体"]
    assert run["criterion"].startswith("AI 大模型")
    assert run["model"] == "test-model"
    assert set(run["resources"]) == {
        "feeds.json",
        "tags.txt",
        "source_tiers.json",
        "categories.json",
    }
    assert run["settings"]["min_importance"] == 0.35


def test_only_query_focus_make_an_adhoc_run(tmp_path: Path) -> None:
    run = _run(
        started_run(
            tmp_path / "p", "--only", "qbitai,hn", "--query", "Sora", "--focus", "Sora 相关的新闻"
        )
    )
    assert list(run["sources"]) == ["qbitai", "hn"]
    assert (run["kind"], run["queries"], run["criterion"]) == ("adhoc", ["Sora"], "Sora 相关的新闻")


def test_adhoc_focus_only_keeps_profile_queries_and_query_only_uses_queries(
    tmp_path: Path,
) -> None:
    run = _run(started_run(tmp_path / "p", "--focus", "只看芯片"))
    assert run["kind"] == "adhoc" and run["queries"] == ["AI 大模型", "智能体"]
    assert run["criterion"] == "只看芯片"
    run = _run(started_run(tmp_path / "q", "--query", "a", "--query", "b"))
    assert run["criterion"] == "a、b"


def test_skip_removes_sources(tmp_path: Path) -> None:
    run = _run(started_run(tmp_path / "p", "--skip", "rss"))
    assert list(run["sources"]) == ["gnews"]


@pytest.mark.parametrize(
    "argv, message",
    [
        (["--only", "nope"], "unknown source"),
        (["--since", "yesterday"], "cannot parse --since"),
        (["--hours", "5", "--since", "2026-10-20"], "not allowed with"),
        (["--hours", "0"], "--hours must be greater than 0"),
        (["--hours", "-3"], "--hours must be greater than 0"),
    ],
)
def test_start_usage_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], argv: list[str], message: str
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    assert cli.main(["start", "--pool", str(pool), *argv]) == 1
    assert message in capsys.readouterr().err


def test_start_without_profile_points_to_init(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert cli.main(["start", "--pool", str(tmp_path / "empty")]) == 1
    err = capsys.readouterr().err
    assert "nd.py init --example" in err and "ai-zh" in err and "ask the user" in err


def test_search_sources_need_queries(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    config = pool / "profile" / "config.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["queries"] = []
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    assert cli.main(["start", "--pool", str(pool)]) == 1
    assert "need queries" in capsys.readouterr().err


def test_sources_lists_feeds_and_builtins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    capsys.readouterr()
    assert cli.main(["sources", "--pool", str(pool)]) == 0
    out = capsys.readouterr().out
    assert "qbitai" in out and "量子位" in out and "gdelt" in out and "groups:" in out


def _set_profile_sources(pool: Path, sources: list[str]) -> None:
    config = pool / "profile" / "config.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["sources"] = sources
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def test_unknown_id_in_the_profile_names_the_config_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    _set_profile_sources(pool, ["rss", "nope"])
    capsys.readouterr()
    assert cli.main(["start", "--pool", str(pool)]) == 1
    err = capsys.readouterr().err
    assert "unknown source 'nope' in the profile's `sources` (config.json)" in err
    assert "nd.py sources" in err


def test_sources_still_lists_everything_and_warns_about_an_unknown_profile_id(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    _set_profile_sources(pool, ["rss", "nope"])
    capsys.readouterr()
    assert cli.main(["sources", "--pool", str(pool)]) == 0
    out = capsys.readouterr().out
    assert "qbitai" in out and "gdelt" in out
    assert "warning" in out and "'nope'" in out and "config.json" in out


def test_init_ends_with_a_next_line(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    pool = tmp_path / "p"
    capsys.readouterr()
    assert cli.main(["init", "--pool", str(pool)]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[-1].startswith("[nd] next: tailor `interests` and `queries`")
    assert "config.json" in lines[-1] and lines[-1].endswith("then start")
    assert any(line.startswith("[nd] pool: ") for line in lines[:-1])
    assert cli.main(["init", "--pool", str(pool)]) == 0  # profile 已经存在
    assert capsys.readouterr().out.splitlines()[-1].startswith("[nd] next: ")


def _covered(pool: Path, until: datetime, *sids: str) -> None:
    """新闻池里一次已 finalize 的每日运行，`sids` 都成功抓到了 `until`。"""
    window = ((until - timedelta(hours=24)).isoformat(), until.isoformat())
    write_run(
        pool,
        "20260901-000000",
        sources=dict.fromkeys(sids, window),
        fetch_ok=dict.fromkeys(sids, True),
    )


def test_daily_run_after_a_long_break_warns_about_the_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    last = NOW - timedelta(days=20)
    _covered(pool, last, "qbitai", "gnews")
    capsys.readouterr()
    run_dir = started_run(pool)
    out = capsys.readouterr().out
    run = _run(run_dir)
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
    adhoc = _run(started_run(pool, "--focus", "芯片"))
    assert adhoc["window_gaps"] == {} and adhoc["warnings"] == []


def test_backfill_run_over_a_past_range_scales_limits_without_a_gap(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    _covered(pool, NOW - timedelta(hours=1), "qbitai")
    capsys.readouterr()
    run = _run(
        started_run(pool, "--since", "2026-10-01T08:00+08:00", "--until", "2026-10-18T08:00+08:00")
    )
    out = capsys.readouterr().out
    assert run["kind"] == "daily" and run["window_gaps"] == {}
    assert run["sources"]["qbitai"]["end"] == "2026-10-18T08:00:00+08:00"
    assert run["sources"]["qbitai"]["limit"] == 70  # 17 天，最多放大 7 倍
    assert "(limit 70)" in out and "at most x7" in out


def test_search_sources_use_their_own_queries_unless_query_is_given(tmp_path: Path) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    config = pool / "profile" / "config.json"
    data = json.loads(config.read_text(encoding="utf-8"))
    data["hn"] = {"queries": ["LLM", "AI agent"]}
    config.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    run = _run(started_run(pool, "--only", "hn,gnews"))
    assert run["sources"]["hn"]["queries"] == ["LLM", "AI agent"]
    assert run["sources"]["gnews"]["queries"] == ["AI 大模型", "智能体"]
    run = _run(started_run(pool, "--only", "hn,gnews", "--focus", "芯片"))
    assert run["sources"]["hn"]["queries"] == ["LLM", "AI agent"]
    run = _run(started_run(pool, "--only", "hn,gnews", "--query", "Sora"))
    assert run["sources"]["hn"]["queries"] == run["sources"]["gnews"]["queries"] == ["Sora"]


def test_start_that_cannot_write_run_json_leaves_no_empty_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0

    def denied(run_dir: Path, run: dict) -> None:
        raise PermissionError(13, "Permission denied", str(run_dir / "run.json"))

    monkeypatch.setattr(runs, "save_run", denied)
    assert cli.main(["start", "--pool", str(pool)]) == 1
    assert list((pool / "runs").iterdir()) == []
