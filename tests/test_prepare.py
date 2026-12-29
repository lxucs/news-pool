from __future__ import annotations

import json
from pathlib import Path

import pytest
from helpers import (
    SAMPLE,
    SAMPLE_NOW,
    id_for,
    pin_clock,
    prepared_run,
    read_json_file,
    sample_triage,
    set_fetched,
    started_run,
    write_candidates,
    write_triage,
)

from newsdigest import cli
from newsdigest.pool import load_run, save_run


def test_sample_counts_tiers_and_triage_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = prepared_run(tmp_path / "p", monkeypatch)
    run = load_run(run_dir)
    assert run["stage"] == "prepared"
    stats = run["stats"]
    assert stats["candidates"] == 8 and stats["new"] == 5
    assert stats["duplicate"] == stats["out_of_window"] == stats["no_time"] == 1
    tri = read_json_file(run_dir / "triage_input.json")
    assert tri["kind"] == "daily" and tri["min_importance"] == 0.35
    assert tri["criterion"].startswith("AI 大模型")
    assert tri["categories"][0]["name"] == "AI"
    items = tri["items"]
    times = [i["published_at"] for i in items]
    assert times == sorted(times, reverse=True)
    by_id = {i["id"]: i for i in items}
    reuters = by_id[id_for(run_dir, "reuters.com")]
    assert (reuters["tier"], reuters["lang"]) == (1, "zh")
    techcrunch = by_id[id_for(run_dir, "techcrunch.com")]
    assert (techcrunch["tier"], techcrunch["lang"], techcrunch["source"]) == (2, "en", "TechCrunch")
    assert all(len(i["snippet"]) <= 120 for i in items)
    assert not any(i["related_only"] for i in items)  # 都有正文，都能当 primary


@pytest.fixture
def manual_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pin_clock(monkeypatch, SAMPLE_NOW)
    return started_run(tmp_path / "p", "--only", "none", "--hours", "48")


def _fetch_manual(run_dir: Path, rows: list[dict[str, str]] | str) -> None:
    write_candidates(run_dir, "manual", rows)
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0


def _article(url: str, title: str, time: str, **fields: str) -> dict[str, str]:
    return {
        "url": url,
        "title": title,
        "published_at": f"2026-10-20T{time}:00+08:00",
        "snippet": "正文",
        **fields,
    }


@pytest.mark.parametrize(
    "blog, reuters, blog_time, reuters_time",
    [
        pytest.param("英伟达发布新 GPU", "英伟达发布新GPU！", "08:00", "09:00", id="normalized"),
        pytest.param(
            "英伟达发布新一代数据中心 GPU",
            "英伟达发布新一代数据中心 GPU，功耗降低 30%",
            "08:00",
            "09:00",
            id="suffix",
        ),
        pytest.param("快讯：苹果发布M5芯片", "苹果发布M5芯片", "09:00", "08:00", id="prefix"),
    ],
)
def test_title_duplicates_keep_the_more_authoritative_copy(
    manual_run: Path, blog: str, reuters: str, blog_time: str, reuters_time: str
) -> None:
    _fetch_manual(
        manual_run,
        [
            _article("https://blog.example.com/copy", blog, blog_time, source="Some Blog"),
            _article("https://www.reuters.com/news", reuters, reuters_time, source="Reuters"),
        ],
    )
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    assert [r["source_name"] for r in read_json_file(manual_run / "records.json")] == ["Reuters"]
    assert load_run(manual_run)["stats"]["duplicate"] == 1


def test_cross_run_dedup_daily_skips_all_adhoc_skips_only_kept(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = tmp_path / "p"
    first = prepared_run(pool, monkeypatch)
    reuters, sports = id_for(first, "reuters.com"), id_for(first, "sports.example.com")
    run = load_run(first)
    run["status"] = "finalized"
    save_run(first, run)
    (first / "seen.txt").write_text(f"{reuters} kept\n{sports} dropped\n", encoding="utf-8")

    daily = prepared_run(pool, monkeypatch)
    daily_ids = {i["id"] for i in read_json_file(daily / "triage_input.json")["items"]}
    assert reuters not in daily_ids and sports not in daily_ids

    adhoc = prepared_run(pool, monkeypatch, "--query", "体育")
    adhoc_ids = {i["id"] for i in read_json_file(adhoc / "triage_input.json")["items"]}
    assert reuters not in adhoc_ids and sports in adhoc_ids


@pytest.fixture
def feed_run(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pin_clock(monkeypatch, SAMPLE_NOW)
    return started_run(tmp_path / "p", "--only", "qbitai", "--hours", "6")  # 从 10-20 18:00 开始


def test_source_window_applies_and_links_are_exempt(feed_run: Path) -> None:
    write_candidates(
        feed_run,
        "qbitai",
        [
            _article("https://www.qbitai.com/a", "窗口内", "20:00"),
            _article("https://www.qbitai.com/b", "窗口外", "10:00"),
        ],
    )
    write_candidates(
        feed_run,
        "links",
        [
            {
                "url": "https://mp.weixin.qq.com/s/old",
                "title": "用户投递的旧文",
                "published_at": "2026-10-01T10:00:00+08:00",
                "snippet": "正文",
                "source": "某公众号",
            },
        ],
    )
    set_fetched(
        feed_run,
        {"qbitai": {"ok": True, "fetched": 2, "error": "", "oldest": "2026-10-20T10:00:00+08:00"}},
    )
    assert cli.main(["prepare", "--run", str(feed_run)]) == 0
    titles = {i["title"] for i in read_json_file(feed_run / "triage_input.json")["items"]}
    assert titles == {"窗口内", "用户投递的旧文"}
    assert load_run(feed_run)["warnings"] == []


def _feed_warnings(feed_run: Path, oldest: str, **limits: int) -> list[str]:
    write_candidates(feed_run, "qbitai", [_article("https://www.qbitai.com/a", "最新", "20:00")])
    fetched = {"ok": True, "fetched": 1, "error": "", "oldest": f"2026-10-20T{oldest}:00+08:00"}
    set_fetched(feed_run, {"qbitai": {**fetched, **limits}})
    assert cli.main(["prepare", "--run", str(feed_run)]) == 0
    return load_run(feed_run)["warnings"]


def test_feed_that_only_reaches_back_part_of_the_window_warns(feed_run: Path) -> None:
    (warning,) = _feed_warnings(feed_run, "20:00")
    assert warning.startswith("qbitai: its oldest entry")


def test_feed_deep_enough_warns_only_about_its_limit(feed_run: Path) -> None:
    (warning,) = _feed_warnings(feed_run, "10:00", over_limit=3)
    assert warning.startswith("qbitai: 3 more entries in the window were left out (limit 10)")
    # 兼容缺少 over_limit 的旧运行，重跑时不保留过期的警告。
    assert _feed_warnings(feed_run, "10:00") == []


def test_window_gap_warning_survives_a_rerun_of_prepare(manual_run: Path) -> None:
    run = load_run(manual_run)
    run["window_gaps"] = {
        "qbitai": {"start": "2026-10-01T08:00:00+08:00", "end": "2026-10-18T00:00:00+08:00"}
    }
    save_run(manual_run, run)
    _fetch_manual(manual_run, SAMPLE.read_text(encoding="utf-8"))
    for _ in range(2):
        assert cli.main(["prepare", "--run", str(manual_run)]) == 0
        (warning,) = load_run(manual_run)["warnings"]
        assert warning.startswith("window gap: qbitai covered until 2026-10-01T08:00:00+08:00")
        assert "start --since 2026-10-01T08:00:00+08:00 --until 2026-10-18T00:00:00+08:00" in (
            warning
        )


def test_triage_input_shows_how_much_text_each_item_has(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = prepared_run(tmp_path / "p", monkeypatch)
    run = load_run(run_dir)
    run["settings"]["triage_snippet_chars"] = 20
    save_run(run_dir, run)
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    records = {r["id"]: r for r in read_json_file(run_dir / "records.json")}
    items = read_json_file(run_dir / "triage_input.json")["items"]
    assert all(i["text_chars"] == len(records[i["id"]]["snippet"]) for i in items)
    assert any(i["text_chars"] > 20 == len(i["snippet"]) for i in items)  # 短摘要截断了，长度没截


def test_rerunning_prepare_with_manual_rows_keeps_the_triage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 补素材的流程：triage 之后用搜索找到更多报道，写进 manual.jsonl，重跑 prepare，
    # 只把新出现的 id 补进 triage.json。
    run_dir = prepared_run(tmp_path / "p", monkeypatch)
    triage = sample_triage(run_dir)
    write_triage(run_dir, triage)
    assert cli.main(["check", "--run", str(run_dir)]) == 0
    assert cli.main(["leads", "--run", str(run_dir), "--no-fetch"]) == 0
    extra = {
        "url": "https://news.example.com/more-on-the-model",
        "title": "OpenAI 新推理模型的更多细节",
        "source": "某报",
        "published_at": "2026-10-20T12:00:00+08:00",
        "snippet": "补充报道：新模型的基准与价格细节。",
    }
    manual = run_dir / "candidates" / "manual.jsonl"
    with manual.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(extra, ensure_ascii=False) + "\n")
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    new_id = id_for(run_dir, "more-on-the-model")
    capsys.readouterr()
    assert cli.main(["check", "--run", str(run_dir)]) == 3
    assert f"{new_id}: missing" in capsys.readouterr().err  # 只缺新的那一条
    triage["events"][0]["members"].append(new_id)
    write_triage(run_dir, triage)
    assert cli.main(["check", "--run", str(run_dir)]) == 0
    assert capsys.readouterr().out.splitlines()[-1].startswith("[nd] next: leads --run")


def test_rows_without_text_are_dropped_except_from_search_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin_clock(monkeypatch, SAMPLE_NOW)
    run_dir = started_run(tmp_path / "p", "--only", "gnews", "--hours", "48")
    when = "2026-10-20T10:00:00+08:00"
    gnews_url = "https://news.google.com/rss/articles/a"
    write_candidates(
        run_dir, "gnews", [{"url": gnews_url, "title": "只有标题", "published_at": when}]
    )
    write_candidates(
        run_dir,
        "manual",
        [{"url": "https://a.example.com/x", "title": "手动找到的", "published_at": when}],
    )
    set_fetched(run_dir, {"gnews": {"ok": True, "fetched": 1, "error": "", "oldest": when}})
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    assert [r["source_id"] for r in read_json_file(run_dir / "records.json")] == ["gnews"]
    assert load_run(run_dir)["stats"]["no_text"] == 1
    # 只有标题的 Google News 条目交给 triage，但标明它只能当同一事件的其他报道
    items = read_json_file(run_dir / "triage_input.json")["items"]
    assert [i["related_only"] for i in items] == [True]


def test_cap_keeps_the_newest_and_warns_about_excess(manual_run: Path) -> None:
    _fetch_manual(manual_run, SAMPLE.read_text(encoding="utf-8"))
    run = load_run(manual_run)
    run["settings"]["max_candidates"] = 2
    save_run(manual_run, run)
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    urls = [r["url"] for r in read_json_file(manual_run / "records.json")]
    assert len(urls) == 2 and "bloomberg.com" in urls[0] and "sports.example.com" in urls[1]
    result = load_run(manual_run)
    assert result["stats"]["over_cap"] == 3
    (warning,) = result["warnings"]
    assert "3 candidates over max_candidates" in warning


def test_no_new_candidates_finalizes_an_empty_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pin_clock(monkeypatch, SAMPLE_NOW)
    run_dir = started_run(tmp_path / "p", "--only", "none", "--hours", "1")
    _fetch_manual(run_dir, SAMPLE.read_text(encoding="utf-8"))
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    assert load_run(run_dir)["status"] == "finalized"
    assert read_json_file(run_dir / "manifest.json")["items"] == []
    assert (run_dir / "seen.txt").read_text(encoding="utf-8") == ""
    out = capsys.readouterr().out
    assert "no new candidates" in out
    assert "wechat push: skipped (empty digest)" in out
    assert out.splitlines()[-2:] == [f"[nd] run: {run_dir}", "[nd] next: open the viewer: nv.py up"]


def test_prepare_before_fetch_is_a_usage_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    pin_clock(monkeypatch, SAMPLE_NOW)
    run_dir = started_run(tmp_path / "p", "--only", "none")
    assert cli.main(["prepare", "--run", str(run_dir)]) == 1
    assert "fetch" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text, line",
    [
        pytest.param(
            SAMPLE.read_text(encoding="utf-8").splitlines()[0]
            + '\n{"url": "https://a.example.com/x", "title": \n',
            2,
            id="broken-second-row",
        ),
        pytest.param(
            '{\n  "url": "https://a.example.com/x",\n  "title": "t"\n}\n', 1, id="pretty-json"
        ),
    ],
)
def test_invalid_manual_jsonl_exits_3_before_anything_is_written(
    manual_run: Path, capsys: pytest.CaptureFixture[str], text: str, line: int
) -> None:
    _fetch_manual(manual_run, text)
    assert cli.main(["prepare", "--run", str(manual_run)]) == 3
    assert f"manual.jsonl:{line}:" in capsys.readouterr().err
    run = load_run(manual_run)
    assert run["stage"] == "fetched" and run["status"] == "started"
    assert not (manual_run / "records.json").exists()


def test_manual_file_tolerates_a_bom_and_a_fence(manual_run: Path) -> None:
    body = SAMPLE.read_text(encoding="utf-8")
    _fetch_manual(manual_run, "\ufeff```json\n" + body + "```\n")
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    assert load_run(manual_run)["stats"]["candidates"] == 8


def test_bom_in_an_adapter_candidate_file_is_stripped_and_unreadable_lines_warn(
    manual_run: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    row = json.dumps(_article("https://a.example.com/x", "某新闻", "10:00"), ensure_ascii=False)
    write_candidates(manual_run, "qbitai", "\ufeff" + row + "\nnot json\n")
    set_fetched(manual_run, {})
    capsys.readouterr()
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    out = capsys.readouterr().out
    assert load_run(manual_run)["stats"]["new"] == 1
    assert "warning" in out and "qbitai.jsonl" in out and "1 unreadable" in out


@pytest.mark.parametrize(
    "titles, expected",
    [
        pytest.param(
            ["苹果发布M5芯片", "苹果发布M6芯片", "苹果发布M5 Pro芯片"],
            ["苹果发布M5 Pro芯片", "苹果发布M5芯片", "苹果发布M6芯片"],
            id="single-token-difference",
        ),
        pytest.param(
            ["声明", "某公司发布重要声明", "声明"], ["声明", "某公司发布重要声明"], id="short-title"
        ),
    ],
)
def test_only_exact_matches_merge_for_distinct_or_short_titles(
    manual_run: Path, titles: list[str], expected: list[str]
) -> None:
    _fetch_manual(
        manual_run,
        [
            _article(f"https://news.example.com/{hour}", title, f"{hour:02d}:00")
            for hour, title in enumerate(titles, 8)
        ],
    )
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    assert sorted(r["title"] for r in read_json_file(manual_run / "records.json")) == expected
    assert load_run(manual_run)["stats"]["duplicate"] == len(titles) - len(expected)


def test_title_dup_min_tokens_is_tunable(manual_run: Path) -> None:
    _fetch_manual(
        manual_run,
        [
            _article("https://a.example.com/1", "声明", "08:00"),
            _article("https://b.example.com/2", "某公司发布重要声明", "09:00"),
        ],
    )
    run = load_run(manual_run)
    run["settings"]["title_dup_min_tokens"] = 2
    save_run(manual_run, run)
    assert cli.main(["prepare", "--run", str(manual_run)]) == 0
    # 两条都是 tier 3，所以较早的候选（声明）留下，较长的标题算作重复。
    assert [r["title"] for r in read_json_file(manual_run / "records.json")] == ["声明"]
    assert load_run(manual_run)["stats"]["duplicate"] == 1
