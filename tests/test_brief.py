"""微信详情、分段与 Bark 短通知的排版和链接安全。"""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

import pytest

from newsdigest.brief import (
    APNS_PAYLOAD_BYTES,
    BARK_ENVELOPE_BYTES,
    SERVERCHAN_BODY_BYTES,
    SERVERCHAN_TITLE_CHARS,
    render_briefs,
)

END = datetime.fromisoformat("2026-10-20T12:13:35+08:00")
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


def test_wechat_digest_layout_and_order() -> None:
    first = _entry()
    first.update(
        key_points=["轮次切换", "中途纠正", "继续对话"],
        why_it_matters="可以在播报时纠正地点。",
    )
    (msg,) = render_briefs("serverchan", [first, _entry("第二条", SECOND)], END)
    assert not msg.url and "示例周刊" in msg.body
    assert "2026-10-20" in msg.body and "共 2 条" in msg.body
    assert "## 01　新语音模型发布" in msg.body and f"> {first['summary']}" in msg.body
    assert "- 轮次切换\n- 中途纠正\n- 继续对话" in msg.body
    assert "**为什么重要**　可以在播报时纠正地点。" in msg.body
    assert f"[原文]({FIRST})\n\n---\n\n## 02　第二条" in msg.body
    assert f"[原文]({SECOND})" in msg.body


def test_bark_shortens_the_headline_without_cutting_a_number() -> None:
    first = _entry("OpenAI 发布新一代推理模型，API 价格下调 60%")
    (msg,) = render_briefs("bark", [first, _entry("第二条", SECOND)], END, topic="Voice AI")
    assert msg.title.endswith("下调…｜共2条") and msg.url == FIRST
    assert msg.body.index(first["title_zh"]) < msg.body.index("第二条")
    assert first["summary"] in msg.body and first["source_name"] in msg.body
    assert FIRST in msg.body and SECOND in msg.body and "not-public" not in msg.body
    assert "**" not in msg.body and "[原文]" not in msg.body


@pytest.mark.parametrize(("alert", "label"), [(False, ""), (True, " 快讯")])
def test_wechat_keeps_headlines_in_the_body_and_omits_private_fields(
    alert: bool, label: str
) -> None:
    row = _entry("第一行\n第二行\r\n" + "语音模型" * 15)
    row.update(
        category="示例分类",
        region="CN",
        run_kind="adhoc",
        tags=["示例标签"],
        entities={"people": ["某位作者"], "products": ["某产品"], "companies": ["某公司"]},
        note="私密笔记",
        profile="私有配置",
        llm={"model": "模型名称"},
    )
    (msg,) = render_briefs("serverchan", [row], END, topic=" Voice\n AI ", alert=alert)
    assert msg.title == f"Voice AI{label}｜10月20日 12:13"
    assert "第一行 第二行 " + "语音模型" * 15 in msg.body
    for text in ("标签", "涉及", "示例分类", "中国", "专题", "某位作者", "某产品", "某公司"):
        assert text not in msg.body
    for text in ("not-public", "私密笔记", "私有配置", "模型名称"):
        assert text not in msg.body


def test_wechat_escapes_story_text_and_filters_related_links() -> None:
    row = _entry("![封面](https://images.example.com/x)")
    row.update(
        title="原题 <img src=x>",
        summary=r"\[点击](javascript:run) <img src=x> **加粗**",
        source_name="来源\n# [原文](https://other.example.com)",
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
    )
    body = render_briefs("serverchan", [row], END)[0].body
    assert "待核实" in body and r"\*\*未转义文本\*\*" in body
    assert "相关来源" in body and "2026-10-20 10:00" in body
    assert r"\[点击\]" in body and r"\# " in body
    assert body.count("https://") == body.count("](") == 1 and FIRST in body
    for text in ("127.0.0.1", "internal", "![", "<img", "**加粗**", "**未转义文本**"):
        assert text not in body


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
        (brief,) = render_briefs(channel, entries, END)
        assert not brief.url and url not in brief.body and SECOND in brief.body
        assert "新语音模型发布" in brief.body


def test_link_keeps_article_id_but_not_secrets_tracking_or_markdown_delimiters() -> None:
    url = FIRST + ")![x](foo)?id=42&utm_source=test&access_token=private#private"
    expected = FIRST + "%29%21%5Bx%5D%28foo%29?id=42"
    row = _entry(url=url)
    assert render_briefs("bark", [row], END)[0].url == expected
    body = render_briefs("serverchan", [row], END)[0].body
    assert f"[原文]({expected})" in body
    assert "private" not in body and "utm_source" not in body


def test_wechat_splits_oversized_detail_without_losing_text_or_later_stories() -> None:
    first = _entry()
    first["synopsis"] = '语音&*"' * SERVERCHAN_BODY_BYTES
    entries = [first, _entry("后续报道", SECOND)]
    parts = render_briefs("serverchan", entries, END, topic="全双工语音" * 10, correction=True)
    assert len(parts) > 2
    for i, part in enumerate(parts, 1):
        assert len(part.title) <= SERVERCHAN_TITLE_CHARS
        assert part.title.startswith("全双工语音")
        assert part.title.endswith(f"… 修正版｜10月20日 12:13 {i}/{len(parts)}")
        assert "共 2 条" in part.body and len(part.body.encode()) <= SERVERCHAN_BODY_BYTES
    combined = "".join(p.body for p in parts)
    for word in ("&amp;", r"\*", '"'):
        assert combined.count(word) == SERVERCHAN_BODY_BYTES
    assert combined.index(f"[原文]({FIRST})") < combined.index("后续报道") < combined.index(SECOND)


def test_bark_payload_limit_includes_multibyte_text_and_json_escaping() -> None:
    entries = [_entry('语音模型"<&>\\' * 5) for _ in range(300)]
    (msg,) = render_briefs("bark", entries, END, correction=True)
    assert msg.title.startswith("修正版｜") and msg.title.endswith("｜共300条")
    assert FIRST in msg.body and "另有" in msg.body
    payload = json.dumps([msg.title, msg.body, msg.url], ensure_ascii=False)
    escaped = payload.replace("&", r"\u0026").replace("<", r"\u003c").replace(">", r"\u003e")
    assert len(escaped.encode()) + BARK_ENVELOPE_BYTES <= APNS_PAYLOAD_BYTES


@pytest.mark.parametrize("channel", ["serverchan", "bark"])
def test_one_oversized_story_keeps_readable_text_and_never_cuts_url(channel: str) -> None:
    huge = "长" * SERVERCHAN_BODY_BYTES
    parts = render_briefs(channel, [_entry(huge)], END)
    body = "".join(p.body for p in parts)
    assert "长" in body and FIRST in body
    if channel == "serverchan":
        assert body.count("长") == len(huge)
        assert all(len(p.body.encode()) <= SERVERCHAN_BODY_BYTES for p in parts)
    (url,) = render_briefs(channel, [_entry(url=FIRST + huge)], END)
    assert not url.url and FIRST not in url.body and "新语音模型发布" in url.body
