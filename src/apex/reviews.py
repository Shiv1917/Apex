"""Answering and reopening human reviews. Used by the API and the UI."""

from __future__ import annotations

from typing import Any

from apex.db import Database, Jsonb
from apex.models import ReviewAction, ReviewResponse, State


class ReviewError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status, self.message = status, message


def _audit(conn: Any, actor: str, tool: str, args: dict[str, Any], result: dict[str, Any]) -> None:
    conn.execute(
        "INSERT INTO audit_log (actor, tool, args_json, result_json) VALUES (%s, %s, %s, %s)",
        (f"reviewer:{actor}", tool, Jsonb(args), Jsonb(result)),
    )


def _requeue(conn: Any, invoice_id: str) -> str:
    row = conn.execute(
        "UPDATE work_queue SET done = false, next_attempt_at = now() WHERE message_id = "
        "(SELECT message_id FROM workflow_runs WHERE invoice_id = %s) RETURNING message_id",
        (invoice_id,),
    ).fetchone()
    if not row:
        raise ReviewError(404, "No workflow run for this invoice")
    return row["message_id"]


def respond(
    db: Database, review_id: str, reviewer: str, action: ReviewAction, comment: str
) -> tuple[ReviewResponse, str]:
    """Stores the answer once, puts the invoice back in the queue, returns its message id."""
    reviewer, comment = reviewer.strip(), comment.strip()
    if not reviewer:
        raise ReviewError(422, "Reviewer name is required")
    with db.tx() as conn:
        row = conn.execute(
            "SELECT r.invoice_id, r.status, d.body->>'fraud_risk' AS fraud, "
            "d.body->>'injection_detected' AS injection "
            "FROM reviews r JOIN workflow_runs w USING (invoice_id) "
            "LEFT JOIN decisions d USING (decision_id) WHERE r.review_id = %s FOR UPDATE OF r",
            (review_id,),
        ).fetchone()
        if not row:
            raise ReviewError(404, f"No review {review_id}")
        if row["status"] != "PENDING":
            raise ReviewError(409, "This review has already been answered")
        if action == "APPROVE_POST" and "true" in (row["fraud"], row["injection"]) and not comment:
            raise ReviewError(
                422,
                "Approving an invoice with a security flag needs a comment saying what you checked",
            )
        saved = conn.execute(
            "UPDATE reviews SET status = 'RESOLVED', reviewer = %s, action = %s, comment = %s, "
            "responded_at = now() WHERE review_id = %s RETURNING responded_at",
            (reviewer, action, comment, review_id),
        ).fetchone()
        args = {"review_id": review_id, "invoice_id": row["invoice_id"]}
        _audit(conn, reviewer, "answer_review", args, {"action": action, "comment": comment})
        message_id = _requeue(conn, row["invoice_id"])
    response = ReviewResponse(
        review_id=review_id,
        reviewer=reviewer,
        action=action,
        comment=comment,
        responded_at=saved["responded_at"],
    )
    return response, message_id


def reopen(db: Database, invoice_id: str, reviewer: str) -> str:
    """After REQUEST_INFO the invoice rests ON_HOLD; this asks for a new review of it."""
    if not reviewer.strip():
        raise ReviewError(422, "Reviewer name is required")
    with db.tx() as conn:
        row = conn.execute(
            "UPDATE workflow_runs w SET state = %s, updated_at = now() FROM decisions d "
            "WHERE w.invoice_id = %s AND w.state = %s AND d.decision_id = w.decision_id "
            "AND d.outcome = 'HOLD_FOR_REVIEW' RETURNING w.invoice_id",
            (State.DECIDED, invoice_id, State.ON_HOLD),
        ).fetchone()
        if not row:
            raise ReviewError(409, "Only an invoice that is ON_HOLD can be reopened")
        _audit(conn, reviewer.strip(), "reopen_review", {"invoice_id": invoice_id}, {"ok": True})
        conn.execute(
            "INSERT INTO run_events (invoice_id, kind, data) VALUES (%s, 'state', %s)",
            (invoice_id, Jsonb({"from": "ON_HOLD", "to": "DECIDED", "by": reviewer.strip()})),
        )
        return _requeue(conn, invoice_id)
