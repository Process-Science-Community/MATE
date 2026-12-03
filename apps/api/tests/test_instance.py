"""Process identity (01-foundation §4.1, F2)."""

from __future__ import annotations

from collections.abc import Iterator

import pytest

from mate.api import instance


@pytest.fixture(autouse=True)
def _fresh_cache() -> Iterator[None]:
    instance.instance_id.cache_clear()
    yield
    instance.instance_id.cache_clear()


def test_instance_id_env_and_default(monkeypatch: pytest.MonkeyPatch) -> None:
    """The id lands in String(64) columns (jobs.worker_id, job_workers.id, ...) and in
    application_name; an over-long or odd pod name must not overflow them, and the
    id must not change within one process (a fenced worker is told apart by it)."""
    monkeypatch.delenv("MATE_INSTANCE_ID", raising=False)
    monkeypatch.setenv("POD_NAME", "mate-worker-" + "x" * 200)
    first = instance.instance_id()
    assert len(first) <= 64
    assert first.startswith("mate-worker-")
    assert instance.instance_id() == first  # stable for the process
    instance.instance_id.cache_clear()
    assert instance.instance_id() != first  # a restart is a new identity
    assert len(instance.application_name("coord")) <= 63

    instance.instance_id.cache_clear()
    monkeypatch.setenv("MATE_INSTANCE_ID", "api-0")
    assert instance.instance_id() == "api-0"

    for bad in ("", "x" * 65, "has space", "semi;colon"):
        instance.instance_id.cache_clear()
        monkeypatch.setenv("MATE_INSTANCE_ID", bad)
        with pytest.raises(ValueError, match="MATE_INSTANCE_ID"):
            instance.instance_id()
