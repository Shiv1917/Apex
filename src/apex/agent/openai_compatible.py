"""Transport for any server with an OpenAI-style /chat/completions endpoint: Ollama, Gemini,
OpenRouter, Groq and others. Translates the requests `LLM` makes and the answers it expects.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from types import SimpleNamespace as NS
from typing import Any

import httpx2

from apex.config import ConfigError, Settings
from apex.redact import redact_text

RETRYABLE = {408, 409, 429, 500, 502, 503, 504, 529}
MAX_WAIT = 60.0
log = logging.getLogger("apex.llm")


class ProviderError(Exception):
    """The provider rejected or failed one request."""


def _user_content(blocks: Any) -> Any:
    if isinstance(blocks, str):
        return blocks
    parts = []
    for b in blocks:
        if b["type"] == "image":
            source = b["source"]
            url = f"data:{source['media_type']};base64,{source['data']}"
            parts.append({"type": "image_url", "image_url": {"url": url}})
        else:
            parts.append({"type": "text", "text": b["text"]})
    if all(p["type"] == "text" for p in parts):  # some text-only models accept only a plain string
        return "\n\n".join(p["text"] for p in parts)
    return parts


def to_chat(request: dict[str, Any], max_output_tokens: int) -> dict[str, Any]:
    system = request.get("system", "")
    schema = request.get("output_config", {}).get("format", {}).get("schema")
    tools = request.get("tools")
    body: dict[str, Any] = {
        "model": request["model"],
        "max_tokens": min(request["max_tokens"], max_output_tokens),
    }
    if schema and not tools:
        body["response_format"] = {
            "type": "json_schema",
            "json_schema": {"name": "result", "schema": schema, "strict": True},
        }
    if schema:
        # Enforcement varies by provider, and several reject or ignore tools when a response format
        # is set, so the schema is always stated in words too. The caller validates the answer.
        system += (
            "\n\nYour final answer must be one JSON object that follows this JSON schema, with no "
            f"other text:\n{json.dumps(schema)}"
        )
    if tools:
        body["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t["name"],
                    "description": t["description"],
                    "parameters": t["input_schema"],
                },
            }
            for t in tools
        ]
    messages: list[dict[str, Any]] = [{"role": "system", "content": system}]
    for m in request["messages"]:
        content = m["content"]
        if m["role"] == "assistant":
            # Exactly what the provider sent: Gemini, for one, wants its signatures back.
            messages.append(next(b.message for b in content if b.type == "raw"))
        elif isinstance(content, list) and content and content[0]["type"] == "tool_result":
            messages += [
                {"role": "tool", "tool_call_id": b["tool_use_id"], "content": b["content"]}
                for b in content
            ]
        else:
            messages.append({"role": "user", "content": _user_content(content)})
    body["messages"] = messages
    return body


def _arguments(text: Any) -> dict[str, Any]:
    try:
        value = json.loads(text) if isinstance(text, str) else text
    except json.JSONDecodeError:
        value = None
    return value if isinstance(value, dict) else {}  # the tool server reports what is missing


def from_chat(data: dict[str, Any]) -> NS:
    choices = data.get("choices") or []
    if not choices:
        raise ProviderError("the provider sent no answer")
    message, reason = choices[0]["message"], choices[0].get("finish_reason")
    blocks = [NS(type="raw", message=message)]
    text = message.get("content") or ""
    if fenced := re.fullmatch(r"\s*```(?:json)?\s*(.*?)\s*```\s*", text, re.S):
        text = fenced[1]
    if text:
        blocks.append(NS(type="text", text=text))
    calls = message.get("tool_calls") or []
    for i, call in enumerate(calls):
        call["id"] = call.get("id") or f"call_{i}"
        function = call["function"]
        arguments = _arguments(function.get("arguments"))
        blocks.append(NS(type="tool_use", id=call["id"], name=function["name"], input=arguments))
    stop = {"length": "max_tokens", "content_filter": "refusal"}.get(reason or "", "end_turn")
    usage = data.get("usage") or {}
    return NS(
        content=blocks,
        stop_reason="tool_use" if calls else "refusal" if message.get("refusal") else stop,
        usage=NS(
            input_tokens=usage.get("prompt_tokens") or 0,
            output_tokens=usage.get("completion_tokens") or 0,
        ),
    )


class OpenAICompatible:
    def __init__(self, settings: Settings, http: httpx2.AsyncClient | None = None):
        self.url = settings.llm_base_url.rstrip("/") + "/chat/completions"
        self.headers = (
            {"Authorization": f"Bearer {settings.llm_api_key}"} if settings.llm_api_key else {}
        )
        self.retries = settings.llm_max_retries
        self.max_output_tokens = settings.llm_max_output_tokens
        self.gap = 60 / settings.llm_max_rpm if settings.llm_max_rpm else 0.0
        self.http = http or httpx2.AsyncClient(timeout=settings.llm_timeout)
        self._next_slot = 0.0

    async def _pace(self) -> None:
        """Spaces requests evenly, over all workers of this process."""
        now = time.monotonic()
        slot = max(now, self._next_slot)
        self._next_slot = slot + self.gap
        await asyncio.sleep(slot - now)

    async def __call__(self, **request: Any) -> NS:
        body = to_chat(request, self.max_output_tokens)
        for attempt in range(self.retries + 1):
            await self._pace()
            wait = min(2.0**attempt, MAX_WAIT)
            try:
                response = await self.http.post(self.url, json=body, headers=self.headers)
            except httpx2.TransportError as exc:
                status, problem = 0, f"{type(exc).__name__} from {self.url}"
            else:
                status = response.status_code
                if status == 200:
                    return from_chat(response.json())
                problem = f"HTTP {status}: {redact_text(response.text[:400])}"
                try:
                    wait = min(max(wait, float(response.headers["retry-after"])), MAX_WAIT)
                except (KeyError, ValueError):
                    pass
            if status and status not in RETRYABLE:
                break
            if attempt < self.retries:
                # Without this a slow provider looks like a hung program.
                log.warning(
                    "Model call failed (%s). Retry %d of %d in %.0f s.",
                    f"HTTP {status}" if status else problem, attempt + 1, self.retries, wait,
                )  # fmt: skip
                await asyncio.sleep(wait)
        # Problems every invoice would share stop the run instead of failing invoices one by one.
        if status == 429:
            raise ConfigError(
                f"Rate limit or daily quota reached. Continue later with `apex run`, or lower "
                f"APEX_LLM_MAX_RPM. {problem}"
            )
        if status in (401, 403, 404) or "does not support tools" in problem:
            raise ConfigError(f"The model provider refused the request. {problem}")
        raise ProviderError(problem)
