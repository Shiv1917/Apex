import json
from decimal import Decimal

import httpx2
import pytest

from apex.agent import openai_compatible as module
from apex.agent.llm import LLM, LLMError, Usage
from apex.agent.offline import offline_transport
from apex.agent.openai_compatible import OpenAICompatible, ProviderError, from_chat, to_chat
from apex.config import ConfigError, Price, get_settings

ASK = {"system": "s", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}


def provider(monkeypatch, handler, **env):
    values = {"APEX_LLM_BACKEND": "openai-compatible", "APEX_LLM_BASE_URL": "http://p.example/v1/",
              "APEX_LLM_API_KEY": "k", "APEX_MODEL": "m"} | env  # fmt: skip
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    http = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return LLM(OpenAICompatible(get_settings(), http), "m", Price(input="0", output="0"))


def ok(message, finish="stop"):
    body = {"choices": [{"message": {"role": "assistant"} | message, "finish_reason": finish}],
            "usage": {"prompt_tokens": 7, "completion_tokens": 3}}  # fmt: skip
    return httpx2.Response(200, json=body)


@pytest.fixture
def no_waiting(monkeypatch):
    waits = []

    async def sleep(seconds):
        waits.append(seconds)

    monkeypatch.setattr(module.asyncio, "sleep", sleep)
    return waits


async def test_whole_pipeline(orchestrator, monkeypatch):
    """Invoices go through the real translation in both directions, with tool calls."""
    seen = []

    async def handler(http_request):
        assert str(http_request.url) == "http://p.example/v1/chat/completions"
        assert http_request.headers["authorization"] == "Bearer k"
        body = json.loads(http_request.content)
        seen.append(body)
        # Back to the shape that the rule-based stand-in understands.
        messages = []
        for m in body["messages"][1:]:
            if m["role"] == "tool":
                block = {"tool_use_id": m["tool_call_id"], "content": m["content"]}
                messages.append({"role": "user", "content": [block]})
            elif m["role"] == "user":
                is_document = "<email>" in str(m["content"])
                images = [{"type": "image"}] if isinstance(m["content"], list) else []
                text = m["content"][-1]["text"] if images else m["content"]
                content = [*images, {"type": "text", "text": text}] if is_document else text
                messages.append({"role": "user", "content": content})
            else:
                assert m["signature"] == "keep me"
                messages.append(m)
        [block] = (await offline_transport(messages=messages)).content
        if block.type == "tool_use":
            function = {"name": block.name, "arguments": json.dumps(block.input)}
            call = {"id": block.id, "type": "function", "function": function}
            return ok({"content": None, "tool_calls": [call], "signature": "keep me"}, "tool_calls")
        return ok({"content": f"```json\n{block.text}\n```"})

    async with orchestrator(provider(monkeypatch, handler)) as o:
        records = await o.run(workers=4, limit=15)
    assert len(records) == 15 and not [r for r in records if r.errors]
    assert {"POSTED", "AWAITING_HUMAN"} <= {r.state for r in records}
    assert all(r.input_tokens == 7 * r.llm_calls for r in records)
    kinds = {("tools" in b, "response_format" in b) for b in seen}
    assert kinds == {(True, False), (False, True)}  # never both


def test_images_become_data_urls():
    image = {
        "type": "image",
        "source": {"type": "base64", "media_type": "image/jpeg", "data": "QUJD"},
    }
    request = ASK | {
        "model": "m",
        "messages": [{"role": "user", "content": [image, {"type": "text", "text": "x"}]}],
    }
    body = to_chat(request, 5)
    assert body["messages"][1]["content"][0]["image_url"]["url"] == "data:image/jpeg;base64,QUJD"
    assert body["max_tokens"] == 5


def test_broken_tool_arguments_do_not_crash():
    call = {"function": {"name": "f", "arguments": "{oops"}}
    answer = from_chat({"choices": [{"message": {"tool_calls": [call]}}]})
    assert answer.content[-1].input == {} and answer.content[-1].id == "call_0"
    with pytest.raises(ProviderError):
        from_chat({"choices": []})


@pytest.mark.parametrize("finish,text", [("length", "cut off"), ("content_filter", "declined")])
async def test_stop_reasons(env, monkeypatch, finish, text):
    llm = provider(monkeypatch, lambda r: ok({"content": "x"}, finish))
    with pytest.raises(LLMError, match=text):
        await llm.create("x", Usage(Decimal(1)), **ASK)


async def test_retries_and_honours_retry_after(env, monkeypatch, no_waiting, caplog):
    answers = [
        httpx2.Response(429, headers={"retry-after": "9"}),
        httpx2.Response(503),
        ok({"content": "x"}),
    ]
    llm = provider(monkeypatch, lambda r: answers.pop(0))
    await llm.create("x", Usage(Decimal(1)), **ASK)
    assert not answers and 9.0 in no_waiting
    assert "HTTP 429" in caplog.text and "Retry 1 of 4 in 9 s" in caplog.text


@pytest.mark.parametrize(
    "status,body,error",
    [(429, "", ConfigError), (401, "", ConfigError), (404, "", ConfigError),
     (400, "m does not support tools", ConfigError), (400, "bad", ProviderError), (500, "", ProviderError)],
)  # fmt: skip
async def test_which_failures_stop_the_run(env, monkeypatch, no_waiting, status, body, error):
    llm = provider(monkeypatch, lambda r: httpx2.Response(status, text=body))
    with pytest.raises(error):
        await llm.create("x", Usage(Decimal(1)), **ASK)


async def test_requests_are_spaced(env, monkeypatch, no_waiting):
    llm = provider(monkeypatch, lambda r: ok({"content": "x"}), APEX_LLM_MAX_RPM="30")
    for _ in range(3):
        await llm.create("x", Usage(Decimal(1)), **ASK)
    assert no_waiting[0] == 0 and 1.5 < no_waiting[1] <= 2 and 3.5 < no_waiting[2] <= 4


def test_settings_are_checked(env, monkeypatch):
    monkeypatch.setenv("APEX_LLM_BACKEND", "openai-compatible")
    monkeypatch.setenv("APEX_MODEL", "m")
    with pytest.raises(ConfigError, match="BASE_URL"):
        LLM.from_settings(get_settings())
    monkeypatch.setenv("APEX_LLM_BASE_URL", "http://x")
    with pytest.raises(ConfigError, match="No price"):  # even a free model is declared as such
        LLM.from_settings(get_settings())
    monkeypatch.setenv("APEX_PRICE_INPUT_PER_MTOK", "0")
    monkeypatch.setenv("APEX_PRICE_OUTPUT_PER_MTOK", "0")
    assert LLM.from_settings(get_settings()).price.input == 0
