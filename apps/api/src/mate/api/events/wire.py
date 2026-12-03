"""JSON normalisation shared by every wire path (03-bus §3.3.3)."""

from __future__ import annotations

import json
import re
from datetime import datetime
from typing import Any

from mate.api.schemas.common import utc_isoformat

_SURROGATE = re.compile("[\ud800-\udfff]")


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        # Naive datetimes are UTC platform-wide; serialise with the offset.
        return utc_isoformat(value)
    return str(value)


def wire_json(payload: Any) -> str:
    """Compact JSON that is always valid UTF-8.

    A lone surrogate (from a lossy decode, or a subprocess module's JSON-RPC
    `\\udXXX` escape) cannot be encoded: it would fail every NOTIFY, row write
    and SSE frame that carries it, so it becomes U+FFFD here."""
    body = json.dumps(payload, default=json_default, separators=(",", ":"), ensure_ascii=False)
    if not body.isascii():
        try:
            body.encode("utf-8")
        except UnicodeEncodeError:
            body = _SURROGATE.sub("\ufffd", body)
    return body
