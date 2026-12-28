"""The provider calls against a stand-in API.

The one for Anthropic answers like current models do: 400 for a forced tool call, 200 with
``stop_reason: refusal`` for a declined request.
"""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from mate.api import ai_guidance
from mate.api.ai_config import AiConfigPayload, ProviderConfig
from mate.api.ai_models import fetch_provider_models
from mate.api.routes.ai import ChatMessage, _stream_anthropic, _stream_chat

_REAL_CLIENT = httpx.AsyncClient

CFG = AiConfigPayload(
    anthropic=ProviderConfig(api_key="k"),
    selected_provider="anthropic",
    selected_model="claude-opus-5-6",
)


def _serve(monkeypatch: pytest.MonkeyPatch, reply: dict[str, Any] | list[dict[str, Any]]) -> None:
    """Route every httpx client to a fake Messages API (a list is an SSE stream)."""

    def handler(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content).get("tool_choice", {}).get("type") in ("tool", "any"):
            return httpx.Response(400, text='tool_choice: type "tool" and "any" not supported')
        if isinstance(reply, list):
            return httpx.Response(200, text="".join(f"data: {json.dumps(e)}\n\n" for e in reply))
        return httpx.Response(200, json=reply)

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_k: _REAL_CLIENT(transport=httpx.MockTransport(handler))
    )


async def _complete() -> dict[str, Any]:
    return await ai_guidance.structured_completion(
        CFG, system_prompt="s", payload={}, schema={"type": "object"}, tool_name="emit"
    )


@pytest.mark.parametrize(
    "block",
    [
        {"type": "tool_use", "name": "emit", "input": {"a": 1}},
        {"type": "text", "text": 'Here it is:\n```json\n{"a": 1}\n```'},
    ],
)
async def test_structured_result_from_tool_or_text(
    monkeypatch: pytest.MonkeyPatch, block: dict[str, Any]
) -> None:
    thinking = {"type": "thinking", "thinking": ""}
    _serve(monkeypatch, {"stop_reason": "end_turn", "content": [thinking, block]})
    assert await _complete() == {"a": 1}


async def test_refusal_is_reported_as_such(monkeypatch: pytest.MonkeyPatch) -> None:
    refusal = {"stop_reason": "refusal", "stop_details": {"category": "bio"}}
    _serve(monkeypatch, {**refusal, "content": []})
    with pytest.raises(ai_guidance.GuidanceError, match=r"declined this request \(bio\)"):
        await _complete()

    _serve(monkeypatch, [{"type": "message_delta", "delta": refusal}])
    chat = [c async for c in _stream_anthropic(CFG, [ChatMessage(role="user", content="hi")])]
    assert len(chat) == 1
    assert "declined this request (bio)" in chat[0]


async def test_an_address_saved_for_openai_gets_the_requests(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """It was stored and ignored: data meant for the user's own gateway went to OpenAI."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(str(request.url))
        if request.url.path.endswith("/models"):
            return httpx.Response(200, json={"data": []})
        return httpx.Response(200, json={"choices": [{"message": {"content": "{}"}}]})

    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **_k: _REAL_CLIENT(transport=httpx.MockTransport(handler))
    )
    gateway = "https://gateway.example/v1"
    cfg = AiConfigPayload(
        openai=ProviderConfig(api_key="k", base_url=gateway),
        selected_provider="openai",
        selected_model="m",
    )
    await ai_guidance.structured_completion(
        cfg, system_prompt="s", payload={}, schema={"type": "object"}, tool_name="emit"
    )
    assert not [
        c async for c in ai_guidance.stream_interpretation(cfg, system_prompt="s", payload={})
    ]
    chat = [c async for c in _stream_chat(cfg, [ChatMessage(role="user", content="hi")])]
    assert not any("error" in c for c in chat)
    await fetch_provider_models("openai", "k", gateway)
    assert asked == [f"{gateway}/chat/completions"] * 3 + [f"{gateway}/models"]

    asked.clear()
    await fetch_provider_models("openai", "k", None)
    assert asked == ["https://api.openai.com/v1/models"]
