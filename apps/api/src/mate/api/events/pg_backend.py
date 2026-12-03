"""Postgres bus backend, publisher half (03-bus §3.3, step B3).

- `write_in_tx`: durable events are written inside the caller's transaction,
  as its last statements, under `LockNs.BUS_COMMIT` so id order equals commit
  order; each gets a NOTIFY on `mate_bus` in the same transaction.
- `enqueue`: everything published with `publish()`/`broadcast()` goes to an
  in-memory outbox; one writer task flushes it in batches (durable rows +
  NOTIFY for each, order preserved). A DB outage never blocks or raises into a
  publisher: the batch is retried with backoff, stale ephemeral events are shed
  first, and a full outbox drops ephemeral events before durable ones.
- Wire limits: durable payloads above `BUS_MAX_PAYLOAD_BYTES` are stored
  truncated; NOTIFY bodies above `BUS_NOTIFY_INLINE_MAX_BYTES` carry a row
  reference (durable) or are truncated/dropped (ephemeral, control).
- `job.progress` is coalesced per job and `module.log.*` rate-limited per
  (module, user), on the wire only: local subscribers still see every tick.

Listener half (03-bus §3.4, step B4): with a `PgListener`, the backend
subscribes to `mate_bus` and a single dispatcher task delivers other
instances' events to CLUSTER subscribers in id order (row references are
fetched; ids at or below `last_seen_id` are dropped). After every reconnect it
backfills: same epoch -> `id > last_seen_id`; new epoch (failover, restore) ->
a created_at window around the outage, deduplicated by uid, then `_bus.reset`.
Every Postgres-only SQL string of the bus lives in this module (03-bus §6).
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import random
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from mate.api.db.ha_ids import Channel, LockNs, lock_args
from mate.api.db.listen import PgListener, Subscription
from mate.api.events.policy import (
    TERMINAL_JOB_TOPICS,
    is_control,
    is_durable,
    topic_matches,
)
from mate.api.events.types import BusHealth, Cursor, EventEnvelope
from mate.api.events.wire import wire_json
from mate.api.instance import instance_id

if TYPE_CHECKING:
    from mate.api.events.bus import EventBus

log = structlog.get_logger(__name__)

WIRE_VERSION = 1
_RESERVED_KEYS = ("user_id", "log_id", "id")
_SCALAR_KEEP_MAX_BYTES = 1024
_PROGRESS_MESSAGE_MAX = 512
_EPHEMERAL_MAX_AGE_S = 5.0
_BACKOFF_FIRST_S = 0.25
_BACKOFF_MAX_S = 5.0
_TERMINAL_LRU_SIZE = 10_000
_TERMINAL_LRU_TTL_S = 600.0
_LOG_RATE_PER_S = 50.0
_LOG_BURST = 200.0

_EPOCH_SQL = text(
    "SELECT left(md5(pg_postmaster_start_time()::text || ':' || "
    "(SELECT oid FROM pg_database WHERE datname = current_database())::text), 12)"
)
_LOCK_CLAUSE, _LOCK_PARAMS = lock_args(LockNs.BUS_COMMIT, None)
_LOCK_SQL = text(f"SELECT pg_advisory_xact_lock{_LOCK_CLAUSE}")
_INSERT_SQL = text(
    "INSERT INTO bus_events (uid, topic, user_id, payload, origin, created_at) "
    "VALUES (CAST(:uid AS uuid), :topic, :user_id, CAST(:payload AS jsonb), :origin, "
    "timezone('UTC', statement_timestamp())) RETURNING id"
)
_NOTIFY_SQL = text("SELECT pg_notify(:channel, :body)")
_REPLAY_SQL = text(
    "SELECT id, uid::text AS uid, topic, payload::text AS payload, origin, "
    "extract(epoch FROM created_at)::float8 AS ts "
    "FROM bus_events WHERE user_id = :user_id AND id > :after ORDER BY id LIMIT :limit"
)
_LOW_WATERMARK_SQL = text("SELECT low_watermark FROM bus_meta WHERE id = 1")
# Never below the low watermark: once retention has emptied the table, max(id)
# would fall to 0 and every valid cursor would look like it is from the future.
_HEAD_SQL = text(
    "SELECT GREATEST((SELECT coalesce(max(id), 0) FROM bus_events), "
    "(SELECT coalesce(max(low_watermark), 0) FROM bus_meta))"
)
_ROW_COLUMNS = (
    "id, uid::text AS uid, topic, payload::text AS payload, origin, "
    "extract(epoch FROM created_at)::float8 AS ts"
)
_ROW_SQL = text(f"SELECT {_ROW_COLUMNS} FROM bus_events WHERE id = :id")
_BACKFILL_SQL = text(
    f"SELECT {_ROW_COLUMNS} FROM bus_events WHERE id > :after ORDER BY id LIMIT :limit"
)
_WINDOW_SQL = text(
    f"SELECT {_ROW_COLUMNS} FROM bus_events WHERE created_at >= "
    "timezone('UTC', statement_timestamp()) - make_interval(secs => :window_s) ORDER BY id"
)
# Retention (03-bus B5): every instance runs it; SKIP LOCKED keeps concurrent
# runs disjoint and GREATEST keeps the watermark monotonic, so no leader is needed.
_RETENTION_BATCH = 5000
_RETENTION_SQL = text(
    "WITH doomed AS (SELECT id FROM bus_events WHERE created_at < "
    "timezone('UTC', statement_timestamp()) - make_interval(mins => :minutes) "
    "ORDER BY id LIMIT :batch FOR UPDATE SKIP LOCKED) "
    "DELETE FROM bus_events WHERE id IN (SELECT id FROM doomed) RETURNING id"
)
_RAISE_WATERMARK_SQL = text(
    "UPDATE bus_meta SET low_watermark = GREATEST(low_watermark, :upto) WHERE id = 1"
)
_BACKFILL_PAGE = 5000
_RECENT_UIDS = 20_000
_WINDOW_MARGIN_S = 10.0
_ALIVE_TICK_S = 1.0

EpochFn = Callable[[AsyncConnection], Awaitable[str]]


async def default_epoch(conn: AsyncConnection) -> str:
    """Identity of the primary incarnation + database (03-bus §3.4): changes on
    failover/restart (postmaster start time) and on a restored database (oid)."""
    return str((await conn.execute(_EPOCH_SQL)).scalar_one())


class _RecentUids:
    """The last N uids published or delivered here (dedupe across epochs)."""

    def __init__(self, size: int = _RECENT_UIDS) -> None:
        self._order: deque[str] = deque()
        self._set: set[str] = set()
        self._size = size

    def add(self, uid: str | None) -> None:
        if not uid or uid in self._set:
            return
        self._order.append(uid)
        self._set.add(uid)
        if len(self._order) > self._size:
            self._set.discard(self._order.popleft())

    def __contains__(self, uid: object) -> bool:
        return uid in self._set


@dataclass(frozen=True)
class PgBusConfig:
    max_payload_bytes: int = 262_144
    notify_inline_max_bytes: int = 7_500
    outbox_max: int = 10_000
    outbox_batch: int = 100
    outbox_flush_ms: int = 20
    progress_min_interval_ms: int = 250
    retention_minutes: int = 60
    retention_every_s: float = 60.0


def _kind(topic: str) -> str:
    if is_control(topic):
        return "c"
    return "d" if is_durable(topic) else "e"


def _strip_nul(value: Any) -> Any:
    if isinstance(value, str):
        return value.replace("\x00", "\ufffd")
    if isinstance(value, dict):
        return {_strip_nul(k): _strip_nul(v) for k, v in value.items()}  # pyright: ignore[reportUnknownVariableType]
    if isinstance(value, list | tuple):
        return [_strip_nul(v) for v in value]  # pyright: ignore[reportUnknownVariableType]
    return value


def _is_poison(exc: BaseException) -> bool:
    """A deterministic data/integrity error (SQLSTATE class 22/23, or a value
    the driver cannot encode): retrying the same event can never succeed,
    unlike a connection failure."""
    seen: BaseException | None = exc
    while seen is not None:
        if isinstance(seen, UnicodeError):
            return True
        seen = seen.__cause__ or seen.__context__
    orig = getattr(exc, "orig", None)
    state = getattr(orig, "sqlstate", None) or getattr(exc, "sqlstate", None)
    return isinstance(state, str) and state[:2] in ("22", "23")


def stored_payload(topic: str, payload: dict[str, Any], max_bytes: int) -> str:
    """The JSON stored in `bus_events.payload`: wire-normalised, size-capped.

    Above `max_bytes` the payload is replaced by a marker that keeps the
    routing keys and small scalar top-level fields, so consumers can still
    route and re-read state; it never raises into the publisher.
    """
    body = wire_json(payload)
    if "\\u0000" in body:
        # jsonb rejects NUL (22P05); text from a parsed binary upload can carry it.
        payload = _strip_nul(payload)
        body = wire_json(payload)
    size = len(body.encode())
    if size <= max_bytes:
        return body
    kept: dict[str, Any] = {"_truncated": True, "_bytes": size}
    for key, value in payload.items():
        small_scalar = (isinstance(value, str | int | float | bool) or value is None) and len(
            wire_json(value).encode()
        ) <= _SCALAR_KEEP_MAX_BYTES
        if key in _RESERVED_KEYS or small_scalar:
            kept[key] = value
    log.warning("event_bus.payload_truncated", topic=topic, bytes=size)
    return wire_json(kept)


def notify_body(env: EventEnvelope, payload_json: str | None, inline_max: int) -> str | None:
    """The NOTIFY body for `env` (03-bus §3.3.3), or None when it cannot be sent.

    `payload_json` is the stored payload for durable events (None otherwise).
    """
    kind = _kind(env.topic)
    owner = env.payload.get("user_id")
    head: dict[str, Any] = {
        "v": WIRE_VERSION,
        "k": kind,
        "x": env.uid,
        "o": env.origin,
        "t": env.topic,
        "u": owner if isinstance(owner, str) else None,
        "ts": env.ts,
    }
    if env.id is not None:
        head["i"] = env.id
    prefix = wire_json(head)[:-1]  # without the closing brace
    p = payload_json if payload_json is not None else wire_json(env.payload)
    body = f'{prefix},"p":{p}}}'
    if len(body.encode()) <= inline_max:
        return body
    if kind == "d":
        return f'{prefix},"r":1}}'  # listener fetches the row by id
    # Ephemeral / control: shrink the known-large fields, else drop.
    shrunk = dict(env.payload)
    if topic_matches("job.progress", env.topic) and isinstance(shrunk.get("message"), str):
        shrunk["message"] = shrunk["message"][:_PROGRESS_MESSAGE_MAX]
    if topic_matches("module.log.*", env.topic) and "fields" in shrunk:
        shrunk["fields"] = {"_truncated": True}
    body = f'{prefix},"p":{wire_json(shrunk)}}}'
    if len(body.encode()) <= inline_max:
        return body
    return None


async def _write_durable(
    conn: AsyncSession | AsyncConnection,
    envs: Sequence[EventEnvelope],
    *,
    epoch: str,
    cfg: PgBusConfig,
) -> tuple[list[EventEnvelope], int]:
    """Write `envs` in order inside the open transaction on `conn`.

    Durable events: lock (once), INSERT ... RETURNING id, NOTIFY. Others:
    NOTIFY only. Returns the envelopes (durable ones with ids) and how many
    NOTIFYs were dropped as oversized.
    """
    out: list[EventEnvelope] = []
    dropped = 0
    locked = False
    for env in envs:
        payload_json: str | None = None
        if is_durable(env.topic):
            if not locked:
                await conn.execute(_LOCK_SQL, _LOCK_PARAMS)
                locked = True
            payload_json = stored_payload(env.topic, env.payload, cfg.max_payload_bytes)
            owner = env.payload.get("user_id")
            row_id = (
                await conn.execute(
                    _INSERT_SQL,
                    {
                        "uid": env.uid or uuid.uuid4().hex,
                        "topic": env.topic,
                        "user_id": owner if isinstance(owner, str) else None,
                        "payload": payload_json,
                        "origin": env.origin or instance_id(),
                    },
                )
            ).scalar_one()
            env = dataclasses.replace(env, id=int(row_id), epoch=epoch)
        body = notify_body(env, payload_json, cfg.notify_inline_max_bytes)
        if body is None:
            dropped += 1
            log.warning("event_bus.notify_dropped", topic=env.topic)
        else:
            await conn.execute(_NOTIFY_SQL, {"channel": str(Channel.BUS), "body": body})
        out.append(env)
    return out, dropped


class _Wire:
    """Wire-only shaping of best-effort traffic: progress coalescing and
    module log rate limits (03-bus §3.3.5)."""

    def __init__(self, backend: PostgresBackend, min_interval_s: float) -> None:
        self._backend = backend
        self._min_interval_s = min_interval_s
        # job id -> (last sent at, last sent stage)
        self._sent: dict[str, tuple[float, Any]] = {}
        self._pending: dict[str, EventEnvelope] = {}
        self._timers: dict[str, asyncio.TimerHandle] = {}
        self._terminal: OrderedDict[str, float] = OrderedDict()
        self._buckets: dict[tuple[str, str], tuple[float, float]] = {}

    def _is_terminal(self, job_id: str, now: float) -> bool:
        seen = self._terminal.get(job_id)
        if seen is None:
            return False
        if now - seen > _TERMINAL_LRU_TTL_S:
            del self._terminal[job_id]
            return False
        return True

    def offer(self, env: EventEnvelope) -> None:
        now = time.monotonic()
        if env.topic in TERMINAL_JOB_TOPICS:
            job_id = env.payload.get("id")
            if isinstance(job_id, str):
                self._pending.pop(job_id, None)
                timer = self._timers.pop(job_id, None)
                if timer is not None:
                    timer.cancel()
                self._sent.pop(job_id, None)
                self._terminal[job_id] = now
                self._terminal.move_to_end(job_id)
                while len(self._terminal) > _TERMINAL_LRU_SIZE:
                    self._terminal.popitem(last=False)
            self._backend.push(env)
            return
        if topic_matches("job.progress", env.topic):
            self._offer_progress(env, now)
            return
        if topic_matches("module.log.*", env.topic) and not self._log_allowed(env, now):
            self._backend.count_drop("module_log_rate")
            return
        self._backend.push(env)

    def _offer_progress(self, env: EventEnvelope, now: float) -> None:
        job_id = env.payload.get("id")
        if not isinstance(job_id, str):
            self._backend.push(env)
            return
        if self._is_terminal(job_id, now):
            return  # a late tick must never follow the terminal frame
        last = self._sent.get(job_id)
        stage = env.payload.get("stage")
        if last is None or last[1] != stage or now - last[0] >= self._min_interval_s:
            self._send_progress(job_id, env, now)
            return
        self._pending[job_id] = env  # latest value wins
        if job_id not in self._timers:
            delay = max(0.0, last[0] + self._min_interval_s - now)
            loop = asyncio.get_running_loop()
            self._timers[job_id] = loop.call_later(delay, self._flush_progress, job_id)

    def _send_progress(self, job_id: str, env: EventEnvelope, now: float) -> None:
        self._sent[job_id] = (now, env.payload.get("stage"))
        self._pending.pop(job_id, None)
        timer = self._timers.pop(job_id, None)
        if timer is not None:
            timer.cancel()
        self._backend.push(env)

    def _flush_progress(self, job_id: str) -> None:
        self._timers.pop(job_id, None)
        env = self._pending.pop(job_id, None)
        if env is not None:
            self._send_progress(job_id, env, time.monotonic())

    def _log_allowed(self, env: EventEnvelope, now: float) -> bool:
        key = (str(env.payload.get("module_id")), str(env.payload.get("user_id")))
        tokens, at = self._buckets.get(key, (_LOG_BURST, now))
        tokens = min(_LOG_BURST, tokens + (now - at) * _LOG_RATE_PER_S)
        if tokens < 1.0:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1.0, now)
        return True

    def close(self) -> None:
        for timer in self._timers.values():
            timer.cancel()
        self._timers.clear()
        # Trailing values still go out with the final flush.
        for env in self._pending.values():
            self._backend.push(env)
        self._pending.clear()


class PostgresBackend:
    name = "postgres"

    def __init__(
        self,
        engine: AsyncEngine,
        cfg: PgBusConfig | None = None,
        *,
        listener: PgListener | None = None,
        instance: str | None = None,
        epoch_fn: EpochFn = default_epoch,
    ) -> None:
        self._engine = engine
        self._cfg = cfg or PgBusConfig()
        self.instance = instance or instance_id()
        self._epoch_fn = epoch_fn
        self._epoch = "pending"
        self._listener = listener
        self._sub: Subscription | None = None
        self._dispatcher: asyncio.Task[None] | None = None
        self._alive: asyncio.Task[None] | None = None
        self._retention: asyncio.Task[None] | None = None
        self.retention_deleted = 0
        self._recv_lock = asyncio.Lock()
        self._last_seen: int | None = None  # None until the first LISTEN + head read
        self._alive_at = time.monotonic()
        self._was_down = False  # the alive watcher saw LISTEN down since the last backfill
        self._gap = False  # a backfill is owed (failed fetch or backfill)
        self._recent = _RecentUids()  # uids delivered to CLUSTER subscribers here
        self.delivered = 0
        self.backfilled = 0
        self.epoch_changes = 0
        self._outbox: deque[EventEnvelope] = deque()
        self._wake = asyncio.Event()
        self._full = asyncio.Event()
        self._writer: asyncio.Task[None] | None = None
        self._stopping = False
        self._wire = _Wire(self, self._cfg.progress_min_interval_ms / 1000)
        self._bus: EventBus | None = None
        self.dropped: dict[str, int] = {}
        self.notify_dropped = 0
        self.flush_failures = 0
        self.last_batch_size = 0
        self._isolate = 0  # flush one event at a time for this many events

    # ---------------------------------------------------------------- state

    @property
    def epoch(self) -> str:
        return self._epoch

    @property
    def cluster_via_listener(self) -> bool:
        """Durable events reach CLUSTER subscribers through the listener only
        (in commit order, with ids), never at publish time."""
        return self._listener is not None

    @property
    def outbox_depth(self) -> int:
        return len(self._outbox)

    def health(self) -> BusHealth:
        return BusHealth(
            backend=self.name,
            epoch=self._epoch,
            instance_id=self.instance,
            subscribers=self._bus.subscriber_count if self._bus is not None else 0,
            listener_up=self._listener.connected if self._listener is not None else None,
            outbox_depth=len(self._outbox),
            outbox_dropped=sum(self.dropped.values()),
        )

    def count_drop(self, kind: str) -> None:
        self.dropped[kind] = self.dropped.get(kind, 0) + 1

    # ------------------------------------------------------------ lifecycle

    async def _load_epoch(self) -> None:
        async with self._engine.connect() as conn:
            self._epoch = await self._epoch_fn(conn)

    async def start(self, bus: EventBus) -> None:
        self._bus = bus
        self._stopping = False
        try:
            await asyncio.wait_for(self._load_epoch(), 10)
        except Exception as exc:  # never fail boot over the bus; the writer retries
            log.warning("event_bus.epoch_unavailable", error=repr(exc))
        if self._writer is None:
            self._writer = asyncio.create_task(self._run_writer(), name="bus-outbox-writer")
        if self._retention is None and self._cfg.retention_every_s > 0:
            self._retention = asyncio.create_task(self._run_retention(), name="bus-retention")
        if self._listener is not None and self._sub is None:
            self._sub = self._listener.subscribe(Channel.BUS)
            self._listener.on_reconnect(self._on_reconnect)
            self._dispatcher = asyncio.create_task(self._run_dispatcher(), name="bus-dispatcher")
            self._alive = asyncio.create_task(self._watch_alive(), name="bus-listener-alive")

    async def stop(self, *, drain_s: float) -> None:
        for task in (self._dispatcher, self._alive, self._retention):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
        self._dispatcher = self._alive = self._retention = None
        if self._sub is not None:
            self._sub.close()
            self._sub = None
        self._wire.close()
        self._stopping = True
        self._wake.set()
        self._full.set()
        writer, self._writer = self._writer, None
        if writer is not None:
            try:
                await asyncio.wait_for(asyncio.shield(writer), drain_s)
            except TimeoutError:
                writer.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await writer
        if self._outbox:
            log.error("event_bus.outbox_unflushed", events=len(self._outbox))
            for env in self._outbox:
                self.count_drop("durable" if is_durable(env.topic) else "ephemeral")
            self._outbox.clear()
        self._bus = None

    # -------------------------------------------------------------- publish

    def stamp(self, env: EventEnvelope) -> EventEnvelope:
        return env  # ids are assigned by the database at write time

    def enqueue(self, env: EventEnvelope) -> None:
        if env.id is not None:
            return  # already written in the caller's transaction
        try:
            self._wire.offer(env)
        except Exception:  # never raise into a publisher
            log.exception("event_bus.enqueue_failed", topic=env.topic)

    def push(self, env: EventEnvelope) -> None:
        """Append to the outbox (after wire shaping); bounded, never blocks."""
        if len(self._outbox) >= self._cfg.outbox_max:
            self._shed_for_space()
        self._outbox.append(env)
        self._wake.set()
        if len(self._outbox) >= self._cfg.outbox_batch:
            self._full.set()

    def _shed_for_space(self) -> None:
        for i, queued in enumerate(self._outbox):
            if not is_durable(queued.topic):
                del self._outbox[i]
                self.count_drop("ephemeral")
                return
        dropped = self._outbox.popleft()
        self.count_drop("durable")
        log.error("event_bus.outbox_overflow", topic=dropped.topic, depth=len(self._outbox))

    def _shed_stale_ephemeral(self) -> None:
        cutoff = time.time() - _EPHEMERAL_MAX_AGE_S
        kept = deque(e for e in self._outbox if is_durable(e.topic) or e.ts >= cutoff)
        shed = len(self._outbox) - len(kept)
        if shed:
            self._outbox = kept
            self.dropped["ephemeral"] = self.dropped.get("ephemeral", 0) + shed

    async def write_in_tx(
        self, session: AsyncSession, envs: Sequence[EventEnvelope]
    ) -> list[EventEnvelope]:
        written, dropped = await _write_durable(session, envs, epoch=self._epoch, cfg=self._cfg)
        self.notify_dropped += dropped
        return written

    # --------------------------------------------------------------- writer

    async def _flush_once(self) -> None:
        # Take the batch out first: publishers keep appending (and shedding)
        # while it is in flight. On failure it goes back to the front, in order.
        size = 1 if self._isolate else self._cfg.outbox_batch
        batch = [self._outbox.popleft() for _ in range(min(size, len(self._outbox)))]
        self.last_batch_size = len(batch)
        try:
            async with self._engine.begin() as conn:
                if self._epoch == "pending":
                    self._epoch = await self._epoch_fn(conn)
                _, dropped = await _write_durable(conn, batch, epoch=self._epoch, cfg=self._cfg)
        except BaseException:
            self._outbox.extendleft(reversed(batch))
            raise
        self.notify_dropped += dropped
        if self._isolate:
            self._isolate -= 1

    async def _run_writer(self) -> None:
        attempt = 0
        while True:
            if not self._outbox:
                if self._stopping:
                    return
                self._wake.clear()
                await self._wake.wait()
                continue
            if len(self._outbox) < self._cfg.outbox_batch and not self._stopping:
                self._full.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._full.wait(), self._cfg.outbox_flush_ms / 1000)
            try:
                await self._flush_once()
                attempt = 0
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if _is_poison(exc):
                    if self.last_batch_size > 1:
                        # Find the bad event: flush this batch one event at a time.
                        self._isolate = self.last_batch_size
                    else:
                        poison = self._outbox.popleft()
                        self._isolate = max(0, self._isolate - 1)
                        self.count_drop("poison")
                        log.error(
                            "event_bus.outbox_poison_dropped", topic=poison.topic, error=repr(exc)
                        )
                    continue
                self.flush_failures += 1
                delay = random.uniform(0, min(_BACKOFF_MAX_S, _BACKOFF_FIRST_S * 2**attempt))
                attempt += 1
                log.warning(
                    "event_bus.outbox_flush_failed",
                    error=repr(exc),
                    depth=len(self._outbox),
                    retry_in_s=round(delay, 2),
                )
                self._shed_stale_ephemeral()
                if self._stopping:
                    return  # stop() accounts for what is left
                await asyncio.sleep(delay)

    # ------------------------------------------------------------ retention

    async def run_retention(self) -> int:
        """Delete durable events older than the retention window and raise the
        low watermark past them (one transaction per batch, so a replay never
        sees rows gone without the watermark that makes it reset). Returns the
        number of rows deleted."""
        total = 0
        while True:
            async with self._engine.begin() as conn:
                ids = (
                    (
                        await conn.execute(
                            _RETENTION_SQL,
                            {"minutes": self._cfg.retention_minutes, "batch": _RETENTION_BATCH},
                        )
                    )
                    .scalars()
                    .all()
                )
                if ids:
                    await conn.execute(_RAISE_WATERMARK_SQL, {"upto": max(int(i) for i in ids)})
            total += len(ids)
            if len(ids) < _RETENTION_BATCH:
                break
        self.retention_deleted += total
        if total:
            log.info("event_bus.retention", deleted=total)
        return total

    async def _run_retention(self) -> None:
        while True:
            await asyncio.sleep(self._cfg.retention_every_s * random.uniform(0.5, 1.0))
            try:
                await self.run_retention()
            except Exception as exc:  # DB down: the next round catches up
                log.warning("event_bus.retention_failed", error=repr(exc))

    # --------------------------------------------------------------- replay

    async def replay(
        self, *, user_id: str, after: Cursor | None, limit: int
    ) -> tuple[list[EventEnvelope], bool, int]:
        async with self._engine.connect() as conn:
            head = int((await conn.execute(_HEAD_SQL)).scalar_one())
            if after is None:
                return [], False, head
            if after.id > head:
                return [], True, head
            rows = (
                await conn.execute(
                    _REPLAY_SQL, {"user_id": user_id, "after": after.id, "limit": limit + 1}
                )
            ).all()
            # The watermark is read AFTER the rows (each statement has its own
            # snapshot): retention deleting rows the read above missed has then
            # committed its watermark too, and the cursor below it resets.
            low = int((await conn.execute(_LOW_WATERMARK_SQL)).scalar_one_or_none() or 0)
        if after.id < low or len(rows) > limit:
            return [], True, head
        events = [
            EventEnvelope(
                topic=r.topic,
                payload=json.loads(r.payload),
                ts=float(r.ts),
                id=int(r.id),
                epoch=self._epoch,
                origin=r.origin,
                uid=r.uid.replace("-", ""),
            )
            for r in rows
        ]
        return events, False, head

    # ------------------------------------------------------------- listener

    def _row_env(self, row: Any) -> EventEnvelope:
        return EventEnvelope(
            topic=row.topic,
            payload=json.loads(row.payload),
            ts=float(row.ts),
            id=int(row.id),
            epoch=self._epoch,
            origin=row.origin,
            uid=row.uid.replace("-", ""),
        )

    def _deliver(self, env: EventEnvelope) -> None:
        self._recent.add(env.uid)
        if self._bus is not None:
            self._bus.deliver_remote(env)
            self.delivered += 1

    async def _watch_alive(self) -> None:
        """Track the outage window an epoch-change backfill must cover, and
        retry a backfill that failed (`_gap`).

        `_alive_at` is the last tick the LISTEN connection was known up. Once a
        tick has seen it down, it is not refreshed again until a backfill has
        succeeded: the reconnect callback may run after a tick already sees the
        new connection, and must still measure the whole outage."""
        assert self._listener is not None
        while True:
            if self._listener.connected:
                if not self._was_down:
                    self._alive_at = time.monotonic()
                if self._gap and self._last_seen is not None:
                    async with self._recv_lock:
                        if self._gap:
                            await self._try_backfill()
            else:
                self._was_down = True
            await asyncio.sleep(_ALIVE_TICK_S)

    async def _init_cursor(self) -> None:
        attempt = 0
        while True:
            try:
                async with self._engine.connect() as conn:
                    head = int((await conn.execute(_HEAD_SQL)).scalar_one())
                    self._epoch = await self._epoch_fn(conn)
                self._last_seen = head
                log.info("event_bus.listener_connected", epoch=self._epoch, last_seen_id=head)
                return
            except Exception as exc:
                delay = random.uniform(0, min(_BACKOFF_MAX_S, _BACKOFF_FIRST_S * 2**attempt))
                attempt += 1
                log.warning("event_bus.listener_init_failed", error=repr(exc))
                await asyncio.sleep(delay)

    async def _run_dispatcher(self) -> None:
        sub = self._sub
        assert sub is not None
        await sub.ready()
        async with self._recv_lock:
            # A fresh instance has no subscriber that needs history (SSE replay
            # serves clients): start from the current head.
            await self._init_cursor()
        async for raw in sub:
            async with self._recv_lock:
                try:
                    await self._handle(raw)
                except Exception:
                    log.exception("event_bus.dispatch_failed")

    async def _handle(self, raw: str) -> None:
        """One NOTIFY, in commit order (the single LISTEN connection delivers
        them in the order their transactions committed).

        Durable events reach this instance's CLUSTER subscribers only through
        here, its own included (`cluster_via_listener`): ids then arrive in
        order, with their id, whichever pod raised them."""
        try:
            body: dict[str, Any] = json.loads(raw)
        except ValueError:
            log.warning("event_bus.notify_unparseable")
            return
        if int(body.get("v", 0)) > WIRE_VERSION:
            log.warning("event_bus.notify_unknown_version", v=body.get("v"))
            return
        kind, origin = body.get("k"), body.get("o")
        if kind == "d":
            if self._gap:
                await self._try_backfill()  # deliver what was missed first
            event_id = int(body["i"])
            if self._last_seen is not None and event_id <= self._last_seen:
                return  # already backfilled
            uid = body.get("x")
            if isinstance(uid, str) and uid in self._recent:
                self._advance(event_id)  # delivered by a window backfill
                return
            if body.get("r"):
                try:
                    async with self._engine.connect() as conn:
                        row = (await conn.execute(_ROW_SQL, {"id": event_id})).one_or_none()
                except Exception as exc:
                    # Keep the cursor before this event: a backfill fetches it.
                    self._gap = True
                    log.warning("event_bus.row_fetch_failed", id=event_id, error=repr(exc))
                    return
                if row is not None:  # None: removed by retention already
                    self._deliver(self._row_env(row))
                self._advance(event_id)
                return
            payload = body.get("p")
            if isinstance(payload, dict):
                self._deliver(
                    EventEnvelope(
                        topic=str(body["t"]),
                        payload=payload,  # pyright: ignore[reportUnknownArgumentType]
                        ts=float(body.get("ts") or time.time()),
                        id=event_id,
                        epoch=self._epoch,
                        origin=origin,
                        uid=uid if isinstance(uid, str) else None,
                    )
                )
            self._advance(event_id)
        elif kind in ("e", "c"):
            if origin == self.instance:
                return  # the origin delivered it locally (publish / broadcast)
            payload = body.get("p")
            if isinstance(payload, dict):
                self._deliver(
                    EventEnvelope(
                        topic=str(body["t"]),
                        payload=payload,  # pyright: ignore[reportUnknownArgumentType]
                        ts=float(body.get("ts") or time.time()),
                        origin=origin,
                        uid=body.get("x"),
                    )
                )

    def _advance(self, event_id: int) -> None:
        # While a gap is open the cursor stays before it; events delivered
        # meanwhile are skipped by uid when the backfill reaches them.
        if not self._gap:
            self._last_seen = event_id

    async def _on_reconnect(self) -> None:
        """Backfill what was committed while the LISTEN connection was down."""
        if self._bus is None or self._last_seen is None:
            return
        async with self._recv_lock:
            await self._try_backfill()

    async def _try_backfill(self) -> None:
        """Run a backfill (caller holds `_recv_lock`). On failure the gap stays
        open and is retried by the next NOTIFY or the alive watcher."""
        try:
            await self._backfill()
        except Exception as exc:
            self._gap = True
            log.warning("event_bus.backfill_failed", error=repr(exc))
            return
        self._gap = False
        self._was_down = False
        self._alive_at = time.monotonic()

    async def _backfill(self) -> None:
        assert self._last_seen is not None
        outage_s = time.monotonic() - self._alive_at
        async with self._engine.connect() as conn:
            epoch_now = await self._epoch_fn(conn)
            if epoch_now == self._epoch:
                count = 0
                last = self._last_seen
                while True:
                    rows = (
                        await conn.execute(_BACKFILL_SQL, {"after": last, "limit": _BACKFILL_PAGE})
                    ).all()
                    for row in rows:
                        last = int(row.id)
                        env = self._row_env(row)
                        if env.uid not in self._recent:
                            self._deliver(env)
                            count += 1
                    if len(rows) < _BACKFILL_PAGE:
                        break
                self._last_seen = last
                self.backfilled += count
                log.info("event_bus.backfill", events=count, last_seen_id=last)
                return
            # Failover / restore: ids may have regressed or advanced. Deliver what
            # was committed around the outage that this instance has not seen.
            # Head first: a row committed after it is in the window (delivered,
            # then skipped by uid when its NOTIFY arrives) or arrives live.
            head = int((await conn.execute(_HEAD_SQL)).scalar_one())
            rows = (
                await conn.execute(_WINDOW_SQL, {"window_s": outage_s + _WINDOW_MARGIN_S})
            ).all()
        self._epoch = epoch_now
        count = 0
        for row in rows:
            env = self._row_env(row)
            if env.uid not in self._recent:
                self._deliver(env)
                count += 1
        self._last_seen = head
        self.backfilled += count
        self.epoch_changes += 1
        log.warning("event_bus.epoch_changed", epoch=epoch_now, head=head, backfilled=count)
        if self._bus is not None:
            self._bus.deliver_reset(epoch_now, head)
