"""Smoke tests of the multi-process harness (01-foundation §3.3, F4).

They assert only behaviour that holds today; later tracks build their HA tests on it.
"""

from __future__ import annotations

import uuid

import httpx
from cryptography.hazmat.primitives.asymmetric import rsa

from .harness import Cluster, wait_until


def _user() -> str:
    return str(uuid.uuid4())


async def test_two_instances_share_one_database(cluster: Cluster) -> None:
    """Shared DB, real JWT auth, separate DATA_DIRs: what A writes, B serves."""
    a = await cluster.start("a")
    b = await cluster.start("b")
    assert a.data_dir != b.data_dir
    token = cluster.token(_user())
    async with a.client(token) as ca:
        created = await ca.post("/api/v1/dashboards", json={"name": "shared"})
        assert created.status_code == 201, created.text
    async with b.client(token) as cb:
        listed = await cb.get("/api/v1/dashboards")
        assert listed.status_code == 200, listed.text
        assert [d["name"] for d in listed.json()] == ["shared"]


async def test_sigkill_of_one_instance_leaves_the_other_serving(cluster: Cluster) -> None:
    """Instances are independent processes: killing one (OOM, node loss) does not
    take the other down."""
    a = await cluster.start("a")
    b = await cluster.start("b")
    a.sigkill()
    assert await a.wait_exit(10) != 0
    async with b.client(cluster.token(_user())) as cb:
        assert (await cb.get("/api/v1/dashboards")).status_code == 200


async def test_instance_recovers_after_db_outage(cluster: Cluster) -> None:
    """After a Patroni-style outage (all connections reset, new ones refused), the
    next requests succeed again once the DB is back (pool_pre_ping path)."""
    b = await cluster.start("b")
    token = cluster.token(_user())
    async with b.client(token) as cb:
        assert (await cb.get("/api/v1/dashboards")).status_code == 200
        with cluster.proxy.outage():
            failed = await cb.get("/api/v1/dashboards")
            assert failed.status_code >= 500

        async def serving() -> bool:
            try:
                return (await cb.get("/api/v1/dashboards")).status_code == 200
            except httpx.TransportError:
                return False

        await wait_until(serving, timeout_s=10, interval_s=0.2, what="b to serve again")


async def test_idp_rejects_foreign_key(cluster: Cluster) -> None:
    """Guards the harness against an auth bypass that would make every
    multi-process test silently unauthenticated."""
    b = await cluster.start("b")
    foreign = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    bad = cluster.idp.token(_user(), signing_key=foreign)
    async with b.client(bad) as cb:
        assert (await cb.get("/api/v1/dashboards")).status_code == 401
    async with b.client(cluster.token(_user())) as cb:
        assert (await cb.get("/api/v1/dashboards")).status_code == 200
