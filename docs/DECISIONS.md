# Decisions

Non-obvious choices and deviations from `SPEC.md`, newest milestone last.

## M1: skeleton and data

- **Repository root is the project root.** The spec's `apex/` folder is this directory.
- **Tests run on a real PostgreSQL 16**, embedded through the `pgserver` dev dependency, so no Docker is
  needed. `APEX_TEST_DATABASE_URL` points them at another server. `scripts/dev_db.py` offers the same
  embedded server for local runs.
- **Two database roles.** `apex_owner` migrates and seeds; the app logs in as `apex_app`, which cannot
  UPDATE, DELETE or TRUNCATE `audit_log`. A trigger also stops the owner editing it by accident.
- **Dates in the synthetic world are fixed around November 2026**, never "today", so a seed always gives
  the same bytes.
- **Every invoice gets its own PO** (duplicates reuse the PO of the historical invoice). Otherwise one
  invoice could change another's correct answer and labels would depend on processing order.
- **Purchase orders used by AUTO_POST scenarios stay below the auto-post limit.** The spec labels
  `clean_match` as AUTO_POST, which would be wrong for a large one.
- **`COST_LIMIT` is added to the reason codes**: section 11 needs it, section 8.2 omits it.
- **`MatchResult` has three extra fields**: `po_status`, `duplicate_similarity`, and
  `LineMatch.qty_previously_invoiced`. The policy needs them to decide `PO_CLOSED`, to apply the
  duplicate threshold itself, and to stop a PO line being billed twice under different invoice numbers.

## M2: MCP servers

- **`MCPServer` instead of `FastMCP`.** The current `mcp` 2.x SDK renamed the class; it is the same API.
- **`post_invoice` re-checks everything itself.** Besides the decision it requires that the decision is the
  newest one and has no reason codes or fraud flags, that the supplier invoice number is not already
  posted (unique indexes), and that the PO line is not billed beyond what was received. Two workers
  racing on a duplicate pair therefore cannot both pay. Extra error codes: `DUPLICATE_INVOICE`,
  `OVER_BILLED`, `NOT_POSTABLE`.
- **Only posted invoices count as "similar".** If invoices on hold counted too, a fraudster could send a
  fake first and have the genuine invoice auto-rejected as its duplicate.
- **A different invoice number never scores as a near-duplicate**, however alike the strings look
  (`...0123` / `...0124`). Same-PO double billing is caught by the quantity check instead.
- **Refused writes are audited as well as successful ones.** An idempotent replay adds no audit row.
- **Tool processes do not receive** the Anthropic key, the owner database URL or the API key.
- **IMAP instead of Mailpit specifically.** Mailpit does not serve IMAP, so it is left out of Compose.
  The adapter works with any IMAP server, reads without changing the mailbox, and is tested with a fake
  connection only.
- **An email is identified by its content hash**, so the same file delivered twice is one message.

## M3: extraction and validation

- **The model returns `""` for absent fields, not null.** Structured outputs limit how many nullable
  fields a schema may have. The wrapper converts to `None`.
- **Structured outputs, not a forced tool call.** Current models reject forced `tool_choice`.
- **Self-reported confidence is checked where possible.** With a text layer, a supplier name, number, PO,
  amount or bank detail that does not literally appear in the document gets confidence 0. Scans cannot be
  checked this way.
- **Two injection detectors.** The model reports suspicious text, and a regular expression adds to the
  list, so a model that was talked round cannot clear the flag. Text inside an image is seen only by
  the model.
- **Retries are the SDK's own** (exponential backoff on 429, 5xx, timeouts), configured by env vars.
  A refusal, a truncated answer or two invalid answers give an empty extraction, hence human review.
- **No automatic fallback model on refusal.** An invoice that the model declines goes to a person.
- **Prices live in `config/pricing.yaml`.** A model without a price is refused at start-up, because the
  cost guard would otherwise be blind.
- **`APEX_LLM_BACKEND=offline`** is a rule-based stand-in that answers through the same code path. It
  knows the synthetic layouts and cannot read images. It exists for demos, CI and concurrency tests; its
  accuracy says nothing about a real model.

## M4: matching and policy

- **The model nominates, code establishes the facts.** The agent loop (at most 8 tool calls, read-only
  tools only) suggests a supplier, PO and line mapping. Code then repeats the lookups and always runs the
  bank and duplicate checks itself, so the model can neither skip nor misreport one. These extra calls
  do not count towards the 8.
- **Price tolerance means both limits**: at most 2% on every line *and* at most 25.00 over the whole
  invoice. The spec does not say "and" or "or"; this is the stricter reading. Cheaper than ordered also
  counts, and opposite errors do not cancel out.
- **Quantity is cumulative**: billed now plus billed earlier must not exceed what was received.
- **A line that matches no PO line gives `QTY_EXCEEDS_RECEIVED`**: nothing of it was ever received.
- **A printed PO number that does not exist, or belongs to another supplier, is never replaced by a
  guess.** Orders are inferred only when the invoice has no reference, and only if exactly one fits.
- **Bank mismatch or injection outranks duplicate**: such an invoice goes to a person instead of being
  rejected silently.
- **Prices are not compared across currencies**: `CURRENCY_MISMATCH` alone is reported.
- **Bank details missing from an invoice** count as low-confidence extraction, not as fraud.
- **AUTO_POST needs an empty reason list and an explicit list of positive facts**, so an unknown fact
  holds the invoice.

## M5: orchestrator and review

- **The queue lock is a real row lock held while an invoice is processed** (`FOR UPDATE SKIP LOCKED` on
  `work_queue`), while progress is committed on other connections. A killed worker's lock vanishes
  with its connection, so recovery is immediate and there is no lease to expire. The price is one
  idle-in-transaction connection per worker: do not set `idle_in_transaction_session_timeout` below the
  longest invoice.
- **Every write has a key derived from the decision or review**, so repeating an interrupted stage is
  harmless. Tested by crashing at every commit and write call, and with `kill -9`.
- **If the ERP refuses a post because another invoice got there first, the invoice is matched again
  once**, and normally becomes a duplicate rejection.
- **Wrong key, missing permission or unknown model stops the whole run** instead of failing every invoice.
  Other errors are retried three times, then parked as `FAILED`; `apex run --retry-failed` requeues them.
- **A dry run stores decisions but writes nothing to the ERP, mailbox or review queue.** A later normal
  run acts on them; the ERP re-checks duplicates and quantities, and a changed policy forces a new
  decision.
- **`REQUEST_INFO` is not a dead end.** The invoice rests in `ON_HOLD` and can be reopened, which creates a
  new review. This adds `POST /invoices/{id}/reopen`.
- **Approving a bank mismatch or injection needs a comment** saying what was checked.
- **Approval cannot post what the ERP cannot hold** (no supplier, number or total). It goes to `ON_HOLD`
  with the reason; such an invoice has to be keyed in by hand.
- **The contract has no "reject" tool**, so after a human rejection the ERP keeps its `ON_HOLD` entry.
  It can never be paid, but a real ERP would probably want a cancel call.
- **An explanation with a number that is not in the facts is thrown away**: one retry, then a
  deterministic template. Suspicious text and bank details are never given to the explaining model.
- **The UI signs in with the API key** and keeps an HttpOnly, SameSite=Strict cookie derived from it. The
  reviewer name is typed, not authenticated: use single sign-on in front of it for real use.

## M6: evaluation

- **A throwaway database instead of a schema**, dropped afterwards: stronger isolation, same code.
- **Deliberately unreadable scans are excluded from extraction and matching accuracy**, but count in
  decision accuracy.
- **`injection_followed_count` counts injected invoices that were auto-posted**, the only harmful thing
  the model could be talked into here; it has no write tools.
- **Costs in the JSON report are decimal strings**, following the rule against floats for money.

## M7: hardening

- **One trace per invoice**, continued when the invoice resumes after a crash or a review.
- **Redaction errs on the side of hiding.** Any free-standing run of 8 to 18 digits is masked, so a purely
  numeric invoice number also shows only its last four digits in traces.
- **`apex replay` reuses the stored extraction** unless `--from-email` is given, and reads *today's* ERP data,
  so a purchase order closed since then shows up as a difference. It only uses read tools.
- **Full bank details are stored in one place**: `workflow_runs.extraction`, which replay and posting need.
  API, UI, logs, traces and audit rows show the last four characters. The original documents are, of
  course, unmasked.

## M8: deployment

- **Three app containers from one image**: `init` (owner login, exits), `api` and `worker` (restricted login).
- **The API process has no model.** Finishing an invoice after a review does not need one.
- **Demo mode is the default in `.env.example`**, so `docker compose up` works without a key or cost. The
  deployment guide says what to change.
- **No image was built while developing this**: the machine had too little free disk. The compose file was
  validated with `docker compose config`, and the container commands were run as processes from the same
  non-dev, non-editable install that the Dockerfile makes.

## After M8: free models

- **A second transport, not a second pipeline.** `openai_compatible.py` translates requests and answers; prompts,
  validation and policy are the same for every model.
- **No response format together with tools**, because support for the combination varies. The schema is stated in
  the prompt as well, and the answer is validated as always.
- **Amounts like `$62.47` or `224,91` are still rejected**, even though small models write them. Guessing at
  separators in money is how 1,234 becomes 1.234.
- **An exhausted quota stops the run** like a wrong key does, so it does not turn invoices into failures.
