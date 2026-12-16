"""Mock ERP. To connect a real one, re-implement these tools with the same contracts."""

import hashlib
import re
from datetime import date
from decimal import Decimal, InvalidOperation
from difflib import SequenceMatcher
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer

from apex.mcp_servers.common import ToolError, audited_write, database, tool_errors
from apex.models import BankAccount, ReasonCode
from apex.numbers import number_key

mcp = MCPServer("apex-erp", log_level="ERROR")

_LEGAL = re.compile(r"\b(ltd|limited|plc|llp|gmbh|b\.?v\.?|sarl|inc|llc|co)\b\.?", re.I)


def normalise_name(name: str) -> str:
    name = _LEGAL.sub(" ", name.lower().replace("&", " and "))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name).split())


def name_score(query: str, name: str) -> float:
    a, b = normalise_name(query), normalise_name(name)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else round(SequenceMatcher(None, a, b).ratio(), 4)


def _digits(value: str | None) -> str:
    return re.sub(r"[^A-Z0-9]", "", (value or "").upper())


def bank_fingerprint(bank: dict[str, str | None]) -> str:
    parts = "|".join(_digits(bank.get(k)) for k in ("iban", "sort_code", "account_number"))
    return hashlib.sha256(parts.encode()).hexdigest()


def _bank_matches(given: BankAccount, master: dict[str, str | None]) -> bool:
    """Every detail on the invoice must equal master data, and it must identify an account."""
    stated = {k: _digits(v) for k, v in given.model_dump().items() if _digits(v)}
    if "iban" not in stated and not {"sort_code", "account_number"} <= stated.keys():
        return False
    return all(_digits(master.get(k)) == v for k, v in stated.items())


def _decimal(value: str | None, name: str) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        number = Decimal(value)
    except InvalidOperation:
        number = Decimal("NaN")
    if not number.is_finite():
        raise ToolError("INVALID_INPUT", f"{name} must be a decimal string such as 1240.00")
    return number


def _supplier(conn: psycopg.Connection, supplier_id: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM suppliers WHERE supplier_id = %s", (supplier_id,)).fetchone()
    if not row:
        raise ToolError("NOT_FOUND", f"No supplier {supplier_id}")
    return row


@mcp.tool()
@tool_errors
def search_suppliers(query: str, limit: int = 5) -> list[dict[str, Any]] | dict[str, Any]:
    """Find suppliers by name, former or trading name, or VAT number. Best match first.
    `score` runs from 0 to 1."""
    with database().tx() as conn:
        rows = conn.execute(
            "SELECT supplier_id, name, aliases, vat_number FROM suppliers"
        ).fetchall()
    vat = _digits(query)
    for row in rows:
        row["score"] = max(name_score(query, n) for n in (row["name"], *row["aliases"]))
        if row["vat_number"] and vat == _digits(row["vat_number"]):
            row["score"] = 1.0
    rows.sort(key=lambda r: (-r["score"], r["supplier_id"]))
    return rows[: max(1, min(limit, 50))]


@mcp.tool()
@tool_errors
def get_supplier(supplier_id: str) -> dict[str, Any]:
    """Supplier master record. Bank details are never returned, only a fingerprint."""
    with database().tx() as conn:
        row = _supplier(conn, supplier_id)
    row["bank_fingerprint"] = bank_fingerprint(row.pop("bank"))
    return row


@mcp.tool()
@tool_errors
def verify_bank_details(supplier_id: str, bank_account: BankAccount) -> dict[str, Any]:
    """Check bank details from an invoice against supplier master data."""
    with database().tx() as conn:
        return {"matches_master": _bank_matches(bank_account, _supplier(conn, supplier_id)["bank"])}


@mcp.tool()
@tool_errors
def get_purchase_order(po_number: str) -> dict[str, Any]:
    """A purchase order with its lines. `invoiced` lists what posted invoices already billed."""
    with database().tx() as conn:
        po = conn.execute(
            "SELECT * FROM purchase_orders WHERE po_number = upper(trim(%s))", (po_number,)
        ).fetchone()
        if not po:
            raise ToolError("NOT_FOUND", f"No purchase order {po_number}")
        po["lines"] = conn.execute(
            "SELECT po_line_id, line_no, description, quantity, unit_price, line_total "
            "FROM purchase_order_lines WHERE po_number = %s ORDER BY line_no",
            (po["po_number"],),
        ).fetchall()
        billed = conn.execute(
            "SELECT l.po_line_id, l.invoice_id, sum(l.quantity) AS quantity FROM invoice_lines l "
            "JOIN invoices i USING (invoice_id) JOIN purchase_order_lines p USING (po_line_id) "
            "WHERE i.status = 'POSTED' AND p.po_number = %s GROUP BY 1, 2 ORDER BY 1, 2",
            (po["po_number"],),
        ).fetchall()
    for line in po["lines"]:
        line["invoiced"] = [
            {"invoice_id": b["invoice_id"], "quantity": b["quantity"]}
            for b in billed
            if b["po_line_id"] == line["po_line_id"]
        ]
    return po


@mcp.tool()
@tool_errors
def find_purchase_orders(
    supplier_id: str,
    total_approx: str | None = None,
    currency: str | None = None,
    open_only: bool = True,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Purchase orders of a supplier. `total_approx` is the net total (before tax), matched within 5%."""
    total = _decimal(total_approx, "total_approx")
    with database().tx() as conn:
        _supplier(conn, supplier_id)
        return conn.execute(
            "SELECT p.po_number, p.currency, p.status, p.order_date, p.total, "
            "(SELECT count(*) FROM purchase_order_lines l WHERE l.po_number = p.po_number) AS line_count "
            "FROM purchase_orders p WHERE supplier_id = %(s)s "
            "AND (%(c)s::text IS NULL OR currency = %(c)s) "
            "AND (NOT %(o)s OR status = 'OPEN') "
            "AND (%(t)s::numeric IS NULL OR abs(total - %(t)s) <= abs(%(t)s) * 0.05) "
            "ORDER BY po_number",
            {"s": supplier_id, "c": currency or None, "o": open_only, "t": total},
        ).fetchall()


@mcp.tool()
@tool_errors
def get_goods_receipts(po_number: str) -> list[dict[str, Any]] | dict[str, Any]:
    """What the warehouse received for a purchase order."""
    with database().tx() as conn:
        return conn.execute(
            "SELECT g.po_line_id, g.qty_received, g.received_at FROM goods_receipts g "
            "JOIN purchase_order_lines l USING (po_line_id) WHERE l.po_number = upper(trim(%s)) "
            "ORDER BY g.po_line_id, g.received_at",
            (po_number,),
        ).fetchall()


def invoice_similarity(number: str, total, day, other: dict[str, Any]) -> float:
    """1.0 is reserved for the identical number. Sequential numbers must not look like duplicates,
    so a different normalised number can never score above 0.90."""
    same_total = total is not None and total == other["total"]
    same_day = day is not None and day == other["invoice_date"]
    if number and number.upper().strip() == (other["invoice_number"] or "").upper():
        return 1.0 if same_total or total is None else 0.95
    if number and number_key(number) == other["number_key"]:
        return 0.98 if same_total else 0.93 if same_day else 0.85
    ratio = SequenceMatcher(None, number_key(number), other["number_key"] or "").ratio()
    return round(0.5 * ratio + 0.2 * same_total + 0.2 * same_day, 4)


@mcp.tool()
@tool_errors
def find_similar_invoices(
    supplier_id: str,
    invoice_number: str | None = None,
    total: str | None = None,
    invoice_date: date | None = None,
) -> list[dict[str, Any]] | dict[str, Any]:
    """Posted invoices of this supplier that resemble the given one, most similar first."""
    amount = _decimal(total, "total")
    with database().tx() as conn:
        rows = conn.execute(
            "SELECT invoice_id, invoice_number, number_key, total, invoice_date FROM invoices "
            "WHERE supplier_id = %s AND status = 'POSTED'",
            (supplier_id,),
        ).fetchall()
    for row in rows:
        row["similarity"] = invoice_similarity(invoice_number or "", amount, invoice_date, row)
        del row["number_key"]
    rows.sort(key=lambda r: (-r["similarity"], r["invoice_id"]))
    return [r for r in rows if r["similarity"] >= 0.5][:10]


def _authorisation(conn: psycopg.Connection, invoice_id: str, decision_id: str) -> str:
    """ "policy" or "human"; refuses everything else."""
    decision = conn.execute(
        "SELECT decision_id, outcome, body, created_at FROM decisions WHERE invoice_id = %s "
        "ORDER BY created_at DESC LIMIT 1",
        (invoice_id,),
    ).fetchone()
    if not decision or decision["decision_id"] != decision_id:
        raise ToolError(
            "NOT_AUTHORISED", "decision_id is not the current decision for this invoice"
        )
    body = decision["body"]
    clean = not (body["reason_codes"] or body["fraud_risk"] or body["injection_detected"])
    if decision["outcome"] == "AUTO_POST" and clean:
        return "policy"
    review = conn.execute(
        "SELECT status, action FROM reviews WHERE invoice_id = %s AND created_at >= %s "
        "ORDER BY created_at DESC LIMIT 1",
        (invoice_id, decision["created_at"]),
    ).fetchone()
    if review and review["status"] == "RESOLVED" and review["action"] == "APPROVE_POST":
        return "human"
    raise ToolError("NOT_AUTHORISED", "Needs an AUTO_POST decision or a human APPROVE_POST")


def _check_not_overbilled(conn: psycopg.Connection, po_number: str, lines: list[dict]) -> None:
    """Re-checked under the PO lock: another invoice may have posted since matching."""
    rows = conn.execute(
        "SELECT l.po_line_id, "
        "coalesce((SELECT sum(qty_received) FROM goods_receipts g WHERE g.po_line_id = l.po_line_id), 0)"
        " - coalesce((SELECT sum(x.quantity) FROM invoice_lines x JOIN invoices i USING (invoice_id) "
        "   WHERE x.po_line_id = l.po_line_id AND i.status = 'POSTED'), 0) AS open_qty "
        "FROM purchase_order_lines l WHERE l.po_number = %s",
        (po_number,),
    ).fetchall()
    open_qty = {r["po_line_id"]: r["open_qty"] for r in rows}
    for line in lines:
        key = line["po_line_id"]
        open_qty[key] = open_qty.get(key, Decimal(0)) - Decimal(line["qty_invoiced"])
    if any(q < 0 for q in open_qty.values()):
        raise ToolError("OVER_BILLED", f"More would be invoiced on {po_number} than was received")


@mcp.tool()
@tool_errors
def post_invoice(invoice_id: str, decision_id: str, idempotency_key: str) -> dict[str, Any]:
    """Post an invoice for payment. Refused without an AUTO_POST decision or a human approval."""

    def action(conn: psycopg.Connection) -> dict[str, Any]:
        authority = _authorisation(conn, invoice_id, decision_id)
        run = conn.execute(
            "SELECT extraction, match FROM workflow_runs WHERE invoice_id = %s", (invoice_id,)
        ).fetchone()
        extraction, match = (run or {}).get("extraction") or {}, (run or {}).get("match") or {}
        needed = (
            match.get("supplier_id"),
            extraction.get("invoice_number"),
            extraction.get("total"),
            extraction.get("currency"),
        )
        if not all(needed):
            raise ToolError(
                "NOT_POSTABLE", "Supplier, invoice number, currency and total must be known to post"
            )
        # Serialises postings per supplier, so checks below see every earlier posting.
        conn.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 1))", (needed[0],))
        existing = conn.execute(
            "SELECT erp_document_number FROM invoices WHERE invoice_id = %s AND status = 'POSTED'",
            (invoice_id,),
        ).fetchone()
        if existing:
            return {"status": "POSTED", **existing}
        lines = match.get("line_matches") or []
        if po_number := match.get("po_number"):
            conn.execute(
                "SELECT 1 FROM purchase_orders WHERE po_number = %s FOR UPDATE", (po_number,)
            )
            if authority == "policy":
                _check_not_overbilled(conn, po_number, lines)
        number = conn.execute("SELECT 'ERP-' || nextval('erp_document_seq') AS n").fetchone()["n"]
        try:
            conn.execute(
                "INSERT INTO invoices (invoice_id, supplier_id, invoice_number, number_key, "
                "invoice_date, currency, total, po_number, status, erp_document_number, decision_id, "
                "posted_at) VALUES (%(id)s, %(supplier)s, %(number)s, %(key)s, %(date)s, %(currency)s, "
                "%(total)s, %(po)s, 'POSTED', %(doc)s, %(decision)s, now()) "
                "ON CONFLICT (invoice_id) DO UPDATE SET supplier_id = excluded.supplier_id, "
                "invoice_number = excluded.invoice_number, number_key = excluded.number_key, "
                "invoice_date = excluded.invoice_date, currency = excluded.currency, "
                "total = excluded.total, po_number = excluded.po_number, status = 'POSTED', "
                "erp_document_number = excluded.erp_document_number, "
                "decision_id = excluded.decision_id, posted_at = now()",
                {
                    "id": invoice_id,
                    "supplier": needed[0],
                    "number": needed[1],
                    "key": number_key(needed[1]),
                    "date": extraction.get("invoice_date"),
                    "currency": needed[3],
                    "total": needed[2],
                    "po": po_number,
                    "doc": number,
                    "decision": decision_id,
                },
            )
        except psycopg.errors.UniqueViolation:
            raise ToolError(
                "DUPLICATE_INVOICE", "This supplier invoice number is already posted"
            ) from None
        for line in lines:
            conn.execute(
                "INSERT INTO invoice_lines (invoice_id, idx, po_line_id, quantity) "
                "VALUES (%s, %s, %s, %s) ON CONFLICT DO NOTHING",
                (invoice_id, line["invoice_line_idx"], line["po_line_id"], line["qty_invoiced"]),
            )
        return {"status": "POSTED", "erp_document_number": number}

    args = {"invoice_id": invoice_id, "decision_id": decision_id}
    return audited_write("post_invoice", args, idempotency_key, action)


@mcp.tool()
@tool_errors
def place_on_hold(
    invoice_id: str, reason_codes: list[ReasonCode], idempotency_key: str
) -> dict[str, Any]:
    """Record an invoice in the ERP as blocked for payment."""

    def action(conn: psycopg.Connection) -> dict[str, Any]:
        row = conn.execute(
            "INSERT INTO invoices (invoice_id, status, reason_codes) VALUES (%s, 'ON_HOLD', %s) "
            "ON CONFLICT (invoice_id) DO UPDATE SET reason_codes = excluded.reason_codes "
            "WHERE invoices.status <> 'POSTED' RETURNING invoice_id",
            (invoice_id, [str(c) for c in reason_codes]),
        ).fetchone()
        if not row:
            raise ToolError("ALREADY_POSTED", "A posted invoice cannot be put on hold")
        return {"status": "ON_HOLD"}

    args = {"invoice_id": invoice_id, "reason_codes": reason_codes}
    return audited_write("place_on_hold", args, idempotency_key, action)


if __name__ == "__main__":
    mcp.run()
