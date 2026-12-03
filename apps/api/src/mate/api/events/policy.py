"""Topic policy, in one place (03-bus §3.1, §4.1)."""

from __future__ import annotations

EPHEMERAL_PATTERNS: tuple[str, ...] = ("job.progress", "module.log.*")
CONTROL_PREFIX = "_ctl."
INTERNAL_PREFIX = "_"
TERMINAL_JOB_TOPICS: frozenset[str] = frozenset({"job.completed", "job.failed", "job.cancelled"})
# Sent to CLUSTER subscribers when the replay cursor space changed (new epoch).
RESET_TOPIC = "_bus.reset"


def topic_matches(pattern: str, topic: str) -> bool:
    """Whether subscription ``pattern`` matches concrete ``topic``.

    Segments are dot-separated. ``*`` matches one segment, ``**`` the rest, and
    a pattern is a prefix match (``job.*`` matches ``job.queued`` and
    ``job.queued.x``). The only matcher: the bus fan-out, replay filtering and
    the module loader's subscriber index all call this.
    """
    if pattern in ("*", "**"):
        return True
    p_segs = pattern.split(".")
    t_segs = topic.split(".")
    for idx, seg in enumerate(p_segs):
        if seg == "**":
            return True
        if idx >= len(t_segs):
            return False
        if seg == "*":
            continue
        if seg != t_segs[idx]:
            return False
    return len(t_segs) >= len(p_segs)


def is_internal(topic: str) -> bool:
    """Never serialised to a browser or handed to a module."""
    return topic.startswith(INTERNAL_PREFIX)


def is_control(topic: str) -> bool:
    return topic.startswith(CONTROL_PREFIX)


def is_ephemeral(topic: str) -> bool:
    return any(topic_matches(p, topic) for p in EPHEMERAL_PATTERNS)


def is_durable(topic: str) -> bool:
    """Gets a commit-ordered id and is replayable."""
    return not is_internal(topic) and not is_ephemeral(topic)
