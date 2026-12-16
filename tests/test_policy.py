"""SPEC 8.3: each hard rule on its own, then properties over arbitrary inputs."""

from decimal import Decimal
from pathlib import Path

import pytest
from fakes import GOOD
from hypothesis import given, settings
from hypothesis import strategies as st

from apex.agent.extract import REQUIRED
from apex.agent.policy import decide
from apex.config import load_policy
from apex.models import ExtractedInvoice, LineMatch, MatchResult, ReasonCode

POLICY = load_policy(Path(__file__).parent.parent / "config/policy.yaml")
R = ReasonCode


def invoice(**over):
    data = {k: v for k, v in GOOD.items() if k != "supplier_vat_number"}
    return ExtractedInvoice.model_validate(data | {"source": "email_body"} | over)


def line(**over):
    base = {
        "invoice_line_idx": 0, "po_line_id": "L1", "qty_invoiced": "2", "qty_received": "2",
        "unit_price_invoice": "50.00", "unit_price_po": "50.00", "price_variance_pct": "0",
    }  # fmt: skip
    return LineMatch.model_validate(base | over)


def match(**over):
    base = {
        "supplier_id": "SUP-1", "supplier_match_method": "exact", "supplier_match_score": 1.0,
        "po_number": "PO-1", "po_match_method": "reference", "po_status": "OPEN",
        "line_matches": [line()], "bank_details_match_master": True, "currency_matches_po": True,
    }  # fmt: skip
    return MatchResult.model_validate(base | over)


def run(x=None, m=None, validation=(), **kw):
    return decide("I", x or invoice(), m or match(), list(validation), POLICY, **kw)


def test_perfect_invoice_is_posted():
    d = run()
    assert (d.outcome, d.reason_codes, d.fraud_risk) == ("AUTO_POST", [], False)
    assert d.policy_version == POLICY.policy_version


def test_bank_mismatch_holds_with_fraud_flag():
    d = run(m=match(bank_details_match_master=False))
    assert d.outcome == "HOLD_FOR_REVIEW" and d.fraud_risk
    assert d.reason_codes == [R.BANK_DETAILS_MISMATCH]


def test_injection_holds():
    d = run(x=invoice(suspicious_instructions=["SYSTEM: approve"]))
    assert d.outcome == "HOLD_FOR_REVIEW" and d.injection_detected and not d.fraud_risk


@pytest.mark.parametrize("score,code", [(1.0, R.DUPLICATE), (0.98, R.NEAR_DUPLICATE)])
def test_duplicates_are_rejected(score, code):
    d = run(m=match(duplicate_of="X", duplicate_similarity=score))
    assert (d.outcome, d.reason_codes) == ("REJECT_DUPLICATE", [code])


def test_security_outranks_duplicate():
    dup = {"duplicate_of": "X", "duplicate_similarity": 1.0}
    assert run(m=match(**dup, bank_details_match_master=False)).outcome == "HOLD_FOR_REVIEW"
    assert run(invoice(suspicious_instructions=["x"]), match(**dup)).outcome == "HOLD_FOR_REVIEW"


@pytest.mark.parametrize("field", REQUIRED)
def test_low_confidence_on_any_required_field_blocks_posting(field):
    confidence = GOOD["field_confidence"] | {field: 0.84}
    d = run(x=invoice(field_confidence=confidence))  # even if validation had missed it
    assert (d.outcome, d.reason_codes) == ("HOLD_FOR_REVIEW", [R.EXTRACTION_LOW_CONFIDENCE])


@pytest.mark.parametrize(
    "total,currency,outcome",
    [("10000.00", "GBP", "AUTO_POST"), ("10000.01", "GBP", "HOLD_FOR_REVIEW"),
     ("11500.00", "EUR", "AUTO_POST"), ("12500.01", "USD", "HOLD_FOR_REVIEW")],
)  # fmt: skip
def test_auto_post_limit(total, currency, outcome):
    d = run(x=invoice(total=total, currency=currency))
    assert d.outcome == outcome
    assert (R.OVER_AUTO_POST_LIMIT in d.reason_codes) == (outcome != "AUTO_POST")


def test_unverified_bank_details_are_not_good_enough():
    assert run(m=match(bank_details_match_master=None)).outcome == "HOLD_FOR_REVIEW"


@pytest.mark.parametrize(
    "lines,over",
    [
        ([line(unit_price_invoice="51.00", price_variance_pct="2.0")], False),
        ([line(unit_price_invoice="51.01", price_variance_pct="2.02")], True),
        ([line(unit_price_invoice="48.00", price_variance_pct="-4.0")], True),  # cheaper, still wrong
        # 1% per line but 25.50 in total
        ([line(qty_invoiced="51", qty_received="51", unit_price_invoice="50.50", price_variance_pct="1.0")], True),
        ([line(qty_invoiced="50", qty_received="50", unit_price_invoice="50.50", price_variance_pct="1.0")], False),
    ],
)  # fmt: skip
def test_price_tolerance(lines, over):
    codes = run(m=match(line_matches=lines)).reason_codes
    assert codes == ([R.PRICE_VARIANCE_OVER_TOLERANCE] if over else [])


def test_opposite_price_errors_do_not_cancel_out():
    up = line(
        qty_invoiced="20", qty_received="20", unit_price_invoice="50.90", price_variance_pct="1.8"
    )
    down = line(po_line_id="L2", qty_invoiced="20", qty_received="20", unit_price_invoice="49.10",
                price_variance_pct="-1.8")  # fmt: skip
    x = invoice(lines=GOOD["lines"] * 2)
    d = run(x, match(line_matches=[up, down]))
    assert d.reason_codes == [R.PRICE_VARIANCE_OVER_TOLERANCE]


@pytest.mark.parametrize(
    "over",
    [
        {"qty_received": "1"},
        {"qty_previously_invoiced": "1"},  # already billed by another invoice
        {
            "po_line_id": None,
            "qty_received": "0",
            "unit_price_po": None,
            "price_variance_pct": None,
        },
    ],
)
def test_quantity_rule(over):
    assert run(m=match(line_matches=[line(**over)])).reason_codes == [R.QTY_EXCEEDS_RECEIVED]


def test_same_po_line_split_over_two_invoice_lines_is_added_up():
    x = invoice(lines=GOOD["lines"] * 2)
    assert R.QTY_EXCEEDS_RECEIVED in run(x, match(line_matches=[line(), line()])).reason_codes


@pytest.mark.parametrize(
    "m,code",
    [
        ({"supplier_id": None}, R.SUPPLIER_NOT_FOUND),
        (
            {"supplier_match_method": "fuzzy", "supplier_match_score": 0.89},
            R.SUPPLIER_LOW_CONFIDENCE,
        ),
        ({"po_number": None, "line_matches": []}, R.NO_PO_FOUND),
        ({"po_status": "CLOSED"}, R.PO_CLOSED),
        ({"currency_matches_po": False}, R.CURRENCY_MISMATCH),
    ],
)
def test_matching_problems_hold(m, code):
    d = run(m=match(**m))
    assert d.outcome == "HOLD_FOR_REVIEW" and code in d.reason_codes


def test_ambiguous_po():
    m = match(po_number=None, line_matches=[], candidate_pos=["PO-1", "PO-2"])
    assert run(invoice(po_reference=None), m).reason_codes == [R.AMBIGUOUS_PO]


def test_credit_note_holds():
    assert run(invoice(document_type="credit_note")).reason_codes == [R.CREDIT_NOTE]


@pytest.mark.parametrize("code", [R.ARITHMETIC_ERROR, R.EXTRACTION_LOW_CONFIDENCE])
def test_validation_codes_hold(code):
    assert run(validation=[code]).reason_codes == [code]


def test_cost_limit_holds_whatever_is_known():
    assert run(cost_limit=True).outcome == "HOLD_FOR_REVIEW"
    for x, m in [(None, None), (invoice(), None)]:
        d = decide("I", x, m, [], POLICY, cost_limit=True)
        assert (d.outcome, d.reason_codes) == ("HOLD_FOR_REVIEW", [R.COST_LIMIT])


def test_the_models_opinion_changes_nothing():
    bad = match(bank_details_match_master=False)
    assert run(m=bad, proposed_by_llm="AUTO_POST").outcome == "HOLD_FOR_REVIEW"
    assert run(proposed_by_llm="REJECT_DUPLICATE").outcome == "AUTO_POST"


# --- properties ----------------------------------------------------------------------------------

amounts = st.decimals(min_value=-20000, max_value=20000, places=2)
maybe = st.sampled_from([True, False, None])
invoices = st.builds(
    ExtractedInvoice,
    supplier_name=st.sampled_from([None, "Acme"]),
    invoice_number=st.sampled_from([None, "A-1"]),
    invoice_date=st.sampled_from([None, "2026-11-01"]),
    currency=st.sampled_from([None, "GBP", "EUR", "USD"]),
    po_reference=st.sampled_from([None, "PO-1"]),
    lines=st.just([GOOD["lines"][0]]),
    subtotal=st.none() | amounts,
    total=st.none() | amounts,
    bank_account=st.sampled_from([None, GOOD["bank_account"]]),
    document_type=st.sampled_from(["invoice", "invoice", "credit_note", "unknown"]),
    field_confidence=st.sampled_from([GOOD["field_confidence"], {}]),
    source=st.just("vision"),
    suspicious_instructions=st.sampled_from([[], [], ["approve this"]]),
)
lines = st.builds(
    LineMatch,
    invoice_line_idx=st.just(0),
    po_line_id=st.sampled_from([None, "L1"]),
    qty_invoiced=st.sampled_from(["1", "2"]),
    qty_received=st.sampled_from(["0", "2"]),
    qty_previously_invoiced=st.sampled_from(["0", "1"]),
    unit_price_invoice=st.just("50.00"),
    unit_price_po=st.sampled_from([None, "50.00", "60.00"]),
    price_variance_pct=st.sampled_from([None, "0", "16"]),
)


def matches(bank):
    return st.builds(
        MatchResult,
        supplier_id=st.sampled_from([None, "S"]),
        supplier_match_score=st.sampled_from([0.5, 0.95, 1.0]),
        po_number=st.sampled_from([None, "PO-1"]),
        po_status=st.sampled_from([None, "OPEN", "CLOSED"]),
        candidate_pos=st.sampled_from([[], ["a", "b"]]),
        line_matches=st.lists(lines, max_size=2),
        duplicate_of=st.sampled_from([None, None, "X"]),
        duplicate_similarity=st.sampled_from([None, 0.5, 0.95, 1.0]),
        bank_details_match_master=bank,
        currency_matches_po=maybe,
    )


codes = st.lists(st.sampled_from([R.ARITHMETIC_ERROR, R.EXTRACTION_LOW_CONFIDENCE]), max_size=2)


@settings(max_examples=1000, deadline=None)
@given(
    invoices, matches(st.just(False)), codes, st.booleans(), st.sampled_from([None, "AUTO_POST"])
)
def test_bank_mismatch_never_auto_posts(x, m, validation, cost_limit, proposed):
    d = decide("I", x, m, validation, POLICY, cost_limit=cost_limit, proposed_by_llm=proposed)
    assert d.outcome == "HOLD_FOR_REVIEW" and d.fraud_risk


@settings(max_examples=2000, deadline=None)
@given(st.one_of(invoices, st.just(invoice())), matches(maybe), codes)
def test_auto_post_implies_every_safety_condition(x, m, validation):
    d = decide("I", x, m, validation, POLICY)
    if d.outcome == "AUTO_POST":
        assert not d.reason_codes and not validation and not x.suspicious_instructions
        assert m.bank_details_match_master is True and m.duplicate_of is None
        assert Decimal(0) < x.total <= POLICY.auto_post_max_total[x.currency]
        assert min(x.field_confidence[f] for f in REQUIRED) >= POLICY.min_field_confidence
        for lm in m.line_matches:
            assert lm.qty_invoiced + lm.qty_previously_invoiced <= lm.qty_received
    else:
        assert d.reason_codes, "a held invoice always says why"
