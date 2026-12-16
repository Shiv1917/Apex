# APex

APex reads supplier invoices from an inbox, matches them against purchase orders and goods receipts, and
posts them, rejects duplicates, or asks a person. A language model reads the documents and proposes; a
policy engine in plain Python decides. The model has no way to move money.

## Quick start

With Docker, in demo mode (no API key needed):

```bash
cp .env.example .env
docker compose up --build
```

Open <http://localhost:8000> and sign in with the `APEX_API_KEY` from `.env`. The worker processes 250
synthetic invoices; the ones it will not post itself wait in the review queue.

Without Docker ([uv](https://docs.astral.sh/uv/) needed), on an embedded PostgreSQL:

```bash
cp .env.example .env
uv run python scripts/dev_db.py apex db init
uv run python scripts/dev_db.py apex generate --seed 42
uv run python scripts/dev_db.py apex run --workers 4
uv run python scripts/dev_db.py apex serve
```

With your own PostgreSQL 16, set the two database URLs in `.env` and leave out `python scripts/dev_db.py`.

## Using a real model

Demo mode (`APEX_LLM_BACKEND=offline`) is a rule-based stand-in. It knows the synthetic layouts and cannot
read scans, so every scan goes to a person. For the real thing, set in `.env`:

```
APEX_LLM_BACKEND=anthropic
APEX_MODEL=<model id, priced in config/pricing.yaml>
```

and sign in: on your own machine run `ant auth login`; in a container or on a server set
`ANTHROPIC_API_KEY`. Then try a few invoices before a full evaluation, because each one costs money:

```bash
apex eval --subset 15 --tag first-try
```

No Anthropic account? See [testing with a free model](docs/FREE_MODELS.md).

## Commands

| command | what it does |
|---|---|
| `apex db init` | apply migrations |
| `apex generate --seed 42` | synthetic suppliers, orders, receipts, emails and labels |
| `apex run [--workers N] [--limit N] [--dry-run] [--watch] [--retry-failed]` | process the inbox |
| `apex status` | invoices per state |
| `apex show <invoice_id>` | decision, explanation, timeline, tool calls, cost |
| `apex replay <invoice_id> [--from-email]` | run it again with today's code and policy, show differences |
| `apex eval [--subset N] [--model X] [--tag T]` | measure against the labels, write `reports/` |
| `apex eval compare a.json b.json` | difference between two reports |
| `apex serve` | API (docs at `/docs`) and review UI |

## Tests

```bash
uv run pytest                                      # no network, no Docker
APEX_MODEL=<model id> uv run pytest -m live        # ten real extractions
uv run ruff check . && uv run ruff format --check .
```

## More

- [Architecture](docs/ARCHITECTURE.md)
- [Deployment guide for IT teams](docs/DEPLOYMENT.md)
- [Measured results](docs/RESULTS.md)
- [Decisions and deviations from the spec](docs/DECISIONS.md)
