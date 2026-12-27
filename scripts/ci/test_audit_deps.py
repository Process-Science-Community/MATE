"""The dependency audit fails for what an update would fix, and never passes without looking."""

from __future__ import annotations

import sys
import urllib.error
from pathlib import Path
from typing import Any

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))

import audit_deps


def _advisory(id_: str, severity: str | None, fixed: str | None, *aliases: str) -> dict[str, Any]:
    events = [{"introduced": "0"}, *([{"fixed": fixed}] if fixed else [])]
    return {
        "id": id_,
        "aliases": list(aliases),
        "database_specific": {"severity": severity} if severity else {},
        "affected": [
            {
                "package": {"name": "Demo", "ecosystem": "PyPI"},
                "ranges": [{"type": "ECOSYSTEM", "events": events}],
            }
        ],
    }


def _osv(*advisories: dict[str, Any]) -> audit_deps.Fetch:
    """An osv.dev that knows these advisories, all of them for the first locked package."""

    def get(url: str, body: dict[str, Any] | None) -> dict[str, Any]:
        if body is None:
            return next(a for a in advisories if url.endswith(f"/{a['id']}"))
        found = [{"vulns": [{"id": a["id"]} for a in advisories]}]
        return {"results": found + [{} for _ in body["queries"][1:]]}

    return get


@pytest.fixture(autouse=True)
def _demo_lock(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "demo"\nversion = "1.9"\nsource = { registry = "https://x" }\n'
        '[[package]]\nname = "mate-api"\nversion = "0"\nsource = { editable = "apps/api" }\n'
    )
    monkeypatch.setattr(audit_deps, "REPO", tmp_path)


@pytest.mark.parametrize(
    ("advisories", "code"),
    [
        ([], 0),
        ([_advisory("GHSA-1", "HIGH", "1.10")], 1),
        ([_advisory("GHSA-1", "CRITICAL", "2.0")], 1),
        ([_advisory("GHSA-1", "HIGH", None)], 0),  # nothing to update to
        ([_advisory("GHSA-1", "MODERATE", "1.10")], 0),
        # PyPI's twin of an advisory knows the fix, GitHub's the rating.
        (
            [
                _advisory("PYSEC-1", None, "1.10", "CVE-1"),
                _advisory("GHSA-1", "HIGH", None, "CVE-1"),
            ],
            1,
        ),
    ],
)
def test_only_a_fixable_high_or_critical_finding_fails(
    advisories: list[dict[str, Any]], code: int
) -> None:
    assert audit_deps.main(["--always"], _osv(*advisories)) == code


def test_a_service_that_is_down_is_no_pass(capsys: pytest.CaptureFixture[str]) -> None:
    def down(_url: str, _body: Any) -> dict[str, Any]:
        raise urllib.error.URLError("refused")

    assert audit_deps.main(["--always"], down) != 0
    assert "did not run" in capsys.readouterr().out


@pytest.mark.parametrize("changed", [True, False])
def test_an_overnight_advisory_blocks_only_a_change_of_the_lock(
    monkeypatch: pytest.MonkeyPatch, changed: bool
) -> None:
    monkeypatch.setattr(audit_deps, "lock_changed", lambda _base: changed)
    known = _osv(_advisory("GHSA-1", "HIGH", "1.10"))
    assert audit_deps.main([], known) == int(changed)


def test_the_weekly_run_audits_an_unchanged_lock() -> None:
    workflow = (Path(__file__).parents[2] / ".github/workflows/ci.yml").read_text()
    assert "AUDIT: ${{ github.event_name == 'schedule' && '--always' || '' }}" in workflow
