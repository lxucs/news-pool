from __future__ import annotations

import pytest

from newsdigest.config import Feed
from newsdigest.errors import UsageError
from newsdigest.selection import build_registry, select_sources

FEEDS = [
    Feed("qbitai", "量子位", "https://www.qbitai.com/feed"),
    Feed("aiera", "新智元", "https://www.aiera.com.cn/feed"),
    Feed("huxiu", "虎嗅", "https://www.huxiu.com/rss/0.xml", enabled=False),
]
REGISTRY = build_registry(FEEDS)


def test_rss_expands_enabled_feeds_and_skip_removes_individual_sources() -> None:
    selected = select_sources(["rss", "hn"], None, ["aiera"], REGISTRY)
    assert [s.id for s in selected] == ["qbitai", "hn"]


def test_only_none_clears_profile_sources() -> None:
    assert select_sources(["rss"], ["none"], None, REGISTRY) == []


def test_disabled_feed_is_only_an_error_when_explicitly_requested() -> None:
    with pytest.raises(UsageError, match="disabled"):
        select_sources(["rss"], ["huxiu"], None, REGISTRY)
    selected = select_sources(["huxiu", "hn"], None, None, REGISTRY)
    assert [s.id for s in selected] == ["hn"]
