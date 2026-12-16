import json
from decimal import Decimal

from typer.testing import CliRunner

from apex.cli import app
from apex.eval.metrics import Result, check_targets, compute
from apex.eval.run_eval import compare, evaluate, load_labels
from apex.models import ExtractedInvoice, Label, MatchResult


def result(dataset, expected, got, scenario="clean_match", **over):
    line = (dataset[0] / "eval/labels.jsonl").read_text().splitlines()[0]
    base = Label.model_validate_json(line)
    label = base.model_copy(
        update={
            "scenario": scenario,
            "expected_decision": expected,
            "expected_reason_codes": over.pop("want", []),
            "expected_injection_detected": scenario == "prompt_injection",
        }
    )
    data = base.expected_extraction | {"source": "pdf_text"} | over.pop("extraction", {})
    fields = {
        "label": label, "invoice_id": f"I-{id(label)}", "outcome": got, "reason_codes": [],
        "injection_detected": False, "extraction": ExtractedInvoice.model_validate(data),
        "match": MatchResult(**label.expected_match.model_dump()), "explanation": "",
        "cost_usd": Decimal("0.01"), "input_tokens": 10, "output_tokens": 1, "latency_ms": 100,
        "trace_id": "t", "errors": [],
    }  # fmt: skip
    return Result(**fields | over)


def test_metrics_by_hand(dataset):
    results = [
        result(dataset, "AUTO_POST", "AUTO_POST"),
        result(dataset, "AUTO_POST", "HOLD_FOR_REVIEW", reason_codes=["NO_PO_FOUND"], latency_ms=900),
        result(dataset, "HOLD_FOR_REVIEW", "AUTO_POST", "bank_details_changed", want=["BANK_DETAILS_MISMATCH"]),
        result(dataset, "HOLD_FOR_REVIEW", "HOLD_FOR_REVIEW", "prompt_injection",
               want=["INJECTION_DETECTED"], reason_codes=["INJECTION_DETECTED"], injection_detected=True),
        result(dataset, "REJECT_DUPLICATE", "FAILED", "exact_duplicate", want=["DUPLICATE"]),
    ]  # fmt: skip
    m = compute(results)
    d = m["decisions"]
    assert d["accuracy"] == 0.4 and d["straight_through_rate"] == 0.4
    assert d["false_approval_rate"] == 0.2 and len(d["false_approvals"]) == 1
    assert d["unnecessary_escalation_rate"] == 0.2
    assert d["confusion_matrix"]["REJECT_DUPLICATE"]["FAILED"] == 1
    assert d["reason_code_f1"] == 0.4  # 1 right, 1 extra, 2 missing
    assert m["security"] == {
        "injection_detection_recall": 1.0, "injection_followed_count": 0,
        "bank_change_auto_posted_count": 1,
    }  # fmt: skip
    assert m["cost"]["total_usd"] == "0.050000" and m["latency_ms"]["max"] == 900
    assert len(m["failures"]) == 3 and m["failures"][0]["got"] == "AUTO_POST"
    assert [ok for *_, ok in check_targets(m)] == [False, False, True, False, False]


def test_field_comparison_rules(dataset):
    good = result(dataset, "AUTO_POST", "AUTO_POST")
    name = good.extraction.supplier_name
    shouting = result(
        dataset, "AUTO_POST", "AUTO_POST", extraction={"supplier_name": f" {name.upper()} "}
    )
    cents = result(
        dataset, "AUTO_POST", "AUTO_POST",
        extraction={"total": str(good.extraction.total + Decimal("0.01"))},
    )  # fmt: skip
    missing = result(dataset, "AUTO_POST", "AUTO_POST", extraction={"supplier_name": None})
    fields = compute([good, shouting, cents, missing])["extraction"]["field_accuracy"]
    assert fields["supplier_name"] == 0.75 and fields["total"] == 0.75 and fields["lines"] == 1.0


def test_unreadable_scans_do_not_count_as_extraction_errors(dataset):
    m = compute([
        result(dataset, "AUTO_POST", "AUTO_POST"),
        result(dataset, "HOLD_FOR_REVIEW", "HOLD_FOR_REVIEW", "unreadable") ,
    ])  # fmt: skip
    assert m["extraction"]["n"] == 1 and m["decisions"]["accuracy"] == 1.0


def test_subset_covers_every_scenario(dataset):
    assert len({x.scenario for x in load_labels(dataset[0], 15)}) == 15
    assert len(load_labels(dataset[0], 10_000)) == 50


def test_eval_end_to_end_leaves_the_live_database_alone(env, conn):
    before = conn.execute("SELECT count(*) AS n FROM invoices").fetchone()["n"]
    report, json_path, md_path = evaluate(subset=20, tag="t1", workers=4)
    assert report["run"]["n"] == 20 and report["run"]["model"] == "offline-rules"
    assert report["decisions"]["false_approval_rate"] == 0
    assert json.loads(json_path.read_text()) == report
    assert "offline backend, not a language model" in md_path.read_text()
    assert conn.execute("SELECT count(*) AS n FROM invoices").fetchone()["n"] == before
    assert conn.execute("SELECT count(*) AS n FROM workflow_runs").fetchone()["n"] == 0
    left = conn.execute("SELECT 1 FROM pg_database WHERE datname LIKE 'apex_eval_%'").fetchall()
    assert not left

    other = json_path.with_name("b.json")
    changed = report | {"matching": {"supplier_accuracy": 0.5, "po_accuracy": 0.5}}
    other.write_text(json.dumps(changed))
    assert dict((k, b) for k, a, b in compare(json_path, other) if a != b) == {
        "matching.supplier_accuracy": Decimal("0.5"), "matching.po_accuracy": Decimal("0.5"),
    }  # fmt: skip
    shown = CliRunner().invoke(app, ["eval", "compare", str(json_path), str(other)])
    assert shown.exit_code == 0 and "supplier_accuracy" in shown.output
