"""One JSON object per line for the standard library's loggers.

structlog already renders the platform's own events as JSON. Everything that logs
through :mod:`logging` (uvicorn, SQLAlchemy, httpx, the modules' libraries) came out as
free text between them, tracebacks spread over many lines.
"""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        line: dict[str, str] = {
            "event": record.getMessage(),
            "logger": record.name,
            "level": record.levelname.lower(),
            "timestamp": datetime.fromtimestamp(record.created, UTC).isoformat(),
        }
        if record.exc_info:
            line["exception"] = self.formatException(record.exc_info)
        return json.dumps(line, ensure_ascii=False)


def _not_a_health_check(record: logging.LogRecord) -> bool:
    """The probes ask every few seconds; their 200s would push real lines out of the
    rotated log. A failing check stays visible."""
    args = record.args
    if not isinstance(args, tuple) or len(args) < 5:
        return True
    return not (str(args[2]).startswith("/health") and args[4] == 200)


def configure_stdlib_logging(level: str) -> None:
    """Send every stdlib logger through :class:`JsonFormatter`.

    Called by the ``mate-api`` runner before the application is imported, with uvicorn's
    own logging setup switched off: whoever configures the root logger first wins."""
    handler = logging.StreamHandler()
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    root.handlers[:] = [handler]
    root.setLevel(level.upper())
    logging.getLogger("uvicorn.access").addFilter(_not_a_health_check)
    # One line per outgoing request at INFO, with the full URL.
    logging.getLogger("httpx").setLevel(logging.WARNING)
