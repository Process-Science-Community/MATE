"""Which source this process runs: the version number alone does not tell two builds apart."""

from __future__ import annotations

import os
import re
import subprocess
from functools import lru_cache
from pathlib import Path

UNKNOWN = "unknown"
_COMMIT = re.compile(r"[0-9a-f]{7,64}(-dirty)?")
_PACKAGE = Path("apps/api/src/mate/api")


@lru_cache(maxsize=1)
def build_commit() -> str:
    """The commit of this build. The image carries it as ``MATE_COMMIT`` (a build argument);
    from a checkout git tells, with ``-dirty`` for changes that are in no commit."""
    if "MATE_COMMIT" in os.environ:
        # Compose falls back to the image tag, which need not be a commit.
        given = os.environ["MATE_COMMIT"].strip().lower()
        return given if _COMMIT.fullmatch(given) else UNKNOWN
    here = Path(__file__).resolve()
    # Only MATE's own checkout: an installed package can lie inside someone else's.
    root = next((p for p in here.parents if p / _PACKAGE in here.parents), None)
    if root is None or not (root / ".git").exists():
        return UNKNOWN
    try:
        told = subprocess.run(
            ["git", "describe", "--always", "--dirty", "--abbrev=40", "--exclude=*"],
            cwd=root,
            capture_output=True,
            text=True,
            timeout=5,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return UNKNOWN
    return told if _COMMIT.fullmatch(told) else UNKNOWN
