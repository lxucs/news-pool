"""fetch：每个选中的来源按各自的时间窗抓取；需要时再抓手动给出的链接。"""

from __future__ import annotations

import argparse
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from . import clock
from .adapters import (
    ParseError,
    is_captcha_page,
    parse_article_page,
    parse_feed,
    parse_gdelt,
    parse_gnews,
    parse_hn,
    parse_wscn,
)
from .console import say, warn
from .errors import AllSourcesFailed, UsageError
from .files import write_jsonl_atomic
from .net import FetchError, http_get
from .normalize import from_iso, parse_time, parse_tz, strip_html
from .pool import STAGE_FETCHED, open_run, require_open, save_run
from .selection import KIND_FEED

CANDIDATES_DIR = "candidates"
LINKS_SOURCE = "links"
MANUAL_SOURCE = "manual"

# 各接口地址及文档规定的上限（协议常量，不是可调参数）。
GNEWS_URL = "https://news.google.com/rss/search"
HN_URL = "https://hn.algolia.com/api/v1/search_by_date"
GDELT_URL = "https://api.gdeltproject.org/api/v2/doc/doc"
WSCN_URL = "https://api-one.wallstcn.com/apiv1/content/articles"
WSCN_MAX_LIMIT = 35  # 2026-10-26 实测：limit 超过 35 时 `data` 返回空字符串
HN_MAX_HITS = 1000
GDELT_MAX_RECORDS = 250
GDELT_MIN_MINUTES = 15
GDELT_TIME_FORMAT = "%Y%m%d%H%M%S"  # STARTDATETIME / ENDDATETIME，UTC
# 2026-11-19 实测：`when:26h`、`when:100h`、`when:168h` 都按小时生效；
# `after:` / `before:` 只能写到日期。
GNEWS_WHEN_MAX_HOURS = 168
SEARCH_PARSERS = {"gnews": parse_gnews, "hn": parse_hn, "gdelt": parse_gdelt}


def register(sub: argparse._SubParsersAction) -> None:
    p = sub.add_parser("fetch", help="fetch every selected source over its window")
    p.add_argument("--run", required=True)
    p.add_argument("--links", help="file of article URLs to add, one per line")
    p.set_defaults(handler=cmd_fetch)


def cmd_fetch(args: argparse.Namespace) -> int:
    run_dir, run = open_run(args.run)
    require_open(run)
    settings = run["settings"]
    tz = parse_tz(settings["tz"])
    cand_dir = run_dir / CANDIDATES_DIR
    results: dict[str, dict[str, Any]] = {}
    for sid, info in run["sources"].items():
        # 用 .get 兼容：旧的 run.json 里来源没有自己的 queries（也没有 limit，见 _limit）。
        got = _fetch_source(info, info.get("queries") or run["queries"], settings, tz)
        write_jsonl_atomic(cand_dir / f"{sid}.jsonl", got.rows)
        results[sid] = {
            "ok": not got.errors,
            "fetched": len(got.rows),
            "error": "; ".join(got.errors),
            "oldest": got.oldest or _oldest(got.rows, tz),
        }
        if info.get("kind") == KIND_FEED:
            results[sid]["over_limit"] = got.over_limit
        say(
            f"{sid}: {len(got.rows)} candidates"
            + (f" ({got.no_text} without text skipped)" if got.no_text else "")
            + (
                f" ({got.over_limit} more in the window left out: limit {_limit(info, settings)})"
                if got.over_limit
                else ""
            )
            + (f"; FAILED: {'; '.join(got.errors)}" if got.errors else "")
        )
    linked = 0
    if args.links:
        linked = _fetch_links(Path(args.links).expanduser(), cand_dir, settings, tz)
        say(f"links: {linked} candidates")
    run["fetch"] = results
    # 某个来源部分 query 失败但仍返回了候选行，不算彻底失败；links 产出了候选的运行也不算。
    if results and not linked and not any(r["ok"] or r["fetched"] for r in results.values()):
        save_run(run_dir, run)
        raise AllSourcesFailed(
            "every selected source failed (reasons above and in run.json); this usually means "
            "no network access, which sandboxed harnesses often block"
        )
    run["stage"] = STAGE_FETCHED
    save_run(run_dir, run)
    failed = [sid for sid, r in results.items() if not r["ok"]]
    if failed:
        warn(f"failed sources keep their window for the next run: {', '.join(failed)}")
    say(f"next: prepare --run {run_dir}")
    return 0


def _limit(info: dict[str, Any], settings: dict[str, Any]) -> int:
    """`start` 为这个来源定的条数上限（长时间窗会放大）；旧的 run.json 里没有，用设置里的。"""
    if "limit" in info:
        return int(info["limit"])
    key = "per_source_limit" if info.get("kind") == KIND_FEED else "per_query_limit"
    return int(settings[key])


@dataclass
class Fetched:
    rows: list[dict[str, Any]]
    errors: list[str] = field(default_factory=list)
    no_text: int = 0  # 订阅源里跳过的没有正文的行
    over_limit: int = 0  # 时间窗内超出上限、没有留下的行
    oldest: str = ""  # 订阅源暴露的最早一条（包括没有留下的），空串表示按留下的行算


def _fetch_source(
    info: dict[str, Any], queries: list[str], settings: dict[str, Any], tz: tzinfo
) -> Fetched:
    """订阅式来源先丢掉没有正文的行，再取时间窗内的前 limit 条；检索式来源每条 query 取窗内的前
    limit 条，条目本来就没有正文，原样交给 triage。"""
    adapter = info["adapter"]
    start, end = from_iso(info["start"]), from_iso(info["end"])
    limit = _limit(info, settings)
    try:
        if adapter == "rss":
            _, rows = parse_feed(http_get(info["url"], settings["http"]).text)
            rows = [dict(row, source=info["name"]) for row in rows]
        elif adapter == "wscn":
            # 总是要接口允许的最多条数：丢掉没有正文的、窗外的之后，剩下的还要够 limit 条。
            url = f"{WSCN_URL}?{urlencode({'limit': WSCN_MAX_LIMIT})}"
            rows = parse_wscn(http_get(url, settings["http"]).text)
        else:
            rows, errors = _search(adapter, queries, start, end, limit, settings, tz)
            return Fetched(rows, errors)
    except (FetchError, ParseError) as exc:
        return Fetched([], [str(exc)])
    with_text, no_text = _with_text(rows)
    kept, over = _within_limit(with_text, start, end, limit, tz)
    return Fetched(kept, no_text=no_text, over_limit=over, oldest=_oldest(with_text, tz))


def _with_text(rows: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    """有正文的行（保持原顺序），以及跳过的行数。"""
    kept = [row for row in rows if strip_html(str(row.get("snippet") or ""))]
    return kept, len(rows) - len(kept)


def _within_limit(
    rows: list[dict[str, Any]], start: datetime, end: datetime, limit: int, tz: tzinfo
) -> tuple[list[dict[str, Any]], int]:
    """按原顺序只留时间窗内的前 limit 行，返回留下的行和丢掉的窗内行数。窗外的、没有可用时间的行
    不占名额，原样留给 `prepare` 过滤和计数：回补过去的时间窗时，比窗口新的条目不能把名额占满。"""
    kept: list[dict[str, Any]] = []
    inside = over = 0
    for row in rows:
        published = parse_time(row.get("published_at"), tz)
        if published is not None and start <= published < end:
            if inside == limit:
                over += 1
                continue
            inside += 1
        kept.append(row)
    return kept, over


def _search(
    adapter: str,
    queries: list[str],
    start: datetime,
    end: datetime,
    limit: int,
    settings: dict[str, Any],
    tz: tzinfo,
) -> tuple[list[dict[str, Any]], list[str]]:
    """每条 query 单独请求，各取窗内的前 limit 条（与订阅源的上限分开：总量随 query 数成倍增长）；
    前面的 query 已经拿到的 URL 不再占名额。"""
    rows: list[dict[str, Any]] = []
    errors: list[str] = []
    seen: set[str] = set()
    for i, query in enumerate(queries):
        if adapter == "gdelt" and i:
            time.sleep(float(settings["gdelt"]["min_interval_s"]))
        try:
            url = search_url(adapter, query, start, end, limit, settings, clock.now(tz))
            found = SEARCH_PARSERS[adapter](http_get(url, settings["http"]).text)
        except (FetchError, ParseError) as exc:
            errors.append(f"{query!r}: {exc}")
            continue
        fresh = [row for row in found if row["url"] not in seen]
        kept, _ = _within_limit(fresh, start, end, limit, tz)
        seen.update(row["url"] for row in kept)
        rows += kept
    return rows, errors


def _ends_now(end: datetime, now: datetime, settings: dict[str, Any]) -> bool:
    """时间窗终点离现在不超过 overlap_hours 时，检索接口可以用「最近 N 小时」这种相对时间：
    多出来的那一点由 `prepare` 按时间窗过滤。回补过去的时间窗时必须用绝对时间，否则比窗口新的
    结果会占满名额。"""
    return now - end <= timedelta(hours=float(settings["window"]["overlap_hours"]))


def search_url(
    adapter: str,
    query: str,
    start: datetime,
    end: datetime,
    limit: int,
    settings: dict[str, Any],
    now: datetime,
) -> str:
    recent = _ends_now(end, now, settings)
    if adapter == "gnews":
        hours = math.ceil((now - start).total_seconds() / 3600)
        if recent and hours <= GNEWS_WHEN_MAX_HOURS:
            span = f"when:{max(1, hours)}h"
        else:  # 只能到日期，时区也不明：两头各多留一天，再由时间窗精确过滤
            first = (start - timedelta(days=1)).date().isoformat()
            last = (end + timedelta(days=1)).date().isoformat()
            span = f"after:{first} before:{last}"
        g = settings["gnews"]
        params = {"q": f"{query} {span}", "hl": g["hl"], "gl": g["gl"], "ceid": g["ceid"]}
        return f"{GNEWS_URL}?{urlencode(params)}"
    if adapter == "hn":
        filters = [f"created_at_i>{int(start.timestamp())}", f"created_at_i<{int(end.timestamp())}"]
        min_points = int(settings["hn"]["min_points"])
        if min_points > 0:  # 刚提交、没人投票的帖子大多是噪声
            filters.append(f"points>={min_points}")
        params = {
            "query": query,
            "tags": "story",
            "hitsPerPage": min(limit, HN_MAX_HITS),
            "numericFilters": ",".join(filters),
        }
        return f"{HN_URL}?{urlencode(params)}"
    if adapter == "gdelt":
        if recent:
            minutes = max(GDELT_MIN_MINUTES, math.ceil((now - start).total_seconds() / 60))
            span = {"timespan": f"{math.ceil(minutes / 60)}h" if minutes >= 60 else f"{minutes}min"}
        else:  # 文档：最近 3 个月之内
            span = {
                "startdatetime": start.astimezone(timezone.utc).strftime(GDELT_TIME_FORMAT),
                "enddatetime": end.astimezone(timezone.utc).strftime(GDELT_TIME_FORMAT),
            }
        params = {
            "query": f'"{query}"' if " " in query else query,
            "mode": "ArtList",
            "format": "json",
            **span,
            "maxrecords": min(limit, GDELT_MAX_RECORDS),
            "sort": "DateDesc",
        }
        return f"{GDELT_URL}?{urlencode(params)}"
    raise UsageError(f"unknown search adapter {adapter!r}")


def _oldest(rows: list[dict[str, Any]], tz: tzinfo) -> str:
    times = [t for t in (parse_time(r.get("published_at"), tz) for r in rows) if t is not None]
    return min(times).isoformat() if times else ""


def _fetch_links(path: Path, cand_dir: Path, settings: dict[str, Any], tz: tzinfo) -> int:
    if not path.is_file():
        raise UsageError(f"--links file not found: {path}")
    lines = path.read_text(encoding="utf-8").splitlines()
    urls = [s.strip() for s in lines if s.strip() and not s.lstrip().startswith("#")]
    http = settings["http"]
    rows: list[dict[str, Any]] = []
    for url in urls:
        try:
            resp = http_get(url, http, user_agent=http["article_user_agent"])
        except FetchError as exc:
            warn(f"link skipped ({exc}): {url}")
            continue
        if is_captcha_page(resp.url, resp.text):
            warn(f"link blocked by a captcha page, skipped: {url}")
            continue
        page = parse_article_page(resp.text, resp.url, tz)
        if not page["title"]:
            warn(f"link skipped (no title found): {url}")
            continue
        if not page["snippet"]:
            warn(f"link skipped (no description found on the page): {url}")
            continue
        if not page["published_at"]:
            warn(f"link has no publish time; prepare will drop it: {url}")
        rows.append(page)
    write_jsonl_atomic(cand_dir / f"{LINKS_SOURCE}.jsonl", rows)
    return len(rows)
