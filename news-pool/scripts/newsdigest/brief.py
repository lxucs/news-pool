"""把阅读器中的公开新闻排成微信图文简报或 Bark 短通知。"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from .normalize import from_iso, public_article_url

# Server酱 Turbo 卡片标题上限和官方建议的 Markdown 正文容量。
SERVERCHAN_TITLE_CHARS = 32
SERVERCHAN_BODY_BYTES = 32 * 1024
# APNs 限制的是整个 JSON。除文案和跳转地址外，还要给 Bark 添加的 aps 等字段留空间。
APNS_PAYLOAD_BYTES = 4096
BARK_ENVELOPE_BYTES = 512

_INLINE_LINK = re.compile(r"(?:(?:https?|ftp)://|www\.)[^\s<>，。！？]+", re.I)
_MARKDOWN = re.compile(r"[\\`*_\[\]()~|#!]")
_FLAGS = {"is_breaking": "突发", "is_opinion": "观点", "needs_review": "待核实"}


@dataclass(frozen=True)
class Brief:
    title: str
    body: str
    url: str = ""


def _plain(text: str) -> str:
    # 折叠换行和控制字符。链接单独走 public_article_url，正文不能自行插入链接。
    single = "".join(c if c.isprintable() else " " for c in html.unescape(text))
    return _INLINE_LINK.sub("（链接略）", " ".join(single.split()))


def _markdown(text: str) -> str:
    return _MARKDOWN.sub(r"\\\g<0>", html.escape(text, quote=False))


def _short(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    prefix = text[: limit - 1]
    # 避免把「降价 60%」截成「降价 6…」，小数和带千分位的金额也要一起保留或略去。
    if text[limit - 1] in "0123456789%％.,万亿":
        prefix = re.sub(r"[-+¥$￥]?\d[\d,.]*$", "", prefix)
    return (prefix.rstrip() or "新闻简报") + "…"


def _time(iso: str) -> str:
    return from_iso(iso).strftime("%Y-%m-%d %H:%M") if iso else ""


def _pack(blocks: Iterable[str], capacity: int, separator: str = "\n\n") -> Iterator[str]:
    """先按报道分段，单篇超限时再按段落分。分隔符也占用正文容量。"""
    page: list[str] = []
    size = 0
    gap = len(separator.encode())
    for block in blocks:
        length = len(block.encode())
        if page and size + gap + length > capacity:
            yield separator.join(page)
            page, size = [], 0
        if page:
            size += gap
        page.append(block)
        size += length
    if page:
        yield separator.join(page)


def _text_parts(text: str, capacity: int) -> Iterator[str]:
    """极长的单段文字按字符切分，不能切开 Unicode、Markdown 转义或 HTML 实体。"""
    escaped = _markdown(text)
    if len(escaped.encode()) <= capacity:
        yield escaped
        return
    part: list[str] = []
    size = 0
    for char in text:
        token = _markdown(char)
        length = len(token.encode())
        if size + length > capacity:
            yield "".join(part)
            part, size = [], 0
        part.append(token)
        size += length
    if part:
        yield "".join(part)


def _story(number: int, entry: dict[str, Any], capacity: int) -> Iterator[str]:
    paragraphs: list[str] = []

    def add(text: str, prefix: str = "", suffix: str = "") -> None:
        if text:
            room = capacity - len((prefix + suffix).encode())
            for part in _text_parts(_plain(text), room):
                paragraphs.append(prefix + part + suffix)

    def link(raw: str, label: str) -> None:
        url = public_article_url(raw)
        if url:
            ref = f"[{label}]({html.escape(url)})"
            # 单个超长网址不能切开或截断，正文仍然照常分段。
            paragraphs.append(
                ref if len(ref.encode()) <= capacity else f"{label}链接过长，见新闻池。"
            )

    title = entry["title_zh"] or entry["title"]
    # 微信服务号的详情页由 Server酱渲染 Markdown，不能直接嵌入自定义 HTML。
    add(title, f"## {number:02d}　")
    meta = [
        entry["source_name"],
        _time(entry.get("published_at", "")),
    ]
    if "importance" in entry:
        meta.append(f"重要度 {entry['importance']:.2f}")
    meta.extend(label for key, label in _FLAGS.items() if entry.get("flags", {}).get(key))
    add(" · ".join(filter(None, meta)))
    add(entry["summary"], "> ")
    add(entry.get("synopsis", ""))
    # 列表内只用一个换行，避免手机上每个要点都被排成独立的大段落。
    points = (
        "- " + part
        for point in entry.get("key_points", [])
        for part in _text_parts(_plain(point), capacity - len("- "))
    )
    paragraphs.extend(_pack(points, capacity, separator="\n"))
    add(entry.get("why_it_matters", ""), "**为什么重要**　")
    if entry.get("title") and entry["title"] != title:
        add(entry["title"], "**原题**　")
    if entry.get("missing"):
        add("条目文件缺失，仅显示清单摘要。")
    link(entry["url"], "原文")
    for related in entry.get("related", []):
        add(related["title"], "**其他报道**　")
        add(" · ".join(filter(None, (related["source_name"], _time(related["published_at"])))))
        link(related["url"], "查看报道")
    yield from _pack(paragraphs, capacity)


def _wechat_topic(topic: str, entries: list[dict[str, Any]]) -> str:
    # 筛选要求和检索词可能含私人信息。未指定公开主题时只取本条消息的共同分类。
    name = _plain(topic)
    if not name:
        categories = {entry.get("category", "") for entry in entries}
        if len(categories) == 1:
            name = _plain(categories.pop())
    return name or "新闻简报"


def render_briefs(
    channel: str,
    entries: list[dict[str, Any]],
    end: datetime,
    *,
    topic: str = "",
    alert: bool = False,
    correction: bool = False,
) -> list[Brief]:
    """一份简报尽量只发一次，微信超长时返回全部分段，编号沿用整份简报的顺序。"""
    if channel not in {"serverchan", "bark"}:
        raise ValueError("expected serverchan or bark")
    if not entries:
        return []
    # 终点不在时间窗内。回补到次日零点时，日期归前一天，卡片上也不拼接 00:00。
    date = (end - timedelta.resolution).date()
    label = "快讯" if alert else "修正版" if correction else ""
    header = f"{date} · {label or '新闻简报'}"
    if channel == "bark":
        lead = _plain(entries[0]["title_zh"] or entries[0]["title"])
        prefix = f"{label}｜" if label else ""
        suffix = "" if alert else f"｜共{len(entries)}条"
        room = SERVERCHAN_TITLE_CHARS - len(prefix + suffix)
        return [_bark_brief(entries, prefix + _short(lead, room) + suffix, header)]

    name = _wechat_topic(topic, entries)
    stamp = f"{date.month}月{date.day}日"
    if date == end.date():
        stamp += f" {end:%H:%M}"
    header = f"**{header}**" + ("" if alert else f"　共 {len(entries)} 条") + "\n\n"
    capacity = SERVERCHAN_BODY_BYTES - len(header.encode())
    stories = (chunk for n, row in enumerate(entries, 1) for chunk in _story(n, row, capacity))
    pages = list(_pack(stories, capacity, separator="\n\n---\n\n"))

    def title(number: int) -> str:
        part = f" {number}/{len(pages)}" if len(pages) > 1 else ""
        suffix = (f" {label}" if label else "") + f"｜{stamp}{part}"
        return _short(name, SERVERCHAN_TITLE_CHARS - len(suffix)) + suffix

    return [Brief(title(i), header + page) for i, page in enumerate(pages, 1)]


def _fits_bark(brief: Brief) -> bool:
    payload = json.dumps([brief.title, brief.body, brief.url], ensure_ascii=False)
    # Bark 服务端的 Go JSON 编码器会把 < > & 写成六个字节的 Unicode 转义。
    size = len(payload.encode()) + sum(payload.count(c) for c in "<>&") * 5
    return size + BARK_ENVELOPE_BYTES <= APNS_PAYLOAD_BYTES


def _bark_brief(entries: list[dict[str, Any]], title: str, body: str) -> Brief:
    result = Brief(title, body)
    for number, entry in enumerate(entries, start=1):
        fields = [_plain(entry[key]) for key in ("title_zh", "summary", "source_name")]
        url = public_article_url(entry["url"])
        left = len(entries) - number
        tail = f"\n\n另有 {left} 条见新闻池。" if left else ""
        variants = [(url, fields)]
        if number == 1:
            short = [_short(v, SERVERCHAN_TITLE_CHARS) for v in fields]
            variants.extend([(url, short), ("", fields), ("", short)])
        for link, (headline, summary, source) in variants:
            candidate = f"{body}\n\n{number}. {headline}（{source}）\n{summary}"
            if link:
                candidate += f"\n{link}"
            message = Brief(title, candidate + tail, link if number == 1 else result.url)
            if _fits_bark(message):
                body, result = candidate, message
                break
        else:
            break
    return result
