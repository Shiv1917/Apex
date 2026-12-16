"""The persisted state machine (SPEC section 7).

Every stage commits its result to `workflow_runs` before the next one starts, and every side effect is
an idempotent tool call. A process may die anywhere: the next worker continues from the last committed
state, and repeating the interrupted stage has no second effect.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import anthropic

from apex.agent.documents import read_documents
from apex.agent.explain import build_facts, template_explanation, write_explanation
from apex.agent.extract import extract_invoice, validate
from apex.agent.llm import LLM, CostLimitExceeded, Usage
from apex.agent.match import ToolCaller, match_invoice
from apex.agent.policy import decide
from apex.agent.toolbox import Toolbox, ToolCallError
from apex.config import ConfigError, Policy, Settings
from apex.db import Database, Jsonb
from apex.models import (
    Decision,
    ExtractedInvoice,
    InboundMessage,
    MatchResult,
    ReasonCode,
    RunRecord,
    State,
)
from apex.redact import redact, redact_text
from apex.tracing import invoice_span, span

MAX_ATTEMPTS = 3
RESTING = {State.POSTED, State.REJECTED, State.ON_HOLD, State.AWAITING_HUMAN}
# Wrong key, no permission, unknown model: every invoice would fail the same way, so stop the run.
FATAL = (
    ConfigError,
    anthropic.AuthenticationError,
    anthropic.PermissionDeniedError,
    anthropic.NotFoundError,
)


class ReadOnlyStop(Exception):
    """Decided, but nothing may be written."""


@dataclass
class Transition:
    state: State
    fields: dict[str, Any]
    decision: tuple[str, Decision] | None = None


def invoice_id_for(message_id: str) -> str:
    return "INV-" + message_id.removeprefix("msg_")[:16]


def to_record(row: dict[str, Any]) -> RunRecord:
    """Row of `workflow_runs` left-joined with `decisions.body AS decision`."""
    keys = RunRecord.model_fields.keys()
    return RunRecord.model_validate({k: row[k] for k in keys})


RUN_QUERY = (
    "SELECT r.*, d.body AS decision FROM workflow_runs r LEFT JOIN decisions d USING (decision_id) "
)


class Orchestrator:
    def __init__(
        self,
        settings: Settings,
        db: Database,
        tools: Toolbox,
        llm: LLM | None,
        policy: Policy,
        *,
        retry_base_seconds: float = 2.0,
    ):
        self.settings, self.db, self.tools = settings, db, tools
        self.llm, self.policy, self.retry_base = llm, policy, retry_base_seconds

    # --- queue -----------------------------------------------------------------------------------

    async def enqueue_new_mail(self) -> int:
        messages = await self.tools.call("list_unprocessed", limit=100_000)
        with self.db.tx() as conn, conn.cursor() as cur:
            cur.executemany(
                "INSERT INTO work_queue (message_id, received_at) VALUES (%s, %s) "
                "ON CONFLICT DO NOTHING",
                [(m["message_id"], m["received_at"]) for m in messages],
            )
            if not self.settings.read_only:  # release what an earlier run left for later
                cur.execute(
                    "UPDATE work_queue SET next_attempt_at = now() WHERE message_id IN "
                    "(SELECT q.message_id FROM work_queue q JOIN workflow_runs r USING (message_id) "
                    "WHERE NOT q.done FOR UPDATE OF q SKIP LOCKED)"
                )
        return len(messages)

    def requeue_failed(self) -> int:
        with self.db.tx() as conn:
            return conn.execute(
                "WITH f AS (UPDATE workflow_runs SET attempts = 0 WHERE state = 'FAILED' "
                "RETURNING message_id) UPDATE work_queue q SET done = false, next_attempt_at = now() "
                "FROM f WHERE q.message_id = f.message_id"
            ).rowcount

    @contextmanager
    def _claim(self, message_id: str | None):
        """Holds the queue row's lock for as long as the block runs. Other workers skip the row; if
        this process dies, PostgreSQL releases it at once."""
        with self.db.tx() as conn:
            yield (
                conn,
                conn.execute(
                    "SELECT message_id FROM work_queue WHERE "
                    "(%(m)s::text IS NULL AND NOT done AND next_attempt_at <= now() "
                    " OR message_id = %(m)s) "
                    "ORDER BY received_at, message_id LIMIT 1 FOR UPDATE SKIP LOCKED",
                    {"m": message_id},
                ).fetchone(),
            )

    async def process_one(self, message_id: str | None = None) -> RunRecord | None:
        """Takes one message as far as it can go. None: nothing to claim."""
        with self._claim(message_id) as (queue, row):
            if row is None:
                return None
            record, retry_in = await self._advance(row["message_id"])
            queue.execute(
                "UPDATE work_queue SET done = %s, next_attempt_at = now() + %s * interval '1 second' "
                "WHERE message_id = %s",
                (retry_in is None, retry_in or 0, row["message_id"]),
            )
            return record

    async def run(
        self,
        workers: int = 1,
        limit: int | None = None,
        on_done: Callable[[RunRecord], None] = lambda _: None,
    ) -> list[RunRecord]:
        """Processes the inbox until it is empty. A worker stays with a failing invoice until it
        succeeds or has used up its attempts."""
        await self.enqueue_new_mail()
        records: dict[str, RunRecord] = {}
        started = 0
        fatal: list[Exception] = []

        async def work() -> None:
            nonlocal started
            while not fatal and (limit is None or started < limit):
                started += 1  # reserved before the await, so workers cannot overshoot the limit
                record = await self.process_one()
                if record is None:
                    started -= 1
                    return
                attempt = 1
                while record.state == State.FAILED and attempt < MAX_ATTEMPTS:
                    await asyncio.sleep(self.retry_base**attempt)
                    attempt += 1
                    record = await self.process_one(record.message_id) or record
                records[record.invoice_id] = record
                on_done(record)

        async def worker() -> None:
            # Cancelling the other workers would cut off their tool calls half way. They finish the
            # invoice they are on, then the run stops.
            try:
                await work()
            except Exception as exc:
                fatal.append(exc)

        async with asyncio.TaskGroup() as group:
            for _ in range(workers):
                group.create_task(worker())
        if fatal:
            raise fatal[0]
        return list(records.values())

    # --- state machine ---------------------------------------------------------------------------

    def _load(self, message_id: str) -> dict[str, Any]:
        with self.db.tx() as conn:
            conn.execute(
                "INSERT INTO workflow_runs (invoice_id, message_id, state) VALUES (%s, %s, %s) "
                "ON CONFLICT DO NOTHING",
                (invoice_id_for(message_id), message_id, State.RECEIVED),
            )
            return conn.execute(RUN_QUERY + "WHERE r.message_id = %s", (message_id,)).fetchone()

    def _event(self, conn: Any, invoice_id: str, kind: str, data: dict[str, Any]) -> None:
        conn.execute(
            "INSERT INTO run_events (invoice_id, kind, data) VALUES (%s, %s, %s)",
            (invoice_id, kind, Jsonb(redact(data))),
        )

    def _log(self, invoice_id: str, kind: str, data: dict[str, Any]) -> None:
        with self.db.tx() as conn:
            self._event(conn, invoice_id, kind, data)

    def _save(self, run: dict[str, Any], usage: Usage, since: float, step: Transition) -> None:
        """One transaction: new state, stage output, decision, usage totals, timeline entry."""
        values = {
            **step.fields,
            "state": step.state,
            "llm_calls": usage.calls,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cost_usd": usage.cost,
            "latency_ms": run["latency_ms"] + round((time.perf_counter() - since) * 1000),
        }
        with self.db.tx() as conn:
            if step.decision:
                decision_id, decision = step.decision
                values["decision_id"] = decision_id
                conn.execute(
                    "INSERT INTO decisions (decision_id, invoice_id, outcome, body) "
                    "VALUES (%s, %s, %s, %s)",
                    (
                        decision_id,
                        run["invoice_id"],
                        decision.outcome,
                        Jsonb(decision.model_dump(mode="json")),
                    ),
                )
            assignments = ", ".join(f"{k} = %({k})s" for k in values)
            conn.execute(
                f"UPDATE workflow_runs SET {assignments}, updated_at = now() "
                "WHERE invoice_id = %(invoice_id)s",
                {
                    **{k: Jsonb(v) if isinstance(v, dict) else v for k, v in values.items()},
                    "errors": Jsonb(values.get("errors", run["errors"])),
                    "invoice_id": run["invoice_id"],
                },
            )
            self._event(
                conn, run["invoice_id"], "state", {"from": run["state"], "to": str(step.state)}
            )
        run.update(values)
        if step.decision:
            run["decision"] = step.decision[1].model_dump(mode="json")

    async def _advance(self, message_id: str) -> tuple[RunRecord, float | None]:
        """Returns the record and the delay before the next attempt (None: finished for now)."""
        run = self._load(message_id)
        if run["state"] == State.FAILED:
            run["state"] = run["failed_from"]
        usage = Usage(
            self.settings.max_cost_per_invoice,
            run["llm_calls"],
            run["input_tokens"],
            run["output_tokens"],
            run["cost_usd"],
            on_call=lambda data: self._log(run["invoice_id"], "llm_call", data),
        )
        caller = ToolCaller(
            self.tools, lambda data: self._log(run["invoice_id"], "tool_call", data)
        )
        with invoice_span(run["invoice_id"], run["trace_id"]) as trace_id:
            first = True
            while first or State(run["state"]) not in RESTING:
                first = False
                since, state = time.perf_counter(), State(run["state"])
                if state in (State.POSTED, State.REJECTED, State.ON_HOLD):
                    break
                try:
                    with span("stage", stage=str(state), invoice_id=run["invoice_id"]):
                        step = await self._step(state, run, usage, caller)
                    if step is None:  # still waiting for the reviewer
                        break
                    step.fields |= {"attempts": 0, "failed_from": None, "trace_id": trace_id}
                    self._save(run, usage, since, step)
                except ReadOnlyStop:
                    return to_record(run), 60.0
                except FATAL:
                    raise
                except Exception as exc:
                    return self._failed(run, usage, since, state, trace_id, exc)
        return to_record(run), None

    def _failed(
        self,
        run: dict[str, Any],
        usage: Usage,
        since: float,
        state: State,
        trace_id: str,
        exc: Exception,
    ) -> tuple[RunRecord, float | None]:
        attempts = run["attempts"] + 1
        error = redact_text(f"{state}: {type(exc).__name__}: {exc}")[:500]
        fields = {
            "attempts": attempts,
            "failed_from": str(state),
            "errors": [*run["errors"], error],
            "trace_id": trace_id,
        }
        self._save(run, usage, since, Transition(State.FAILED, fields))
        retry_in = self.retry_base**attempts if attempts < MAX_ATTEMPTS else None
        return to_record(run), retry_in

    async def _step(
        self, state: State, run: dict[str, Any], usage: Usage, caller: ToolCaller
    ) -> Transition | None:
        """One transition. Stage results are read back from `run`, i.e. from the database."""
        match state:
            case State.RECEIVED:
                return await self._extract(run, usage)
            case State.EXTRACTED:
                x = ExtractedInvoice.model_validate(run["extraction"])
                received = datetime.fromisoformat(run["message"]["received_at"])
                codes = [str(c) for c in validate(x, received, self.policy)]
                return Transition(State.VALIDATED, {"validation_codes": codes})
            case State.VALIDATED:
                return await self._match(run, usage, caller)
            case State.MATCHED:
                return await self._decide(run, usage)
            case State.DECIDED:
                return await self._act(run, caller)
            case State.AWAITING_HUMAN:
                review = await caller.call("act", "get_review", review_id=run["review_id"])
                if review["status"] == "PENDING":
                    return None
                return Transition(State.RESOLVED, {})
            case State.RESOLVED:
                return await self._carry_out_review(run, caller)
        raise AssertionError(f"no step from {state}")

    def _model(self) -> LLM:
        if self.llm is None:
            raise ConfigError("This process has no language model configured")
        return self.llm

    async def _extract(self, run: dict[str, Any], usage: Usage) -> Transition:
        raw = await self.tools.call("get_message", message_id=run["message_id"])
        message = InboundMessage.model_validate(raw)
        docs = await asyncio.to_thread(read_documents, message)
        if docs.problems:
            self._log(run["invoice_id"], "attachment_problem", {"problems": docs.problems})
        fields: dict[str, Any] = {"message": raw}
        try:
            x = await extract_invoice(self._model(), usage, message, docs)
        except CostLimitExceeded:
            return self._cost_limit(run, None, None, fields)
        return Transition(State.EXTRACTED, fields | {"extraction": x.model_dump(mode="json")})

    async def _match(self, run: dict[str, Any], usage: Usage, caller: ToolCaller) -> Transition:
        x = ExtractedInvoice.model_validate(run["extraction"])
        try:
            m, proposed = await match_invoice(
                self._model(), usage, caller, run["invoice_id"], x, self.policy
            )
        except CostLimitExceeded:
            return self._cost_limit(run, x, None, {})
        fields = {"match": m.model_dump(mode="json"), "proposed_by_llm": proposed}
        return Transition(State.MATCHED, fields)

    def _decision_id(self, invoice_id: str) -> str:
        with self.db.tx() as conn:
            n = conn.execute(
                "SELECT count(*) AS n FROM decisions WHERE invoice_id = %s", (invoice_id,)
            ).fetchone()["n"]
        return f"DEC-{invoice_id.removeprefix('INV-')}-{n + 1}"

    async def _decide(self, run: dict[str, Any], usage: Usage) -> Transition:
        x = ExtractedInvoice.model_validate(run["extraction"])
        m = MatchResult.model_validate(run["match"])
        codes = [ReasonCode(c) for c in run["validation_codes"]]
        decision = decide(
            run["invoice_id"], x, m, codes, self.policy, proposed_by_llm=run["proposed_by_llm"]
        )
        facts = build_facts(x, m, decision, self.policy)
        try:
            decision.explanation = await write_explanation(self._model(), usage, facts)
        except CostLimitExceeded:
            return self._cost_limit(run, x, m, {})
        decision_id = self._decision_id(run["invoice_id"])
        return Transition(State.DECIDED, {}, (decision_id, decision))

    def _cost_limit(
        self,
        run: dict[str, Any],
        x: ExtractedInvoice | None,
        m: MatchResult | None,
        fields: dict[str, Any],
    ) -> Transition:
        """Straight to a HOLD decision, with the template text: no more money is spent."""
        codes = [ReasonCode(c) for c in run["validation_codes"]]
        decision = decide(run["invoice_id"], x, m, codes, self.policy, cost_limit=True)
        decision.explanation = template_explanation(build_facts(x, m, decision, self.policy))
        return Transition(State.DECIDED, fields, (self._decision_id(run["invoice_id"]), decision))

    # --- side effects ----------------------------------------------------------------------------

    async def _write(self, caller: ToolCaller, tool: str, **args: Any) -> Any:
        try:
            return await caller.call("act", tool, **args)
        except ToolCallError as exc:
            if exc.code == "READ_ONLY":
                raise ReadOnlyStop from None
            raise

    async def _mark_processed(self, run: dict[str, Any], caller: ToolCaller) -> None:
        await self._write(
            caller,
            "mark_processed",
            message_id=run["message_id"],
            invoice_id=run["invoice_id"],
            idempotency_key=f"mail:{run['message_id']}",
        )

    async def _act(self, run: dict[str, Any], caller: ToolCaller) -> Transition:
        if self.settings.read_only:
            raise ReadOnlyStop
        decision = Decision.model_validate(run["decision"])
        decision_id, invoice_id = run["decision_id"], run["invoice_id"]
        if decision.outcome == "AUTO_POST":
            if decision.policy_version != self.policy.policy_version:
                # Decided before a policy change (for instance while read-only): decide again.
                return Transition(State.VALIDATED, {})
            try:
                await self._write(
                    caller,
                    "post_invoice",
                    invoice_id=invoice_id,
                    decision_id=decision_id,
                    idempotency_key=f"post:{decision_id}",
                )
            except ToolCallError as exc:
                stale = exc.code in ("DUPLICATE_INVOICE", "OVER_BILLED")
                if stale and not any("re-matching" in e for e in run["errors"]):
                    # Another invoice was posted after this one was matched. Look again.
                    note = f"DECIDED: {exc.code} while posting, re-matching"
                    return Transition(State.VALIDATED, {"errors": [*run["errors"], note]})
                raise
            await self._mark_processed(run, caller)
            return Transition(State.POSTED, {})
        if decision.outcome == "REJECT_DUPLICATE":
            await self._mark_processed(run, caller)
            return Transition(State.REJECTED, {})

        codes = [str(c) for c in decision.reason_codes]
        await self._write(
            caller,
            "place_on_hold",
            invoice_id=invoice_id,
            reason_codes=codes,
            idempotency_key=f"hold:{decision_id}",
        )
        with self.db.tx() as conn:  # a reopened invoice gets a new review, a retry does not
            answered = conn.execute(
                "SELECT count(*) AS n FROM reviews WHERE invoice_id = %s AND status = 'RESOLVED'",
                (invoice_id,),
            ).fetchone()["n"]
        review = await self._write(
            caller,
            "request_review",
            invoice_id=invoice_id,
            summary=decision.explanation,
            reason_codes=codes,
            evidence=self._evidence(run, decision),
            idempotency_key=f"review:{decision_id}:{answered}",
        )
        await self._mark_processed(run, caller)
        return Transition(State.AWAITING_HUMAN, {"review_id": review["review_id"]})

    def _evidence(self, run: dict[str, Any], decision: Decision) -> dict[str, Any]:
        x = run["extraction"] and ExtractedInvoice.model_validate(run["extraction"])
        m = run["match"] and MatchResult.model_validate(run["match"])
        facts = build_facts(x or None, m or None, decision, self.policy)
        if x and x.bank_account:
            facts["bank_details_on_invoice"] = redact(x.bank_account.model_dump(exclude_none=True))
        if x and x.suspicious_instructions:
            facts["suspicious_text"] = x.suspicious_instructions
        return facts

    async def _carry_out_review(self, run: dict[str, Any], caller: ToolCaller) -> Transition:
        if self.settings.read_only:
            raise ReadOnlyStop
        review = await caller.call("act", "get_review", review_id=run["review_id"])
        action = review["response"]["action"]
        if action == "REJECT":
            return Transition(State.REJECTED, {})
        if action == "REQUEST_INFO":
            return Transition(State.ON_HOLD, {})
        try:
            await self._write(
                caller,
                "post_invoice",
                invoice_id=run["invoice_id"],
                decision_id=run["decision_id"],
                idempotency_key=f"post:{run['review_id']}",
            )
        except ToolCallError as exc:
            if exc.code in ("NOT_POSTABLE", "DUPLICATE_INVOICE"):
                note = f"RESOLVED: approved, but the ERP refused: {exc.code}: {exc.message}"
                return Transition(State.ON_HOLD, {"errors": [*run["errors"], note]})
            raise
        return Transition(State.POSTED, {})


__all__ = ["RUN_QUERY", "Orchestrator", "invoice_id_for", "to_record"]
