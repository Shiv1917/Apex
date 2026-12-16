"""M7: traces, redaction, parallel processes, replay."""

import asyncio
import json
import os
import subprocess
import sys

import pytest
from test_orchestrator import assert_consistent, rows

from apex.agent.replay import replay
from apex.redact import mask, redact, redact_text


def traces(env):
    return [
        json.loads(line)
        for file in env.traces_dir.glob("*.jsonl")
        for line in file.read_text().splitlines()
    ]


@pytest.mark.parametrize(
    "text,secret",
    [
        ("IBAN: GB29NWBK60161331926819", "NWBK6016133192"),
        ("IBAN DE89 3704 0044 0532 0130 00.", "0440532"),
        ("Sort Code: 20-45-77", "20-45"),
        ("A/C 41234567, thanks", "4123"),
        ("routing 771756551 account 3567468071", "356746"),
    ],
)
def test_redact_text(text, secret):
    assert secret not in redact_text(text) and "****" in redact_text(text)


@pytest.mark.parametrize(
    "text",
    ["PO-100245", "Total 12,345,678.90", "2026-11-03", "msg_1234567890ab", "INV-b26a2dee17cc6a98",
     "1240.00", "M6 hex bolt x100", "12345678.90"],
)  # fmt: skip
def test_redaction_leaves_business_data_alone(text):
    assert redact_text(text) == text


def test_redact_nested_values():
    value = {"a": [{"iban": "DE1", "sort_code": "20 45 77", "account_number": None}], "n": 5}
    assert redact(value) == {
        "a": [{"iban": "****", "sort_code": "****4577", "account_number": None}], "n": 5,
    }  # fmt: skip
    assert mask("GB29NWBK60161331926819") == "****6819"


async def test_traces_are_complete_and_hold_no_bank_details(orchestrator, env, labels):
    async with orchestrator() as o:
        records = await o.run(workers=4)
    spans = traces(env)
    raw = json.dumps(spans)
    secrets = {
        v
        for label in labels.values()
        for v in label.expected_extraction["bank_account"].values()
        if v
    }
    assert len(secrets) > 10
    assert not [s for s in secrets if s in raw]

    by_trace = {}
    for s in spans:
        by_trace.setdefault(s["trace_id"], []).append(s)
    assert len({r.trace_id for r in records}) == 50  # one trace per invoice, none shared
    for r in records:
        mine = by_trace[r.trace_id]
        names = [s["name"] for s in mine]
        assert names.count("llm") == r.llm_calls and "tool" in names and "stage" in names
        for s in mine:
            if s["name"] == "llm":
                keys = {
                    "stage",
                    "model",
                    "input_tokens",
                    "output_tokens",
                    "cost_usd",
                    "input",
                    "output",
                }
                assert keys <= s["attributes"].keys() and s["latency_ms"] >= 0


async def test_resumed_invoice_keeps_its_trace(orchestrator, env, conn):
    from apex.reviews import respond

    async with orchestrator() as o:
        await o.run(workers=4)
        run = rows(conn, "SELECT * FROM workflow_runs WHERE state = 'AWAITING_HUMAN' LIMIT 1")[0]
        respond(o.db, run["review_id"], "Sam", "REJECT", "")
        record = await o.process_one()
    assert record.trace_id == run["trace_id"]
    roots = [s for s in traces(env) if s["trace_id"] == run["trace_id"] and s["name"] == "invoice"]
    assert len(roots) == 2


async def test_several_processes_with_four_workers_never_double_post(env, conn):
    command = [sys.executable, "-m", "apex", "run", "--workers", "4"]
    processes = [
        subprocess.Popen(
            command, env=os.environ.copy(), stdout=subprocess.PIPE, stderr=subprocess.PIPE
        )
        for _ in range(3)
    ]
    for p in processes:
        _, err = await asyncio.to_thread(p.communicate, None, 120)
        assert p.returncode == 0, err.decode()
    runs = rows(conn, "SELECT * FROM workflow_runs")
    assert len(runs) == 50 and {r["state"] for r in runs} <= {
        "POSTED",
        "REJECTED",
        "AWAITING_HUMAN",
    }
    assert_consistent(conn)
    # Each invoice went through each state once: nobody worked on it twice.
    repeated = rows(
        conn,
        "SELECT invoice_id FROM run_events WHERE kind = 'state' GROUP BY invoice_id, data->>'to' "
        "HAVING count(*) > 1",
    )
    assert not repeated


async def test_replay_is_stable_and_shows_policy_changes(
    orchestrator,
    env,
    conn,
    monkeypatch,
    tmp_path,
):
    async with orchestrator() as o:
        records = await o.run(workers=4)
        audit = len(rows(conn, "SELECT 1 FROM audit_log"))
        for r in records:
            decision, differences = await replay(o, r.invoice_id)
            assert decision.outcome == r.decision.outcome and not differences, differences
        posted = next(r for r in records if r.state == "POSTED")
        _, again = await replay(o, posted.invoice_id, from_email=True)
        assert not again
    assert len(rows(conn, "SELECT 1 FROM audit_log")) == audit  # replay wrote nothing

    strict = tmp_path / "policy.yaml"
    strict.write_text(
        env.policy_file.read_text().replace(
            "min_field_confidence: 0.85", "min_field_confidence: 0.99"
        )
    )
    monkeypatch.setenv("APEX_POLICY_FILE", str(strict))
    async with orchestrator() as o:
        decision, differences = await replay(o, posted.invoice_id)
    assert decision.outcome == "HOLD_FOR_REVIEW"
    assert ("decision.outcome", "AUTO_POST", "HOLD_FOR_REVIEW") in differences
