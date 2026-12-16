"""Whole invoices through the real Anthropic SDK client, with a fake HTTP server behind it.

Shows that requests serialise and multi-turn tool use survives the SDK's own types. It cannot show that
the real API accepts them: that is what `pytest -m live` is for.
"""

import json
from decimal import Decimal

import anthropic
import httpx2

from apex.agent.llm import LLM, anthropic_transport
from apex.agent.offline import offline_transport
from apex.config import Price, get_settings
from apex.models import State

ALLOWED = {"model", "max_tokens", "system", "messages", "output_config", "tools", "cache_control"}


async def test_pipeline_through_the_sdk(orchestrator, conn, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    requests = []

    async def handler(http_request):
        request = json.loads(http_request.content)
        requests.append(request)
        answer = await offline_transport(**request)
        blocks = [vars(b) for b in answer.content]
        # Models think first; those blocks must be passed back untouched.
        thinking = {"type": "thinking", "thinking": "", "signature": f"sig{len(requests)}"}
        return httpx2.Response(
            200,
            json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": request["model"],
                "content": [thinking, *blocks], "stop_reason": answer.stop_reason,
                "stop_sequence": None,
                "usage": {"input_tokens": 1000, "output_tokens": 100,
                          "cache_read_input_tokens": 500, "cache_creation_input_tokens": None},
            },
        )  # fmt: skip

    original = anthropic.AsyncAnthropic
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    monkeypatch.setattr(
        anthropic, "AsyncAnthropic", lambda **kw: original(**kw, http_client=client)
    )
    llm = LLM(anthropic_transport(get_settings()), "m", Price(input="4", output="20"), "low")
    async with orchestrator(llm) as o:
        records = await o.run(workers=4, limit=12)
    assert len(records) == 12 and State.POSTED in {r.state for r in records}
    assert not [r for r in records if r.errors]
    per_call = (1000 * 4 + 500 * Decimal("0.4") + 100 * 20) / Decimal(1_000_000)
    for r in records:
        assert r.cost_usd == per_call * r.llm_calls and r.input_tokens == 1500 * r.llm_calls

    assert set().union(*requests) <= ALLOWED
    for request in requests:
        assert request["output_config"]["effort"] == "low"
        for before, after in zip(request["messages"], request["messages"][1:], strict=False):
            if before["role"] == "assistant":
                assert before["content"][0]["signature"].startswith("sig")
                called = {b["id"] for b in before["content"] if b["type"] == "tool_use"}
                assert called == {b["tool_use_id"] for b in after["content"]}
    assert max(len(r["messages"]) for r in requests) >= 5  # a real multi-turn tool loop
