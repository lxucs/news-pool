from __future__ import annotations

from pathlib import Path
from unittest.mock import Mock

import pytest

from newsviewer import cli, lifecycle
from newsviewer.lifecycle import ServerInfo


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = cli.main(list(argv))
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_a_missing_pool_exits_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, _, err = run(capsys, "up", "--pool", str(tmp_path / "none"))
    assert code == 1 and "nd.py start" in err


def test_bad_arguments_exit_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert run(capsys)[0] == 1
    assert run(capsys, "up", "--port", "abc")[0] == 1
    assert run(capsys, "up", "--pool", str(tmp_path), "--port", "70000")[0] == 1
    code, _, err = run(capsys, "up", "--pool", str(tmp_path), "--run", "20990101-000000")
    assert code == 1 and "no run" in err


def test_up_prints_the_url_with_the_run(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    run_dir = tmp_path / "runs" / "20261022-080000"
    run_dir.mkdir(parents=True)
    (run_dir / "run.json").write_text("{}", encoding="utf-8")
    info = ServerInfo(1, 8765, "http://127.0.0.1:8765/", str(tmp_path), "i", "1.0.0", "t")
    fake_up = Mock(return_value=(info, False))
    monkeypatch.setattr(lifecycle, "up", fake_up)
    code, out, _ = run(capsys, "up", "--pool", str(tmp_path), "--run", str(run_dir))
    assert code == 0
    assert "url: http://127.0.0.1:8765/#/run/20261022-080000" in out
    assert out.strip().splitlines()[-1].startswith("[nv] next:")
    fake_up.assert_called_once_with(tmp_path.resolve(), 8765, 10.0)


def test_status_and_down_when_nothing_runs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    for command in ("status", "down"):
        code, out, _ = run(capsys, command, "--pool", str(tmp_path))
        assert code == 0 and "not running" in out, command


def test_unexpected_errors_exit_5_with_a_crash_log(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(lifecycle, "up", Mock(side_effect=RuntimeError("boom")))
    code, _, err = run(capsys, "up", "--pool", str(tmp_path))
    assert code == 5 and "boom" in err
    log = tmp_path / "viewer" / "nv-error.log"
    assert "RuntimeError" in log.read_text(encoding="utf-8")
