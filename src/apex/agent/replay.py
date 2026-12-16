"""`apex replay`: run a finished invoice through today's code, policy and ERP data. Changes nothing."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from apex.agent.documents import read_documents
from apex.agent.extract import extract_invoice, validate
from apex.agent.llm import Usage
from apex.agent.match import ToolCaller, match_invoice
from apex.agent.orchestrator import RUN_QUERY, Orchestrator
from apex.agent.policy import decide
from apex.config import ConfigError
from apex.models import Decision, ExtractedInvoice, InboundMessage
from apex.redact import redact
from apex.tracing import invoice_span

COMPARED = ("outcome", "reason_codes", "fraud_risk", "injection_detected", "policy_version")


def _changes(before: Any, after: Any, path: str = "") -> list[tuple[str, Any, Any]]:
    if isinstance(before, dict) and isinstance(after, dict):
        keys = dict.fromkeys([*before, *after])
        return [
            c
            for k in keys
            for c in _changes(before.get(k), after.get(k), f"{path}.{k}" if path else k)
        ]
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        pairs = enumerate(zip(before, after, strict=True))
        return [c for i, (b, a) in pairs for c in _changes(b, a, f"{path}[{i}]")]
    return [] if before == after else [(path, before, after)]


async def replay(
    o: Orchestrator, invoice_id: str, *, from_email: bool = False
) -> tuple[Decision, list[tuple[str, Any, Any]]]:
    """The new decision and (field, original, now) for everything that differs."""
    with o.db.tx() as conn:
        run = conn.execute(RUN_QUERY + "WHERE r.invoice_id = %s", (invoice_id,)).fetchone()
    if not run or not run["decision"] or not run["message"]:
        raise ConfigError(f"{invoice_id} has no decision to replay")
    if o.llm is None:
        raise ConfigError("Replay needs a language model backend")
    message = InboundMessage.model_validate(run["message"])
    usage = Usage(o.settings.max_cost_per_invoice)
    with invoice_span(invoice_id, None):
        if from_email or not run["extraction"]:
            x = await extract_invoice(o.llm, usage, message, read_documents(message))
        else:
            x = ExtractedInvoice.model_validate(run["extraction"])
        received = datetime.fromisoformat(run["message"]["received_at"])
        codes = validate(x, received, o.policy)
        m, proposed = await match_invoice(
            o.llm, usage, ToolCaller(o.tools), invoice_id, x, o.policy
        )
    decision = decide(invoice_id, x, m, codes, o.policy, proposed_by_llm=proposed)
    now = decision.model_dump(mode="json")
    before = {
        "decision": {k: run["decision"][k] for k in COMPARED},
        "match": run["match"],
        "extraction": run["extraction"],
    }
    after = {
        "decision": {k: now[k] for k in COMPARED},
        "match": m.model_dump(mode="json"),
        "extraction": x.model_dump(mode="json"),
    }
    differences = _changes(before, after)
    return decision, [tuple(redact(list(d))) for d in differences]  # type: ignore[misc]
