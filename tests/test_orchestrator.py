import asyncio
import contextlib
import json
import os
import signal
import subprocess
import sys
import time
from collections import Counter
from decimal import Decimal

import anthropic
import httpx2
import pytest

from apex.agent.llm import LLM
from apex.agent.orchestrator import Orchestrator, invoice_id_for
from apex.config import Price, get_settings, load_policy
from apex.db import Database
from apex.mcp_servers.mail_server import message_id_of
from apex.models import Label, State
from apex.reviews import respond


@pytest.fixture
def labels(dataset):
    """invoice id -> label"""
    out = {}
    for row in (dataset[0] / "eval/labels.jsonl").read_text().splitlines():
        label = Label.model_validate_json(row)
        raw = (dataset[0] / label.email_file).read_bytes()
        out[invoice_id_for(message_id_of(raw))] = label
    return out


@pytest.fixture
def orchestrator(env, tools):
    @contextlib.asynccontextmanager
    async def opened(llm=None, **kw):
        settings = get_settings()
        db = Database(settings.database_url, 12)
        try:
            async with tools() as t:
                yield Orchestrator(
                    settings, db, t, llm or LLM.from_settings(settings),
                    load_policy(settings.policy_file), retry_base_seconds=0.01, **kw,
                )  # fmt: skip
        finally:
            db.close()

    return opened


def rows(conn, query, *args):
    return conn.execute(query, args).fetchall()


def assert_consistent(conn):
    """Nothing was paid twice and every posting was authorised."""
    posted = rows(
        conn, "SELECT * FROM invoices WHERE status = 'POSTED' AND invoice_id LIKE 'INV-%%'"
    )
    keys = Counter((p["supplier_id"], p["number_key"]) for p in posted)
    assert not [k for k, n in keys.items() if n > 1]
    runs = rows(conn, "SELECT invoice_id FROM workflow_runs WHERE state = 'POSTED'")
    assert {p["invoice_id"] for p in posted} == {r["invoice_id"] for r in runs}
    audit = rows(
        conn,
        "SELECT args_json->>'invoice_id' AS i, count(*) AS n FROM audit_log "
        "WHERE tool = 'post_invoice' AND result_json ? 'status' GROUP BY 1",
    )
    assert all(a["n"] == 1 for a in audit)
    assert len(rows(conn, "SELECT 1 FROM reviews")) == len(
        rows(conn, "SELECT DISTINCT invoice_id FROM reviews")
    )


async def test_whole_inbox(orchestrator, labels, conn):
    async with orchestrator() as o:
        records = await o.run(workers=4)
    assert len(records) == len(labels) == 50
    for r in records:
        label = labels[r.invoice_id]
        if r.decision.reason_codes == ["EXTRACTION_LOW_CONFIDENCE"]:
            continue  # a scan: the offline backend cannot read it
        assert r.decision.outcome == label.expected_decision, label
        assert set(r.decision.reason_codes) == set(label.expected_reason_codes), label
        final = {"AUTO_POST": State.POSTED, "REJECT_DUPLICATE": State.REJECTED,
                 "HOLD_FOR_REVIEW": State.AWAITING_HUMAN}  # fmt: skip
        assert r.state == final[r.decision.outcome]
        assert r.trace_id and not r.errors
    assert_consistent(conn)
    async with orchestrator() as o:
        assert await o.run() == []  # nothing left to do


class Crash(BaseException):
    """Not an Exception: nothing in the code can catch it, like a killed process."""


async def test_crash_at_every_point_resumes_without_duplicates(
    orchestrator, labels, conn, monkeypatch
):
    """Dies just before and just after every committed stage and every write tool call."""
    original_save, original_call = Orchestrator._save, None
    from apex.agent.toolbox import Toolbox

    original_call = Toolbox.call_raw
    fuse = {"left": 0, "n": 0}

    def tick():
        fuse["n"] += 1
        fuse["left"] -= 1
        if fuse["left"] == 0:
            raise Crash

    def save(self, *a):
        tick()
        original_save(self, *a)
        tick()

    async def call_raw(self, tool, args):
        write = "idempotency_key" in args
        if write:
            tick()
        result = await original_call(self, tool, args)
        if write:
            tick()
        return result

    monkeypatch.setattr(Orchestrator, "_save", save)
    monkeypatch.setattr(Toolbox, "call_raw", call_raw)
    wanted = {}
    for invoice_id, label in labels.items():
        wanted.setdefault(label.expected_decision, invoice_id)

    crashes, at = 0, 1
    async with orchestrator() as o:
        await o.enqueue_new_mail()
        messages = {
            invoice_id_for(m["message_id"]): m["message_id"]
            for m in rows(conn, "SELECT message_id FROM work_queue")
        }
        ids = list(messages)
        while ids:  # crash invoice k at point k, then finish it
            invoice_id = ids.pop()
            fuse["left"] = at
            try:
                await o.process_one(messages[invoice_id])
                at = 1  # this one had fewer points than `at`: start over with the next
            except Crash:
                crashes += 1
                at += 1
                fuse["left"] = 0
                record = await o.process_one(messages[invoice_id])
                assert record.state in (State.POSTED, State.REJECTED, State.AWAITING_HUMAN)
    assert crashes > 35
    assert_consistent(conn)


async def test_kill_minus_9_then_restart(env, labels, conn):
    command = [sys.executable, "-m", "apex", "run", "--workers", "4"]
    process = subprocess.Popen(command, env=os.environ.copy(), stdout=subprocess.DEVNULL)
    deadline = time.time() + 60
    while time.time() < deadline:
        done = rows(conn, "SELECT count(*) AS n FROM workflow_runs WHERE state = 'POSTED'")[0]["n"]
        if done >= 5:
            break
        await asyncio.sleep(0.01)
    process.send_signal(signal.SIGKILL)
    process.wait()
    states = {r["state"] for r in rows(conn, "SELECT DISTINCT state FROM workflow_runs")}
    total = rows(conn, "SELECT count(*) AS n FROM workflow_runs")[0]["n"]
    assert total < 50 or states - {"POSTED", "REJECTED", "AWAITING_HUMAN"}, "killed too late"

    finished = subprocess.run(command, env=os.environ.copy(), capture_output=True, timeout=120)
    assert finished.returncode == 0, finished.stderr.decode()
    runs = rows(conn, "SELECT invoice_id, state FROM workflow_runs")
    assert len(runs) == 50
    assert {r["state"] for r in runs} <= {"POSTED", "REJECTED", "AWAITING_HUMAN"}
    assert_consistent(conn)


def message_for(labels, conn, decision):
    for invoice_id, label in labels.items():
        if label.expected_decision == decision:
            found = rows(conn, "SELECT w.* FROM workflow_runs w JOIN decisions d USING (decision_id) "
                         "WHERE w.invoice_id = %s AND d.outcome = %s", invoice_id, decision)  # fmt: skip
            if found and found[0]["extraction"]["total"]:
                return found[0]
    raise AssertionError


@pytest.mark.parametrize(
    "action,state",
    [("APPROVE_POST", "POSTED"), ("REJECT", "REJECTED"), ("REQUEST_INFO", "ON_HOLD")],
)
async def test_review_resumes_the_workflow(orchestrator, labels, conn, action, state):
    async with orchestrator() as o:
        await o.run(workers=4)
        run = message_for(labels, conn, "HOLD_FOR_REVIEW")
        assert (
            await o.process_one(run["message_id"])
        ).state == State.AWAITING_HUMAN  # no answer yet
        respond(o.db, run["review_id"], "Sam", action, "Checked by phone")
        record = await o.process_one()
        assert (record.invoice_id, record.state) == (run["invoice_id"], state)
    erp = rows(conn, "SELECT status FROM invoices WHERE invoice_id = %s", run["invoice_id"])
    assert erp[0]["status"] == ("POSTED" if action == "APPROVE_POST" else "ON_HOLD")


async def test_dry_run_writes_nothing_and_a_later_run_finishes(orchestrator, conn, monkeypatch):
    monkeypatch.setenv("APEX_READ_ONLY", "true")
    async with orchestrator() as o:
        records = await o.run(workers=2)
    assert len(records) == 50 and {r.state for r in records} == {State.DECIDED}
    assert not rows(conn, "SELECT 1 FROM invoices WHERE invoice_id LIKE 'INV-%%'")
    assert not rows(conn, "SELECT 1 FROM audit_log") and not rows(conn, "SELECT 1 FROM reviews")
    monkeypatch.delenv("APEX_READ_ONLY")
    async with orchestrator() as o:
        assert State.DECIDED not in {r.state for r in await o.run(workers=2)}
    assert_consistent(conn)


async def test_new_duplicates_racing_in_parallel_post_once(
    orchestrator, env, dataset, labels, conn, tmp_path, monkeypatch
):
    """Five copies of one genuine invoice arrive together; none is in the ERP yet."""
    (tmp_path / "inbox").mkdir()
    monkeypatch.setenv("APEX_DATA_DIR", str(tmp_path))
    candidates = [
        (dataset[0] / x.email_file).read_bytes()
        for x in labels.values()
        if x.scenario == "clean_match"
    ]
    raw = next(r for r in candidates if b"application/pdf" in r)
    for i in range(5):
        copy = raw.replace(b"@mail.example>", b"-%d@mail.example>" % i)
        (tmp_path / "inbox" / f"{i}.eml").write_bytes(copy)
    async with orchestrator() as o:
        # All are matched before any is posted: the worst case.
        gate, matched = asyncio.Event(), []
        act = Orchestrator._act

        async def gated(self, run, caller):
            matched.append(run["invoice_id"])
            if len(set(matched)) == 5:
                gate.set()
            await gate.wait()
            return await act(self, run, caller)

        monkeypatch.setattr(Orchestrator, "_act", gated)
        records = await o.run(workers=5)
    assert sorted(r.decision.outcome for r in records) == ["AUTO_POST"] + ["REJECT_DUPLICATE"] * 4
    assert len(rows(conn, "SELECT 1 FROM invoices WHERE invoice_id LIKE 'INV-%%'")) == 1


async def test_failures_are_retried_three_times_then_parked(orchestrator, conn, monkeypatch):
    from apex.agent import orchestrator as module

    calls = Counter()

    async def broken(llm, usage, message, docs):
        calls[message.message_id] += 1
        raise RuntimeError("boom, account 12345678")

    with monkeypatch.context() as m:
        m.setattr(module, "extract_invoice", broken)
        async with orchestrator() as o:
            [record] = await o.run(limit=1)
    assert record.state == State.FAILED and list(calls.values()) == [3]
    assert len(record.errors) == 3 and "12345678" not in record.errors[0]
    async with orchestrator() as o:
        assert o.requeue_failed() == 1
        done = await o.process_one(record.message_id)
    assert done.state in (State.POSTED, State.REJECTED, State.AWAITING_HUMAN)


async def test_wrong_api_key_stops_the_run_and_marks_nothing_failed(orchestrator, conn):
    async def transport(**_):
        response = httpx2.Response(401, request=httpx2.Request("POST", "https://x.example"))
        raise anthropic.AuthenticationError("bad key", response=response, body=None)

    async with orchestrator(LLM(transport, "m", Price(input="1", output="1"))) as o:
        with pytest.raises(anthropic.AuthenticationError):
            await o.run(workers=2)
    assert not rows(conn, "SELECT 1 FROM workflow_runs WHERE state = 'FAILED'")


async def test_cost_limit_holds_the_invoice(orchestrator, conn, monkeypatch):
    from types import SimpleNamespace as NS

    from apex.agent.offline import offline_transport

    async def pricey(**request):
        response = await offline_transport(**request)
        response.usage = NS(input_tokens=100_000, output_tokens=0)  # 0.10 USD a call
        return response

    for limit, calls in [("0.05", 1), ("0.15", 2)]:
        monkeypatch.setenv("APEX_MAX_COST_PER_INVOICE_USD", limit)
        async with orchestrator(LLM(pricey, "m", Price(input="1", output="1"))) as o:
            [record] = await o.run(limit=1)
        assert record.state == State.AWAITING_HUMAN
        assert "COST_LIMIT" in record.decision.reason_codes and record.llm_calls == calls
        assert record.cost_usd == Decimal("0.1") * calls
        assert "cost limit" in record.decision.explanation


async def test_policy_change_while_waiting_means_a_new_decision(
    orchestrator, env, conn, monkeypatch, tmp_path
):
    monkeypatch.setenv("APEX_READ_ONLY", "true")
    async with orchestrator() as o:
        await o.run(workers=4)
    monkeypatch.delenv("APEX_READ_ONLY")
    strict = tmp_path / "policy.yaml"
    text = env.policy_file.read_text()
    strict.write_text(
        text.replace('"10000.00"', '"1.00"')
        .replace('"11500.00"', '"1.00"')
        .replace('"12500.00"', '"1.00"')
    )
    monkeypatch.setenv("APEX_POLICY_FILE", str(strict))
    async with orchestrator() as o:
        await o.run(workers=4)
    assert not rows(
        conn, "SELECT 1 FROM invoices WHERE status='POSTED' AND invoice_id LIKE 'INV-%%'"
    )


async def test_timeline_has_no_bank_details(orchestrator, conn, labels):
    async with orchestrator() as o:
        await o.run(workers=4)
    dump = json.dumps(rows(conn, "SELECT data FROM run_events")) + json.dumps(
        rows(conn, "SELECT args_json, result_json FROM audit_log")
    ) + json.dumps(rows(conn, "SELECT request FROM reviews"))  # fmt: skip
    for label in labels.values():
        for value in filter(None, label.expected_extraction["bank_account"].values()):
            assert value not in dump
