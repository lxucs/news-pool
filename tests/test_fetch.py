from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

import pytest
from helpers import fixture_bytes, pin_clock, read_json_file, started_run

from newsdigest import cli, fetch
from newsdigest.config import load_settings
from newsdigest.net import FetchError, Response
from newsdigest.paths import EXAMPLE_PROFILE_DIR
from newsdigest.pool import load_run, save_run

CST = timezone(timedelta(hours=8))
NOW = datetime(2026, 10, 21, 8, 0, tzinfo=CST)
HN_NOW = datetime(2026, 10, 21, 20, 0, tzinfo=CST)  # hn_search.json 的三条都在这之前的一天里
Routes = dict[str, Any]


@pytest.fixture(autouse=True)
def _clock(monkeypatch: pytest.MonkeyPatch) -> None:
    pin_clock(monkeypatch, NOW)


def fake_http(routes: Routes, calls: list[str]) -> Callable[..., Response]:
    """按 URL 前缀返回 fixture 的字节内容，或抛出给定的异常。"""

    def http_get(url: str, http_cfg: dict[str, Any], user_agent: str | None = None) -> Response:
        calls.append(url)
        for prefix, payload in routes.items():
            if url.startswith(prefix):
                if isinstance(payload, Exception):
                    raise payload
                return Response(url, 200, "", payload)
        raise FetchError("HTTP 404")

    return http_get


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def test_fetch_writes_candidates_and_records_failures(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "qbitai,aiera,hn")
    calls: list[str] = []
    routes: Routes = {
        "https://www.qbitai.com/feed": fixture_bytes("rss_qbitai.xml"),
        "https://www.aiera.com.cn/feed": b"<html><body>blocked</body></html>",
        "https://hn.algolia.com/": fixture_bytes("hn_search.json"),
    }
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, calls))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    run = load_run(run_dir)
    assert run["stage"] == "fetched"
    assert run["fetch"]["qbitai"]["ok"] and run["fetch"]["qbitai"]["fetched"] == 3
    assert run["fetch"]["qbitai"]["oldest"]
    assert run["fetch"]["aiera"]["ok"] is False
    assert "not an RSS/Atom feed" in run["fetch"]["aiera"]["error"]
    assert {r["source"] for r in _rows(run_dir / "candidates" / "qbitai.jsonl")} == {"量子位"}
    assert _rows(run_dir / "candidates" / "aiera.jsonl") == []
    hn_calls = [c for c in calls if "hn.algolia.com" in c]
    assert len(hn_calls) == 2  # profile 的每条 query 单独请求：同义词之间不做 AND
    assert all("created_at_i%3E" in c for c in hn_calls)


def test_every_source_failing_exits_4_and_keeps_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "qbitai,hn")
    monkeypatch.setattr(fetch, "http_get", fake_http({}, []))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 4
    run = load_run(run_dir)
    assert run["stage"] == "started"
    assert not any(r["ok"] for r in run["fetch"].values())


def test_partial_search_failure_keeps_rows_but_does_not_count_as_ok(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "hn")
    calls: list[str] = []
    ok = fake_http({"https://hn.algolia.com/": fixture_bytes("hn_search.json")}, calls)

    def flaky(url: str, http_cfg: dict[str, Any], user_agent: str | None = None) -> Response:
        if len(calls) == 1:  # 第二条 query 失败
            calls.append(url)
            raise FetchError("HTTP 503")
        return ok(url, http_cfg, user_agent)

    monkeypatch.setattr(fetch, "http_get", flaky)
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    result = load_run(run_dir)["fetch"]["hn"]
    assert result["ok"] is False and "HTTP 503" in result["error"] and result["fetched"] == 3


def test_wscn_request_stays_within_the_api_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "wscn")
    calls: list[str] = []
    routes: Routes = {fetch.WSCN_URL: fixture_bytes("wscn_articles.json")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, calls))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    # 总是要接口允许的最多条数：丢掉没有正文的、窗外的之后，剩下的还要够这个来源的上限。
    assert calls == [f"{fetch.WSCN_URL}?limit={fetch.WSCN_MAX_LIMIT}"]
    assert load_run(run_dir)["fetch"]["wscn"]["ok"]


def test_search_urls_carry_query_and_window() -> None:
    settings = load_settings(EXAMPLE_PROFILE_DIR)
    start = NOW - timedelta(hours=26)
    gnews = fetch.search_url("gnews", "AI 大模型", start, NOW, 50, settings, NOW)
    assert gnews.startswith("https://news.google.com/rss/search?")
    assert "when%3A26h" in gnews and "hl=zh-CN" in gnews
    gdelt = fetch.search_url("gdelt", "AI 大模型", start, NOW, 50, settings, NOW)
    assert "timespan=26h" in gdelt and "%22AI" in gdelt
    hn = fetch.search_url("hn", "AI", start, NOW, 50, settings, NOW)
    assert f"created_at_i%3E{int(start.timestamp())}" in hn
    assert "points%3E%3D10" in hn  # 默认只要至少 10 分的帖子
    settings["hn"]["min_points"] = 0
    assert "points" not in fetch.search_url("hn", "AI", start, NOW, 50, settings, NOW)


def test_relative_spans_count_from_now_when_fetch_runs_later() -> None:
    settings = load_settings(EXAMPLE_PROFILE_DIR)
    start, end = NOW - timedelta(hours=24), NOW
    later = NOW + timedelta(hours=1)  # 运行恢复后才 fetch：仍在 overlap_hours 之内
    assert "when%3A25h" in fetch.search_url("gnews", "AI", start, end, 10, settings, later)
    assert "timespan=25h" in fetch.search_url("gdelt", "AI", start, end, 10, settings, later)


def test_past_and_long_windows_use_absolute_dates() -> None:
    settings = load_settings(EXAMPLE_PROFILE_DIR)
    start = datetime(2026, 9, 28, 12, 0, tzinfo=CST)
    end = datetime(2026, 10, 16, 16, 0, tzinfo=CST)
    gnews = fetch.search_url("gnews", "AI", start, end, 10, settings, NOW)
    # 只能到日期、时区不明：两头各多留一天，由时间窗精确过滤
    assert "after%3A2026-09-27+before%3A2026-10-17" in gnews and "when" not in gnews
    gdelt = fetch.search_url("gdelt", "AI", start, end, 10, settings, NOW)
    assert "startdatetime=20260928040000&enddatetime=20261016080000" in gdelt
    assert "timespan" not in gdelt
    week = fetch.search_url("gnews", "AI", NOW - timedelta(hours=168), NOW, 10, settings, NOW)
    assert "when%3A168h" in week
    longer = fetch.search_url("gnews", "AI", NOW - timedelta(days=10), NOW, 10, settings, NOW)
    assert "after%3A2026-10-10+before%3A2026-10-22" in longer


def test_search_sources_take_per_query_limit_from_each_query(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin_clock(monkeypatch, HN_NOW)
    run_dir = started_run(tmp_path / "p", "--only", "hn")
    run = load_run(run_dir)
    run["sources"]["hn"]["limit"] = 2
    save_run(run_dir, run)
    calls: list[str] = []
    routes: Routes = {"https://hn.algolia.com/": fixture_bytes("hn_search.json")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, calls))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    assert len(calls) == 2 and all("hitsPerPage=2" in c for c in calls)
    # 两条 query 拿到的是同一份 3 条的 fixture：第一条取前 2 条，前面拿到过的 URL 不占第二条的名额
    assert len(_rows(run_dir / "candidates" / "hn.jsonl")) == 3


def test_search_rows_outside_the_window_do_not_take_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pin_clock(monkeypatch, HN_NOW)
    # 时间窗只含 fixture 里最早的那条（10:49:39Z）；比它新的两条在窗外，不占名额
    run_dir = started_run(
        tmp_path / "p", "--only", "hn", "--query", "x",
        "--since", "2026-10-21T18:40+08:00", "--until", "2026-10-21T18:55+08:00",
    )  # fmt: skip
    run = load_run(run_dir)
    run["sources"]["hn"]["limit"] = 1
    save_run(run_dir, run)
    routes: Routes = {"https://hn.algolia.com/": fixture_bytes("hn_search.json")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    assert len(_rows(run_dir / "candidates" / "hn.jsonl")) == 3
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    assert [r["published_at"] for r in read_json_file(run_dir / "records.json")] == [
        "2026-10-21T18:49:39+08:00"
    ]


def test_feed_limit_counts_only_entries_in_the_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    # 回补过去的时间窗：比窗口新的条目不能把名额占满。fixture 的三条分别在 10-21 10:37、
    # 10-21 09:04、10-20 21:29（北京时间）。
    run_dir = started_run(
        tmp_path / "p", "--only", "qbitai",
        "--since", "2026-10-20T20:00+08:00", "--until", "2026-10-21T10:00+08:00",
    )  # fmt: skip
    run = load_run(run_dir)
    run["sources"]["qbitai"]["limit"] = 1
    save_run(run_dir, run)
    routes: Routes = {"https://www.qbitai.com/feed": fixture_bytes("rss_qbitai.xml")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    result = load_run(run_dir)["fetch"]["qbitai"]
    # 窗外的 10:37 那条原样留给 prepare；窗内两条只留最新的一条
    assert (result["fetched"], result["over_limit"]) == (2, 1)
    # 最早一条按订阅源暴露的全部条目算，包括没有留下的那条
    assert datetime.fromisoformat(result["oldest"]) == datetime(
        2026, 10, 20, 21, 29, 54, tzinfo=CST
    )
    assert "1 more in the window left out: limit 1" in capsys.readouterr().out
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    records = read_json_file(run_dir / "records.json")
    assert [r["published_at"][:16] for r in records] == ["2026-10-21T09:04"]
    depth, over = load_run(run_dir)["warnings"]
    assert depth.startswith("qbitai: its oldest entry")  # 21:29 那条也比窗口起点 20:00 新
    assert over == (
        "qbitai: 1 more entries in the window were left out (limit 1); raise per_source_limit "
        "in the profile to keep them"
    )


def test_each_search_source_can_have_its_own_queries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = tmp_path / "p"
    assert cli.main(["init", "--pool", str(pool)]) == 0
    config = pool / "profile" / "config.json"
    profile = json.loads(config.read_text(encoding="utf-8"))
    profile["hn"] = {"queries": ["LLM"]}
    config.write_text(json.dumps(profile, ensure_ascii=False), encoding="utf-8")
    calls: list[str] = []
    routes: Routes = {
        "https://hn.algolia.com/": fixture_bytes("hn_search.json"),
        "https://news.google.com/": fixture_bytes("gnews_search.xml"),
    }
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, calls))
    run_dir = started_run(pool, "--only", "hn,gnews")
    assert cli.main(["fetch", "--run", str(run_dir)]) == 0
    assert [c for c in calls if "hn.algolia" in c] == [
        c for c in calls if "hn.algolia" in c and "query=LLM" in c
    ] and len([c for c in calls if "hn.algolia" in c]) == 1
    assert len([c for c in calls if "news.google" in c]) == 2  # 仍用 profile 的两条 query
    calls.clear()
    adhoc = started_run(pool, "--only", "hn", "--query", "Sora")  # --query 替换所有检索源的
    assert cli.main(["fetch", "--run", str(adhoc)]) == 0
    assert len(calls) == 1 and "query=Sora" in calls[0]


def test_links_become_candidates(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "none")
    links = tmp_path / "links.txt"
    links.write_text(
        "# shared from WeChat\nhttps://www.qbitai.com/2026/10/x.html\nhttps://gone.example.com/a\n",
        encoding="utf-8",
    )
    routes: Routes = {"https://www.qbitai.com/": fixture_bytes("article_qbitai.html")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    rows = _rows(run_dir / "candidates" / "links.jsonl")
    assert len(rows) == 1 and rows[0]["title"]
    assert load_run(run_dir)["stage"] == "fetched"


def test_link_with_a_visible_date_reaches_triage_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 从线上抓取的真实 qbitai 页面：唯一的发布时间就是页面上可见的日期和时间 span。
    run_dir = started_run(tmp_path / "p", "--only", "none", "--focus", "收录这些链接")
    links = tmp_path / "links.txt"
    links.write_text("https://www.qbitai.com/2026/10/x.html\n", encoding="utf-8")
    routes: Routes = {"https://www.qbitai.com/": fixture_bytes("article_qbitai.html")}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    assert cli.main(["prepare", "--run", str(run_dir)]) == 0
    items = read_json_file(run_dir / "triage_input.json")["items"]
    assert len(items) == 1 and items[0]["published_at"] == "2026-10-21T10:37:39+08:00"
    assert items[0]["title"].startswith("飞书豆包工作AI先锋")


def test_link_without_a_publish_time_warns(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "none")
    links = tmp_path / "links.txt"
    links.write_text("https://www.qbitai.com/2026/10/x.html\n", encoding="utf-8")
    undated = (
        b'<html><head><title>Undated</title><meta name="description" content="summary">'
        b"</head><body><p>text</p></body></html>"
    )
    routes: Routes = {"https://www.qbitai.com/": undated}
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    assert "no publish time" in capsys.readouterr().out


def test_link_without_a_description_is_skipped_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "none")
    links = tmp_path / "links.txt"
    links.write_text("https://www.qbitai.com/2026/10/x.html\n", encoding="utf-8")
    bare = b"<html><head><title>No description</title></head><body><p>text</p></body></html>"
    monkeypatch.setattr(fetch, "http_get", fake_http({"https://www.qbitai.com/": bare}, []))
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    assert "link skipped (no description found on the page)" in capsys.readouterr().out
    assert _rows(run_dir / "candidates" / "links.jsonl") == []


def test_feed_rows_without_text_are_skipped() -> None:
    rows = [{"snippet": ""}, {"snippet": "<p> </p>"}, {"snippet": "a"}, {}, {"snippet": "b"}]
    assert fetch._with_text(rows) == ([{"snippet": "a"}, {"snippet": "b"}], 3)


def test_within_limit_keeps_rows_outside_the_window_for_prepare() -> None:
    start, end = NOW - timedelta(hours=10), NOW
    at = lambda h: (NOW - timedelta(hours=h)).isoformat()  # noqa: E731
    rows = [
        {"id": "newer", "published_at": (NOW + timedelta(hours=1)).isoformat()},
        {"id": "a", "published_at": at(1)},
        {"id": "undated"},
        {"id": "b", "published_at": at(2)},
        {"id": "c", "published_at": at(3)},
        {"id": "older", "published_at": at(20)},
    ]
    kept, over = fetch._within_limit(rows, start, end, 2, CST)
    assert [r["id"] for r in kept] == ["newer", "a", "undated", "b", "older"] and over == 1


def test_link_redirected_to_a_captcha_page_is_skipped_with_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "none")
    links = tmp_path / "links.txt"
    links.write_text("https://mp.weixin.qq.com/s/abc\n", encoding="utf-8")
    captcha = "https://mp.weixin.qq.com/mp/wappoc_appmsgcaptcha?poc_token=x"

    def http_get(url: str, http_cfg: dict[str, Any], user_agent: str | None = None) -> Response:
        return Response(captcha, 200, "", b"<html><head><title>Verify</title></head></html>")

    monkeypatch.setattr(fetch, "http_get", http_get)
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    out = capsys.readouterr().out
    assert "blocked by a captcha page" in out and "links: 0 candidates" in out
    assert _rows(run_dir / "candidates" / "links.jsonl") == []


def test_links_alone_keep_the_run_going_when_every_source_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = started_run(tmp_path / "p", "--only", "qbitai")
    links = tmp_path / "links.txt"
    links.write_text("https://www.qbitai.com/2026/10/x.html\n", encoding="utf-8")
    routes: Routes = {
        "https://www.qbitai.com/feed": FetchError("HTTP 503"),
        "https://www.qbitai.com/2026": fixture_bytes("article_qbitai.html"),
    }
    monkeypatch.setattr(fetch, "http_get", fake_http(routes, []))
    assert cli.main(["fetch", "--run", str(run_dir), "--links", str(links)]) == 0
    assert load_run(run_dir)["stage"] == "fetched"
