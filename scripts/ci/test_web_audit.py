"""What the web audit blocks and what it only reports."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import pytest
from web_audit import judge

NOW = datetime(2026, 12, 27, tzinfo=UTC)


def advisory(**over: Any) -> dict[str, Any]:
    return {
        "severity": "high",
        "module_name": "next",
        "title": "Remote code execution",
        "url": "https://example.org/a",
        "created": "2026-08-01T10:00:00.000Z",
        "patched_versions": ">=15.5.24",
        "findings": [{"version": "15.3.9", "paths": ["apps__web>next"]}],
        **over,
    }


@pytest.mark.parametrize(
    ("over", "failures", "warnings"),
    [
        ({}, 1, 0),
        ({"severity": "critical"}, 1, 0),
        ({"severity": "moderate"}, 0, 0),
        ({"patched_versions": "<0.0.0"}, 0, 1),
        ({"created": "2026-12-26T10:00:00.000Z"}, 0, 1),
        ({"created": "2026-12-19T10:00:00.000Z"}, 1, 0),
    ],
)
def test_blocks_only_severe_findings_with_a_released_fix(
    over: dict[str, Any], failures: int, warnings: int
) -> None:
    verdict = judge({"advisories": {"1": advisory(**over)}}, NOW)
    assert verdict is not None
    assert (len(verdict[0]), len(verdict[1])) == (failures, warnings)


def test_a_registry_error_is_not_a_clean_report() -> None:
    assert judge({"error": {"code": "ERR_PNPM_AUDIT_BAD_RESPONSE"}}, NOW) is None
