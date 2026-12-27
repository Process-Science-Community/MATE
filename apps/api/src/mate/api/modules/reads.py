"""HTTP reads of module results: compute once, wait politely, say "busy" in time.

A module route answers from the module's result cache or computes on the spot. The second
kind can take a minute on a big log, so this module makes sure that

  - the same question asked twice at once is computed once (dashboards ask per card, a
    browser asks again after a reload). The answer goes to every request of the same user.
    Requests of other users (a shared dashboard) wait for the first one and then run their
    own handler, which finds the result in the cache: an answer never crosses accounts;
  - a request waits :data:`PATIENCE_S` for its turn and then gets a 503 with
    ``Retry-After``. The computation keeps its place in the queue, and the next try joins
    it. Once it is running, requests wait for it however long it takes;
  - a client that goes away or an error in a handler never leaves a slot taken. What only
    waits for its turn is dropped. What already runs goes on, because its result is cached,
    except a child process that nobody has waited for in :data:`UNATTENDED_CHILD_S` or that
    keeps its own user from the next computation: some miners would run for half an hour.

The turns themselves are `jobs/slots.py`. Only GET handlers come here: they may run without
anyone waiting and be shared. Any other method runs inside its request and is turned away
after the same time.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections import Counter
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import structlog
from fastapi import HTTPException

from mate.api.jobs.slots import ComputeTicket, PlatformBusyError

log = structlog.get_logger(__name__)

PATIENCE_S = 25.0
# How long a computation nobody waits for any more keeps its place in the queue, and how
# long its child process may go on.
ABANDONED_AFTER_S = 30.0
UNATTENDED_CHILD_S = 600.0
# How often a waiting request looks whether its client is still there. The server does not
# cancel a handler when the browser closes the connection.
CLIENT_CHECK_S = 5.0
RETRY_AFTER_S = 5

# What a second request may get as well. A Response object belongs to one request.
_SHAREABLE = (dict, list, str, int, float, bool, type(None))


# Whether the client of a request has closed its connection.
Gone = Callable[[], Awaitable[bool]]


class ClientGoneError(HTTPException):
    """Nobody is left to read the answer (the status is for the log only)."""

    def __init__(self) -> None:
        super().__init__(status_code=499, detail="Client closed the request.")


def busy_error() -> HTTPException:
    return HTTPException(
        status_code=503,
        detail=str(PlatformBusyError()),
        headers={"Retry-After": str(RETRY_AFTER_S)},
    )


def read_key(**parts: Any) -> str | None:
    """One key per question, ``None`` if a part has no plain JSON form (then the read is
    not shared). Hashed: the configuration in it can hold credentials."""
    try:
        return hashlib.sha256(json.dumps(parts, sort_keys=True).encode()).hexdigest()
    except (TypeError, ValueError):
        return None


@dataclass(eq=False)
class _Flight:
    user_id: str
    key: str
    ticket: ComputeTicket
    task: asyncio.Task[Any]
    waiters: int = 0
    # When the last waiter left (loop time), and whether `_check_abandoned` is due.
    left_at: float = 0.0
    watched: bool = False


class ReadFlights:
    """The reads in progress."""

    def __init__(self) -> None:
        self._flights: dict[tuple[str, str], _Flight] = {}
        # Raised by everything of a user that can change an answer (see `changed`).
        self._epoch: Counter[str] = Counter()

    def changed(self, user_id: str) -> None:
        """Something of *user_id* changed: later reads must not join earlier ones, or a
        page that reloads after an upload would get the state from before it."""
        self._epoch[user_id] += 1

    async def read(
        self,
        key: str,
        ticket: ComputeTicket,
        handler: Callable[[], Awaitable[Any]],
        time_limit: float | None,
        gone: Gone | None = None,
    ) -> Any:
        """The result of *handler*, or of an identical read that is already running."""
        user_id = ticket.user_id
        mine = (user_id, f"{self._epoch[user_id]}:{key}")
        deadline = asyncio.get_running_loop().time() + PATIENCE_S

        flight = self._flights.get(mine)
        if flight is None:
            other = next((f for f in self._flights.values() if f.key == key), None)
            if other is not None and other.user_id != user_id:
                await self._wait(other, deadline, gone)
                flight = self._flights.get(mine)
        joined = flight is not None
        if flight is None:
            flight = self._start(mine, key, ticket, handler, time_limit)
        await self._wait(flight, deadline, gone)
        if flight.task.cancelled():
            raise busy_error()
        result = flight.task.result()
        if joined and not isinstance(result, _SHAREABLE):
            flight = self._start(None, key, ticket, handler, time_limit)
            await self._wait(flight, deadline, gone)
            if flight.task.cancelled():
                raise busy_error()
            return flight.task.result()
        return result

    def _start(
        self,
        name: tuple[str, str] | None,
        key: str,
        ticket: ComputeTicket,
        handler: Callable[[], Awaitable[Any]],
        time_limit: float | None,
    ) -> _Flight:
        async def _run() -> Any:
            async with asyncio.timeout(time_limit):
                return await handler()

        flight = _Flight(ticket.user_id, key, ticket, asyncio.create_task(_run()))
        name = name or (ticket.user_id, f"alone:{id(flight)}")
        self._flights[name] = flight

        def _finished(task: asyncio.Task[Any]) -> None:
            self._flights.pop(name, None)
            if not task.cancelled():
                task.exception()  # nobody may be left to look at it

        flight.task.add_done_callback(_finished)
        return flight

    async def _wait(self, flight: _Flight, deadline: float, gone: Gone | None) -> None:
        """Until *flight* is done or the client is gone. 503 if it is still waiting for its
        turn at *deadline*."""
        loop = asyncio.get_running_loop()
        flight.waiters += 1
        try:
            while not flight.task.done():
                left = deadline - loop.time()
                if left <= 0 and flight.ticket.waiting:
                    raise busy_error()
                # Later on the turn can still be ahead (a handler reads the log late).
                pause = max(left, 1.0) if gone is None else min(max(left, 1.0), CLIENT_CHECK_S)
                await asyncio.wait({flight.task}, timeout=pause)
                if gone is not None and not flight.task.done() and await gone():
                    raise ClientGoneError
        finally:
            flight.waiters -= 1
            if flight.waiters == 0 and not flight.task.done():
                flight.left_at = loop.time()
                if not flight.watched:
                    flight.watched = True
                    loop.call_later(ABANDONED_AFTER_S, self._check_abandoned, flight)

    def _check_abandoned(self, flight: _Flight) -> None:
        """Whether a read that nobody waits for may go on; looked at again until it ends."""
        if flight.task.done() or flight.waiters:
            flight.watched = False
            return
        loop = asyncio.get_running_loop()
        ticket = flight.ticket
        # Only a child process stops when its task is cancelled, a thread would go on.
        too_long = ticket.in_child and loop.time() - flight.left_at >= UNATTENDED_CHILD_S
        if ticket.waiting or ticket.in_own_way or too_long:
            log.info("module_read.abandoned", user_id=flight.user_id, waiting=ticket.waiting)
            flight.task.cancel()
        else:
            loop.call_later(ABANDONED_AFTER_S, self._check_abandoned, flight)

    async def close(self) -> None:
        """Stop every read (shutdown)."""
        tasks = [flight.task for flight in self._flights.values()]
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks, timeout=3.0) if tasks else None
