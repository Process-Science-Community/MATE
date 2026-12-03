"""MCP over two real api processes (HA S10, 04-state-storage §3.7.1).

Behind the k8s Service, consecutive MCP requests of one client land on different
pods. The stateless transport must make that invisible: no ``Mcp-Session-Id``
binds a client to the process that answered ``initialize``.
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path

from ..test_mcp_e2e import _RPC_HEADERS, _rpc_result  # pyright: ignore[reportPrivateUsage]
from .harness import Cluster

_FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "sample.xes"
_MCP_ENV = {
    "MCP_ENABLED": "1",
    "API_BASE_URL": "http://mate",
    # Consent is per-user server state, unrelated to the transport under test.
    "MCP_REQUIRE_EGRESS_CONSENT": "false",
}


def _call(rpc_id: int, tool: str, arguments: dict[str, object]) -> dict[str, object]:
    return {
        "jsonrpc": "2.0",
        "id": rpc_id,
        "method": "tools/call",
        "params": {"name": tool, "arguments": arguments},
    }


async def test_mcp_calls_alternating_two_instances_without_session(cluster: Cluster) -> None:
    """initialize on A, tools/call on B, wait_for_job on A - for a job B runs.

    Catches a revert to the stateful transport: A would mint a session id only A
    knows, and B would answer the follow-up ``400 Missing session ID`` (or ``404``
    when the client echoes A's id), i.e. every call after a pod switch fails."""
    a = await cluster.start("a", env=_MCP_ENV)
    b = await cluster.start("b", env=_MCP_ENV)
    token = cluster.token(str(uuid.uuid4()))

    async with a.client(token) as ca, b.client(token) as cb:
        init = await ca.post(
            "/mcp/",
            headers=_RPC_HEADERS,
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "ha-test", "version": "0"},
                },
            },
        )
        assert "mcp-session-id" not in init.headers
        assert _rpc_result(init)["serverInfo"]["name"] == "Mate"

        # The job runs on B (in-process runtime there); its row is in the shared DB.
        with _FIXTURE.open("rb") as fh:
            upload = await cb.post(
                "/api/v1/event-logs",
                files={"file": ("sample.xes", fh, "application/xml")},
                data={"name": "ha mcp"},
            )
        assert upload.status_code == 202, upload.text
        log_id, job_id = upload.json()["log_id"], upload.json()["job_id"]

        listed = _rpc_result(
            await cb.post("/mcp/", headers=_RPC_HEADERS, json=_call(2, "list_processes", {}))
        )
        assert listed["isError"] is False, listed
        page = json.loads(listed["content"][0]["text"])
        assert any(item["id"] == log_id for item in page["items"])

        waited = _rpc_result(
            await ca.post(
                "/mcp/",
                headers=_RPC_HEADERS,
                json=_call(3, "wait_for_job", {"job_id": job_id, "timeout_seconds": 20}),
            )
        )
        assert waited["isError"] is False, waited
        detail = json.loads(waited["content"][0]["text"])
        assert detail["timed_out"] is False, detail
        assert detail["status"] == "completed", detail
