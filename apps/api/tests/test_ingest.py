from __future__ import annotations

import asyncio
import json
from pathlib import Path

import pandas as pd
import pytest
from httpx import AsyncClient

FIXTURES = Path(__file__).parent / "fixtures"


async def _wait_until_ready(client: AsyncClient, log_id: str, timeout: float = 5.0) -> dict:
    deadline = asyncio.get_event_loop().time() + timeout
    last: dict = {}
    while asyncio.get_event_loop().time() < deadline:
        resp = await client.get(f"/api/v1/event-logs/{log_id}")
        assert resp.status_code == 200
        last = resp.json()
        if last["status"] == "ready":
            return last
        if last["status"] == "failed":
            raise AssertionError(f"Import failed: {last.get('error')}")
        await asyncio.sleep(0.05)
    raise AssertionError(f"Import did not finish in {timeout}s - last state: {last}")


@pytest.mark.asyncio
async def test_xes_round_trip(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.xes"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xes", f, "application/xml")},
            data={"name": "Sample XES"},
        )
    assert resp.status_code == 202, resp.text
    body = resp.json()
    assert body["log_id"]
    assert body["job_id"]

    detail = await _wait_until_ready(client, body["log_id"])
    assert detail["events_count"] == 9
    assert detail["cases_count"] == 3
    assert detail["variants_count"] == 2  # case-1/case-3 share a variant; case-2 cancels

    # Parquet artefacts on disk
    from mate.api.ingest.storage import log_paths

    from .conftest import TEST_USER_ID

    paths = log_paths(body["log_id"], TEST_USER_ID)
    assert paths.events.exists()
    assert paths.cases.exists()
    assert paths.meta.exists()

    meta = json.loads(paths.meta.read_text())
    assert meta["source_format"] == "xes"
    assert meta["events_count"] == 9


@pytest.mark.asyncio
async def test_csv_round_trip(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.csv"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.csv", f, "text/csv")},
            data={"name": "Sample CSV"},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    assert detail["source_format"] == "csv"
    assert detail["events_count"] == 9
    # The default test client loads no modules, so nothing subscribes to
    # `log.imported` - the import must skip the `processing` gate and resolve
    # straight to `ready`. (See test_module_processing.py for the
    # subscriber-installed → `processing` path.)
    assert detail["status"] == "ready"


@pytest.mark.asyncio
async def test_xml_round_trip_autodetect(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.xml"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xml", f, "application/xml")},
            data={"name": "Sample XML"},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    assert detail["source_format"] == "xml"
    assert detail["events_count"] == 9
    assert detail["cases_count"] == 3
    schema = detail.get("detected_schema") or {}
    assert schema.get("xml_event_element") == "event"
    assert "case_id" in (schema.get("canonical_columns") or [])


@pytest.mark.asyncio
async def test_xml_probe_endpoint(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.xml"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs/probe-xml",
            files={"file": ("sample.xml", f, "application/xml")},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["event_element"] == "event"
    # All four fields appear in every event in the fixture.
    field_names = {f["name"] for f in body["fields"]}
    assert {"case_id", "activity", "timestamp", "resource"}.issubset(field_names)
    # Autodetect should succeed for canonically-named fields.
    assert body["auto_mapping"] is not None
    assert body["auto_mapping"]["case_id"] == "case_id"
    assert body["auto_mapping"]["activity"] == "activity"


@pytest.mark.asyncio
async def test_xml_with_xes_payload_delegates_to_xes_parser(client: AsyncClient) -> None:
    """A .xml file whose contents are XES should parse via the XES parser
    instead of the generic flat-event model - otherwise the typed-attribute
    children (<string>/<int>/<date>) out-vote the real <event> rows and the
    detected schema comes out garbage.
    """
    fixture = FIXTURES / "sample_xes_as_xml.xml"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xml", f, "application/xml")},
            data={"name": "XES-as-XML"},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    # Same numbers as the equivalent .xes fixture - 9 events / 3 cases.
    assert detail["events_count"] == 9
    assert detail["cases_count"] == 3
    schema = detail.get("detected_schema") or {}
    assert schema.get("format_hint") == "xes"


@pytest.mark.asyncio
async def test_xml_probe_recognises_xes(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample_xes_as_xml.xml"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs/probe-xml",
            files={"file": ("sample.xml", f, "application/xml")},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["format_hint"] == "xes"
    # XES probes skip field enumeration; the frontend uses format_hint to
    # bypass the mapping wizard entirely.
    assert body["fields"] == []
    assert body["auto_mapping"] is None


@pytest.mark.asyncio
async def test_xml_round_trip_with_explicit_mapping(client: AsyncClient) -> None:
    # Same fixture but supply an explicit mapping - exercises the wizard path.
    mapping = {
        "event_element": "event",
        "case_id": "case_id",
        "activity": "activity",
        "timestamp": "timestamp",
        "resource": "resource",
    }
    fixture = FIXTURES / "sample.xml"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xml", f, "application/xml")},
            data={"xml_mapping": json.dumps(mapping)},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    assert detail["events_count"] == 9


@pytest.mark.asyncio
async def test_json_round_trip_autodetect(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.json"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.json", f, "application/json")},
            data={"name": "Sample JSON"},
        )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    # A plain .json event array is case-centric, not OCEL.
    assert detail["source_format"] == "json"
    assert detail["log_model"] == "case_centric"
    assert detail["events_count"] == 9
    assert detail["cases_count"] == 3
    schema = detail.get("detected_schema") or {}
    assert schema.get("json_event_path") == "events"
    assert "case_id" in (schema.get("canonical_columns") or [])


@pytest.mark.asyncio
async def test_json_probe_endpoint(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.json"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs/probe-json",
            files={"file": ("sample.json", f, "application/json")},
        )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["format_hint"] == "generic"
    assert body["event_path"] == "events"
    field_names = {f["name"] for f in body["fields"]}
    assert {"case_id", "activity", "timestamp", "resource"}.issubset(field_names)
    assert body["auto_mapping"] is not None
    assert body["auto_mapping"]["case_id"] == "case_id"


@pytest.mark.asyncio
async def test_unsupported_format_415(client: AsyncClient) -> None:
    resp = await client.post(
        "/api/v1/event-logs",
        files={"file": ("notes.docx", b"hello", "application/octet-stream")},
    )
    assert resp.status_code == 415


@pytest.mark.asyncio
async def test_list_and_delete(client: AsyncClient) -> None:
    fixture = FIXTURES / "sample.xes"
    with fixture.open("rb") as f:
        resp = await client.post(
            "/api/v1/event-logs",
            files={"file": ("sample.xes", f, "application/xml")},
        )
    log_id = resp.json()["log_id"]
    await _wait_until_ready(client, log_id)

    listing = await client.get("/api/v1/event-logs")
    assert listing.status_code == 200
    assert any(row["id"] == log_id for row in listing.json())

    delete = await client.delete(f"/api/v1/event-logs/{log_id}")
    assert delete.status_code == 204

    after = await client.get(f"/api/v1/event-logs/{log_id}")
    assert after.status_code == 404


def test_to_datetime_robust_mixed_precision() -> None:
    """pandas >=2 infers one format from the first value - a column mixing
    whole-second and fractional-second stamps must NOT NaT the rest."""

    from mate.sdk.ingest.parquet_coerce import to_datetime_robust

    series = pd.Series(
        [
            "2023-04-20 08:00:00+00:00",
            "2023-04-20 08:14:14.736853625+00:00",
            "2023-04-20 08:34:48.002094331+00:00",
        ]
    )
    parsed = to_datetime_robust(series, utc=True)
    assert parsed.notna().all(), parsed

    # Junk stays NaT; parseable neighbours still survive.
    messy = pd.Series(["2023-04-20 08:00:00", "not a date", "2023-04-20 09:00:00.5"])
    parsed = to_datetime_robust(messy, utc=True)
    assert parsed.notna().tolist() == [True, False, True]

    # An explicit format is honoured verbatim (no mixed retry).
    fmt = pd.Series(["20.04.2023 08:00", "2023-04-20 09:00:00"])
    parsed = to_datetime_robust(fmt, format="%d.%m.%Y %H:%M", utc=True)
    assert parsed.notna().tolist() == [True, False]


@pytest.mark.asyncio
async def test_csv_mixed_timestamp_precision_keeps_all_rows(client: AsyncClient) -> None:
    """Regression: first row whole-second, later rows nanosecond fractions -
    the import used to NaT-drop every fractional row, leaving one activity."""
    csv = (
        "case_id,activity_name,start_timestamp\n"
        "1,Register,2023-04-20 08:00:00+00:00\n"
        "1,Check,2023-04-20 08:14:14.736853625+00:00\n"
        "1,Approve,2023-04-20 08:34:48.002094331+00:00\n"
        "2,Register,2023-04-20 08:30:00+00:00\n"
        "2,Check,2023-04-20 08:45:12.111222333+00:00\n"
    )
    resp = await client.post(
        "/api/v1/event-logs",
        files={"file": ("mixed_ts.csv", csv.encode(), "text/csv")},
        data={"name": "Mixed timestamp precision"},
    )
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    assert detail["events_count"] == 5
    assert detail["cases_count"] == 2
    schema = detail.get("detected_schema") or {}
    assert schema.get("rows_dropped_invalid_timestamp") == 0


async def _import(client: AsyncClient, name: str, text: str) -> tuple[dict, pd.DataFrame]:
    """The log's record and the events every module reads."""
    from mate.api.ingest.storage import log_paths

    from .conftest import TEST_USER_ID

    resp = await client.post("/api/v1/event-logs", files={"file": (name, text.encode())})
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    detail = await _wait_until_ready(client, log_id)
    return detail, pd.read_parquet(log_paths(log_id, TEST_USER_ID).events)


@pytest.mark.asyncio
async def test_csv_with_local_times_across_a_clock_change(client: AsyncClient) -> None:
    """Two offsets in one column: pandas refuses them unless it reads them as UTC."""
    detail, events = await _import(
        client,
        "berlin.csv",
        "case_id,activity,start_timestamp,timestamp\n"
        "1,a,2026-03-29T01:00:00+01:00,2026-03-29T01:30:00+01:00\n"
        "1,b,2026-03-29T03:00:00+02:00,2026-03-29T03:30:00+02:00\n",
    )
    assert detail["events_count"] == 2
    assert events["timestamp"].astype(str).tolist() == [
        "2026-03-29 00:30:00",
        "2026-03-29 01:30:00",
    ]
    # pm4py computes with a start column when there is one, so it must not stay text.
    assert events["start_timestamp"].astype(str).tolist() == [
        "2026-03-29 00:00:00",
        "2026-03-29 01:00:00",
    ]


@pytest.mark.asyncio
async def test_csv_events_without_a_case_or_an_activity(client: AsyncClient) -> None:
    """The first belong nowhere and are counted, the second stay under a name of their own."""
    detail, events = await _import(
        client,
        "gaps.csv",
        "case_id,activity,timestamp\n"
        "1,a,2026-01-01T10:00:00\n"
        "1,,2026-01-01T11:00:00\n"
        ",b,2026-01-01T12:00:00\n"
        "1,c,never\n",
    )
    assert events["activity"].tolist() == ["a", "(no activity)"]
    assert set(events["case_id"]) == {"1"}
    schema = detail["detected_schema"]
    assert schema["rows_dropped_missing_case"] == 1
    assert schema["events_without_activity"] == 1
    assert schema["rows_dropped_invalid_timestamp"] == 1


@pytest.mark.asyncio
async def test_xes_with_unnamed_events_and_traces(client: AsyncClient) -> None:
    def trace(name: str, activity: str) -> str:
        return (
            f'<trace>{name}<event>{activity}<date key="time:timestamp" '
            'value="2026-01-01T10:00:00Z"/></event></trace>'
        )

    named = '<string key="concept:name" value="a"/>'
    _, events = await _import(
        client,
        "gaps.xes",
        f"<log>{trace(named, '')}{trace('', named)}{trace('', named)}</log>",
    )
    assert dict(zip(events["case_id"], events["activity"], strict=True)) == {
        "a": "(no activity)",
        "trace_2": "a",
        "trace_3": "a",
    }


@pytest.mark.parametrize(
    ("dates", "days"),
    [
        (["03.04.2026 08:00", "25.04.2026 08:00"], ["2026-04-03", "2026-04-25"]),
        (["03.04.2026", "05.04.2026"], ["2026-04-03", "2026-04-05"]),
        (["3/4/2026", "25/4/2026"], ["2026-04-03", "2026-04-25"]),
        (["3/4/2026", "4/25/2026"], ["2026-03-04", "2026-04-25"]),
        (["2026-04-03", "2026-04-25"], ["2026-04-03", "2026-04-25"]),
    ],
)
def test_one_column_has_one_order_of_day_and_month(dates: list[str], days: list[str]) -> None:
    """pandas decides per row: 25.04. is April, 03.04. next to it became March."""
    from mate.sdk.ingest.parquet_coerce import to_datetime_robust

    parsed = to_datetime_robust(pd.Series(dates), utc=True)
    assert parsed.dt.strftime("%Y-%m-%d").tolist() == days


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "content_type"),
    [
        ("sample_log.csv", "text/csv"),
        ("costs.csv", "text/csv"),
        ("sample.xes", "application/xml"),
    ],
)
async def test_run_loads_a_log_like_the_import_job(
    client: AsyncClient, tmp_path: Path, name: str, content_type: str
) -> None:
    """`mate-module run` and the platform import share one normalisation: the frame a module
    gets locally has the columns, dtypes and rows that events.parquet holds."""

    from mate.api.ingest.storage import log_paths
    from mate.sdk import testing
    from mate.sdk.run import load_log

    from .conftest import TEST_USER_ID

    if name == "costs.csv":  # one unreadable cost must not turn the column into text
        source = tmp_path / name
        source.write_text(
            "case_id,activity,timestamp,end_timestamp,cost\n"
            "1,a,2026-01-01T10:00:00,2026-01-01T10:30:00,12.5\n"
            "1,b,2026-01-01T11:00:00,,n/a\n"
        )
    elif name.endswith(".csv"):
        source = Path(testing.__file__).parent / "data" / name
    else:
        source = FIXTURES / name
    resp = await client.post(
        "/api/v1/event-logs", files={"file": (name, source.read_bytes(), content_type)}
    )
    assert resp.status_code == 202, resp.text
    await _wait_until_ready(client, resp.json()["log_id"])

    imported = pd.read_parquet(log_paths(resp.json()["log_id"], TEST_USER_ID).events)
    local, _ = load_log(source, {})
    pd.testing.assert_frame_equal(local, imported)


@pytest.mark.asyncio
async def test_a_failed_import_marks_the_log_failed_with_the_reason(client: AsyncClient) -> None:
    """The log used to stay `importing` for good: only the job knew it had failed."""
    broken = (FIXTURES / "sample.xes").read_bytes()[:-200]
    resp = await client.post(
        "/api/v1/event-logs",
        files={"file": ("broken.xes", broken, "application/xml")},
        data={"name": "Broken"},
    )
    assert resp.status_code == 202, resp.text

    with pytest.raises(AssertionError, match=r"Import failed: ."):
        await _wait_until_ready(client, resp.json()["log_id"])
