"""微信详情、分段与 Bark 短通知的排版和链接安全。"""

from __future__ import annotations

import json
from typing import Any

import pytest

from newsdigest.brief import (
    APNS_PAYLOAD_BYTES,
    BARK_ENVELOPE_BYTES,
    SERVERCHAN_BODY_BYTES,
    SERVERCHAN_TITLE_CHARS,
    render_briefs,
)

DATE = "2026-10-20"
FIRST = "https://news.example.com/articles/1"
SECOND = "https://news.example.com/articles/2"


def _entry(title: str = "新语音模型发布", url: str = FIRST) -> dict[str, Any]:
    return {
        "title_zh": title,
        "summary": "支持在说话时听取对方的反馈。",
        "source_name": "示例周刊",
        "url": url,
        "file": "not-public.json",
    }


@pytest.mark.parametrize("channel", ["serverchan", "bark"])
def test_digest_preserves_order_and_only_shows_public_fields(channel: str) -> None:
    first = _entry()
    second = _entry("全双工评测开源", SECOND)
    (brief,) = render_briefs(channel, [first, second], DATE)
    assert first["title_zh"] in brief.title and "共2条" in brief.title
    assert DATE in brief.body and "not-public" not in brief.body
    assert brief.body.index(first["title_zh"]) < brief.body.index(second["title_zh"])
    assert first["summary"] in brief.body and first["source_name"] in brief.body
    if channel == "serverchan":
        assert not brief.url
        assert f"[原文]({FIRST})" in brief.body and f"[原文]({SECOND})" in brief.body
    else:
        assert brief.url == FIRST
        assert FIRST in brief.body and SECOND in brief.body
        assert "**" not in brief.body and "[原文]" not in brief.body


def test_alert_has_short_single_line_title_and_full_text() -> None:
    title = "第一行\n第二行\r\n" + "语音模型" * 15
    (alert,) = render_briefs("serverchan", [_entry(title)], DATE, alert=True)
    assert "快讯" in alert.title and "共1条" not in alert.title
    assert alert.title.endswith("…") and len(alert.title) <= SERVERCHAN_TITLE_CHARS
    assert "第一行 第二行" in alert.title and len(alert.title.splitlines()) == 1
    assert "语音模型" * 15 in alert.body


def test_wechat_detail_uses_headings_lead_and_compact_list() -> None:
    story = _entry()
    story.update(
        synopsis="模型在输出回复时继续监听用户的语音。",
        key_points=["轮次切换", "中途纠正", "继续对话"],
        why_it_matters="可以在播报时纠正地点。",
    )
    (brief,) = render_briefs("serverchan", [story, _entry("第二条", SECOND)], DATE)
    assert "## 01　新语音模型发布" in brief.body
    assert f"> {story['summary']}" in brief.body
    assert "- 轮次切换\n- 中途纠正\n- 继续对话" in brief.body
    assert "**为什么重要**　可以在播报时纠正地点。" in brief.body
    assert "\n\n---\n\n## 02　第二条" in brief.body
    assert all(t not in brief.body for t in ("<h2", "<style", "<blockquote"))


def test_short_title_does_not_partially_quote_a_number() -> None:
    first = _entry("OpenAI 发布新一代推理模型，API 价格下调 60%")
    (brief,) = render_briefs("serverchan", [first, _entry("另一条")], DATE)
    assert "下调…｜共2条" in brief.title and "60%" in brief.body


def test_untrusted_text_cannot_add_markdown_images_links_or_html() -> None:
    row = _entry("![封面](https://images.example.com/x)")
    row["summary"] = r"\[点击](javascript:run) <img src=x> **加粗**"
    row["source_name"] = "来源\n# [原文](https://other.example.com)"
    body = render_briefs("serverchan", [row], DATE)[0].body
    assert body.count("https://") == 1 and FIRST in body
    assert "![" not in body and body.count("](") == 1
    assert "<img" not in body and "**加粗**" not in body
    assert r"\[点击\]" in body and r"\# " in body


@pytest.mark.parametrize(
    "url",
    [
        "file:///example",
        "javascript:example",
        "//example.com/post",
        "https://user:example@example.com",
        "https://example.com:invalid/",
        "https://[invalid",
        "http://localhost/",
        "http://127.0.0.1/",
        "http://[::1]/",
        "http://192.168.0.1/",
        "http://example.local/",
        "http://example.internal/",
        "https://example.com/secret/example",
        "https://example.com/token%2Fexample",
        "https://example.com/x\n![img](https://other.example.com)",
    ],
)
def test_unsafe_url_never_becomes_a_link(url: str) -> None:
    entries = [_entry(url=url), _entry("另一条", SECOND)]
    for channel in ("serverchan", "bark"):
        (brief,) = render_briefs(channel, entries, DATE)
        assert not brief.url and url not in brief.body and SECOND in brief.body
        assert "新语音模型发布" in brief.body


def test_link_keeps_article_id_but_not_secrets_tracking_or_markdown_delimiters() -> None:
    url = FIRST + ")![x](foo)?id=42&utm_source=test&access_token=private#private"
    expected = FIRST + "%29%21%5Bx%5D%28foo%29?id=42"
    row = _entry(url=url)
    assert render_briefs("bark", [row], DATE)[0].url == expected
    body = render_briefs("serverchan", [row], DATE)[0].body
    assert f"[原文]({expected})" in body
    assert "private" not in body and "utm_source" not in body


@pytest.mark.parametrize("channel", ["serverchan", "bark"])
def test_payload_limits_include_multibyte_text_and_escaped_json(channel: str) -> None:
    entries = [_entry('语音模型"<&>\\' * 5) for _ in range(300)]
    parts = render_briefs(channel, entries, DATE)
    for part in parts:
        assert "共300条" in part.title and len(part.title) <= SERVERCHAN_TITLE_CHARS
        assert FIRST in part.body
    if channel == "serverchan":
        assert len(parts) > 1
        for i, part in enumerate(parts, 1):
            assert f"{i}/{len(parts)}" in part.title
            assert len(part.body.encode()) <= SERVERCHAN_BODY_BYTES
            assert part.body.count("[原文](") == part.body.count(f"]({FIRST})")
        assert sum(p.body.count(FIRST) for p in parts) == len(entries)
        assert not any("另有" in p.body for p in parts)
    else:
        (brief,) = parts
        assert "另有" in brief.body
        payload = json.dumps([brief.title, brief.body, brief.url], ensure_ascii=False)
        escaped = payload.replace("&", r"\u0026").replace("<", r"\u003c").replace(">", r"\u003e")
        assert len(escaped.encode()) + BARK_ENVELOPE_BYTES <= APNS_PAYLOAD_BYTES


@pytest.mark.parametrize("channel", ["serverchan", "bark"])
def test_one_oversized_story_keeps_readable_text_and_never_cuts_url(channel: str) -> None:
    huge = "长" * SERVERCHAN_BODY_BYTES
    parts = render_briefs(channel, [_entry(huge)], DATE)
    body = "".join(p.body for p in parts)
    assert "长" in body and FIRST in body
    if channel == "serverchan":
        assert body.count("长") == len(huge)
        assert all(len(p.body.encode()) <= SERVERCHAN_BODY_BYTES for p in parts)
    (url,) = render_briefs(channel, [_entry(url=FIRST + huge)], DATE)
    assert not url.url and FIRST not in url.body and "新语音模型发布" in url.body


def test_wechat_escapes_detail_fields_and_filters_related_links() -> None:
    row = _entry()
    row.update(
        title="原题 <img src=x>",
        synopsis="![图片](https://internal.example.com)",
        key_points=["[隐藏链接](javascript:example)"],
        why_it_matters="**未转义文本**",
        flags={"needs_review": True},
        related=[
            {
                "title": "报道 [图](https://internal.example.com)",
                "url": "http://127.0.0.1/news",
                "source_name": "相关来源",
                "published_at": "2026-10-20T10:00:00+08:00",
            }
        ],
        note="私密笔记",
        profile="私有配置",
        llm={"model": "模型名称"},
    )
    (msg,) = render_briefs("serverchan", [row], DATE)
    assert "待核实" in msg.body
    assert r"\*\*未转义文本\*\*" in msg.body
    assert "相关来源" in msg.body and "2026-10-20 10:00" in msg.body
    assert msg.body.count("](") == 1 and FIRST in msg.body
    for value in (
        "127.0.0.1",
        "internal",
        "![",
        "<img",
        "**未转义文本**",
        "私密笔记",
        "私有配置",
        "模型名称",
    ):
        assert value not in msg.body


@pytest.mark.parametrize("alert", [False, True])
def test_wechat_omits_tag_and_entity_lines(alert: bool) -> None:
    row = _entry()
    row.update(
        category="示例分类",
        region="CN",
        run_kind="adhoc",
        tags=["示例标签"],
        entities={"people": ["某位作者"], "products": ["某产品"], "companies": ["某公司"]},
    )
    (msg,) = render_briefs("serverchan", [row], DATE, alert=alert)
    assert row["summary"] in msg.body
    for value in ("标签", "涉及", "示例分类", "中国", "专题", "某位作者", "某产品", "某公司"):
        assert value not in msg.body


def test_long_single_detail_does_not_lose_later_stories() -> None:
    first = _entry()
    repeated = '语音&*"'
    first["synopsis"] = repeated * SERVERCHAN_BODY_BYTES
    second = _entry("后续报道", SECOND)
    parts = render_briefs("serverchan", [first, second], DATE)
    assert len(parts) > 2
    assert all(len(p.body.encode()) <= SERVERCHAN_BODY_BYTES for p in parts)
    assert all(len(p.title) <= SERVERCHAN_TITLE_CHARS for p in parts)
    combined = "".join(p.body for p in parts)
    for word in ("&amp;", r"\*", '"'):
        assert combined.count(word) == SERVERCHAN_BODY_BYTES
    assert combined.index(FIRST) < combined.index("后续报道") < combined.index(SECOND)
