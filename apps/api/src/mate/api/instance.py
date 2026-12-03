"""Process identity for HA bookkeeping (01-foundation §4.1).

``instance_id()`` is the one identity every HA table and the Postgres
``application_name`` use: job claims, worker heartbeats, bus origins, tick and
leader holders, storage generations. It is unique per process (a restarted
container gets a new one, so a fenced old process can never pass as the new one)
and fits the ``String(64)`` identity columns.
"""

from __future__ import annotations

import functools
import os
import re
import secrets
import socket

_MAX_LEN = 64
_VALID = re.compile(r"[A-Za-z0-9._:/-]{1,64}")


def pod_name() -> str:
    """``POD_NAME`` (downward API), else ``HOSTNAME``, else the host name."""
    return os.environ.get("POD_NAME") or os.environ.get("HOSTNAME") or socket.gethostname()


@functools.cache
def instance_id() -> str:
    """Stable for the life of this process, unique across restarts, at most 64 chars.

    ``MATE_INSTANCE_ID`` overrides it (tests, the multi-process harness); it must be
    1-64 characters of ``[A-Za-z0-9._:/-]``. Otherwise ``<pod name[:50]>/<12 hex>``.
    """
    override = os.environ.get("MATE_INSTANCE_ID")
    if override is not None:
        if not _VALID.fullmatch(override):
            raise ValueError(
                f"MATE_INSTANCE_ID must be 1-{_MAX_LEN} chars of [A-Za-z0-9._:/-], got {override!r}"
            )
        return override
    return f"{pod_name()[:50]}/{secrets.token_hex(6)}"


def application_name(kind: str) -> str:
    """Postgres ``application_name`` for a connection of ``kind`` (``app``, ``alembic``, ...).

    ``kind:<instance id>``, cut to Postgres' 63-byte limit; the harness matches the id
    as a suffix to terminate every pool of one instance.
    """
    return f"{kind}:{instance_id()}"[:63]
