-- ERP (mock) ---------------------------------------------------------------
CREATE TABLE suppliers (
    supplier_id      text PRIMARY KEY,
    name             text NOT NULL,
    aliases          text[] NOT NULL DEFAULT '{}',
    vat_number       text,
    country          text NOT NULL,
    default_currency text NOT NULL,
    email            text NOT NULL,
    bank             jsonb NOT NULL
);

CREATE TABLE purchase_orders (
    po_number   text PRIMARY KEY,
    supplier_id text NOT NULL REFERENCES suppliers,
    currency    text NOT NULL CHECK (currency IN ('GBP', 'EUR', 'USD')),
    status      text NOT NULL CHECK (status IN ('OPEN', 'CLOSED')),
    order_date  date NOT NULL,
    total       numeric(14, 2) NOT NULL
);
CREATE INDEX ON purchase_orders (supplier_id);

CREATE TABLE purchase_order_lines (
    po_line_id  text PRIMARY KEY,
    po_number   text NOT NULL REFERENCES purchase_orders,
    line_no     int NOT NULL,
    description text NOT NULL,
    quantity    numeric(14, 3) NOT NULL,
    unit_price  numeric(14, 4) NOT NULL,
    line_total  numeric(14, 2) NOT NULL
);
CREATE INDEX ON purchase_order_lines (po_number);

CREATE TABLE goods_receipts (
    grn_id       text PRIMARY KEY,
    po_line_id   text NOT NULL REFERENCES purchase_order_lines,
    qty_received numeric(14, 3) NOT NULL CHECK (qty_received > 0),
    received_at  date NOT NULL
);
CREATE INDEX ON goods_receipts (po_line_id);

CREATE TABLE invoices (
    invoice_id          text PRIMARY KEY,
    supplier_id         text REFERENCES suppliers,
    invoice_number      text,
    number_key          text,
    invoice_date        date,
    currency            text,
    total               numeric(14, 2),
    po_number           text REFERENCES purchase_orders,
    status              text NOT NULL CHECK (status IN ('ON_HOLD', 'POSTED')),
    reason_codes        text[] NOT NULL DEFAULT '{}',
    erp_document_number text UNIQUE,
    decision_id         text,
    posted_at           timestamptz
);
-- Last line of defence against double payment, including two workers racing on a duplicate pair.
CREATE UNIQUE INDEX invoices_posted_number ON invoices (supplier_id, upper(invoice_number))
    WHERE status = 'POSTED';
CREATE UNIQUE INDEX invoices_posted_key_total ON invoices (supplier_id, number_key, total)
    WHERE status = 'POSTED';
CREATE SEQUENCE erp_document_seq START 500001;

CREATE TABLE invoice_lines (
    invoice_id text NOT NULL REFERENCES invoices,
    idx        int NOT NULL,
    po_line_id text REFERENCES purchase_order_lines,
    quantity   numeric(14, 3) NOT NULL,
    PRIMARY KEY (invoice_id, idx)
);
CREATE INDEX ON invoice_lines (po_line_id);

-- Mail ---------------------------------------------------------------------
CREATE TABLE processed_messages (
    message_id   text PRIMARY KEY,
    invoice_id   text NOT NULL,
    processed_at timestamptz NOT NULL DEFAULT now()
);

-- Workflow -----------------------------------------------------------------
-- A worker holds a row lock here (FOR UPDATE SKIP LOCKED) for as long as it works on the message.
-- Progress is committed to workflow_runs on another connection, so a crash drops the lock at once
-- and loses no completed stage.
CREATE TABLE work_queue (
    message_id      text PRIMARY KEY,
    received_at     timestamptz NOT NULL,
    done            boolean NOT NULL DEFAULT false,
    next_attempt_at timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON work_queue (received_at) WHERE NOT done;

CREATE TABLE workflow_runs (
    invoice_id       text PRIMARY KEY,
    message_id       text NOT NULL UNIQUE,
    state            text NOT NULL,
    failed_from      text,
    attempts         int NOT NULL DEFAULT 0,
    message          jsonb,
    extraction       jsonb,
    validation_codes text[] NOT NULL DEFAULT '{}',
    match            jsonb,
    proposed_by_llm  text,
    decision_id      text,
    review_id        text,
    llm_calls        int NOT NULL DEFAULT 0,
    input_tokens     bigint NOT NULL DEFAULT 0,
    output_tokens    bigint NOT NULL DEFAULT 0,
    cost_usd         numeric(14, 6) NOT NULL DEFAULT 0,
    latency_ms       bigint NOT NULL DEFAULT 0,
    trace_id         text,
    errors           jsonb NOT NULL DEFAULT '[]',
    created_at       timestamptz NOT NULL DEFAULT now(),
    updated_at       timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON workflow_runs (state);

CREATE TABLE decisions (
    decision_id text PRIMARY KEY,
    invoice_id  text NOT NULL,
    outcome     text NOT NULL CHECK (outcome IN ('AUTO_POST', 'HOLD_FOR_REVIEW', 'REJECT_DUPLICATE')),
    body        jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);
CREATE INDEX ON decisions (invoice_id);

CREATE TABLE reviews (
    review_id    text PRIMARY KEY,
    invoice_id   text NOT NULL,
    request      jsonb NOT NULL,
    status       text NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING', 'RESOLVED')),
    reviewer     text,
    action       text CHECK (action IN ('APPROVE_POST', 'REJECT', 'REQUEST_INFO')),
    comment      text,
    created_at   timestamptz NOT NULL DEFAULT now(),
    responded_at timestamptz
);
CREATE INDEX ON reviews (status);

-- Timeline shown by `apex show` and the API: state changes, LLM calls, tool calls.
CREATE TABLE run_events (
    event_id   bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    invoice_id text NOT NULL,
    ts         timestamptz NOT NULL DEFAULT clock_timestamp(),
    kind       text NOT NULL,
    data       jsonb NOT NULL
);
CREATE INDEX ON run_events (invoice_id);

CREATE TABLE idempotency_keys (
    key         text PRIMARY KEY,
    tool        text NOT NULL,
    args_hash   text NOT NULL,
    result_json jsonb NOT NULL,
    created_at  timestamptz NOT NULL DEFAULT now()
);

CREATE TABLE audit_log (
    audit_id    bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
    actor       text NOT NULL,
    tool        text NOT NULL,
    args_json   jsonb NOT NULL,
    result_json jsonb NOT NULL,
    ts          timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- Runtime role -------------------------------------------------------------
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'apex_app') THEN
        CREATE ROLE apex_app NOLOGIN;  -- `apex db init` sets LOGIN and the password
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO apex_app;
GRANT SELECT ON suppliers, purchase_orders, purchase_order_lines, goods_receipts TO apex_app;
-- Lets post_invoice lock a PO row (FOR UPDATE) while it checks for over-billing.
GRANT UPDATE (status) ON purchase_orders TO apex_app;
GRANT SELECT, INSERT, UPDATE ON invoices, invoice_lines, processed_messages, work_queue,
    workflow_runs, reviews TO apex_app;
GRANT SELECT, INSERT ON decisions, run_events, idempotency_keys, audit_log TO apex_app;
GRANT USAGE ON ALL SEQUENCES IN SCHEMA public TO apex_app;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM apex_app, PUBLIC;

-- Stops even the owner from editing history by accident.
CREATE FUNCTION audit_log_immutable() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only';
END $$;
CREATE TRIGGER audit_log_no_change BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION audit_log_immutable();
