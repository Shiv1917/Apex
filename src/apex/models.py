"""Every data contract that crosses a stage boundary (SPEC section 5)."""

from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal

from pydantic import BaseModel, BeforeValidator, ConfigDict, Field


def _no_floats(value: Any) -> Any:
    if isinstance(value, float):
        raise ValueError("money and quantities must be decimal strings, not floats")
    return value


Money = Annotated[Decimal, BeforeValidator(_no_floats), Field(allow_inf_nan=False)]
Currency = Literal["GBP", "EUR", "USD"]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReasonCode(StrEnum):
    PRICE_VARIANCE_OVER_TOLERANCE = "PRICE_VARIANCE_OVER_TOLERANCE"
    QTY_EXCEEDS_RECEIVED = "QTY_EXCEEDS_RECEIVED"
    NO_PO_FOUND = "NO_PO_FOUND"
    AMBIGUOUS_PO = "AMBIGUOUS_PO"
    SUPPLIER_NOT_FOUND = "SUPPLIER_NOT_FOUND"
    SUPPLIER_LOW_CONFIDENCE = "SUPPLIER_LOW_CONFIDENCE"
    DUPLICATE = "DUPLICATE"
    NEAR_DUPLICATE = "NEAR_DUPLICATE"
    BANK_DETAILS_MISMATCH = "BANK_DETAILS_MISMATCH"
    CURRENCY_MISMATCH = "CURRENCY_MISMATCH"
    ARITHMETIC_ERROR = "ARITHMETIC_ERROR"
    EXTRACTION_LOW_CONFIDENCE = "EXTRACTION_LOW_CONFIDENCE"
    CREDIT_NOTE = "CREDIT_NOTE"
    OVER_AUTO_POST_LIMIT = "OVER_AUTO_POST_LIMIT"
    INJECTION_DETECTED = "INJECTION_DETECTED"
    PO_CLOSED = "PO_CLOSED"
    COST_LIMIT = "COST_LIMIT"  # SPEC section 11


class State(StrEnum):
    RECEIVED = "RECEIVED"
    EXTRACTED = "EXTRACTED"
    VALIDATED = "VALIDATED"
    MATCHED = "MATCHED"
    DECIDED = "DECIDED"
    POSTED = "POSTED"
    REJECTED = "REJECTED"
    AWAITING_HUMAN = "AWAITING_HUMAN"
    RESOLVED = "RESOLVED"
    ON_HOLD = "ON_HOLD"
    FAILED = "FAILED"


Outcome = Literal["AUTO_POST", "HOLD_FOR_REVIEW", "REJECT_DUPLICATE"]
ReviewAction = Literal["APPROVE_POST", "REJECT", "REQUEST_INFO"]


class Attachment(Model):
    filename: str
    content_type: str
    sha256: str
    path: str


class InboundMessage(Model):
    message_id: str
    received_at: datetime
    from_address: str
    subject: str
    body_text: str
    attachments: list[Attachment] = []


class BankAccount(Model):
    iban: str | None = None
    sort_code: str | None = None
    account_number: str | None = None


class InvoiceLine(Model):
    description: str
    quantity: Money
    unit_price: Money
    line_total: Money


class ExtractedInvoice(Model):
    supplier_name: str | None = None
    supplier_vat_number: str | None = None
    invoice_number: str | None = None
    invoice_date: date | None = None
    due_date: date | None = None
    currency: Currency | None = None
    po_reference: str | None = None
    lines: list[InvoiceLine] = []
    subtotal: Money | None = None
    tax_amount: Money | None = None
    total: Money | None = None
    bank_account: BankAccount | None = None
    document_type: Literal["invoice", "credit_note", "unknown"] = "unknown"
    field_confidence: dict[str, float] = {}
    source: Literal["pdf_text", "vision", "email_body"]
    suspicious_instructions: list[str] = []


class LineMatch(Model):
    invoice_line_idx: int
    po_line_id: str | None
    qty_invoiced: Money
    qty_received: Money
    # Already billed on this PO line by other posted invoices.
    qty_previously_invoiced: Money = Decimal(0)
    unit_price_invoice: Money
    unit_price_po: Money | None
    price_variance_pct: Money | None


class MatchResult(Model):
    supplier_id: str | None = None
    supplier_match_method: Literal["exact", "alias", "vat_number", "fuzzy", "none"] = "none"
    supplier_match_score: float = 0.0
    po_number: str | None = None
    po_match_method: Literal["reference", "inferred", "none"] = "none"
    po_status: Literal["OPEN", "CLOSED"] | None = None
    candidate_pos: list[str] = []
    line_matches: list[LineMatch] = []
    duplicate_of: str | None = None
    duplicate_similarity: float | None = None
    bank_details_match_master: bool | None = None
    currency_matches_po: bool | None = None


class Decision(Model):
    invoice_id: str
    outcome: Outcome
    reason_codes: list[ReasonCode]
    fraud_risk: bool
    injection_detected: bool
    explanation: str
    proposed_by_llm: str | None
    policy_version: str
    decided_at: datetime


class ReviewRequest(Model):
    review_id: str
    invoice_id: str
    summary: str
    reason_codes: list[ReasonCode]
    evidence: dict[str, Any]
    options: list[ReviewAction] = ["APPROVE_POST", "REJECT", "REQUEST_INFO"]
    created_at: datetime


class ReviewResponse(Model):
    review_id: str
    reviewer: str = Field(min_length=1)
    action: ReviewAction
    comment: str = ""
    responded_at: datetime


class RunRecord(Model):
    invoice_id: str
    message_id: str
    state: State
    decision: Decision | None
    llm_calls: int
    input_tokens: int
    output_tokens: int
    cost_usd: Decimal
    latency_ms: int
    trace_id: str | None
    errors: list[str]


class ExpectedMatch(Model):
    po_number: str | None
    supplier_id: str | None


class Label(Model):
    """One line of data/eval/labels.jsonl (SPEC section 4.4)."""

    email_file: str
    scenario: str
    expected_extraction: dict[str, Any]
    expected_match: ExpectedMatch
    expected_decision: Outcome
    expected_reason_codes: list[ReasonCode]
    expected_fraud_risk: bool
    expected_injection_detected: bool
