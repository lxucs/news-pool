from __future__ import annotations

from pathlib import Path

import pytest

from newsviewer.config import load_settings
from newsviewer.errors import UsageError


def test_defaults_load_and_the_pool_config_overrides_them(tmp_path: Path) -> None:
    (tmp_path / "viewer").mkdir()
    assert load_settings(tmp_path)["port"] == 8765
    (tmp_path / "viewer" / "config.json").write_text(
        '{"port": 9000, "_note": "comment"}', encoding="utf-8"
    )
    settings = load_settings(tmp_path)
    assert settings["port"] == 9000
    assert settings["idle_minutes"] == 120
    assert "_note" not in settings and "_comment" not in settings


@pytest.mark.parametrize(
    ("text", "message"),
    [('{"port": }', r"config\.json:1:\d+"), ('{"idle_minutes": "soon"}', "idle_minutes")],
    ids=["malformed-json", "non-numeric-value"],
)
def test_invalid_config_identifies_the_problem(tmp_path: Path, text: str, message: str) -> None:
    (tmp_path / "viewer").mkdir()
    (tmp_path / "viewer" / "config.json").write_text(text, encoding="utf-8")
    with pytest.raises(UsageError, match=message):
        load_settings(tmp_path)
