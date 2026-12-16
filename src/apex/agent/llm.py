"""The only place that talks to a model: retries, cost accounting, tracing, structured output."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from decimal import Decimal
from typing import Any, Protocol, TypeVar

import anthropic
from pydantic import BaseModel, ValidationError

from apex.config import ConfigError, Price, Settings, load_price
from apex.tracing import payload, span

M = TypeVar("M", bound=BaseModel)
MTOK = Decimal(1_000_000)


class LLMError(Exception):
    """The model gave no usable answer (refusal, truncation, invalid twice). Not worth retrying."""


class CostLimitExceeded(Exception):
    pass


class Transport(Protocol):
    """Anything with the shape of `AsyncAnthropic().messages.create`."""

    async def __call__(self, **request: Any) -> Any: ...


@dataclass
class Usage:
    """Running totals for one invoice. Starts from the stored totals when a run resumes."""

    limit: Decimal
    calls: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    cost: Decimal = Decimal(0)
    on_call: Callable[[dict[str, Any]], None] = field(default=lambda _: None)

    def check(self) -> None:
        if self.cost > self.limit:
            raise CostLimitExceeded(f"LLM spend {self.cost:.4f} USD exceeds {self.limit} USD")


def _visible(request: dict[str, Any]) -> dict[str, Any]:
    """Request without image bytes, for traces."""

    def walk(v: Any) -> Any:
        if isinstance(v, dict):
            if v.get("type") == "base64":
                return {"type": "base64", "bytes": len(v["data"]) * 3 // 4}
            return {k: walk(x) for k, x in v.items()}
        if isinstance(v, list):
            return [walk(x) for x in v]
        return v.model_dump(exclude_none=True) if isinstance(v, BaseModel) else v

    return {k: walk(v) for k, v in request.items() if k in ("system", "messages")}


def text_of(response: Any) -> str:
    return "".join(b.text for b in response.content if b.type == "text")


def anthropic_transport(settings: Settings) -> Transport:
    # The SDK retries rate limits, 5xx, timeouts and connection errors with exponential backoff.
    client = anthropic.AsyncAnthropic(
        timeout=settings.llm_timeout, max_retries=settings.llm_max_retries
    )
    return client.messages.create


class LLM:
    def __init__(self, transport: Transport, model: str, price: Price, effort: str = ""):
        self.transport, self.model, self.price, self.effort = transport, model, price, effort

    @classmethod
    def from_settings(cls, settings: Settings) -> LLM:
        if settings.llm_backend == "offline":
            from apex.agent.offline import offline_transport

            return cls(offline_transport, "offline-rules", Price(input="0", output="0"))
        if settings.llm_backend not in ("anthropic", "openai-compatible"):
            raise ConfigError(
                "APEX_LLM_BACKEND must be 'anthropic', 'openai-compatible' or 'offline'"
            )
        if not settings.model:
            raise ConfigError("Set APEX_MODEL (or APEX_LLM_BACKEND=offline to run without a model)")
        if settings.llm_backend == "openai-compatible":
            from apex.agent.openai_compatible import OpenAICompatible

            if not settings.llm_base_url:
                raise ConfigError(
                    "Set APEX_LLM_BASE_URL, e.g. http://localhost:11434/v1 for Ollama"
                )
            return cls(OpenAICompatible(settings), settings.model, load_price(settings))
        return cls(
            anthropic_transport(settings), settings.model, load_price(settings), settings.effort
        )

    def _cost(self, u: Any) -> tuple[int, Decimal]:
        p = self.price
        read = getattr(u, "cache_read_input_tokens", None) or 0
        write = getattr(u, "cache_creation_input_tokens", None) or 0
        cost = (
            u.input_tokens * p.input
            + u.output_tokens * p.output
            + read * (p.cache_read if p.cache_read is not None else p.input / 10)
            + write * (p.cache_write if p.cache_write is not None else p.input * Decimal("1.25"))
        ) / MTOK
        return u.input_tokens + read + write, cost

    async def create(self, stage: str, usage: Usage, **request: Any) -> Any:
        """One model call. Raises CostLimitExceeded once the invoice is over budget."""
        usage.check()
        config = dict(request.pop("output_config", {}))
        if self.effort:
            config["effort"] = self.effort
        if config:
            request["output_config"] = config
        with span("llm", stage=stage, model=self.model, input=payload(_visible(request))) as s:
            response = await self.transport(model=self.model, **request)
            tokens_in, cost = self._cost(response.usage)
            tokens_out = response.usage.output_tokens
            usage.calls += 1
            usage.input_tokens += tokens_in
            usage.output_tokens += tokens_out
            usage.cost += cost
            s.set_attribute("input_tokens", tokens_in)
            s.set_attribute("output_tokens", tokens_out)
            s.set_attribute("cost_usd", str(cost))
            s.set_attribute("stop_reason", str(response.stop_reason))
            s.set_attribute("output", payload([_block(b) for b in response.content]))
        usage.on_call(
            {"stage": stage, "model": self.model, "input_tokens": tokens_in,
             "output_tokens": tokens_out, "cost_usd": str(cost)}
        )  # fmt: skip
        usage.check()
        if response.stop_reason == "refusal":
            raise LLMError("the model declined the request")
        if response.stop_reason == "max_tokens":
            raise LLMError("the answer was cut off at max_tokens")
        return response

    async def structured(
        self, stage: str, usage: Usage, result: type[M], schema: dict[str, Any], **request: Any
    ) -> M:
        """JSON constrained by `schema`, validated by `result`; asks once more if that fails."""
        messages = list(request.pop("messages"))
        for attempt in (1, 2):
            response = await self.create(
                stage,
                usage,
                messages=messages,
                output_config={"format": {"type": "json_schema", "schema": schema}},
                **request,
            )
            try:
                return result.model_validate(json.loads(text_of(response)))
            except (json.JSONDecodeError, ValidationError) as exc:
                if attempt == 2:
                    raise LLMError(f"invalid structured output twice: {_short(exc)}") from None
                messages += [
                    {"role": "assistant", "content": response.content},
                    {
                        "role": "user",
                        "content": f"That answer failed validation: {_short(exc)}. "
                        "Send the complete corrected JSON.",
                    },
                ]
        raise AssertionError("unreachable")


def _block(block: Any) -> dict[str, Any]:
    if block.type == "text":
        return {"text": block.text}
    if block.type == "tool_use":
        return {"tool_use": block.name, "input": block.input}
    return {"type": block.type}


def _short(exc: Exception) -> str:
    """Field names and reasons only; never echoes document content."""
    if isinstance(exc, ValidationError):
        return "; ".join(f"{'.'.join(map(str, e['loc']))}: {e['type']}" for e in exc.errors()[:8])
    return "not valid JSON"


ToolRunner = Callable[[str, dict[str, Any]], Awaitable[Any]]
