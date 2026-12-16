"""Human review requests. People answer them in the web UI."""

import json
import logging
import os
import urllib.request
import uuid
from datetime import UTC, datetime
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer

from apex.db import Jsonb
from apex.mcp_servers.common import ToolError, audited_write, database, tool_errors
from apex.models import ReasonCode, ReviewAction, ReviewRequest, ReviewResponse
from apex.redact import redact_text

mcp = MCPServer("apex-review", log_level="ERROR")
log = logging.getLogger("apex.review")


def _notify_slack(request: ReviewRequest) -> None:
    """Best effort: a Slack outage must not block the workflow."""
    url = os.environ.get("APEX_SLACK_WEBHOOK")
    if not url:
        return
    codes = ", ".join(request.reason_codes)
    text = f"Invoice {request.invoice_id} needs review ({codes}). {redact_text(request.summary)}"
    call = urllib.request.Request(
        url, json.dumps({"text": text}).encode(), {"Content-Type": "application/json"}
    )
    try:
        urllib.request.urlopen(call, timeout=5).close()
    except (OSError, ValueError) as exc:
        log.warning("Slack notification failed: %s", type(exc).__name__)


@mcp.tool()
@tool_errors
def request_review(
    invoice_id: str,
    summary: str,
    reason_codes: list[ReasonCode],
    evidence: dict[str, Any],
    idempotency_key: str,
    options: list[ReviewAction] | None = None,
) -> dict[str, Any]:
    """Ask a human to decide about an invoice."""
    if len(summary.split()) > 120:
        raise ToolError("INVALID_INPUT", "summary must be at most 120 words")
    created: list[ReviewRequest] = []

    def action(conn: psycopg.Connection) -> dict[str, Any]:
        request = ReviewRequest(
            review_id=f"REV-{uuid.uuid4().hex[:12]}",
            invoice_id=invoice_id,
            summary=summary,
            reason_codes=reason_codes,
            evidence=evidence,
            options=options or ["APPROVE_POST", "REJECT", "REQUEST_INFO"],
            created_at=datetime.now(UTC),
        )
        conn.execute(
            "INSERT INTO reviews (review_id, invoice_id, request) VALUES (%s, %s, %s)",
            (request.review_id, invoice_id, Jsonb(request.model_dump(mode="json"))),
        )
        created.append(request)
        return {"review_id": request.review_id}

    args = {"invoice_id": invoice_id, "summary": summary, "reason_codes": reason_codes,
            "evidence": evidence}  # fmt: skip
    result = audited_write("request_review", args, idempotency_key, action)
    if created:
        _notify_slack(created[0])
    return result


@mcp.tool()
@tool_errors
def get_review(review_id: str) -> dict[str, Any]:
    """PENDING, or RESOLVED with the reviewer's response."""
    with database().tx() as conn:
        row = conn.execute("SELECT * FROM reviews WHERE review_id = %s", (review_id,)).fetchone()
    if not row:
        raise ToolError("NOT_FOUND", f"No review {review_id}")
    if row["status"] == "PENDING":
        return {"status": "PENDING"}
    response = ReviewResponse(
        review_id=review_id,
        reviewer=row["reviewer"],
        action=row["action"],
        comment=row["comment"] or "",
        responded_at=row["responded_at"],
    )
    return {"status": "RESOLVED", "response": response.model_dump(mode="json")}


if __name__ == "__main__":
    mcp.run()
