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
