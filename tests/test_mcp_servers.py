import asyncio
import json
from decimal import Decimal

import pytest

from apex.agent.toolbox import Toolbox
from apex.db import Jsonb
from apex.mcp_servers.common import close_databases
from apex.mcp_servers.erp_server import invoice_similarity

CONTRACT = {
    "search_suppliers", "get_supplier", "verify_bank_details", "get_purchase_order",
    "find_purchase_orders", "get_goods_receipts", "find_similar_invoices", "post_invoice",
    "place_on_hold", "list_unprocessed", "get_message", "mark_processed", "request_review",
    "get_review",
}  # fmt: skip


def seed_run(
    conn, world, *, invoice_id="INV-T", outcome="AUTO_POST", codes=(), number="ZZ-1", **over
):
    """A workflow run and decision for the first fully received, not yet invoiced PO."""
    billed = {x["po_line_id"] for h in world["invoices"] for x in h["lines"]}
    received = {g["po_line_id"]: g["qty_received"] for g in world["goods_receipts"]}
    po = next(
        p
        for p in world["purchase_orders"]
        if all(received.get(x["po_line_id"]) == x["quantity"] for x in p["lines"])
        and not billed & {x["po_line_id"] for x in p["lines"]}
    )
    lines = [
        {"invoice_line_idx": i, "po_line_id": x["po_line_id"], "qty_invoiced": x["quantity"]}
        for i, x in enumerate(po["lines"])
    ]
    match = {"supplier_id": po["supplier_id"], "po_number": po["po_number"], "line_matches": lines}
    extraction = {"invoice_number": number, "total": "10.00", "currency": "GBP",
                  "invoice_date": "2026-11-01"} | over  # fmt: skip
    conn.execute(
        "INSERT INTO workflow_runs (invoice_id, message_id, state, extraction, match) "
        "VALUES (%s, %s, 'DECIDED', %s, %s)",
        (invoice_id, f"m-{invoice_id}", Jsonb(extraction), Jsonb(match)),
    )
    body = {"reason_codes": list(codes), "fraud_risk": False, "injection_detected": False}
    conn.execute(
        "INSERT INTO decisions (decision_id, invoice_id, outcome, body) VALUES (%s, %s, %s, %s)",
        (f"DEC-{invoice_id}", invoice_id, outcome, Jsonb(body)),
    )
    return po


def count(conn, table, where="true"):
    return conn.execute(f"SELECT count(*) AS n FROM {table} WHERE {where}").fetchone()["n"]


async def test_every_tool_over_stdio(env, conn, dataset):
    """The production path: three subprocesses, real stdio transport."""
    world = dataset[1]
    po = seed_run(conn, world)
    supplier = next(s for s in world["suppliers"] if s["supplier_id"] == po["supplier_id"])
    async with Toolbox() as t:
        assert set(t.definitions) == CONTRACT
        found = await t.call("search_suppliers", query=supplier["name"])
        assert found[0]["supplier_id"] == supplier["supplier_id"] and found[0]["score"] == 1.0
        record = await t.call("get_supplier", supplier_id=supplier["supplier_id"])
        assert len(record["bank_fingerprint"]) == 64 and "bank" not in record
        for secret in filter(None, supplier["bank"].values()):
            assert secret not in json.dumps(record)
        bank = supplier["bank"]
        ok = await t.call("verify_bank_details", supplier_id=po["supplier_id"], bank_account=bank)
        assert ok == {"matches_master": True}
        full = await t.call("get_purchase_order", po_number=po["po_number"])
        assert [x["po_line_id"] for x in full["lines"]] == [x["po_line_id"] for x in po["lines"]]
        near = await t.call(
            "find_purchase_orders", supplier_id=po["supplier_id"], total_approx=po["total"]
        )
        assert po["po_number"] in [p["po_number"] for p in near]
        assert len(await t.call("get_goods_receipts", po_number=po["po_number"])) == len(
            po["lines"]
        )
        old = world["invoices"][0]
        similar = await t.call(
            "find_similar_invoices",
            supplier_id=old["supplier_id"],
            invoice_number=old["invoice_number"],
            total=old["total"],
            invoice_date=old["invoice_date"],
        )
        assert similar[0]["invoice_id"] == old["invoice_id"] and similar[0]["similarity"] == 1.0

        posted = await t.call(
            "post_invoice", invoice_id="INV-T", decision_id="DEC-INV-T", idempotency_key="k1"
        )
        assert posted["status"] == "POSTED" and posted["erp_document_number"].startswith("ERP-")
        held = await t.call(
            "place_on_hold", invoice_id="INV-H", reason_codes=["NO_PO_FOUND"], idempotency_key="k2"
        )
        assert held == {"status": "ON_HOLD"}

        mail = await t.call("list_unprocessed", limit=1000)
        assert len(mail) == 50
        message = await t.call("get_message", message_id=mail[0]["message_id"])
        assert message["message_id"] == mail[0]["message_id"]
        done = await t.call(
            "mark_processed", message_id=mail[0]["message_id"], invoice_id="x", idempotency_key="k3"
        )
        assert done == {"ok": True}
        assert len(await t.call("list_unprocessed", limit=1000)) == 49

        review = await t.call(
            "request_review", invoice_id="INV-H", summary="Please look.", evidence={},
            reason_codes=["NO_PO_FOUND"], idempotency_key="k4",
        )  # fmt: skip
        assert await t.call("get_review", review_id=review["review_id"]) == {"status": "PENDING"}


async def test_bank_verification(tools, dataset):
    supplier = next(s for s in dataset[1]["suppliers"] if s["country"] == "GB")
    sid, bank = supplier["supplier_id"], supplier["bank"]

    async def matches(**account):
        result = await t.call("verify_bank_details", supplier_id=sid, bank_account=account)
        return result["matches_master"]

    async with tools() as t:
        assert await matches(**bank)
        assert await matches(
            sort_code=bank["sort_code"].replace("-", " "), account_number=bank["account_number"]
        )
        assert not await matches(sort_code=bank["sort_code"], account_number="11111111")
        assert not await matches(account_number=bank["account_number"])  # not enough to identify
        assert not await matches(**bank | {"iban": "GB00TEST"})  # one extra, unknown detail
        assert not await matches()


async def test_write_twice_with_same_key_has_one_effect(tools, conn, dataset):
    seed_run(conn, dataset[1])
    calls = {
        "post_invoice": {"invoice_id": "INV-T", "decision_id": "DEC-INV-T"},
        "place_on_hold": {"invoice_id": "INV-H", "reason_codes": ["NO_PO_FOUND"]},
        "mark_processed": {"message_id": "m", "invoice_id": "INV-T"},
        "request_review": {
            "invoice_id": "INV-H",
            "summary": "s",
            "reason_codes": [],
            "evidence": {},
        },
    }
    async with tools() as t:
        for tool, args in calls.items():
            results = await asyncio.gather(
                *(t.call(tool, **args, idempotency_key=f"key-{tool}") for _ in range(5))
            )
            assert all(r == results[0] for r in results)
            assert count(conn, "audit_log", f"tool = '{tool}'") == 1
        assert count(conn, "invoices", "invoice_id = 'INV-T'") == 1
        assert count(conn, "reviews") == 1
        clash = await t.call_raw(
            "mark_processed",
            {"message_id": "other", "invoice_id": "q", "idempotency_key": "key-mark_processed"},
        )
        assert clash["error"]["code"] == "IDEMPOTENCY_CONFLICT"


async def test_post_is_refused_without_a_qualifying_decision(tools, conn, dataset):
    seed_run(
        conn, dataset[1], invoice_id="INV-HOLD", outcome="HOLD_FOR_REVIEW", codes=["NO_PO_FOUND"]
    )
    # A contradictory record must not open the door either.
    seed_run(conn, dataset[1], invoice_id="INV-ODD", codes=["BANK_DETAILS_MISMATCH"])
    async with tools() as t:
        for invoice, decision in [
            ("INV-NONE", "DEC-NONE"),
            ("INV-HOLD", "DEC-INV-HOLD"),
            ("INV-ODD", "DEC-INV-ODD"),
            ("INV-HOLD", "DEC-INV-ODD"),
        ]:
            args = {
                "invoice_id": invoice,
                "decision_id": decision,
                "idempotency_key": f"{invoice}{decision}",
            }
            result = await t.call_raw("post_invoice", args)
            assert result["error"]["code"] == "NOT_AUTHORISED"
    assert count(conn, "invoices", "invoice_id LIKE 'INV-%'") == 0
    assert count(conn, "audit_log", "tool = 'post_invoice'") == 4  # refusals are audited


@pytest.mark.parametrize(
    "action,allowed", [("APPROVE_POST", True), ("REJECT", False), (None, False)]
)
async def test_human_approval_authorises_posting(tools, conn, dataset, action, allowed):
    seed_run(conn, dataset[1], outcome="HOLD_FOR_REVIEW", codes=["OVER_AUTO_POST_LIMIT"])
    conn.execute(
        "INSERT INTO reviews (review_id, invoice_id, request, status, action) VALUES "
        "('R', 'INV-T', '{}', %s, %s)",
        ("RESOLVED" if action else "PENDING", action),
    )
    async with tools() as t:
        args = {"invoice_id": "INV-T", "decision_id": "DEC-INV-T", "idempotency_key": "k"}
        result = await t.call_raw("post_invoice", args)
    assert (result.get("status") == "POSTED") is allowed


async def test_same_invoice_number_cannot_be_posted_twice(tools, conn, dataset):
    seed_run(conn, dataset[1], invoice_id="A", number="ZZ-0042")
    seed_run(conn, dataset[1], invoice_id="B", number="ZZ42")
    async with tools() as t:
        results = await asyncio.gather(
            *(
                t.call_raw(
                    "post_invoice",
                    {"invoice_id": i, "decision_id": f"DEC-{i}", "idempotency_key": i},
                )
                for i in "AB"
            )
        )
    codes = sorted(r["error"]["code"] if "error" in r else "POSTED" for r in results)
    assert codes[1] == "POSTED" and codes[0] in ("DUPLICATE_INVOICE", "OVER_BILLED")


async def test_po_line_cannot_be_billed_twice_under_another_number(tools, conn, dataset):
    seed_run(conn, dataset[1], invoice_id="A", number="ZZ-1")
    seed_run(conn, dataset[1], invoice_id="B", number="QQ-777", total="99.00")
    async with tools() as t:
        first = {"invoice_id": "A", "decision_id": "DEC-A", "idempotency_key": "A"}
        await t.call("post_invoice", **first)
        second = {"invoice_id": "B", "decision_id": "DEC-B", "idempotency_key": "B"}
        assert (await t.call_raw("post_invoice", second))["error"]["code"] == "OVER_BILLED"


async def test_read_only_blocks_every_write(tools, conn, dataset, monkeypatch):
    seed_run(conn, dataset[1])
    monkeypatch.setenv("APEX_READ_ONLY", "true")
    async with tools() as t:
        for tool, args in {
            "post_invoice": {"invoice_id": "INV-T", "decision_id": "DEC-INV-T"},
            "place_on_hold": {"invoice_id": "INV-H", "reason_codes": []},
            "mark_processed": {"message_id": "m", "invoice_id": "i"},
            "request_review": {
                "invoice_id": "i",
                "summary": "s",
                "reason_codes": [],
                "evidence": {},
            },
        }.items():
            result = await t.call_raw(tool, args | {"idempotency_key": tool})
            assert result["error"]["code"] == "READ_ONLY"
        assert await t.call("search_suppliers", query="x") is not None
    assert count(conn, "processed_messages") == count(conn, "reviews") == 0
    assert count(conn, "invoices", "invoice_id LIKE 'INV-%'") == 0


async def test_errors_are_json_envelopes(tools):
    async with tools() as t:
        assert (await t.call_raw("get_purchase_order", {"po_number": "nope"}))["error"][
            "code"
        ] == "NOT_FOUND"
        assert (await t.call_raw("get_purchase_order", {}))["error"]["code"] == "INVALID_INPUT"
        assert (await t.call_raw("drop_tables", {}))["error"]["code"] == "UNKNOWN_TOOL"


async def test_database_outage_is_an_error_not_a_trace(env, monkeypatch):
    close_databases()
    monkeypatch.setattr("apex.mcp_servers.erp_server.database", lambda: 1 / 0)
    async with Toolbox(in_process=True) as t:
        result = await t.call_raw("get_supplier", {"supplier_id": "SUP-001"})
    assert result == {"error": {"code": "INTERNAL_ERROR", "message": "Unexpected server error"}}


def test_sequential_numbers_are_not_duplicates():
    from datetime import date

    other = {"invoice_number": "INV-2026-000123", "number_key": "INV2026000123",
             "total": Decimal("10.00"), "invoice_date": date(2026, 11, 1)}  # fmt: skip
    day = date(2026, 11, 1)
    assert invoice_similarity("INV-2026-000124", Decimal("10.00"), day, other) < 0.92
    assert invoice_similarity("inv 2026 000123", Decimal("10.00"), day, other) == 0.98
    assert invoice_similarity("INV-2026-000123", Decimal("10.00"), day, other) == 1.0
    assert 0.92 <= invoice_similarity("INV-2026-000123", Decimal("99.00"), None, other) < 1.0


async def test_hostile_attachment_name_stays_inside_the_data_folder(
    env, tools, tmp_path, monkeypatch
):
    from email.message import EmailMessage

    (tmp_path / "inbox").mkdir()
    monkeypatch.setenv("APEX_DATA_DIR", str(tmp_path))
    msg = EmailMessage()
    msg["From"], msg["Subject"] = "a@b.example", "x"
    msg.set_content("hi")
    msg.add_attachment(b"x", maintype="application", subtype="pdf", filename="../../../evil.pdf")
    (tmp_path / "inbox" / "1.eml").write_bytes(msg.as_bytes())
    async with tools() as t:
        [entry] = await t.call("list_unprocessed")
        message = await t.call("get_message", message_id=entry["message_id"])
    assert message["attachments"][0]["path"].startswith(str((tmp_path / "attachments").resolve()))
    assert message["attachments"][0]["filename"] == "evil.pdf"


async def test_imap_messages_are_copied_to_the_inbox(env, tools, tmp_path, monkeypatch):
    class FakeBox:
        def __init__(self, host, port): ...
        def login(self, user, password): ...
        def select(self, mailbox, readonly): assert readonly  # fmt: skip

        def logout(self): ...
        def uid(self, command, *args):
            if command == "SEARCH":
                return "OK", [b"7"]
            return "OK", [(b"7", b"From: a@b.example\r\nSubject: via imap\r\n\r\nhello")]

    monkeypatch.setattr("imaplib.IMAP4_SSL", FakeBox)
    monkeypatch.setenv("APEX_DATA_DIR", str(tmp_path))
    for key in ("HOST", "USER", "PASSWORD"):
        monkeypatch.setenv(f"APEX_IMAP_{key}", "x")
    async with tools() as t:
        for _ in range(2):  # a second sync must not import it again
            assert [m["subject"] for m in await t.call("list_unprocessed")] == ["via imap"]
