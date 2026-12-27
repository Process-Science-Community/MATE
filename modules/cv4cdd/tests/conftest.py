"""Put the repo root on ``sys.path`` so ``modules.cv4cdd`` resolves.

The tests need numpy / pandas / pm4py / PIL and ``mate.sdk``, all of which the platform
venv already has. TensorFlow lives in the module's own venv; ``module.py`` imports it only
when a detection runs, and no test here runs one.
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[3]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
