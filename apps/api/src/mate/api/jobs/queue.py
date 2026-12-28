"""The order in which queued jobs run.

One queue per process, shared by every account, with two lanes: imports have their own
workers, so a slow module never keeps anyone from getting their data in. Within a lane

  - the user with the fewest running jobs goes first, then the one served longest ago, so
    forty queued jobs of one account cost another account one job of waiting, not forty;
  - a user's own jobs go by priority, then in the order they were queued. Priority only
    orders one user's jobs: module authors set it, and it must not overtake other people;
  - ``big`` jobs of a lane never occupy all of its workers, smaller ones pass them: a big
    import (memory) runs alone, and a module's ``@job(long=True)`` leaves a worker free;
  - the jobs of a user who paused their queue stay where they are.
"""

from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from typing import Literal

Lane = Literal["general", "import"]


@dataclass(frozen=True)
class QueuedJob:
    id: str
    user_id: str
    lane: Lane = "general"
    priority: int = 0
    big: bool = False
    number: int = 0


class JobQueue:
    def __init__(self) -> None:
        self.paused: set[str] = set()
        self._waiting: dict[str, QueuedJob] = {}
        self._running: dict[str, QueuedJob] = {}
        self._served: dict[str, int] = {}
        self._count = 0
        self._changed: set[asyncio.Future[None]] = set()

    def __len__(self) -> int:
        return len(self._waiting)

    def put(
        self,
        job_id: str,
        user_id: str,
        *,
        lane: Lane = "general",
        priority: int = 0,
        big: bool = False,
    ) -> None:
        self._count += 1
        self._waiting[job_id] = QueuedJob(job_id, user_id, lane, priority, big, self._count)
        self.wake()

    def remove(self, job_id: str) -> None:
        self._waiting.pop(job_id, None)

    def pause(self, user_id: str) -> None:
        self.paused.add(user_id)

    def resume(self, user_id: str) -> None:
        self.paused.discard(user_id)
        self.wake()

    def wake(self) -> None:
        """Let every idle worker look again."""
        for changed in self._changed:
            if not changed.done():
                changed.set_result(None)
        self._changed.clear()

    async def changed(self) -> None:
        future = asyncio.get_running_loop().create_future()
        self._changed.add(future)
        try:
            await future
        finally:
            self._changed.discard(future)

    def take(self, lane: Lane, max_big: int = 1) -> QueuedJob | None:
        """The next job of *lane*, counted as running until ``done``."""
        running = Counter(job.user_id for job in self._running.values())
        big_running = sum(job.big and job.lane == lane for job in self._running.values())
        ready = [
            job
            for job in self._waiting.values()
            if job.lane == lane
            and job.user_id not in self.paused
            and not (job.big and big_running >= max_big)
        ]
        if not ready:
            return None
        job = min(
            ready,
            key=lambda j: (
                running[j.user_id],
                self._served.get(j.user_id, 0),
                -j.priority,
                j.number,
            ),
        )
        del self._waiting[job.id]
        self._running[job.id] = job
        self._count += 1
        if len(self._served) > 1000:  # the order of people long gone does not matter
            self._served.clear()
        self._served[job.user_id] = self._count
        return job

    def done(self, job: QueuedJob) -> None:
        self._running.pop(job.id, None)
        self.wake()
