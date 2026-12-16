# Architecture

```mermaid
flowchart LR
    inbox[(Inbox<br/>.eml files or IMAP)]
    model([Language model])
    person([AP clerk])

    subgraph worker [apex run]
        orchestrator[Orchestrator<br/>state machine]
        extract[Extract]
        validate[Validate]
        match[Match]
        policy[Policy engine]
        explain[Explain]
        orchestrator --> extract --> validate --> match --> policy --> explain
    end

    subgraph servers [MCP tool servers]
        mail[mail_server]
        erp[erp_server]
        review[review_server]
    end

    api[API and review UI<br/>apex serve]
    db[(PostgreSQL)]
    traces[(traces/*.jsonl)]

    extract & match & explain <--> model
    orchestrator -- post, hold, ask --> servers
    match -- read only --> erp
    inbox --> mail
    servers --> db
    orchestrator --> db
    orchestrator --> traces
    person <--> api
    api --> db
```

`Validate` and `Policy engine` have no connection to the model: that is the central design rule.

## States of an invoice

```mermaid
stateDiagram-v2
    [*] --> RECEIVED
    RECEIVED --> EXTRACTED: model reads the document
    EXTRACTED --> VALIDATED: sums, dates, confidence
    VALIDATED --> MATCHED: supplier, order, receipts
    MATCHED --> DECIDED: policy and explanation
    DECIDED --> POSTED: AUTO_POST
    DECIDED --> REJECTED: REJECT_DUPLICATE
    DECIDED --> AWAITING_HUMAN: HOLD_FOR_REVIEW
    AWAITING_HUMAN --> RESOLVED: clerk answers
    RESOLVED --> POSTED: approve
    RESOLVED --> REJECTED: reject
    RESOLVED --> ON_HOLD: request info
    ON_HOLD --> DECIDED: reopen
    DECIDED --> VALIDATED: another invoice was posted first
```

Any state can go to `FAILED`. It is retried up to three times from the state it failed in. If the cost limit
is hit, an invoice goes straight to `DECIDED` with a hold.

## Who may do what

| part | reads | writes | can it post? |
|---|---|---|---|
| model | document text or images, read-only ERP lookups | nothing | no |
| policy engine (`policy.py`) | validated facts, `policy.yaml` | a decision | only decides |
| `post_invoice` in `erp_server` | decision, review, posted invoices | the posting | yes, after checking again |
| clerk | summary, evidence, document | an answer | approves |

## How a wrong payment is prevented

1. Document text is marked as untrusted. Text that addresses an AI is recorded by the model and, separately,
   by a regular expression. Either one holds the invoice.
2. A value that is not literally in the document's text layer loses its confidence.
3. The model nominates a supplier, order and line mapping. Code fetches the records itself and always runs
   the bank and duplicate checks.
4. The policy posts only with no reason code *and* a list of positive facts. Unknown means hold.
5. `post_invoice` wants the newest decision for that invoice, or a human approval, and checks duplicates and
   quantities again under a lock.
6. Unique database indexes make a second posting of the same supplier invoice impossible.

**What remains:** a scan has no text layer to check against, so a misread amount on a scan is caught only if it
breaks the arithmetic, the price comparison or the model's own confidence. Suspicious text that is only
in an image is seen only by the model.

## Surviving a crash

A worker locks one row of `work_queue` for as long as it works on an invoice, and other workers skip locked
rows. Each stage commits its output to `workflow_runs` on another connection. When a process dies,
PostgreSQL drops the lock and the next worker continues from the last committed stage. Repeating that stage
is safe because each write carries an idempotency key.

## Where things are

| path | content |
|---|---|
| `src/apex/models.py` | every data contract |
| `src/apex/agent/orchestrator.py` | state machine, queue, side effects |
| `src/apex/agent/{documents,extract,match,policy,explain}.py` | the stages |
| `src/apex/agent/llm.py` | the only code that calls a model |
| `src/apex/agent/offline.py` | rule-based stand-in for demos and tests |
| `src/apex/mcp_servers/` | the three tool servers |
| `src/apex/generator/` | synthetic world |
| `src/apex/eval/` | evaluation |
| `src/apex/api/` | API and UI |
