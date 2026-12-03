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

The listener half (LISTEN, backfill, epoch changes) is step B4; until then this
backend delivers nothing from other instances. Every Postgres-only SQL string
of the bus lives in this module (03-bus §6).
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
from collections.abc import Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import structlog
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from mate.api.db.ha_ids import Channel, LockNs, lock_args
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
_HEAD_SQL = text("SELECT coalesce(max(id), 0) FROM bus_events")


@dataclass(frozen=True)
class PgBusConfig:
    max_payload_bytes: int = 262_144
    notify_inline_max_bytes: int = 7_500
    outbox_max: int = 10_000
    outbox_batch: int = 100
    outbox_flush_ms: int = 20
    progress_min_interval_ms: int = 250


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
    """A deterministic data/integrity error (SQLSTATE class 22/23): retrying the
    same event can never succeed, unlike a connection failure."""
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

    def __init__(self, engine: AsyncEngine, cfg: PgBusConfig | None = None) -> None:
        self._engine = engine
        self._cfg = cfg or PgBusConfig()
        self._epoch = "pending"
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
    def outbox_depth(self) -> int:
        return len(self._outbox)

    def health(self) -> BusHealth:
        return BusHealth(
            backend=self.name,
            epoch=self._epoch,
            instance_id=instance_id(),
            subscribers=self._bus.subscriber_count if self._bus is not None else 0,
            listener_up=None,  # B4
            outbox_depth=len(self._outbox),
            outbox_dropped=sum(self.dropped.values()),
        )

    def count_drop(self, kind: str) -> None:
        self.dropped[kind] = self.dropped.get(kind, 0) + 1

    # ------------------------------------------------------------ lifecycle

    async def _load_epoch(self) -> None:
        async with self._engine.connect() as conn:
            self._epoch = str((await conn.execute(_EPOCH_SQL)).scalar_one())

    async def start(self, bus: EventBus) -> None:
        self._bus = bus
        self._stopping = False
        try:
            await asyncio.wait_for(self._load_epoch(), 10)
        except Exception as exc:  # never fail boot over the bus; the writer retries
            log.warning("event_bus.epoch_unavailable", error=repr(exc))
        if self._writer is None:
            self._writer = asyncio.create_task(self._run_writer(), name="bus-outbox-writer")

    async def stop(self, *, drain_s: float) -> None:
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
                    self._epoch = str((await conn.execute(_EPOCH_SQL)).scalar_one())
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

    # --------------------------------------------------------------- replay

    async def replay(
        self, *, user_id: str, after: Cursor | None, limit: int
    ) -> tuple[list[EventEnvelope], bool, int]:
        async with self._engine.connect() as conn:
            head = int((await conn.execute(_HEAD_SQL)).scalar_one())
            if after is None:
                return [], False, head
            low = int((await conn.execute(_LOW_WATERMARK_SQL)).scalar_one_or_none() or 0)
            if after.id < low or after.id > head:
                return [], True, head
            rows = (
                await conn.execute(
                    _REPLAY_SQL, {"user_id": user_id, "after": after.id, "limit": limit + 1}
                )
            ).all()
        if len(rows) > limit:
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
