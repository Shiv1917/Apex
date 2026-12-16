# Deployment guide

For the IT team that runs APex. The mock ERP has to be replaced before real use; see "Connecting your ERP".

## Requirements

- Docker with Compose v2, or Python 3.12 and PostgreSQL 16
- Outbound HTTPS to `api.anthropic.com`. **Invoice content, including supplier bank details printed on it, is sent
  there.** Clear this with your data protection officer first.
- No inbound access from the internet. APex speaks plain HTTP and binds to localhost: put a reverse proxy
  with TLS, and preferably single sign-on, in front of it.

## Installing

1. `cp .env.example .env` and replace every `change-me` value.
2. Set `APEX_DEMO_DATA=false`.
3. Set `APEX_LLM_BACKEND=anthropic`, `APEX_MODEL` and `ANTHROPIC_API_KEY`. Check the prices in
   `config/pricing.yaml`; the cost limit depends on them.
4. Review `config/policy.yaml` with the finance team.
5. `docker compose up --build -d`

| container | job |
|---|---|
| `postgres` | database |
| `init` | migrates, then exits. The only one with the owner password |
| `api` | API and review UI on port 8000 |
| `worker` | looks for new mail every 15 seconds |

To upgrade: back up, get the new version, `docker compose up --build -d`. Migrations run automatically.

## Settings

`.env.example` describes every variable. The ones to know:

| variable | meaning |
|---|---|
| `APEX_READ_ONLY` | kill switch, see below |
| `APEX_MAX_COST_PER_INVOICE_USD` | an invoice that costs more goes to a person |
| `APEX_API_KEY` | full access to API and UI. Treat it as a password |
| `APEX_DATABASE_URL` | runtime login, must be the `apex_app` role |
| `APEX_ADMIN_DATABASE_URL` | owner login, for `db init`, `generate` and `eval` only |
| `APEX_IMAP_*` | mailbox to read. Without it, `.eml` files are taken from `data/inbox` |
| `APEX_SLACK_WEBHOOK` | announces new reviews. Supplier name and amounts are sent to Slack |
| `LANGFUSE_*` | also sends traces to Langfuse, with bank details masked |

A change to `.env` or `policy.yaml` takes effect after `docker compose up --build -d`.

## Kill switch

Set `APEX_READ_ONLY=true` in `.env`, then:

```bash
docker compose up -d
```

All writing tools now answer `READ_ONLY`: nothing is posted, held or marked as processed. Invoices are still
read and decided, which costs model calls; `docker compose stop worker` stops that too. Reviewers' answers are
stored and carried out later. Set it back to `false` and repeat the command to continue.

To try out a policy without side effects: `apex run --dry-run`.

## Monitoring

- `GET /health`: no key needed; fails if the database is unreachable
- `GET /metrics`: share posted automatically, queue, open reviews, failures, cost, latency
- `apex status`: invoices per state. Look at `FAILED` with `apex show <id>`, fix the cause, then
  `apex run --retry-failed`
- `traces/*.jsonl`: every model and tool call. `trace_id` is in `apex show`

Worth an alert: `failed` above 0, `pending_reviews` growing, a sudden rise in the share posted automatically.

A wrong API key or unknown model stops the worker, which Docker then restarts again and again. No invoice is
marked as failed; see `docker compose logs worker`.

## Backup

Back up both, at the same time:

```bash
docker compose exec -T postgres pg_dump -U apex_owner -Fc apex > apex.dump
docker run --rm -v apex_data:/data -v "$PWD":/out alpine tar czf /out/apex-data.tgz /data
```

(The volume name starts with the project folder's name; check with `docker volume ls`.) Restore into an empty
database with `pg_restore -U apex_owner -d apex`. Practise it once.

## Data retention

| data | where | suggestion |
|---|---|---|
| emails and attachments | `data` volume | your statutory period for invoices |
| decisions, reviews, audit log | PostgreSQL | same |
| extracted data with full bank details | `workflow_runs.extraction` | same; restrict database access |
| traces: document text, bank details masked | `traces` volume, one file per day | 30 to 90 days |

APex deletes nothing by itself. Traces can be deleted by file date. `audit_log` refuses changes even from the
owner; removing old entries means disabling its trigger on purpose.

## Security notes

- The app's database role cannot change or delete audit entries.
- Anyone with `APEX_API_KEY` can approve payments, and the reviewer name is typed, not verified. For real use,
  put single sign-on in front and pass on the verified name.
- Tool processes do not receive the model key or the owner login.
- A worker keeps a transaction open while it processes an invoice. Do not set
  `idle_in_transaction_session_timeout` below a few minutes.

## Connecting your ERP

Re-implement `src/apex/mcp_servers/erp_server.py` with the same nine tools; nothing else talks to the ERP. The
contracts are in SPEC section 6.1, and `tests/test_mcp_servers.py` checks them.

- Return amounts as decimal strings, and errors as `{"error": {"code", "message"}}`.
- `get_purchase_order` must list, per line, what posted invoices have already billed (`invoiced`).
- `get_supplier` must not return bank details.
- `find_similar_invoices` returns posted invoices only. `1.0` means the same number; 0.92 and above is
  treated as a duplicate.
- **`post_invoice` is the last safeguard.** Keep its checks: current decision or human approval, no duplicate,
  no over-billing. Use `idempotency_key` as your ERP's external reference, so a repeated call cannot create a
  second document. Here the posting and the key are one database transaction; with a remote ERP they are
  not, so on a repeat ask the ERP for that reference first.
- `invoices` holds the ERP's data in the mock. `decisions`, `reviews`, `workflow_runs` and `audit_log` belong to
  APex and stay in PostgreSQL.

Before going live, run real past invoices with `--dry-run` and compare the decisions with what your team did.
