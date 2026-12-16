import json
from decimal import Decimal

import anthropic
import httpx2
import pytest
from fakes import reply, scripted

from apex.agent.llm import LLM, CostLimitExceeded, LLMError, Usage, anthropic_transport
from apex.config import ConfigError, Price, get_settings, load_price

ASK = {"system": "s", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}


async def test_usage_and_cost_are_exact_decimals():
    llm, _ = scripted(reply("ok", tokens=(1_000_000, 100_000)))
    seen = []
    usage = Usage(Decimal(100), on_call=seen.append)
    await llm.create("extract", usage, **ASK)
    assert (usage.calls, usage.input_tokens, usage.output_tokens) == (1, 1_000_000, 100_000)
    assert usage.cost == Decimal("6.00") and Decimal(seen[0]["cost_usd"]) == 6


async def test_cost_guard_stops_at_the_limit():
    llm, script = scripted(reply("ok", tokens=(1_000_000, 0)), "never sent")
    usage = Usage(Decimal("1.00"))
    with pytest.raises(CostLimitExceeded):
        await llm.create("extract", usage, **ASK)
    with pytest.raises(CostLimitExceeded):  # and no further call is made
        await llm.create("extract", usage, **ASK)
    assert len(script.requests) == 1


async def test_refusal_is_an_error():
    llm, _ = scripted(reply("", stop="refusal"))
    with pytest.raises(LLMError, match="declined"):
        await llm.create("x", Usage(Decimal(1)), **ASK)


async def test_effort_is_merged_into_output_config():
    llm, script = scripted("ok", effort="low")
    await llm.create("x", Usage(Decimal(1)), **ASK)
    assert script.requests[0]["output_config"] == {"effort": "low"}


def fake_api(monkeypatch, env, *statuses):
    """The real SDK client in front of a fake HTTP server."""
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test")
    calls = []

    def handler(request):
        status = statuses[len(calls)]
        calls.append(json.loads(request.content))
        if status != 200:
            error = {"type": "error", "error": {"type": "x", "message": "x"}}
            return httpx2.Response(status, json=error, headers={"retry-after-ms": "1"})
        return httpx2.Response(
            200,
            json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": "m",
                "content": [{"type": "text", "text": "ok"}], "stop_reason": "end_turn",
                "stop_sequence": None, "usage": {"input_tokens": 5, "output_tokens": 1},
            },
        )  # fmt: skip

    original = anthropic.AsyncAnthropic
    monkeypatch.setattr(
        anthropic,
        "AsyncAnthropic",
        lambda **kw: original(
            **kw, http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
        ),
    )
    llm = LLM(anthropic_transport(get_settings()), "m", Price(input="1", output="1"))
    return llm, calls


async def test_rate_limits_and_server_errors_are_retried(env, monkeypatch):
    llm, calls = fake_api(monkeypatch, env, 429, 529, 500, 200)
    usage = Usage(Decimal(1))
    await llm.create("x", usage, **ASK)
    assert len(calls) == 4 and usage.calls == 1


async def test_bad_request_is_not_retried(env, monkeypatch):
    llm, calls = fake_api(monkeypatch, env, 400)
    with pytest.raises(anthropic.BadRequestError):
        await llm.create("x", Usage(Decimal(1)), **ASK)
    assert len(calls) == 1


def test_model_must_be_named_and_priced(env, monkeypatch):
    monkeypatch.setenv("APEX_LLM_BACKEND", "anthropic")
    with pytest.raises(ConfigError, match="APEX_MODEL"):
        LLM.from_settings(get_settings())
    monkeypatch.setenv("APEX_MODEL", "some-new-model")
    with pytest.raises(ConfigError, match="No price"):
        load_price(get_settings())
    monkeypatch.setenv("APEX_PRICE_INPUT_PER_MTOK", "1.5")
    monkeypatch.setenv("APEX_PRICE_OUTPUT_PER_MTOK", "7")
    assert load_price(get_settings()).input == Decimal("1.5")
