"""Cooperative shutdown flag for long-lived SSE streams.

Uvicorn drains open connections *before* the lifespan shutdown runs and never
sends `http.disconnect` to an in-flight streaming response, so a `while True`
SSE generator (`/events`, `/jobs/{id}/stream`, the AI token stream) blocks the
drain until `--timeout-graceful-shutdown`, gets force-cancelled, and dumps a
`CancelledError` ASGI traceback plus a 500 on that stream's access-log line.

Two independent ways to learn shutdown has begun, because neither covers every
launcher:

* **Signal observer** (`install_signal_observer`) - uvicorn installs its
  `handle_exit` through `signal.signal` (deliberately, "always use
  signal.signal, even if loop.add_signal_handler is available") *before* the
  lifespan runs, so the app can chain onto it at startup and flip the flag the
  instant SIGINT/SIGTERM lands. This is the path that covers **dev**: under
  `uvicorn --reload` the reloader restarts the serving child with SIGTERM, and
  every reload used to force-cancel the open `/events` stream.
* **Server probe** (`set_shutdown_probe`) - the programmatic runner (`cli.py` /
  the `mate-api` script) owns the `uvicorn.Server` and registers its
  `should_exit` flag. Covers a shutdown that begins without a signal.

SSE loops poll `is_shutting_down()` and bow out within one poll interval, so
the drain completes cleanly and no force-cancel happens. Behind a load balancer
(03-bus §3.9) they close with `event: drain` at a per-stream random moment
within `SSE_DRAIN_SPREAD_S` of `shutting_down_since()` (`StreamDrain`), so the
clients' reconnects to the remaining pods are staggered rather than a burst.

Readiness (04-state-storage §3.8.3): the lifespan calls `mark_ready()` once
startup finished; `is_ready()` is that flag and not shutting down, which is the
core of `GET /health/ready` (`routes/health.py`).
"""

from __future__ import annotations

import contextlib
import random
import signal
import threading
import time
from collections.abc import Callable
from typing import Any

# The signals that mean "start shutting down" - the set uvicorn itself handles.
_HANDLED_SIGNALS = (signal.SIGINT, signal.SIGTERM)


def _never() -> bool:
    return False


_probe: Callable[[], bool] = _never
_signalled = False
_since: float | None = None  # time.monotonic() when shutdown was first seen
_ready = False  # startup finished (lifespan), see mark_ready()

# The SSE frame that tells a client to reconnect elsewhere now (03-bus §4.5).
DRAIN_FRAME = "event: drain\ndata: {}\n\n"


def set_shutdown_probe(probe: Callable[[], bool]) -> None:
    """Register the process-wide shutdown probe (called once by the runner)."""
    global _probe
    _probe = probe


def mark_shutting_down() -> None:
    """Flip the flag directly (signal observer, lifespan teardown, tests)."""
    global _signalled, _since
    _signalled = True
    if _since is None:
        _since = time.monotonic()


def is_shutting_down() -> bool:
    """True once the server has begun graceful shutdown; drives SSE self-close."""
    if _signalled:
        return True
    if _probe():
        mark_shutting_down()  # remember when, for shutting_down_since()
        return True
    return False


def reset_for_startup() -> None:
    """A lifespan starts: not ready, not shutting down (the flag is sticky by design,
    and a previous app lifetime in this process - tests - must not leak into this
    one's readiness while it starts). A shutdown *during* startup is still seen:
    the server probe, and the signal observer once installed."""
    global _signalled, _since, _ready
    _signalled, _since, _ready = False, None, False


def mark_ready() -> None:
    """Startup finished: the lifespan reached its `yield` (04 §3.8.2, last step)."""
    global _ready
    _ready = True


def mark_not_ready() -> None:
    """Startup not (or no longer) finished: lifespan start and teardown."""
    global _ready
    _ready = False


def is_ready() -> bool:
    """Startup finished and shutdown has not begun."""
    return _ready and not is_shutting_down()


def shutting_down_since() -> float | None:
    """`time.monotonic()` at which shutdown was first observed, or None.

    A probe-driven shutdown is observed at the first `is_shutting_down()` call
    after it began (streams poll every few seconds)."""
    return _since if is_shutting_down() else None


class StreamDrain:
    """When one stream should send its drain frame: shutdown start plus a random
    offset in [0, spread_s], fixed per stream."""

    def __init__(self, spread_s: float) -> None:
        self._offset = random.uniform(0.0, max(0.0, spread_s))

    def due(self) -> bool:
        since = shutting_down_since()
        return since is not None and time.monotonic() >= since + self._offset

    def wait_s(self, poll_s: float) -> float:
        """How long the stream may block before it must look again."""
        since = shutting_down_since()
        if since is None:
            return poll_s
        return max(0.0, min(poll_s, since + self._offset - time.monotonic()))


def install_signal_observer() -> Callable[[], None]:
    """Chain a flag-setter onto the SIGINT/SIGTERM handlers already installed.

    Called from the lifespan startup, i.e. *after* uvicorn's `capture_signals`
    put `Server.handle_exit` in place - so the previous handler is uvicorn's and
    we must delegate to it, or the server would never actually exit.

    Returns a callable restoring the previous handlers. Signals can only be
    touched from the main thread; off it (a test harness driving the lifespan on
    a worker thread) this is a no-op and the flag stays probe-driven.
    """
    global _signalled, _since
    _signalled = False  # fresh process / app start - never inherit a stale flag
    _since = None

    if threading.current_thread() is not threading.main_thread():
        return lambda: None

    previous: dict[signal.Signals, Any] = {}
    for sig in _HANDLED_SIGNALS:
        try:
            prior = signal.getsignal(sig)
        except (ValueError, OSError):  # pragma: no cover - platform quirk
            continue

        def _observer(signum: int, frame: Any, _prior: Any = prior) -> None:
            mark_shutting_down()
            # Delegate so uvicorn still sees the signal and exits. SIG_DFL /
            # SIG_IGN / None aren't callable - nothing to chain to.
            if callable(_prior):
                _prior(signum, frame)

        try:
            signal.signal(sig, _observer)
        except (ValueError, OSError):  # pragma: no cover - platform quirk
            continue
        previous[sig] = prior

    def _restore() -> None:
        for sig, prior in previous.items():
            with contextlib.suppress(ValueError, OSError, TypeError):  # pragma: no cover
                signal.signal(sig, prior)

    return _restore
