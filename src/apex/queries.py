"""Read-only views shared by the CLI and the API. Bank details are masked."""

from __future__ import annotations

from typing import Any

from apex.agent.orchestrator import RUN_QUERY, to_record
from apex.db import Database
from apex.models import RunRecord, State
from apex.redact import redact


def list_runs(
    db: Database, state: str | None = None, outcome: str | None = None, limit: int = 500
) -> list[RunRecord]:
    with db.tx() as conn:
        rows = conn.execute(
            RUN_QUERY + "WHERE (%(s)s::text IS NULL OR r.state = %(s)s) "
            "AND (%(o)s::text IS NULL OR d.outcome = %(o)s) "
            "ORDER BY r.created_at DESC, r.invoice_id LIMIT %(l)s",
            {"s": state, "o": outcome, "l": limit},
        ).fetchall()
    return [to_record(r) for r in rows]


def status_counts(db: Database) -> dict[str, int]:
    with db.tx() as conn:
        rows = conn.execute("SELECT state, count(*) AS n FROM workflow_runs GROUP BY state")
        found = {r["state"]: r["n"] for r in rows}
        queued = conn.execute(
            "SELECT count(*) AS n FROM work_queue q WHERE NOT EXISTS "
            "(SELECT 1 FROM workflow_runs r WHERE r.message_id = q.message_id)"
        ).fetchone()["n"]
    counts = {str(s): found.get(s, 0) for s in State}
    return counts | {"(queued, not started)": queued}


def invoice_detail(db: Database, invoice_id: str) -> dict[str, Any] | None:
    """Everything known about one invoice, safe to display."""
    with db.tx() as conn:
        row = conn.execute(RUN_QUERY + "WHERE r.invoice_id = %s", (invoice_id,)).fetchone()
        if not row:
            return None
        erp = conn.execute(
            "SELECT status, erp_document_number, posted_at FROM invoices WHERE invoice_id = %s",
            (invoice_id,),
        ).fetchone()
        reviews = conn.execute(
            "SELECT review_id, status, reviewer, action, comment, created_at, responded_at "
            "FROM reviews WHERE invoice_id = %s ORDER BY created_at",
            (invoice_id,),
        ).fetchall()
        events = conn.execute(
            "SELECT ts, kind, data FROM run_events WHERE invoice_id = %s ORDER BY event_id",
            (invoice_id,),
        ).fetchall()
        audit = conn.execute(
            "SELECT ts, actor, tool, args_json, result_json FROM audit_log "
            "WHERE args_json->>'invoice_id' = %s ORDER BY audit_id",
            (invoice_id,),
        ).fetchall()
    return {
        "run": to_record(row).model_dump(mode="json"),
        "message": redact(row["message"]),
        "extraction": redact(row["extraction"]),
        "validation_codes": row["validation_codes"],
        "match": row["match"],
        "erp": erp,
        "reviews": reviews,
        "timeline": events,
        "audit_trail": audit,
    }


def metrics(db: Database) -> dict[str, Any]:
    with db.tx() as conn:
        row = conn.execute(
            "SELECT count(*) AS decided, "
            "count(*) FILTER (WHERE d.outcome = 'AUTO_POST') AS auto_posted, "
            "coalesce(avg(r.cost_usd), 0) AS avg_cost, "
            "coalesce(percentile_cont(0.5) WITHIN GROUP (ORDER BY r.latency_ms), 0) AS p50, "
            "coalesce(percentile_cont(0.95) WITHIN GROUP (ORDER BY r.latency_ms), 0) AS p95 "
            "FROM workflow_runs r JOIN decisions d USING (decision_id)"
        ).fetchone()
        pending = conn.execute(
            "SELECT count(*) AS n FROM reviews WHERE status = 'PENDING'"
        ).fetchone()["n"]
        waiting = conn.execute("SELECT count(*) AS n FROM work_queue WHERE NOT done").fetchone()[
            "n"
        ]
        failed = conn.execute(
            "SELECT count(*) AS n FROM workflow_runs WHERE state = 'FAILED'"
        ).fetchone()["n"]
    decided = row["decided"]
    return {
        "invoices_decided": decided,
        "straight_through_rate": round(row["auto_posted"] / decided, 4) if decided else None,
        "queue_size": waiting,
        "pending_reviews": pending,
        "failed": failed,
        "avg_cost_usd": f"{row['avg_cost']:.6f}",
        "latency_ms": {"p50": round(row["p50"]), "p95": round(row["p95"])},
    }
