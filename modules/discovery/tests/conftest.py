"""Put the repo root on sys.path so ``modules.discovery`` resolves.

The module's own code uses package-relative imports (``from .serializers
import ...``); importing it under the ``modules.discovery`` package name
(mirroring the other modules' tests) requires the repo root on ``sys.path``.
"""

from __future__ import annotations

import asyncio
import functools
import sys
from collections.abc import Callable, Coroutine
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


def in_loop[**P](test: Callable[P, Coroutine[Any, Any, None]]) -> Callable[P, None]:
    """Run an async test; module tests have no asyncio plugin configured."""

    @functools.wraps(test)
    def run(*args: P.args, **kwargs: P.kwargs) -> None:
        asyncio.run(test(*args, **kwargs))

    return run
