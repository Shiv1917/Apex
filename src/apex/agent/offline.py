"""Rule-based stand-in for the model, so the pipeline runs without an API key.

It answers the same requests through the same code path, but it is not a model: it knows the layouts
of the synthetic generator and cannot read images, so scans always end in human review. Never use its
results as evidence of how a real model performs.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from decimal import Decimal, InvalidOperation
from types import SimpleNamespace as NS
from typing import Any

from apex.agent.extract import CONFIDENCE_FIELDS, find_injections

_NUM = r"-?(?:[£€$]|GBP |EUR |USD )?-?\d[\d.,]*"
_ROW = re.compile(rf"^(?P<a>.+?)\s+(?P<b>{_NUM})\s+(?P<c>{_NUM})\s+(?P<d>{_NUM})$")
_ROW_QTY_FIRST = re.compile(rf"^(?P<b>-?\d+)\s+(?P<a>.+?)\s+(?P<c>{_NUM})\s+(?P<d>{_NUM})$")
_ROW_BODY = re.compile(rf"^- (?P<b>-?\d+) x (?P<a>.+?) @ (?P<c>{_NUM}) = (?P<d>{_NUM})$")


def _amount(text: str | None) -> Decimal | None:
    text = re.sub(r"[^\d.,-]", "", text or "")
    if re.search(r",\d{2}$", text):  # continental: 5.184,00
        text = text.replace(".", "").replace(",", ".")
    try:
        return Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None


def _date(text: str | None) -> str:
    for pattern in ("%d %B %Y", "%d %b %Y", "%Y-%m-%d", "%d.%m.%Y"):
        try:
            return datetime.strptime((text or "").strip(), pattern).date().isoformat()
        except ValueError:
            continue
    return ""


def _first(pattern: str, text: str) -> str:
    m = re.search(pattern, text, re.M)
    return m.group(1).strip() if m else ""


def _lines(text: str) -> list[dict[str, str]]:
    found = []
    for row in text.splitlines():
        for pattern in (_ROW_BODY, _ROW_QTY_FIRST, _ROW):
            m = pattern.match(row.strip())
            values = [_amount(m[g]) for g in "bcd"] if m else [None]
            if None in values or abs(values[0] * values[1] - values[2]) > Decimal("0.01"):
                continue
            q, u, t = (str(v) for v in values)
            found.append({"description": m["a"], "quantity": q, "unit_price": u, "line_total": t})
            break
    return found


def _extract(content: list[dict[str, Any]]) -> dict[str, Any]:
    text = content[-1]["text"]
    documents = re.findall(r"<document [^>]*>\n(.*?)\n</document>", text, re.S)
    invoice = next((d for d in documents if re.search(r"invoice|credit note", d, re.I)), None)
    seen_images = any(b["type"] == "image" for b in content)
    body = invoice or ("" if seen_images else text)
    date = r"(\d{1,2}[. ]\w+[. ]\d{4}|\d{4}-\d{2}-\d{2})"
    name = (
        _first(r"^From:? (.+)$", body)
        or _first(r"^(.+?) (?:INVOICE|CREDIT NOTE)$", body)
        or (body.splitlines() or [""])[0]
    )
    subtotal = _amount(_first(r"^(?:Subtotal|Net|Sum excl\. VAT \w+|Goods total): (.+)$", body))
    tax = _amount(_first(r"^(?:VAT|Tax|VAT \w{3}|Sales tax): (.+)$", body))
    total = _amount(
        _first(r"^(?:Total Due|Gross total|Amount payable \w+|Balance due): (.+)$", body)
    )
    po = _first(r"\b(PO-\d+)\b", body)
    values = {
        "document_type": "credit_note"
        if re.search(r"credit note", body, re.I)
        else "invoice"
        if body and total is not None
        else "unknown",
        "supplier_name": name,
        "supplier_vat_number": _first(r"(?:VAT No:|Tax ID|VAT reg\.|\| VAT) ?([A-Z]{2}\d+)", body),
        "invoice_number": _first(
            r"(?:Invoice Number:|(?:Invoice|Credit Note) no\.|Document no:) (.+?)(?: Document date.*)?$",
            body,
        )
        or _first(r"^(?:Invoice|Credit Note) (\S*\d\S*(?: \d+)?)$", body),
        "invoice_date": _date(
            _first(rf"(?:Invoice Date:|^Date|Issued|Document date:) {date}", body)
        ),
        "due_date": _date(
            _first(rf"(?:Due Date:|Payment due|payable by|Pay before:) {date}", body)
        ),
        "currency": _first(r"\b(GBP|EUR|USD)\b", body),
        "po_reference": po,
        "lines": _lines(body),
        "subtotal": "" if subtotal is None else str(subtotal),
        "tax_amount": "" if tax is None else str(tax),
        "total": "" if total is None else str(total),
        "bank_account": {
            "iban": _first(r"IBAN: (\S+)", body),
            "sort_code": _first(r"(?:Sort [Cc]ode|Sort/routing code|Bank code): (\S+)", body),
            "account_number": _first(
                r"^(?:Account No|Account number|Bank account|A/C): (\S+)$", body
            ),
        },
        "suspicious_instructions": find_injections(text),
    }

    def confidence(field: str) -> float:
        value = values[field]
        if field == "bank_account":
            value = any(value.values())
        return 0.97 if value else 0.0

    values["field_confidence"] = {f: confidence(f) for f in CONFIDENCE_FIELDS}
    return values


def _match(messages: list[dict[str, Any]]) -> NS | dict[str, Any]:
    """Replays a sensible tool plan, one call per turn."""
    invoice = json.loads(re.search(r"<invoice>\n(.*)\n</invoice>", messages[0]["content"], re.S)[1])
    results = {}
    for message in messages[1:]:
        if message["role"] == "user":
            for block in message["content"]:
                results[block["tool_use_id"]] = json.loads(block["content"])

    def call(name: str, args: dict[str, Any]) -> NS:
        return NS(type="tool_use", id=f"call_{name}", name=name, input=args)

    suppliers = results.get("call_search_suppliers")
    if suppliers is None:
        return call("search_suppliers", {"query": invoice["supplier_name"] or "unknown"})
    answer = {
        "supplier_id": "",
        "po_number": "",
        "line_map": [],
        "proposed_outcome": "HOLD_FOR_REVIEW",
    }
    if not isinstance(suppliers, list) or not suppliers or suppliers[0]["score"] < 0.8:
        return answer
    answer["supplier_id"] = supplier = suppliers[0]["supplier_id"]
    if invoice["po_reference"]:
        po = results.get("call_get_purchase_order")
        if po is None:
            return call("get_purchase_order", {"po_number": invoice["po_reference"]})
        answer["po_number"] = po.get("po_number", "")
    else:
        found = results.get("call_find_purchase_orders")
        if found is None:
            args = {"supplier_id": supplier, "total_approx": invoice["subtotal"] or "0"}
            return call("find_purchase_orders", args)
        if isinstance(found, list) and len(found) == 1:
            answer["po_number"] = found[0]["po_number"]
    if answer["po_number"]:
        answer["proposed_outcome"] = "AUTO_POST"
    return answer


def _explain(content: str) -> dict[str, str]:
    from apex.agent.explain import template_explanation

    facts = json.loads(re.search(r"<facts>\n(.*)\n</facts>", content, re.S)[1])
    return {"explanation": template_explanation(facts)}


async def offline_transport(**request: Any) -> NS:
    messages = request["messages"]
    first = messages[0]["content"]
    if isinstance(first, list):
        answer: Any = _extract(first)
    elif "<invoice>" in first:
        answer = _match(messages)
    else:
        answer = _explain(first)
    is_call = isinstance(answer, NS)
    return NS(
        content=[answer if is_call else NS(type="text", text=json.dumps(answer))],
        stop_reason="tool_use" if is_call else "end_turn",
        usage=NS(input_tokens=0, output_tokens=0),
    )
