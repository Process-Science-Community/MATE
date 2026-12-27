"""Who may compute next: fair slots for the work that costs memory and cores.

Heavy work reaches the platform two ways. A **job** (a module's precompute) is bounded by
the worker pool; an HTTP **read** whose result is not cached computes while the browser
waits, and nothing used to bound those: six people opening one page each on a
million-event log loaded the log 24 times at once. Both now take a place here.

:class:`FairSlots` is one pool with a cap in total and per user; the user served longest
ago goes first. :class:`ComputeTicket` is what one HTTP
handler carries: it takes a slot the first time the handler touches the whole log and
gives it back when the handler ends. A second heavy step of the same handler finds the
slot taken already, so a handler never waits for itself.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field

# Small logs get their own lane, so a class on a 20,000-event log does not queue behind
# two partners with a million events each. In-process pandas work, hence few.
LIGHT_SLOTS = 4
LIGHT_SLOTS_PER_USER = 2

# DuckDB statements of all event-log views together. Each may use DUCKDB_MEMORY_LIMIT
# and DUCKDB_THREADS, so their number has to be bounded too. A statement waits for
# nothing else while it holds a place.
QUERY_SLOTS = 4
QUERY_SLOTS_PER_USER = 2

# Reads that may wait at once before new ones are turned away.
MAX_WAITING = 400
MAX_WAITING_PER_USER = 40

# Reads go before background jobs, but a job that has waited this long is one of them.
_BACKGROUND_PATIENCE_S = 30.0


class PlatformBusyError(RuntimeError):
    """No free place soon enough. The caller should try again in a few seconds."""

    def __init__(self) -> None:
        super().__init__(
            "The platform is busy with other computations. Yours keeps its place in the "
            "queue; try again in a few seconds."
        )


@dataclass(eq=False)
class Slot:
    """A place in a pool, waiting until ``granted`` is done and held afterwards."""

    user_id: str | None
    background: bool
    number: int
    granted: asyncio.Future[None]
    since: float = field(default_factory=time.monotonic)


class FairSlots:
    """A counting semaphore that shares its places between users.

    ``background`` holders (jobs) and reads each count for themselves against ``size`` and
    ``per_user``, and ``reserved`` places exist on top that jobs cannot fill: a job may
    keep its slot for half an hour, and meanwhile pages still have to open.
    """

    def __init__(
        self, size: int, per_user: int, *, reserved: int = 0, bounded: bool = False
    ) -> None:
        self.size = max(1, size)
        self.per_user = max(1, per_user)
        self._total = self.size + reserved
        self._bounded = bounded
        self._held: list[Slot] = []
        self._waiting: list[Slot] = []
        self._served: dict[str | None, int] = {}
        self._count = 0

    @property
    def held(self) -> int:
        return len(self._held)

    @property
    def waiting(self) -> int:
        return len(self._waiting)

    @property
    def queue(self) -> tuple[Slot, ...]:
        return tuple(self._waiting)

    async def acquire(self, user_id: str | None, *, background: bool = False) -> Slot:
        if self._bounded and not background:
            reads = [s for s in self._waiting if not s.background]
            mine = sum(1 for s in reads if s.user_id == user_id)
            if len(reads) >= MAX_WAITING or mine >= MAX_WAITING_PER_USER:
                raise PlatformBusyError
        self._count += 1
        slot = Slot(
            user_id,
            background,
            self._count,
            asyncio.get_running_loop().create_future(),
        )
        self._waiting.append(slot)
        self._grant()
        try:
            await slot.granted
        except BaseException:
            # Cancelled while waiting, or just after the place was given.
            self.release(slot)
            raise
        return slot

    def release(self, slot: Slot) -> None:
        for places in (self._held, self._waiting):
            with contextlib.suppress(ValueError):
                places.remove(slot)
        self._grant()

    @contextlib.asynccontextmanager
    async def slot(self, user_id: str | None, *, background: bool = False) -> AsyncGenerator[None]:
        held = await self.acquire(user_id, background=background)
        try:
            yield
        finally:
            self.release(held)

    def _grant(self) -> None:
        while len(self._held) < self._total:
            ready = [s for s in self._waiting if self._may_start(s)]
            if not ready:
                return
            now = time.monotonic()
            slot = min(
                ready,
                key=lambda s: (
                    s.background and now - s.since < _BACKGROUND_PATIENCE_S,
                    self._served.get(s.user_id, 0),
                    s.number,
                ),
            )
            self._waiting.remove(slot)
            self._held.append(slot)
            self._count += 1
            if len(self._served) > 1000:  # the order of people long gone does not matter
                self._served.clear()
            self._served[slot.user_id] = self._count
            slot.granted.set_result(None)

    def _may_start(self, slot: Slot) -> bool:
        if slot.granted.done():  # cancelled, about to leave the queue
            return False
        alike = [s for s in self._held if s.background == slot.background]
        if len(alike) >= self.size:
            return False
        return slot.user_id is None or self.per_user > sum(s.user_id == slot.user_id for s in alike)


class ComputeTicket:
    """One HTTP handler's claim on the slots (see the module docstring).

    ``patience`` limits the wait for a slot; ``None`` leaves that to whoever waits for the
    handler (``modules/reads.py``).
    """

    def __init__(
        self,
        heavy: FairSlots,
        light: FairSlots,
        user_id: str,
        *,
        patience: float | None = None,
    ) -> None:
        self._pools = {True: heavy, False: light}
        self.user_id = user_id
        self._patience = patience
        self._slots: dict[bool, Slot] = {}
        self._entering = asyncio.Lock()
        self._offloading = asyncio.Lock()
        self._closed = False
        # In the queue right now / turned away: the refusal can reach the caller as a
        # worker's plain error message, so it is remembered here.
        self.waiting = False
        self.refused = False
        # A child process works for the handler right now.
        self.in_child = False

    async def admit(self, *, heavy: bool) -> None:
        """Take a slot unless this handler has one that is good enough."""
        async with self._entering:
            if True in self._slots or heavy in self._slots:
                return
            if self._closed:
                raise RuntimeError("The handler has already finished.")
            pool = self._pools[heavy]
            self.waiting = True
            try:
                async with asyncio.timeout(self._patience):
                    slot = await pool.acquire(self.user_id)
            except (TimeoutError, PlatformBusyError) as exc:
                self.refused = True
                raise PlatformBusyError from exc
            finally:
                self.waiting = False
            if self._closed:
                pool.release(slot)
                raise RuntimeError("The handler has already finished.")
            self._slots[heavy] = slot

    @contextlib.asynccontextmanager
    async def child_process(self) -> AsyncGenerator[None]:
        """Admission of one ``ctx.run_in_process`` child: the slot stands for one, so a
        handler that starts several at once gets them one after the other."""
        await self.admit(heavy=True)
        async with self._offloading:
            self.in_child = True
            try:
                yield
            finally:
                self.in_child = False

    @property
    def in_own_way(self) -> bool:
        """The same user waits for a place while a child of this handler takes one."""
        return self.in_child and any(s.user_id == self.user_id for s in self._pools[True].queue)

    def close(self) -> None:
        self._closed = True
        for heavy, slot in self._slots.items():
            self._pools[heavy].release(slot)
        self._slots.clear()


_query_slots: FairSlots | None = None


def query_slots() -> FairSlots:
    """The pool every event-log statement goes through."""
    global _query_slots
    if _query_slots is None:
        _query_slots = FairSlots(QUERY_SLOTS, QUERY_SLOTS_PER_USER)
    return _query_slots
