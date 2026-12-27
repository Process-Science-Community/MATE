"""XML uploads that reach for files on the server or blow up in memory.

lxml's defaults are not enough: a parameter entity loads a local file, and a first upload
can be that file. ``mate.sdk.ingest.xml_guard`` refuses entities before every parser runs.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest
from httpx import AsyncClient

from mate.api.ingest import detect, xml_parser
from mate.api.ingest.ocel import parse_ocel
from mate.api.schemas.event_logs import XmlColumnMapping
from mate.sdk.ingest.xes import parse_xes, sample_xes

SECRET = "TOPSECRET"
MAPPING = XmlColumnMapping(event_element="row", case_id="case", activity="act", timestamp="time")
EVENT = (
    '<trace><string key="concept:name" value="c"/><event>'
    '<string key="concept:name" value="{attr}"/><string key="note" value="n">{text}</string>'
    '<date key="time:timestamp" value="2024-01-01T00:00:00Z"/></event></trace>'
)
ROW = "<row><case>c</case><act>{text}</act><time>2024-01-01T00:00:00Z</time></row>"
OCEL = (
    '<object-types/><event-types/><objects><object id="o" type="t"/></objects><events>'
    '<event id="e" type="{attr}" time="2024-01-01T00:00:00Z"><attributes>'
    '<attribute name="n">{text}</attribute></attributes>'
    '<objects><relationship object-id="o" qualifier="q"/></objects></event></events>'
)
PARSERS: dict[str, tuple[str, Callable[[Path], Any]]] = {
    "xes": (EVENT, parse_xes),
    "xes sample": (EVENT, sample_xes),
    "xml": (ROW, lambda p: xml_parser.parse_xml(p, MAPPING)),
    "xml probe": (ROW, xml_parser.probe_xml),
    "xml sample": (ROW, xml_parser.sample_xml_events),
    "ocel": (OCEL, lambda p: _tables(parse_ocel(p, flavor="xml"))),
    "ocel detection": (OCEL, detect.looks_like_ocel_xml),
}


def _tables(result: Any) -> str:
    return "".join(table.to_csv() for table in vars(result).values() if hasattr(table, "to_csv"))


def _nested(levels: int) -> str:
    steps = "".join(f'<!ENTITY e{i} "{f"&e{i - 1};" * 10}">' for i in range(1, levels))
    return f'<!ENTITY e0 "{"x" * 10}">{steps}'


@pytest.mark.parametrize("name", PARSERS)
@pytest.mark.parametrize("attack", ["file", "parameter entity", "false encoding", "nested", "wide"])
def test_no_parser_reads_a_server_file_or_explodes(tmp_path: Path, name: str, attack: str) -> None:
    body, parse = PARSERS[name]
    secret = tmp_path / "secret.txt"
    secret.write_text(SECRET)
    outside = tmp_path / "outside.dtd"
    outside.write_text(  # what an attacker stages first: it wraps any file in an entity
        f'<!ENTITY % f SYSTEM "{secret.as_uri()}"><!ENTITY % w "<!ENTITY x \'%f;\'>">%w;'
    )
    parameter = f'<!ENTITY % p SYSTEM "{outside.as_uri()}"> %p;'
    entities, text, attr = {
        "file": (f'<!ENTITY x SYSTEM "{secret.as_uri()}">', "&x;", "a"),
        "parameter entity": (parameter, "&x;", "a"),
        "false encoding": (parameter, "&x;", "a"),
        "nested": (_nested(10), "&e9;", "&e9;"),
        "wide": (f'<!ENTITY x "{"y" * 100_000}">', "&x;" * 10_000, "a"),
    }[attack]
    upload = tmp_path / "log.xml"
    # pm4py ignores the declared encoding, so a check that trusts it fails where pm4py reads on.
    declaration = '<?xml version="1.0" encoding="none"?>' if attack == "false encoding" else ""
    document = f"<!DOCTYPE log [{entities}]><log>{body.format(text=text, attr=attr)}</log>"
    upload.write_text(declaration + document)
    try:
        result = repr(parse(upload))
    except Exception as exc:  # refusing the file is the good answer
        result = str(exc)
    assert SECRET not in result
    assert len(result) < 20_000_000  # expanded, both bombs are 1 GB


@pytest.mark.asyncio
async def test_a_staged_file_cannot_open_other_files_on_the_server(
    client: AsyncClient, session_data_dir: Path
) -> None:
    """The whole attack over HTTP: stage the DTD as a "CSV", then import XML that names it."""
    secret = session_data_dir / "secret.txt"
    secret.write_text(SECRET)
    dtd = f'<!ENTITY % f SYSTEM "{secret.as_uri()}"><!ENTITY % w "<!ENTITY x \'%f;\'>">%w;'
    dtd += "\n<!-- a second line: a CSV without events is refused -->\n"
    staged = await client.post("/api/v1/event-logs/stage", files={"file": ("a.csv", dtd)})
    token = staged.json()["staging_token"]
    (path,) = (session_data_dir / "staging").glob(f"*/{token}/original*")
    body = ROW.format(text="&x;")
    xml = f'<!DOCTYPE log [<!ENTITY % p SYSTEM "{path.as_uri()}"> %p;]><log>{body}</log>'
    for route in ("stage", "probe-xml"):
        r = await client.post(f"/api/v1/event-logs/{route}", files={"file": ("a.xml", xml)})
        assert SECRET not in r.text
        assert r.status_code == 400, r.text
        assert "entities" in r.json()["detail"]


def test_a_document_type_without_entities_still_imports(tmp_path: Path) -> None:
    upload = tmp_path / "log.xes"
    upload.write_text(
        f'<!DOCTYPE log SYSTEM "xes.dtd"><log>{EVENT.format(text="", attr="a")}</log>'
    )
    events, _schema = parse_xes(upload)
    assert events["activity"].tolist() == ["a"]


def test_recognising_a_format_reads_only_the_head_of_the_file(tmp_path: Path) -> None:
    """It runs in the API process on every upload, and lxml keeps what it has read."""
    upload = tmp_path / "log.xml"
    row = f'<row note="{"y" * 1_000_000}"/>'
    # Past the head there is what would make it OCEL or XES.
    late = '<object-types/><event-types/><string key="a" value="b"/>'
    upload.write_text(f"<log>{row * 20}{late}</log>")

    assert not detect.looks_like_ocel_xml(upload)
    assert not xml_parser.is_xes_like(upload)
