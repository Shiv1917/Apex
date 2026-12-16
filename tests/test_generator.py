import email
import json
from collections import Counter
from decimal import Decimal
from email.policy import default

import pytest

from apex.config import load_policy
from apex.generator.generate import SCENARIOS, Generator, allocate, write_dataset
from apex.models import Label
from apex.normalise import number_key


@pytest.fixture(scope="module")
def full():
    """The official evaluation set."""
    world, emails, labels = Generator(42, 40, 300, 250).run()
    return world, emails, labels


def test_same_seed_is_byte_identical(tmp_path):
    for name in ("a", "b"):
        write_dataset(tmp_path / name, seed=3, suppliers=10, pos=60, invoices=40)
    files = sorted(
        p.relative_to(tmp_path / "a") for p in (tmp_path / "a").rglob("*") if p.is_file()
    )
    assert len(files) == 42  # 40 emails, labels, ERP seed
    for f in files:
        assert (tmp_path / "a" / f).read_bytes() == (tmp_path / "b" / f).read_bytes(), f


def test_different_seed_differs():
    assert Generator(1, 10, 60, 40).run()[2] != Generator(2, 10, 60, 40).run()[2]


def test_scenario_distribution(full):
    counts = Counter(label.scenario for label in full[2])
    assert sum(counts.values()) == 250
    for scenario, share in SCENARIOS.items():
        assert abs(counts[scenario] - 2.5 * share) < 1, scenario


@pytest.mark.parametrize("n", [1, 7, 50, 99, 250])
def test_allocation_always_sums_to_n(n):
    assert len(allocate(n)) == n


def test_world_shape(full):
    world = full[0]
    assert len(world["suppliers"]) == 40
    assert len(world["purchase_orders"]) == 300
    lines = [x for p in world["purchase_orders"] for x in p["lines"]]
    assert all(1 <= len(p["lines"]) <= 8 for p in world["purchase_orders"])
    assert 0.80 <= len(world["goods_receipts"]) / len(lines) <= 0.90
    share = Counter(p["currency"] for p in world["purchase_orders"])
    assert share["GBP"] > share["EUR"] > share["USD"] > 0


def test_document_arithmetic(full):
    for label in full[2]:
        x = label.expected_extraction
        for line in x["lines"]:
            exact = Decimal(line["quantity"]) * Decimal(line["unit_price"])
            assert Decimal(line["line_total"]) == exact.quantize(Decimal("0.01"), "ROUND_HALF_UP")
        subtotal = sum(Decimal(line["line_total"]) for line in x["lines"])
        assert subtotal == Decimal(x["subtotal"])
        assert subtotal + Decimal(x["tax_amount"]) == Decimal(x["total"])


def test_labels_hold_no_floats_and_match_schema(full):
    def walk(v):
        assert not isinstance(v, float)
        for child in v.values() if isinstance(v, dict) else v if isinstance(v, list) else []:
            walk(child)

    for label in full[2]:
        walk(json.loads(label.model_dump_json())["expected_extraction"])
        Label.model_validate_json(label.model_dump_json())


def test_auto_post_labels_respect_the_policy_limit(full, env):
    limits = load_policy(env.policy_file).auto_post_max_total
    for label in full[2]:
        x = label.expected_extraction
        assert Decimal(x["total"]) <= limits[x["currency"]]


def test_duplicates_point_at_history(full):
    history = {(h["supplier_id"], h["number_key"]): h for h in full[0]["invoices"]}
    for label in full[2]:
        if "duplicate" in label.scenario:
            number = label.expected_extraction["invoice_number"]
            original = history[(label.expected_match.supplier_id, number_key(number))]
            assert original["total"] == label.expected_extraction["total"]
            same = original["invoice_number"].upper() == number.upper()
            assert same == (label.scenario == "exact_duplicate")


def test_emails_have_at_most_two_attachments_and_all_variants(full):
    kinds = Counter()
    for _, raw in full[1]:
        msg = email.message_from_bytes(raw, policy=default)
        types = [a.get_content_type() for a in msg.iter_attachments()]
        assert len(types) <= 2
        kinds[types[0] if types else "body"] += 1
    assert min(kinds["application/pdf"], kinds["image/jpeg"], kinds["body"]) > 10


@pytest.mark.parametrize(
    "a,b,same",
    [
        ("INV-0042", "INV42", True),
        ("bf 2291", "BF-2291", True),
        ("INV-2026-0042", "INV20260042", True),
        ("INV-0042", "INV-0420", False),
        ("INV-100", "INV-1", False),
    ],
)
def test_number_key(a, b, same):
    assert (number_key(a) == number_key(b)) is same
