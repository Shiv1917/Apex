"""Stage 4: the decision. Plain, deterministic Python; no model is involved.

`decide` collects reason codes from validated facts. AUTO_POST needs an empty list *and* every positive
condition in `_may_auto_post`, so a fact that is missing or unknown can never turn into a payment.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import UTC, datetime
from decimal import Decimal

from apex.agent.extract import REQUIRED
from apex.config import Policy
from apex.models import Decision, ExtractedInvoice, MatchResult, Outcome, ReasonCode

R = ReasonCode


def price_difference(m: MatchResult) -> Decimal:
    """Absolute price deviation of the whole invoice. Opposite deviations do not cancel out."""
    return sum(
        (
            abs((line.unit_price_invoice - line.unit_price_po) * line.qty_invoiced)
            for line in m.line_matches
            if line.unit_price_po is not None
        ),
        Decimal(0),
    )


def price_over_tolerance(m: MatchResult, policy: Policy) -> bool:
    """Both limits apply: a percentage per line and an amount per invoice."""
    if price_difference(m) > policy.price_variance_tolerance_abs:
        return True
    return any(
        line.price_variance_pct is None
        and line.po_line_id is not None
        or abs(line.price_variance_pct or 0) > policy.price_variance_tolerance_pct
        for line in m.line_matches
    )


def quantity_exceeded(m: MatchResult, policy: Policy) -> bool:
    """Billed now plus billed earlier must not exceed what arrived. A line with no PO line was never
    ordered, so nothing of it was received."""
    billed: dict[str, Decimal] = defaultdict(Decimal)
    for line in m.line_matches:
        if line.po_line_id is None:
            return True
        billed[line.po_line_id] += line.qty_invoiced
    return any(
        billed[line.po_line_id or ""] + line.qty_previously_invoiced
        > line.qty_received + policy.quantity_tolerance
        for line in m.line_matches
    )


def reasons(
    x: ExtractedInvoice, m: MatchResult, validation: list[ReasonCode], policy: Policy
) -> list[ReasonCode]:
    codes = list(validation)
    if x.suspicious_instructions:
        codes.append(R.INJECTION_DETECTED)
    if m.bank_details_match_master is False:
        codes.append(R.BANK_DETAILS_MISMATCH)
    if x.document_type == "credit_note":
        codes.append(R.CREDIT_NOTE)
    if m.duplicate_of and (m.duplicate_similarity or 0) >= policy.near_duplicate_min_similarity:
        codes.append(R.DUPLICATE if m.duplicate_similarity == 1.0 else R.NEAR_DUPLICATE)

    if m.supplier_id is None:
        if x.supplier_name:  # otherwise the missing name is already reported
            codes.append(R.SUPPLIER_NOT_FOUND)
    else:
        if m.supplier_match_score < policy.supplier_fuzzy_min_score:
            codes.append(R.SUPPLIER_LOW_CONFIDENCE)
        if m.po_number is None:
            ambiguous = not x.po_reference and len(m.candidate_pos) > 1
            codes.append(R.AMBIGUOUS_PO if ambiguous else R.NO_PO_FOUND)

    if m.po_number is not None:
        if m.po_status == "CLOSED":
            codes.append(R.PO_CLOSED)
        if m.currency_matches_po is False:
            codes.append(R.CURRENCY_MISMATCH)  # prices in two currencies cannot be compared
        elif price_over_tolerance(m, policy):
            codes.append(R.PRICE_VARIANCE_OVER_TOLERANCE)
        if quantity_exceeded(m, policy):
            codes.append(R.QTY_EXCEEDS_RECEIVED)

    if x.total is not None and x.currency is not None:
        limit = policy.auto_post_max_total.get(x.currency)
        if limit is None or abs(x.total) > limit:
            codes.append(R.OVER_AUTO_POST_LIMIT)
    return list(dict.fromkeys(codes))


def _may_auto_post(x: ExtractedInvoice, m: MatchResult, policy: Policy) -> bool:
    return (
        x.document_type == "invoice"
        and all(
            getattr(x, f) and x.field_confidence.get(f, 0.0) >= policy.min_field_confidence
            for f in REQUIRED
        )
        and x.total is not None
        and x.total > 0
        and m.supplier_id is not None
        and m.bank_details_match_master is True
        and m.po_number is not None
        and m.po_status == "OPEN"
        and m.currency_matches_po is True
        and m.duplicate_of is None
        and len(m.line_matches) == len(x.lines) > 0
    )


def decide(
    invoice_id: str,
    x: ExtractedInvoice | None,
    m: MatchResult | None,
    validation: list[ReasonCode],
    policy: Policy,
    *,
    cost_limit: bool = False,
    proposed_by_llm: str | None = None,
    now: datetime | None = None,
) -> Decision:
    """`x` or `m` is None only if the cost guard stopped the invoice before that stage."""
    codes = [R.COST_LIMIT] if cost_limit else []
    if x is not None and m is not None:
        codes += reasons(x, m, validation, policy)
    elif x is not None:
        codes += validation
        if x.suspicious_instructions:
            codes.append(R.INJECTION_DETECTED)

    outcome: Outcome = "HOLD_FOR_REVIEW"
    security = R.BANK_DETAILS_MISMATCH in codes or R.INJECTION_DETECTED in codes
    if not security and (R.DUPLICATE in codes or R.NEAR_DUPLICATE in codes):
        outcome = "REJECT_DUPLICATE"
    elif not codes and x is not None and m is not None and _may_auto_post(x, m, policy):
        outcome = "AUTO_POST"
    elif not codes:
        codes.append(R.EXTRACTION_LOW_CONFIDENCE)  # some fact is unknown: say so rather than guess
    return Decision(
        invoice_id=invoice_id,
        outcome=outcome,
        reason_codes=codes,
        fraud_risk=R.BANK_DETAILS_MISMATCH in codes,
        injection_detected=R.INJECTION_DETECTED in codes,
        explanation="",
        proposed_by_llm=proposed_by_llm,
        policy_version=policy.policy_version,
        decided_at=now or datetime.now(UTC),
    )
