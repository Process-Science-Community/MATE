"""JSON normalisation shared by every wire path (03-bus §3.3.3)."""

from __future__ import annotations

import json
from datetime import datetime
from typing import Any

from mate.api.schemas.common import utc_isoformat


def json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        # Naive datetimes are UTC platform-wide; serialise with the offset.
        return utc_isoformat(value)
    return str(value)


def wire_json(payload: Any) -> str:
    return json.dumps(payload, default=json_default, separators=(",", ":"), ensure_ascii=False)
