"""发布用的清单和布局：`.claude-plugin/marketplace.json` 要列出仓库里的每一个 skill（Claude Code
插件和 `npx skills` 都读它）；SKILL.md 的 frontmatter 带上 SkillHub 要的字段；收新闻和读新闻
两部分只通过新闻池的格式衔接，代码互不 import。"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
from pathlib import Path

import pytest

import newsdigest
import newsviewer
from newsdigest.paths import SKILL_DIR
from newsdigest.paths import resolve_pool as digest_pool
from newsviewer.paths import resolve_pool as viewer_pool

REPO = SKILL_DIR.parent
SCRIPTS = SKILL_DIR / "scripts"
MARKETPLACE = REPO / ".claude-plugin" / "marketplace.json"
FRONT_MATTER_FIELDS = ["name", "slug", "displayName", "version", "description"]


def _front_matter(skill_md: Path) -> dict[str, str]:
    front = skill_md.read_text(encoding="utf-8").split("---")[1]
    fields = (line.partition(": ") for line in front.strip().splitlines())
    return {key: value for key, _, value in fields}


def _imported_packages(path: Path) -> set[str]:
    """文件里绝对 import 的顶层包名；相对 import（`from . import x`）留在本包里，不算。"""
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            names.update(alias.name.split(".")[0] for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            names.add(node.module.split(".")[0])
    return names


def test_marketplace_and_skill_names_match_directories() -> None:
    manifest = json.loads(MARKETPLACE.read_text(encoding="utf-8"))
    (plugin,) = manifest["plugins"]
    skills = sorted(REPO.glob("*/SKILL.md"))
    assert sorted(plugin["skills"]) == [f"./{p.parent.name}" for p in skills]
    for skill_md in skills:
        assert _front_matter(skill_md)["name"] == skill_md.parent.name, skill_md


def test_front_matter_has_the_skillhub_fields_and_the_package_versions() -> None:
    front = _front_matter(SKILL_DIR / "SKILL.md")
    assert list(front) == FRONT_MATTER_FIELDS
    assert all(front.values())
    assert front["slug"] == front["name"]
    assert front["version"] == newsdigest.__version__ == newsviewer.__version__


@pytest.mark.parametrize(
    ("script", "version"), [("nd.py", newsdigest.__version__), ("nv.py", newsviewer.__version__)]
)
def test_entry_point_runs_under_isolated_python(script: str, version: str) -> None:
    done = subprocess.run(
        [sys.executable, "-I", str(SCRIPTS / script), "--version"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert done.stdout.strip() == version


def test_collecting_and_reading_resolve_the_same_pool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    flag, env = tmp_path / "cli", tmp_path / "env"
    monkeypatch.setenv("NEWS_POOL_DIR", str(env))
    assert digest_pool(str(flag)) == viewer_pool(str(flag)) == flag.resolve()
    assert digest_pool(None) == viewer_pool(None) == env.resolve()
    monkeypatch.delenv("NEWS_POOL_DIR")
    assert digest_pool(None) == viewer_pool(None) == (Path.home() / ".news-pool").resolve()


def test_collecting_and_reading_never_import_each_other() -> None:
    for script, package, other in (
        ("nd.py", "newsdigest", "newsviewer"),
        ("nv.py", "newsviewer", "newsdigest"),
    ):
        entry = _imported_packages(SCRIPTS / script)
        assert package in entry and other not in entry, script
        modules = list((SCRIPTS / package).rglob("*.py"))
        assert modules, package
        for path in modules:
            assert other not in _imported_packages(path), path.relative_to(REPO)
