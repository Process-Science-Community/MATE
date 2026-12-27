#!/usr/bin/env python3
"""Prove that the SDK works from its wheel alone, without this repository.

    python3 scripts/ci/sdk_wheel_proof.py

Builds the `mate-sdk` wheel, installs `mate-sdk[test]` into a clean venv outside the
repository and runs `mate-module new`, `validate`, `test` and `run` there. A module author
who downloads the SDK does exactly this; nothing else in CI would notice that the wheel
lacks a file, a dependency or an extra. Part of `make ci-static`. Needs `uv`; installs
from the package index through uv's cache.
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]


def step(title: str, cmd: list[str], cwd: Path) -> str:
    started = time.monotonic()
    proc = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, env=_clean_env())
    print(f"  {time.monotonic() - started:5.1f}s  {title}", flush=True)
    if proc.returncode != 0:
        sys.exit(f"{title} failed ({' '.join(cmd)}):\n{proc.stdout}\n{proc.stderr}")
    return proc.stdout


def _clean_env() -> dict[str, str]:
    import os

    # The repository's venv and path settings must not leak into the proof.
    drop = {"VIRTUAL_ENV", "PYTHONPATH", "PYTHONHOME", "UV_PROJECT_ENVIRONMENT"}
    return {k: v for k, v in os.environ.items() if k not in drop}


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="sdk-proof-") as tmp:
        root = Path(tmp)
        work = root / "work"
        work.mkdir()
        started = time.monotonic()
        step(
            "build the wheel",
            ["uv", "build", "--wheel", "--package", "mate-sdk", "--out-dir", str(root / "dist")],
            REPO,
        )
        wheel = next((root / "dist").glob("mate_sdk-*.whl"))
        step("create a clean venv", ["uv", "venv", str(root / "venv")], work)
        python = str(root / "venv" / "bin" / "python")
        step(
            "install mate-sdk[test]",
            ["uv", "pip", "install", "--python", python, f"mate-sdk[test] @ {wheel}"],
            work,
        )
        where = step(
            "check where mate.sdk comes from",
            [python, "-c", "import mate.sdk as s; print(s.__file__)"],
            work,
        ).strip()
        if not where.startswith(str(root)):
            sys.exit(f"mate.sdk was imported from {where}, not from the wheel")

        cli = str(root / "venv" / "bin" / "mate-module")
        step("new", [cli, "new", "proof_mod"], work)
        step("validate", [cli, "validate", "modules/proof_mod"], work)
        step("test", [cli, "test", "modules/proof_mod", "-q"], work)
        out = step("run", [cli, "run", "modules/proof_mod", "/summary", "top=2"], work)
        rows = json.loads(out)["rows"]
        if len(rows) != 2:
            sys.exit(f"run returned {len(rows)} rows for top=2: {out}")
        print(f"sdk wheel proof passed in {time.monotonic() - started:.1f}s")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
