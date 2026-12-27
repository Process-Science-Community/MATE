"""`mate-module run`: one route of a module on a log file, without the platform."""

from __future__ import annotations

import gzip
import json
import subprocess
import sys
from pathlib import Path

import pytest

from mate.sdk.cli import main

_MODULE = """
from __future__ import annotations

from typing import Any

from fastapi import Query

from mate.sdk import Module, ModuleContext, job, on_event, route


class RunProbeModule(Module):
    id = "run_probe"

    @route.get("/count")
    async def count(self, ctx: ModuleContext, n: int, tags: list[str] | None = None) -> Any:
        return {"n": n, "tags": tags, "events": len(await ctx.event_log.pandas())}

    @route.get("/same")
    async def same_get(self, ctx: ModuleContext) -> Any:
        return {"method": "get"}

    @route.post("/same")
    async def same_post(self, ctx: ModuleContext) -> Any:
        return {"method": "post"}

    @route.get("/pre")
    async def pre(self, ctx: ModuleContext) -> Any:
        return {"pre": await ctx.cache.get("pre")}

    @on_event("log.imported")
    @job(progress=True)
    async def precompute(self, ctx: ModuleContext, payload: dict[str, Any]) -> None:
        await ctx.cache.set("pre", payload["events_count"])

    @route.post("/frame")
    @job()
    async def frame(self, ctx: ModuleContext) -> None:
        import pandas as pd

        await ctx.cache.set("df", pd.DataFrame({"a": [1]}))

    @route.get("/nan")
    async def nan(self, ctx: ModuleContext) -> Any:
        return {"x": float("nan")}

    @route.get("/limited")
    async def limited(self, ctx: ModuleContext, lim: int | None = Query(None, ge=1, le=3)) -> Any:
        return {"lim": lim}

    @route.get("/any")
    async def any_query(self, ctx: ModuleContext, n: int = 1, **rest: Any) -> Any:
        return {"n": n, "rest": rest}

    @route.get("/boom")
    async def boom(self, ctx: ModuleContext) -> Any:
        raise ValueError("kaput")
"""


@pytest.fixture
def probe(tmp_path: Path) -> Path:
    assert main(["new", "run_probe", "--dir", str(tmp_path)]) == 0
    folder = tmp_path / "run_probe"
    (folder / "module.py").write_text(_MODULE)
    return folder


def _run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    code = main(["run", *argv])
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def test_run_lists_routes_and_answers_on_the_sample_log(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, _ = _run(capsys, str(probe))
    assert code == 0 and "GET    /count" in out and "n: int  (required)" in out
    assert "POST   /frame  [job]" in out

    code, out, err = _run(capsys, str(probe), "count", "n=2", 'tags=["a","b"]')
    assert code == 0
    assert json.loads(out) == {"n": 2, "tags": ["a", "b"], "events": 44}
    assert "does not prove it works hosted" in err

    # GET wins when several methods share a path; a method prefix picks another.
    assert json.loads(_run(capsys, str(probe), "/same")[1]) == {"method": "get"}
    assert json.loads(_run(capsys, str(probe), "POST:/same")[1]) == {"method": "post"}


@pytest.mark.parametrize(
    ("params", "message"),
    [
        (["n=2", "m=3"], "unknown parameter 'm'. Valid: n, tags."),
        (["n=two"], "parameter 'n' (int)"),
        ([], "missing required parameter 'n'"),
        (["n=2", "n=3"], "'n' is given twice"),
        (["n"], "must be written key=value"),
    ],
)
def test_run_is_strict_about_parameters(
    probe: Path, capsys: pytest.CaptureFixture[str], params: list[str], message: str
) -> None:
    code, out, err = _run(capsys, str(probe), "/count", *params)
    assert code == 1 and out == "" and message in err and "Traceback" not in err


def test_run_resolves_fastapi_query_defaults(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # An omitted `= Query(None, ...)` must reach the handler as None, not as the Query object.
    assert json.loads(_run(capsys, str(probe), "/limited")[1]) == {"lim": None}
    assert json.loads(_run(capsys, str(probe), "/limited", "lim=2")[1]) == {"lim": 2}
    code, _, err = _run(capsys, str(probe), "/limited", "lim=9")
    assert code == 1 and "less than or equal to 3" in err


def test_run_reads_csv_with_named_columns_and_reports_dropped_rows(
    probe: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    csv = tmp_path / "odd.csv"
    csv.write_text(
        "Ref,What,When\n1,a,2026-01-01T10:00:00\n1,b,2026-01-01T11:00:00\n2,a,not a time\n"
    )
    code, out, err = _run(capsys, str(probe), "/count", "n=1", "--log", str(csv))
    assert code == 1 and "Name them with --case, --activity, --timestamp" in err
    assert "['Ref', 'What', 'When']" in err

    flags = ["--case", "Ref", "--activity", "What", "--timestamp", "When"]
    code, out, err = _run(capsys, str(probe), "/count", "n=1", "--log", str(csv), *flags)
    assert code == 0 and json.loads(out)["events"] == 2
    assert "dropped 1 rows with an unreadable timestamp" in err

    code, _, err = _run(capsys, str(probe), "/count", "n=1", "--log", str(csv), "--case", "Nope")
    assert code == 1 and "case_id column 'Nope' is not in the file" in err


def test_run_passes_other_keys_to_a_handler_with_kwargs(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = _run(capsys, str(probe), "/any", "n=2", "args=3")[1]
    assert json.loads(out) == {"n": 2, "rest": {"args": "3"}}
    assert "rest:" not in _run(capsys, str(probe))[1]


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("empty.csv", b""),
        ("latin.csv", "case_id,activity,timestamp\n1,prüfen,2026-01-01\n".encode("latin-1")),
        ("cut.xes", b"<log><trace>"),
        ("cut.xes.gz", gzip.compress(b"<log></log>" * 50, mtime=0)[:-12]),
    ],
)
def test_run_names_a_file_it_cannot_read(
    probe: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str, content: bytes
) -> None:
    (tmp_path / name).write_bytes(content)
    code, _, err = _run(capsys, str(probe), "/same", "--log", str(tmp_path / name))
    assert code == 1 and f"{name} cannot be read" in err and "Traceback" not in err


def test_run_refuses_what_it_cannot_run(probe: Path, capsys: pytest.CaptureFixture[str]) -> None:
    manifest = probe / "manifest.yaml"
    text = manifest.read_text()
    manifest.write_text(text.replace("required_columns:", "required_columns:\n      - resource_x"))
    code, _, err = _run(capsys, str(probe), "/same")
    assert code == 1 and "no 'resource_x' column" in err

    manifest.write_text(text.replace("min_events: 1", "min_events: 500"))
    code, _, err = _run(capsys, str(probe), "/same")
    assert code == 1 and "44 events, the module needs 500" in err

    manifest.write_text(text.replace("log_model: case_centric", "log_model: object_centric"))
    code, _, err = _run(capsys, str(probe), "/same")
    assert code == 1 and "case-centric modules only" in err


def test_run_precomputes_before_get_runs_jobs_and_warns_about_uploads(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, str(probe), "/pre")
    assert json.loads(out) == {"pre": 44} and "running precompute first" in err

    code, out, err = _run(capsys, str(probe), "POST:/frame")
    assert code == 0 and out.strip() == "null"
    assert "cache value 'df' is not JSON (DataFrame)" in err
    assert "fails as an upload" in err


def test_run_names_a_declared_version_it_did_not_use(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """The module runs without its own environment: pinned to one version, it silently gave
    the figures of another."""
    manifest = probe / "manifest.yaml"
    text = manifest.read_text()
    assert "packages: []" in text
    manifest.write_text(text.replace("packages: []", 'packages: ["pytest==1.0", "pydantic>=2"]'))
    code, _, err = _run(capsys, str(probe), "/same")
    assert code == 0 and "the manifest asks for ==1.0" in err and "pydantic" not in err


def test_run_separates_a_failing_module_from_a_failing_call(
    probe: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code, out, err = _run(capsys, str(probe), "/boom")
    assert code == 1 and out == ""
    assert "Traceback" in err and "ValueError: kaput" in err

    code, out, err = _run(capsys, str(probe), "/nan")
    assert code == 1 and out == "" and "Out of range float" in err and "Traceback" not in err


def test_importing_the_sdk_does_not_load_pandas() -> None:
    code = "import sys, mate.sdk, mate.sdk.cli; assert 'pandas' not in sys.modules"
    subprocess.run([sys.executable, "-c", code], check=True)
