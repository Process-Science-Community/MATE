"""Exports as partners send them: SAP, ServiceNow, Jira, German ERP systems, Excel.

For each one the import has to find encoding, delimiter and header, name the right columns,
and read the dates in the order they were written. Wrong in any of these, the file either
does not import or - worse - imports with figures nobody questions.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pandas as pd
import pytest
from httpx import AsyncClient

from mate.api.ingest.build import BuiltLog, Source, build_log
from mate.api.ingest.probe import probe_staged
from mate.api.ingest.text_format import detect_encoding
from mate.sdk.ingest.mapping import resolve_roles
from mate.sdk.ingest.parquet_coerce import date_order, to_datetime_robust, to_number_robust

STEPS = ("Bestellung geprüft", "Ware geliefert", "Rechnung gebucht")
PEOPLE = ("Müller", "Weiß", "Schäfer", "Jörg")
CASES = 30
START = datetime(2026, 3, 2, 8, 0)
# (case, step, time): every case takes a few days, so its dates cross days 1 to 12.
EVENTS = [
    (case, step, START + timedelta(hours=30 * case + 25 * step, minutes=7 * case))
    for case in range(CASES)
    for step in range(len(STEPS))
]


@dataclass
class Export:
    header: list[str]
    row: Any  # (n, case, step, time) -> list of cells
    roles: dict[str, str]
    encoding: str = "utf-8"
    delimiter: str = ","
    quoting: Any = csv.QUOTE_MINIMAL
    title: str = ""
    # Columns that must not be taken for these optional roles.
    unset: tuple[str, ...] = field(default=())

    def write(self, path: Path) -> Path:
        out = io.StringIO()
        out.write(self.title)
        writer = csv.writer(out, delimiter=self.delimiter, quoting=self.quoting)
        writer.writerow(self.header)
        writer.writerows(self.row(n, c, s, t) for n, (c, s, t) in enumerate(EVENTS))
        path.write_bytes(out.getvalue().encode(self.encoding))
        return path


EXPORTS = {
    "german-erp": Export(
        ["Belegnummer", "Position", "Vorgang", "Sachbearbeiter", "Buchungsdatum", "Betrag"],
        lambda n, c, s, t: [
            4500000100 + c, 10 * s, STEPS[s], PEOPLE[c % 4], f"{t:%d.%m.%Y %H:%M:%S}", "1.234,50",
        ],
        {
            "case_id": "Belegnummer", "activity": "Vorgang", "timestamp": "Buchungsdatum",
            "resource": "Sachbearbeiter", "cost": "Betrag",
        },
        encoding="cp1252",
        delimiter=";",
    ),
    "excel-unicode-text": Export(
        ["Auftragsnummer", "Tätigkeit", "Erledigt am", "Mitarbeiter"],
        lambda n, c, s, t: [f"A-{c}", STEPS[s], f"{t:%d.%m.%Y %H:%M}", PEOPLE[c % 4]],
        {
            "case_id": "Auftragsnummer", "activity": "Tätigkeit", "timestamp": "Erledigt am",
            "resource": "Mitarbeiter",
        },
        encoding="utf-16",
        delimiter="\t",
    ),
    "sap-table": Export(
        ["MANDT", "EBELN", "EBELP", "VGABE_TXT", "ERNAM", "CPUDT"],
        lambda n, c, s, t: ["100", 45000 + c, "00010", STEPS[s], f"U{c % 3}", f"{t:%Y%m%d%H%M%S}"],
        {
            "case_id": "EBELN", "activity": "VGABE_TXT", "timestamp": "CPUDT", "resource": "ERNAM",
        },
        delimiter="|",
    ),
    "servicenow-audit": Export(
        ["sys_id", "number", "fieldname", "state", "sys_created_on", "sys_created_by", "opened_at"],
        lambda n, c, s, t: [
            f"{n:032x}", f"INC{c}", "state", STEPS[s], t, "jdoe", START + timedelta(hours=30 * c),
        ],
        {
            "case_id": "number", "activity": "state", "timestamp": "sys_created_on",
            "resource": "sys_created_by",
        },
        encoding="utf-8-sig",
        quoting=csv.QUOTE_ALL,
    ),
    "us-am-pm": Export(
        ["Ticket ID", "Status", "Date Modified", "Assigned To", "Amount"],
        lambda n, c, s, t: [c, STEPS[s], f"{t:%m/%d/%Y %I:%M %p}", PEOPLE[c % 4], "$1,234.50"],
        {
            "case_id": "Ticket ID", "activity": "Status", "timestamp": "Date Modified",
            "resource": "Assigned To", "cost": "Amount",
        },
        encoding="cp1252",
    ),
    "uk-day-first": Export(
        ["Case Ref", "Stage", "Completed On", "Vendor"],
        lambda n, c, s, t: [f"C{c}", STEPS[s], f"{t:%d/%m/%Y %H:%M}", "Smith, John"],
        {"case_id": "Case Ref", "activity": "Stage", "timestamp": "Completed On"},
        unset=("end_timestamp",),  # neither "Completed On" nor "V-end-or"
    ),
    "several-dates": Export(
        ["Row ID", "Order Number", "Created Date", "Activity Name", "Start Date", "End Date",
         "Due Date"],
        lambda n, c, s, t: [
            n, f"PO{c}", START + timedelta(hours=30 * c), STEPS[s], t, t + timedelta(minutes=30),
            t + timedelta(days=30),
        ],
        {
            "case_id": "Order Number", "activity": "Activity Name", "timestamp": "Start Date",
            "end_timestamp": "End Date",
        },
    ),
    "report-with-title": Export(
        ["Auftrag", "Arbeitsschritt", "Fertig am", "Werk"],
        lambda n, c, s, t: [c, STEPS[s], f"{t:%d.%m.%Y %H:%M:%S}", "Münster"],
        {"case_id": "Auftrag", "activity": "Arbeitsschritt", "timestamp": "Fertig am"},
        encoding="cp1252",
        delimiter=";",
        title="Bericht: Auftragsverlauf;;;\r\nErstellt am 01.06.2026;;;\r\n;;;\r\n",
    ),
    "excel-sep-line": Export(
        ["Vorgangsnr.", "Schritt", "Zeitstempel Beginn", "Zeitstempel Ende", "Kosten"],
        lambda n, c, s, t: [
            c, STEPS[s], f"{t:%d.%m.%Y %H:%M:%S}", f"{t + timedelta(hours=1):%d.%m.%Y %H:%M:%S}",
            "12,50",
        ],
        {
            "case_id": "Vorgangsnr.", "activity": "Schritt", "timestamp": "Zeitstempel Beginn",
            "end_timestamp": "Zeitstempel Ende", "cost": "Kosten",
        },
        encoding="utf-8-sig",
        delimiter=";",
        title="sep=;\r\n",
    ),
    "jira-history": Export(
        ["Issue key", "Summary", "Field", "From", "To", "Changed", "Author"],
        lambda n, c, s, t: [
            f"OPS-{c}", "Fix; the, thing", "status", "Open", STEPS[s], f"{t:%d/%b/%y %I:%M %p}", "x",
        ],
        {"case_id": "Issue key", "activity": "To", "timestamp": "Changed", "resource": "Author"},
        unset=("cost",),
    ),
    "id-per-row": Export(
        ["ID", "Vorgangs-ID", "Prozessschritt", "Zeitpunkt"],
        lambda n, c, s, t: [n, 9000 + c, STEPS[s], t],
        {"case_id": "Vorgangs-ID", "activity": "Prozessschritt", "timestamp": "Zeitpunkt"},
        delimiter=";",
    ),
}  # fmt: skip


def _build(path: Path, tmp_path: Path, **source: Any) -> tuple[BuiltLog, pd.DataFrame]:
    staging = tmp_path / "staging"
    staging.mkdir(exist_ok=True)
    built = build_log(Source(path, "csv", **source), staging, lambda *_a, **_k: None)
    return built, pd.read_parquet(staging / "events.parquet")


@pytest.mark.parametrize("name", EXPORTS)
def test_export_is_understood(name: str, tmp_path: Path) -> None:
    export = EXPORTS[name]
    path = export.write(tmp_path / "export.csv")

    probe = probe_staged(path, "csv")
    assert {r: probe.roles.get(r) for r in export.roles} == export.roles
    assert not set(export.unset) & probe.roles.keys()

    # What the wizard shows is what an import without the wizard (API, watched folder) does.
    built, events = _build(path, tmp_path)
    assert built.column_roles is not None
    assert {r: built.column_roles.get(r) for r in export.roles} == export.roles
    assert (built.events_count, built.cases_count) == (len(EVENTS), CASES)
    assert set(events["activity"]) == set(STEPS)
    times = sorted(t.replace(second=0) for _, _, t in EVENTS)
    assert built.date_min == times[0]
    assert built.date_max is not None
    assert built.date_max.floor("min") == times[-1]
    if "cost" in export.roles:
        assert events["cost"].iloc[0] in (1234.5, 12.5)


def test_dates_of_one_column_are_read_in_one_order() -> None:
    """pandas alone reads 03.04. as 4 March and 13.04. as 13 April: one week over two months."""
    dotted = to_datetime_robust(pd.Series(["03.04.2026 10:00", "13.04.2026"]), utc=True)
    assert [d.month for d in dotted] == [4, 4]
    slashed = to_datetime_robust(pd.Series(["03/04/2026", "13/04/2026"]), utc=True)
    assert [d.month for d in slashed] == [4, 4]
    american = to_datetime_robust(pd.Series(["04/03/2026", "04/13/2026"]), utc=True)
    assert [d.month for d in american] == [4, 4]

    unclear = date_order(pd.Series(["03/04/2026", "05/04/2026"]))
    assert unclear is not None
    assert unclear.ambiguous
    told = to_datetime_robust(pd.Series(["03/04/2026"]), utc=True, day_first=True)
    assert told[0].month == 4


def test_what_is_not_a_date_does_not_become_one() -> None:
    """A time of day would land on the day of the import, a null date in the year 1."""
    values = pd.Series(["10:15:00", "0001-01-01 00:00:00", "4500000100", "00010", "Mai"])
    for value in values:
        assert to_datetime_robust(pd.Series([value]), utc=True).isna().all(), value
    unix = to_datetime_robust(pd.Series(["1775210400000"]), utc=True)
    assert unix[0] == pd.Timestamp("2026-04-03T10:00:00Z")
    german = to_datetime_robust(pd.Series(["Fr, 13. März 2026 10:00 Uhr"]), utc=True)
    assert german[0] == pd.Timestamp("2026-03-13T10:00:00Z")


@pytest.mark.parametrize(
    ("written", "meant"),
    [
        (["1.234,56", "12,50 €"], [1234.56, 12.5]),
        (["$1,234.50", "12.5"], [1234.5, 12.5]),
        (["1,234", "5"], [1234, 5]),
        (["50,00-", "x"], [-50, None]),
    ],
)
def test_amounts_keep_their_value(written: list[str], meant: list[float | None]) -> None:
    parsed = to_number_robust(pd.Series(written))
    assert [None if pd.isna(v) else v for v in parsed] == meant


def test_encoding_says_when_it_is_a_guess(tmp_path: Path) -> None:
    text = "Fall;Tätigkeit\n" + "1;größer für Müller\n" * 5000
    path = tmp_path / "x.csv"
    for codec, label, guessed in (
        ("utf-8", "UTF-8", False),
        ("utf-16", "UTF-16", False),
        ("utf-16-le", "UTF-16", True),
        ("cp1252", "Windows-1252", True),
        ("cp850", "MS-DOS (code page 850)", True),
        ("mac_roman", "Mac Roman", True),
    ):
        path.write_bytes(text.encode(codec))
        found = detect_encoding(path)
        assert (found.label, found.guessed) == (label, guessed), codec
        assert path.read_bytes().decode(found.codec, found.errors) == text

    # The only umlaut at the very end of a large file still counts.
    path.write_bytes(b"a;b;c\n" * 500_000 + "ü".encode("cp1252"))
    assert detect_encoding(path).label == "Windows-1252"
    # One broken byte does not turn all umlauts of a UTF-8 file into garbage.
    path.write_bytes(text.encode() + b"\xff")
    assert detect_encoding(path).label == "UTF-8"


def test_a_delimiter_at_the_end_of_rows_does_not_shift_the_columns(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("case;activity;timestamp\n1;A;2026-01-01;\n1;B;2026-01-02;\n")
    _, events = _build(path, tmp_path)
    assert list(events["activity"]) == ["A", "B"]


def test_rows_left_out_are_counted(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text(
        "case;activity;timestamp\n1;A;01.02.2026\n1;B;offen\n;Umbuchung;02.02.2026\nSumme;;\n"
    )
    built, events = _build(path, tmp_path)
    assert list(events["case_id"]) == ["1"]
    assert built.detected_schema["rows_dropped_missing_case"] == 1
    assert built.detected_schema["rows_dropped_invalid_timestamp"] == 2


@pytest.mark.parametrize(
    ("content", "says"),
    [
        ("case;activity;timestamp\n1;A;offen\n2;B;egal\n", "'timestamp' could be read as a date"),
        ("case;activity;timestamp\n;A;2026-01-01\n", "empty in every row"),
        ("a,b,c\n1,A,2026-01-01\n1,B, x,2026-01-02,,\n", "Line 3 has 6 columns"),
        ('a,b,c\n1,A,2026-01-01\n1,"B,2026-01-02\n', "quotation mark"),
    ],
)
def test_error_says_where_and_what_to_do(content: str, says: str, tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text(content)
    mapping = None
    if content.startswith("a"):
        mapping = {"case_id": "a", "activity": "b", "timestamp": "c"}
    with pytest.raises(ValueError, match=says):
        _build(path, tmp_path, csv_mapping=mapping)


def test_a_file_without_events_is_refused_before_the_mapping(tmp_path: Path) -> None:
    path = tmp_path / "x.csv"
    path.write_text("case;activity;timestamp\n")
    with pytest.raises(ValueError, match="no events"):
        probe_staged(path, "csv")


def test_a_role_the_user_left_empty_is_not_guessed() -> None:
    columns = ["case_id", "activity", "timestamp", "Amount"]
    assert resolve_roles(columns).roles["cost"] == "Amount"
    assert "cost" not in resolve_roles(columns, overrides={"cost": ""}).roles


async def _import(client: AsyncClient, resp: Any) -> dict[str, Any]:
    assert resp.status_code == 202, resp.text
    log_id = resp.json()["log_id"]
    for _ in range(200):
        log = (await client.get(f"/api/v1/event-logs/{log_id}")).json()
        if log["status"] != "importing":
            assert log["status"] == "ready", log["error"]
            return log
        await asyncio.sleep(0.05)
    raise AssertionError("the import did not finish")


@pytest.mark.asyncio
async def test_columns_chosen_in_the_wizard_can_be_changed_later(client: AsyncClient) -> None:
    """The settings used to list the columns under the names of their roles and to read the
    file again with a comma, so changing one mapping broke a semicolon file for good."""
    text = "Nr;Schritt;Von;Bis;Betrag\n" + "".join(
        f"{c};{STEPS[s]};{t:%d.%m.%Y %H:%M};{t + timedelta(days=9):%d.%m.%Y %H:%M};12,50\n"
        for c, s, t in EVENTS
    )
    staged = await client.post(
        "/api/v1/event-logs/stage",
        files={"file": ("export.csv", text.encode("cp1252"), "text/csv")},
    )
    probe = staged.json()
    assert (probe["encoding"], probe["encoding_guessed"]) == ("Windows-1252", True)
    chosen = {"case_id": "Nr", "activity": "Schritt", "timestamp": "Von"}
    log = await _import(
        client,
        await client.post(
            "/api/v1/event-logs",
            data={
                "staging_token": probe["staging_token"],
                "csv_mapping": json.dumps({**chosen, "delimiter": ";"}),
                "column_roles": json.dumps({**chosen, "cost": "", "end_timestamp": ""}),
            },
        ),
    )
    assert log["column_roles"] == chosen
    assert log["detected_schema"]["source_columns"] == ["Nr", "Schritt", "Von", "Bis", "Betrag"]
    assert log["mapping_needs_review"] is False
    before = log["date_min"]

    path = f"/api/v1/event-logs/{log['id']}"
    log = await _import(
        client, await client.post(f"{path}/remap", json={**chosen, "timestamp": "Bis"})
    )
    assert log["column_roles"]["timestamp"] == "Bis"
    assert log["events_count"] == len(EVENTS)
    assert log["date_min"] > before

    # Reading the file again keeps what was chosen last.
    again = await _import(client, await client.post(f"{path}/reimport"))
    assert again["column_roles"] == log["column_roles"]
    assert again["date_min"] == log["date_min"]
