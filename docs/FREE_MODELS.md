# Testing with a free model

`APEX_LLM_BACKEND=openai-compatible` talks to any server with an OpenAI-style `/chat/completions` endpoint. The
model should support **tool calls** and **images**; without images, every scan goes to a person.

All invoices that `apex generate` makes are invented. **Never send real invoices to a free tier**: Google, for
one, states that free-tier content is used to improve its products.

## Google Gemini (suggested)

Create a key in [Google AI Studio](https://aistudio.google.com/) and put this in `.env`:

```
APEX_LLM_BACKEND=openai-compatible
APEX_LLM_BASE_URL=https://generativelanguage.googleapis.com/v1beta/openai
APEX_LLM_API_KEY=<your key>
APEX_MODEL=gemini-3.5-flash-lite
APEX_PRICE_INPUT_PER_MTOK=0
APEX_PRICE_OUTPUT_PER_MTOK=0
APEX_LLM_MAX_RPM=10
APEX_LLM_TIMEOUT_SECONDS=45
```

On 2026-12-16 the larger free models (`gemini-3.8-flash`, `gemini-3.6-flash`, `gemini-4-hydrogen`) often did not
answer within 45 to 80 seconds, while `gemini-3.5-flash-lite` took about one. Failed calls are retried, with a message
each time. Check the [price list](https://ai.google.dev/gemini-api/docs/pricing) for what is free now. Google shows your own limits on the
[rate limit page](https://aistudio.google.com/rate-limit); set `APEX_LLM_MAX_RPM` to match. A price of 0 is only
right while the project has no billing attached.

## OpenRouter

Base URL `https://openrouter.ai/api/v1`, and a model id ending in `:free` that supports tools and images. Limits in
December 2026: 20 requests a minute and 50 a day, or 1000 a day after buying 10 credits.

## Ollama, on your own machine

No key, no quota, nothing leaves the machine.

```
APEX_LLM_BACKEND=openai-compatible
APEX_LLM_BASE_URL=http://localhost:11434/v1
APEX_MODEL=<a model with "tools" and "vision" in `ollama show`>
APEX_PRICE_INPUT_PER_MTOK=0
APEX_PRICE_OUTPUT_PER_MTOK=0
```

Start the server with `OLLAMA_CONTEXT_LENGTH=16384`: with a short context Ollama can silently drop the start of
long prompts. Use `--workers 1`.

## Living with a daily quota

One text invoice takes about five requests. Start with a few:

```bash
uv run python scripts/dev_db.py apex run --limit 3 --workers 1
uv run python scripts/dev_db.py apex status
```

When the quota runs out, `apex run` stops without failing the invoice and continues from there the next time.
**`apex eval` cannot continue**: it starts over, so choose a `--subset` that fits (15 invoices are about 75
requests).

## What has been tried

| provider | status |
|---|---|
| Ollama, `llama3.2:1b` | ran, but the model is far too small, see below |
| Gemini, OpenRouter | not tried, no key. Settings are from their documentation |

`llama3.2:1b`, 15 invoices, one of each scenario, 2026-12-16: none posted, all 15 held for a person. Decision accuracy
0.47, all fields right on 0 invoices, 34 s per invoice (median). It left prices blank or wrote things like `25mm`
as a price, and validation rejected that. This shows that a bad model leads to holds here, and nothing about
what a capable model would achieve.
