"""Cross-process coordination on the metadata database (04-state-storage §3.2).

- ``locks``: session advisory locks (loss-aware), transaction locks, a sync twin
  for threads.
- ``ticks``: periodic singletons, claimed once per interval cluster-wide.
- ``leader``: leader election with epoch fencing, for continuous singletons.

Identity is ``mate.api.instance.instance_id()``; lock namespaces come from
``mate.api.db.ha_ids.LockNs``. Every timestamp compared here is the DB clock
(``mate.api.db.dialect.db_utcnow``). On SQLite (lite, tests: one process) locks are
process-local, ticks use the same table, and this process is always the leader.
"""

from mate.api.coord.leader import LeaderContext, LeaderElection, leader_fence
from mate.api.coord.locks import (
    LockHandle,
    LockLost,
    LockTimeout,
    SyncLockHandle,
    advisory_lock,
    advisory_lock_sync,
    try_xact_lock,
    xact_lock,
)
from mate.api.coord.ticks import (
    Tick,
    TickScheduler,
    claim_tick,
    ensure_tick,
    finish_tick,
    get_tick_scheduler,
    set_tick_scheduler,
    trigger_tick,
)

__all__ = [
    "LeaderContext",
    "LeaderElection",
    "LockHandle",
    "LockLost",
    "LockTimeout",
    "SyncLockHandle",
    "Tick",
    "TickScheduler",
    "advisory_lock",
    "advisory_lock_sync",
    "claim_tick",
    "ensure_tick",
    "finish_tick",
    "get_tick_scheduler",
    "leader_fence",
    "set_tick_scheduler",
    "trigger_tick",
    "try_xact_lock",
    "xact_lock",
]
