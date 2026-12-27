"""Refuse XML uploads that define entities, before any parser sees them.

lxml resolves internal entities by default, and that includes *parameter* entities with a
``SYSTEM`` path: a document type can pull in any file the process may read and hand its
content back as event data. pm4py's OCEL readers create such a parser themselves, so parser
options in our own code are not enough. No event log format uses entities.
"""

from __future__ import annotations

from pathlib import Path
from typing import BinaryIO

from lxml import etree  # pyright: ignore[reportAttributeAccessIssue]


class XmlEntitiesError(ValueError):
    """The document type declares entities."""

    def __init__(self) -> None:
        super().__init__("The XML file defines its own entities, which is not supported.")


def refuse_entities(source: Path | BinaryIO, *, encoding: str | None = None) -> None:
    """Raise :class:`XmlEntitiesError` if *source* declares entities. Reads up to the first
    element and resolves nothing; an external document type is never loaded.

    ``encoding`` must be what the actual reader forces, if it forces one (pm4py: UTF-8).
    Otherwise a false ``encoding="..."`` in the file makes the two see different documents.
    XML that cannot be read here raises ``XMLSyntaxError`` for the same reason: it must not
    get to a parser that is more tolerant. A file object is rewound.
    """
    handle = source.open("rb") if isinstance(source, Path) else source
    try:
        for _event, root in etree.iterparse(
            handle, events=("start",), resolve_entities=False, encoding=encoding
        ):
            dtd = root.getroottree().docinfo.internalDTD
            if dtd is not None and next(dtd.iterentities(), None) is not None:
                raise XmlEntitiesError
            break
    finally:
        if isinstance(source, Path):
            handle.close()
        else:
            handle.seek(0)
