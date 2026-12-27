"""The module rules a pull request is judged by: version bump, changelog, scan."""

from __future__ import annotations

import subprocess
from pathlib import Path

import pytest
from module_checks import (
    check_counts,
    check_scan,
    check_vendored,
    check_versions,
    with_module_counts,
)

from mate.sdk.scan import scan_module, versioned_files

MANIFEST = """\
id: demo
name: Demo
version: {version}
category: other
outputs:
  - {{id: totals, shape: kpi, route: /totals}}
{extra}"""
MODULE = 'from mate.sdk import Module, route\n\nclass M(Module):\n    @route.get("/totals")\n'
MODULE += "    async def totals(self, ctx):\n        return {}\n"


def write(repo: Path, version: str, *, extra: str = "", module: str = MODULE) -> None:
    folder = repo / "modules" / "demo"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "manifest.yaml").write_text(MANIFEST.format(version=version, extra=extra))
    (folder / "module.py").write_text(module)


def changelog(repo: Path, version: str) -> None:
    text = f"# Changelog\n\n## {version}\n\n- Something.\n"
    (repo / "modules" / "demo" / "CHANGELOG.md").write_text(text)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A repository whose base commit holds module `demo` 1.2.3."""

    def git(*args: str) -> None:
        subprocess.run(["git", *args], cwd=tmp_path, check=True, capture_output=True)

    git("init", "-b", "base")
    git("config", "user.email", "ci@example.org")
    git("config", "user.name", "ci")
    git("config", "commit.gpgsign", "false")
    write(tmp_path, "1.2.3")
    git("add", ".")
    git("commit", "-m", "base")
    git("checkout", "-b", "work")
    return tmp_path


SETTING = "config_schema: {properties: {limit: {type: integer}}}\n"


@pytest.mark.parametrize(
    ("extra", "module", "too_low", "enough"),
    [
        pytest.param("", MODULE + "        # faster\n", "1.2.3", "1.2.4", id="code-is-patch"),
        pytest.param(SETTING, MODULE, "1.2.4", "1.3.0", id="new-setting-is-minor"),
        pytest.param(
            "", MODULE.replace("/totals", "/sums"), "1.9.0", "2.0.0", id="lost-route-is-major"
        ),
        pytest.param(
            "requirements: {event_log: {required_columns: [cost]}}\n",
            MODULE,
            "1.9.0",
            "2.0.0",
            id="stricter-log-is-major",
        ),
        pytest.param(
            "requirements: {event_log: {min_cases: 1000}}\n",
            MODULE,
            "1.9.0",
            "2.0.0",
            id="higher-minimum-is-major",
        ),
        pytest.param(
            "outputs: [{id: totals, shape: kpi, route: /totals, log_models: [object_centric]}]\n",
            MODULE,
            "1.9.0",
            "2.0.0",
            id="output-for-other-logs-is-major",
        ),
        pytest.param("id: renamed\n", MODULE, "1.9.0", "2.0.0", id="new-id-is-major"),
    ],
)
def test_the_change_decides_the_lowest_version(
    repo: Path, extra: str, module: str, too_low: str, enough: str
) -> None:
    write(repo, too_low, extra=extra, module=module)
    changelog(repo, too_low)
    assert f"must be at least {enough}" in "\n".join(check_versions(repo, "base"))
    write(repo, enough, extra=extra, module=module)
    changelog(repo, enough)
    assert check_versions(repo, "base") == []


def test_a_base_manifest_the_sdk_no_longer_accepts_asks_for_a_major_bump(repo: Path) -> None:
    write(repo, "1.2.3", extra="datasets: []\n")
    subprocess.run(["git", "commit", "-am", "old field"], cwd=repo, check=True, capture_output=True)
    write(repo, "1.9.0")
    changelog(repo, "1.9.0")
    assert "must be at least 2.0.0" in "\n".join(check_versions(repo, "HEAD"))
    write(repo, "2.0.0")
    changelog(repo, "2.0.0")
    assert check_versions(repo, "HEAD") == []


def test_a_new_version_needs_its_changelog_entry(repo: Path) -> None:
    write(repo, "1.2.4", module=MODULE + "        # faster\n")
    changelog(repo, "1.2.3")
    assert check_versions(repo, "base") == ["demo: CHANGELOG.md has no `## 1.2.4` entry"]


def test_docs_and_tests_need_no_version(repo: Path) -> None:
    folder = repo / "modules" / "demo"
    (folder / "HOW_TO_USE.md").write_text("reworded")
    (folder / "tests").mkdir()
    (folder / "tests" / "test_demo.py").write_text("def test(): ...\n")
    assert check_versions(repo, "base") == []


@pytest.mark.parametrize(
    ("name", "content", "rule"),
    [
        ("a.py", "import base64\nexec(base64.b64decode('eA=='))\n", "hidden-code"),
        (
            "a.py",
            "import base64\nexec(base64.b64decode('eA=='))\ndef f():\n    from x import y as exec\n",
            "hidden-code",
        ),
        ("a.py", "from mate.api.settings import get_settings\n", "platform-internals"),
        ("a.py", "__import__('mate.api.db')\n", "platform-internals"),
        (
            "a.py",
            "from importlib import import_module\nimport_module('mate.api.settings')\n",
            "platform-internals",
        ),
        ("a.py", "def broken(:\n", "syntax"),
        ("a.txt", "-----BEGIN RSA PRIVATE KEY-----\n", "secret"),
        ("lib.so", "x", "binary"),
        ("tool", "\x7fELF", "binary"),
    ],
)
def test_scan_blocks(tmp_path: Path, name: str, content: str, rule: str) -> None:
    write(tmp_path, "1.0.0")
    folder = tmp_path / "modules" / "demo"
    (folder / name).write_text(content)
    assert [f.rule for f in scan_module(folder) if f.severity == "block"] == [rule]


def test_scan_reports_but_allows_what_needs_a_look(tmp_path: Path) -> None:
    write(tmp_path, "1.0.0", module="import os, subprocess\nos.environ\n" + MODULE)
    (tmp_path / "modules" / "demo" / "link").symlink_to("/etc/passwd")
    found = {f.rule: f.severity for f in scan_module(tmp_path / "modules" / "demo")}
    assert found == {"symlink": "block", "import": "review", "environment": "review"}


@pytest.mark.parametrize(
    ("code", "rule"),
    [
        ("import asyncio\nasyncio.create_subprocess_exec('ls')\n", "process"),
        ("from asyncio import create_subprocess_shell as sh\nsh('ls')\n", "process"),
        ("from os import system\nsystem('ls')\n", "process"),
        ("import os\nos.getenv('KEY')\n", "environment"),
        ("from os import environ\nenviron['KEY']\n", "environment"),
        ("import importlib\nimportlib.import_module('socket')\n", "import"),
        ("from builtins import compile\ncompile('1', '', 'eval')\n", "eval"),
    ],
)
def test_scan_reports_every_spelling(tmp_path: Path, code: str, rule: str) -> None:
    write(tmp_path, "1.0.0", module=code)
    found = scan_module(tmp_path / "modules" / "demo")
    assert [(f.rule, f.severity) for f in found] == [(rule, "review")]


def test_scan_reads_committed_files_in_build_folders(repo: Path) -> None:
    folder = repo / "modules" / "demo"
    (folder / "gone.py").write_text("")
    for rel in (".deps/a.py", "lib/.dist/native.so"):
        (folder / rel).parent.mkdir(parents=True)
        (folder / rel).write_text("import mate.api\n")
    subprocess.run(["git", "add", "."], cwd=repo, check=True)
    (folder / "gone.py").unlink()
    problems, _ = check_scan(repo)
    assert len(problems) == 2
    assert ".deps/a.py" in problems[0]
    assert "lib/.dist/native.so" in problems[1]


def test_scan_reads_a_git_ignored_module(repo: Path) -> None:
    (repo / ".gitignore").write_text("ignored/\n")
    folder = repo / "ignored" / "demo"
    folder.mkdir(parents=True)
    (folder / "manifest.yaml").write_text(MANIFEST.format(version="1.0.0", extra=""))
    (folder / "module.py").write_text("import mate.api\n")
    found = scan_module(folder, versioned_files(folder))
    assert [f.rule for f in found] == ["platform-internals"]


def test_a_copy_that_drifted_from_its_source_is_a_problem(tmp_path: Path) -> None:
    modules = tmp_path / "modules"
    for name in ("a", "b"):
        (modules / name).mkdir(parents=True)
        (modules / name / "core.py").write_text("X = 1\n")
    group = [("a/core.py", "b/core.py")]
    assert check_vendored(tmp_path, group) == []
    (modules / "b" / "core.py").write_text("X = 2\n")
    assert "modules/b/core.py differs" in check_vendored(tmp_path, group)[0]
    (modules / "b" / "core.py").unlink()
    assert "modules/b/core.py is missing" in check_vendored(tmp_path, group)[0]


def test_the_landing_page_count_follows_the_manifests(tmp_path: Path) -> None:
    folder = tmp_path / "modules" / "demo"
    folder.mkdir(parents=True)
    (folder / "manifest.yaml").write_text(MANIFEST.format(version="1.0.0", extra=""))
    page = tmp_path / "landing" / "index.html"
    page.parent.mkdir()
    page.write_text('<b data-count="modules">17</b><data data-count="sourced">9</data>')
    assert "make catalog" in check_counts(tmp_path)[0]
    page.write_text(with_module_counts(page.read_text(), tmp_path))
    assert page.read_text() == '<b data-count="modules">1</b><data data-count="sourced">0</data>'
    assert check_counts(tmp_path) == []
    page.write_text("<b>17</b>")
    assert "expected data-count" in check_counts(tmp_path)[0]
