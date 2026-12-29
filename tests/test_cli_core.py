from __future__ import annotations

import io
import socket
import sys
from pathlib import Path

import pytest

from newsdigest import cli, console, paths, status


def test_network_is_blocked() -> None:
    with pytest.raises(BaseException, match="network"):
        socket.create_connection(("example.com", 80))


def test_missing_command_is_usage_error() -> None:
    assert cli.main([]) == 1


def test_internal_error_logs_traceback_and_exits_5(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken_run(run_arg: str) -> None:
        raise KeyError("kaboom")

    monkeypatch.setattr(status, "open_run", broken_run)
    assert cli.main(["status", "--run", str(tmp_path)]) == 5
    err = capsys.readouterr().err
    assert "internal error in status: KeyError" in err and "do not edit" in err
    log = (tmp_path / "nd-error.log").read_text(encoding="utf-8")
    assert "Traceback" in log and "kaboom" in log


def test_output_streams_are_reconfigured_to_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    raw_out, raw_err = io.BytesIO(), io.BytesIO()
    out = io.TextIOWrapper(raw_out, encoding="cp1252", errors="strict")
    err = io.TextIOWrapper(raw_err, encoding="ascii", errors="strict")
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)
    console.use_utf8()
    print("新闻 ✓")
    print("错误", file=sys.stderr)
    out.flush()
    err.flush()
    assert raw_out.getvalue().decode("utf-8") == "新闻 ✓\n"
    assert raw_err.getvalue().decode("utf-8") == "错误\n"


def test_use_utf8_leaves_streams_without_reconfigure_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys, "stdout", io.StringIO())
    monkeypatch.setattr(sys, "stderr", io.StringIO())
    console.use_utf8()  # 不能抛异常


def test_skill_md_quotes_the_message_check_prints() -> None:
    skill = (paths.SKILL_DIR / "SKILL.md").read_text(encoding="utf-8")
    assert "triage.json changed after `leads` ran" in skill
    assert "kept events still have no text" in skill  # leads 的输出
    assert "next: open the viewer" in skill  # finalize 和空运行的 prepare 的最后一行
    assert "[nv] url:" in skill and "no news pool" in skill  # nv.py up 的输出
    assert "note: a daily run now would skip" in skill  # status 的缺口提示
    assert "long window: limits raised up to" in skill and "window gap:" in skill  # start
    assert "To fetch it, start another daily run: start --since" in skill
    assert "more entries in the window were left out" in skill  # prepare 的提示
    assert "its oldest entry" in skill and "is newer than the window start" in skill
