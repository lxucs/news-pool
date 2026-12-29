from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from viewer_helpers import FakeTime

from newsviewer import __version__, lifecycle
from newsviewer.api import Request
from newsviewer.config import load_settings
from newsviewer.errors import StartFailed
from newsviewer.lifecycle import (
    ServerInfo,
    down,
    read_server_info,
    remove_server_info,
    running,
    up,
    watch_idle,
    write_server_info,
)
from newsviewer.server import Activity


def info(
    pool: Path, instance: str = "one", port: int = 8765, version: str = __version__
) -> ServerInfo:
    return ServerInfo(
        pid=111,
        port=port,
        url=f"http://127.0.0.1:{port}/",
        pool=str(pool),
        instance=instance,
        version=version,
        started_at="2026-10-22T10:00:00+08:00",
    )


@dataclass
class FakeServer:
    pool: Path
    instance: str | None = None
    posted: list[int] = field(default_factory=list)

    def probe(self, port: int) -> dict[str, Any] | None:
        if self.instance is None:
            return None
        return {"app": "news-viewer", "instance": self.instance, "pool": str(self.pool)}

    def post(self, port: int) -> None:
        self.posted.append(port)
        self.instance = None


class FakeChild:
    def __init__(self, code: int | None = None) -> None:
        self.pid = 222
        self.code = code

    def poll(self) -> int | None:
        return self.code


def test_server_info_round_trip_and_owner_only_removal(tmp_path: Path) -> None:
    write_server_info(tmp_path, info(tmp_path))
    assert read_server_info(tmp_path) == info(tmp_path)
    remove_server_info(tmp_path, "someone-else")
    assert read_server_info(tmp_path) is not None
    remove_server_info(tmp_path, "one")
    assert read_server_info(tmp_path) is None


def test_an_unreadable_server_file_counts_as_none(tmp_path: Path) -> None:
    (tmp_path / "viewer").mkdir()
    (tmp_path / "viewer" / "server.json").write_text("{half", encoding="utf-8")
    assert read_server_info(tmp_path) is None


def test_up_reuses_a_live_server(tmp_path: Path) -> None:
    write_server_info(tmp_path, info(tmp_path))

    def spawn(pool: Path, port: int) -> FakeChild:
        raise AssertionError("a live server must be reused")

    server = FakeServer(tmp_path, "one")
    result = up(tmp_path, 8765, 10, spawn=spawn, probe=server.probe)
    assert result == (info(tmp_path), True)
    assert running(tmp_path, probe=server.probe) == info(tmp_path)


@pytest.mark.parametrize(
    ("version", "live", "new_port", "shutdowns"),
    [
        pytest.param(__version__, "other", 8766, [], id="stale-record"),
        pytest.param("1.0.0", "old", 8765, [8765], id="old-version"),
    ],
)
def test_up_replaces_a_server_only_stopping_its_own_instance(
    tmp_path: Path, version: str, live: str, new_port: int, shutdowns: list[int]
) -> None:
    write_server_info(tmp_path, info(tmp_path, "old", version=version))
    server = FakeServer(tmp_path, live)
    fresh = info(tmp_path, "fresh", port=new_port)

    def spawn(pool: Path, port: int) -> FakeChild:
        assert port == 8765
        write_server_info(pool, fresh)
        server.instance = "fresh"
        return FakeChild()

    t = FakeTime()
    result = up(
        tmp_path,
        8765,
        10,
        spawn=spawn,
        probe=server.probe,
        post=server.post,
        sleep=t.sleep,
        clock=t.clock,
    )
    assert result == (fresh, False)
    assert server.posted == shutdowns


@pytest.mark.parametrize(
    ("exit_code", "reason"),
    [(1, r"server\.log"), (None, "did not answer within 10s")],
    ids=["child-exited", "timeout"],
)
def test_up_reports_start_failure(tmp_path: Path, exit_code: int | None, reason: str) -> None:
    t = FakeTime()
    with pytest.raises(StartFailed, match=reason):
        up(
            tmp_path,
            8765,
            10,
            spawn=lambda pool, port: FakeChild(code=exit_code),
            probe=FakeServer(tmp_path).probe,
            sleep=t.sleep,
            clock=t.clock,
        )
    if exit_code is None:
        assert t.now >= 10


def test_down(tmp_path: Path) -> None:
    server = FakeServer(tmp_path)
    assert down(tmp_path, probe=server.probe) is False
    write_server_info(tmp_path, info(tmp_path))
    assert down(tmp_path, probe=server.probe) is False
    assert read_server_info(tmp_path) is None  # 过期的记录被清理掉

    write_server_info(tmp_path, info(tmp_path))
    server.instance = "one"
    t = FakeTime()
    assert (
        down(tmp_path, probe=server.probe, post=server.post, sleep=t.sleep, clock=t.clock) is True
    )
    assert server.posted == [8765]


def test_watch_idle_stops_an_idle_server() -> None:
    t = FakeTime()
    activity = Activity(clock=t.clock)
    stops: list[bool] = []

    def wait(seconds: float) -> bool:
        t.now += seconds
        return False

    watch_idle(activity, 600, lambda: stops.append(True), wait)
    assert stops == [True] and t.now == 600


def test_watch_idle_keeps_a_busy_server_and_returns_when_it_ends() -> None:
    t = FakeTime()
    activity = Activity(clock=t.clock)
    stops: list[bool] = []
    ticks: list[float] = []

    def wait(seconds: float) -> bool:
        ticks.append(seconds)
        t.now += seconds
        activity.touch()
        return len(ticks) >= 5  # 服务自己结束了

    watch_idle(activity, 600, lambda: stops.append(True), wait)
    assert stops == [] and ticks == [30.0] * 5  # 每次等 min(30 s, idle / 4)


def test_serve_records_the_server_while_it_runs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pool = tmp_path / "pool"
    pool.mkdir()
    seen: dict[str, Any] = {}

    class FakeHTTPD:
        port = 8765

        def __init__(self) -> None:
            self.activity = Activity()
            self.app: Any = None

        def serve_forever(self) -> None:
            seen["info"] = read_server_info(pool)
            health = self.app.handle(Request("GET", "/api/health", {}, {"host": "127.0.0.1:8765"}))
            seen["health"] = json.loads(health.body)

        def shutdown(self) -> None:
            pass

        def server_close(self) -> None:
            seen["closed"] = True

    monkeypatch.setattr(lifecycle, "make_server", lambda port: FakeHTTPD())
    lifecycle.serve(pool, load_settings(pool), 8765)
    assert seen["info"].port == 8765
    assert seen["health"]["instance"] == seen["info"].instance
    assert seen["closed"] and read_server_info(pool) is None
