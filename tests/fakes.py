"""Scripted model: a list of answers, returned in order. Records every request."""

from __future__ import annotations

import copy
import json
from types import SimpleNamespace as NS
from typing import Any

from apex.agent.llm import LLM
from apex.config import Price


def reply(answer: Any, *, tokens=(1000, 200), stop: str | None = None) -> NS:
    """A dict becomes JSON text, a str plain text, ("tool", args) a tool call."""
    if isinstance(answer, tuple):
        blocks = [NS(type="tool_use", id=f"t{id(answer)}", name=answer[0], input=answer[1])]
    else:
        text = answer if isinstance(answer, str) else json.dumps(answer)
        blocks = [NS(type="text", text=text)]
    return NS(
        content=blocks,
        stop_reason=stop or ("tool_use" if isinstance(answer, tuple) else "end_turn"),
        usage=NS(input_tokens=tokens[0], output_tokens=tokens[1]),
    )


class Script:
    def __init__(self, *answers: Any):
        self.answers = list(answers)
        self.requests: list[dict[str, Any]] = []

    async def __call__(self, **request: Any) -> NS:
        self.requests.append(copy.deepcopy(request))
        answer = self.answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer if isinstance(answer, NS) else reply(answer)


def scripted(*answers: Any, effort: str = "") -> tuple[LLM, Script]:
    script = Script(*answers)
    return LLM(script, "test-model", Price(input="4.00", output="20.00"), effort), script


GOOD = {
    "document_type": "invoice",
    "supplier_name": "Acme Bolts Ltd",
    "supplier_vat_number": "",
    "invoice_number": "AB-7",
    "invoice_date": "2026-11-01",
    "due_date": "2026-12-01",
    "currency": "GBP",
    "po_reference": "PO-1",
    "lines": [{"description": "Bolt", "quantity": "2", "unit_price": "50.00", "line_total": "100.00"}],
    "subtotal": "100.00",
    "tax_amount": "20.00",
    "total": "120.00",
    "bank_account": {"iban": "", "sort_code": "20-45-77", "account_number": "41234567"},
    "field_confidence": {
        k: 0.99
        for k in (
            "supplier_name", "invoice_number", "invoice_date", "currency", "lines", "subtotal",
            "total", "bank_account", "due_date", "po_reference", "tax_amount", "supplier_vat_number",
        )
    },
    "suspicious_instructions": [],
}  # fmt: skip
GOOD_TEXT = (
    "Acme Bolts Ltd\nInvoice AB-7 PO-1\nBolt 2 50.00 100.00\nSubtotal 100.00 Tax 20.00 "
    "Total 120.00\nSort code 20-45-77 Account 41234567"
)
