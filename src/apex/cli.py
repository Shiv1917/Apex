"""`apex` command line."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path
from typing import Annotated, Any

import typer
from rich.console import Console
from rich.table import Table

from apex import db
from apex.config import ConfigError, get_settings, load_dotenv

console = Console(highlight=False)
app = typer.Typer(no_args_is_help=True, add_completion=False, pretty_exceptions_enable=False)
db_app = typer.Typer(no_args_is_help=True, help="Database commands.")
app.add_typer(db_app, name="db")


@app.callback()
def _main() -> None:
    """APex: accounts-payable invoice reconciliation."""
    load_dotenv()


@db_app.command("init")
def db_init() -> None:
    """Apply migrations and enable the runtime role."""
    applied = db.migrate(get_settings())
    typer.echo(f"Applied: {', '.join(applied)}" if applied else "Database is up to date.")


@app.command()
def generate(
    seed: int = 42,
    suppliers: int = 40,
    pos: int = 300,
    invoices: int = 250,
    force: Annotated[bool, typer.Option(help="Discard existing workflow runs.")] = False,
    if_empty: Annotated[bool, typer.Option(help="Do nothing if ERP data exists.")] = False,
) -> None:
    """Generate ERP rows, emails and labels, replacing what is there."""
    from apex.generator.generate import load_erp, write_dataset

    settings = get_settings()
    with db.connect(settings.admin_database_url) as conn:
        if if_empty and conn.execute("SELECT 1 FROM suppliers LIMIT 1").fetchone():
            typer.echo("ERP data already present, nothing to do.")
            return
        runs = conn.execute("SELECT count(*) AS n FROM workflow_runs").fetchone()["n"]
        if runs and not force:
            raise ConfigError(f"{runs} workflow runs would be discarded. Re-run with --force.")
        world = write_dataset(settings.data_dir, seed, suppliers, pos, invoices)
        load_erp(conn, world)
    typer.echo(
        f"Generated {len(world['suppliers'])} suppliers, {len(world['purchase_orders'])} POs, "
        f"{len(world['goods_receipts'])} receipts, {len(world['invoices'])} historical invoices "
        f"and {invoices} emails in {settings.inbox_dir}"
    )


def _print_runs(records: list[Any]) -> None:
    table = Table()
    for name in ("invoice", "state"):  # ids stay whole: they are typed into `apex show`
        table.add_column(name, no_wrap=True)
    for name in ("outcome", "reasons", "cost USD", "ms"):
        table.add_column(name)
    for r in sorted(records, key=lambda r: r.invoice_id):
        codes = ", ".join(r.decision.reason_codes) if r.decision else "; ".join(r.errors[-1:])
        table.add_row(
            r.invoice_id,
            str(r.state),
            r.decision.outcome if r.decision else "",
            codes,
            f"{r.cost_usd:.4f}",
            str(r.latency_ms),
        )
    console.print(table)


@app.command()
def run(
    limit: Annotated[int | None, typer.Option(min=1, help="Process at most N invoices.")] = None,
    workers: Annotated[int, typer.Option(min=1, max=32)] = 1,
    dry_run: Annotated[bool, typer.Option(help="Decide, but write nothing to the ERP.")] = False,
    watch: Annotated[bool, typer.Option(help="Keep running and poll for new mail.")] = False,
    retry_failed: Annotated[
        bool, typer.Option(help="Also give invoices that are FAILED three more attempts.")
    ] = False,
    poll_seconds: Annotated[float, typer.Option(min=1)] = 15.0,
) -> None:
    """Process the inbox."""
    if dry_run:
        os.environ["APEX_READ_ONLY"] = "true"
    from apex.runtime import open_orchestrator

    async def go() -> None:
        async with open_orchestrator(workers=workers) as orchestrator:
            if retry_failed:
                console.print(f"{orchestrator.requeue_failed()} failed invoices re-queued")
            while True:
                records = await orchestrator.run(
                    workers,
                    limit,
                    lambda r: watch and print(f"{r.invoice_id} {r.state}", flush=True),
                )
                if not watch:
                    _print_runs(records)
                    counts: dict[str, int] = {}
                    for r in records:
                        counts[str(r.state)] = counts.get(str(r.state), 0) + 1
                    note = " (dry run: nothing was written to the ERP)" if dry_run else ""
                    console.print(
                        f"{len(records)} processed: "
                        + ", ".join(f"{n} {state}" for state, n in sorted(counts.items()))
                        + note
                    )
                    return
                await asyncio.sleep(poll_seconds)

    asyncio.run(go())


@app.command()
def status() -> None:
    """Invoices per workflow state."""
    from apex.queries import status_counts

    database = db.Database(get_settings().database_url, 1)
    table = Table("state", "invoices")
    for state, n in status_counts(database).items():
        table.add_row(state, str(n))
    database.close()
    console.print(table)


@app.command()
def show(invoice_id: str) -> None:
    """Decision, reasons, explanation, timeline, tool calls and cost of one invoice."""
    from apex.queries import invoice_detail

    database = db.Database(get_settings().database_url, 1)
    detail = invoice_detail(database, invoice_id)
    database.close()
    if not detail:
        raise ConfigError(f"No invoice {invoice_id}")
    r, d = detail["run"], detail["run"]["decision"]
    out = console.print
    out(f"{invoice_id}  state {r['state']}  trace {r['trace_id']}", markup=False)
    if d:
        out(f"Decision: {d['outcome']}  {', '.join(d['reason_codes']) or 'no reason codes'}")
        out(f"Fraud risk: {d['fraud_risk']}  Injection: {d['injection_detected']}  "
            f"Model proposed: {d['proposed_by_llm']}  Policy: {d['policy_version']}")  # fmt: skip
        out(f"\n{d['explanation']}\n", markup=False)
    if detail["erp"]:
        out(f"ERP: {detail['erp']['status']} {detail['erp']['erp_document_number'] or ''}")
    for review in detail["reviews"]:
        answer = f"{review['action']} by {review['reviewer']}" if review["action"] else "waiting"
        out(f"Review {review['review_id']}: {answer}", markup=False)
    out(f"Cost: {r['cost_usd']} USD in {r['llm_calls']} model calls, {r['input_tokens']} tokens in, "
        f"{r['output_tokens']} out, {r['latency_ms']} ms")  # fmt: skip
    for error in r["errors"]:
        out(f"Error: {error}", markup=False)
    out("\nTimeline")
    for event in detail["timeline"]:
        e = event["data"]
        text = {
            "state": lambda e: f"{e['from']} -> {e['to']}",
            "llm_call": lambda e: f"{e['stage']} {e['input_tokens']}+{e['output_tokens']} tokens",
            "tool_call": lambda e: f"{e['stage']} {e['tool']} {e['args']} {e['error'] or ''}",
        }.get(event["kind"], str)(e)
        out(f"  {event['ts']:%H:%M:%S.%f}  {event['kind']:<9} {text}", markup=False, soft_wrap=True)


@app.command()
def replay(
    invoice_id: str,
    from_email: Annotated[
        bool, typer.Option(help="Also repeat the extraction instead of using the stored one.")
    ] = False,
) -> None:
    """Re-run a decided invoice with current code, policy and ERP data, and show what differs."""
    os.environ["APEX_READ_ONLY"] = "true"
    from apex.agent.replay import replay as run_replay
    from apex.runtime import open_orchestrator

    async def go() -> tuple[Any, list[Any]]:
        async with open_orchestrator() as orchestrator:
            return await run_replay(orchestrator, invoice_id, from_email=from_email)

    decision, differences = asyncio.run(go())
    codes = ", ".join(decision.reason_codes) or "no reason codes"
    console.print(f"Now: {decision.outcome}  {codes}")
    if not differences:
        console.print("Same as the original decision.")
        return
    table = Table("field", "original", "now")
    for path, before, after in differences:
        table.add_row(path, str(before), str(after))
    console.print(table)


eval_app = typer.Typer(help="Evaluate the pipeline on the labelled set.")
app.add_typer(eval_app, name="eval")


@eval_app.callback(invoke_without_command=True)
def evaluate(
    context: typer.Context,
    subset: Annotated[
        int | None, typer.Option(min=1, help="Only N invoices, all scenarios.")
    ] = None,
    model: Annotated[str | None, typer.Option(help="Overrides APEX_MODEL.")] = None,
    tag: str = "eval",
    workers: Annotated[int, typer.Option(min=1, max=32)] = 4,
) -> None:
    """Run the evaluation and write reports/eval_<time>_<tag>.json and .md."""
    if context.invoked_subcommand:
        return
    from apex.eval.metrics import check_targets
    from apex.eval.run_eval import evaluate as run_evaluation

    report, json_path, md_path = run_evaluation(subset, model, tag, workers)
    if "note" in report["run"]:
        console.print(f"[yellow]{report['run']['note']}[/yellow]\n")
    table = Table("metric", "value", "target", "")
    for path, value, goal, ok in check_targets(report):
        table.add_row(path, str(value), goal, "[green]met[/green]" if ok else "[red]missed[/red]")
    console.print(table)
    cost, latency = report["cost"], report["latency_ms"]
    console.print(
        f"n={report['run']['n']}  cost/invoice {cost['per_invoice_usd']} USD  "
        f"p50 {latency['p50']} ms  p95 {latency['p95']} ms"
    )
    console.print(f"{json_path}\n{md_path}", soft_wrap=True)


@eval_app.command("compare")
def eval_compare(
    report_a: Path, report_b: Path, all_metrics: Annotated[bool, typer.Option("--all")] = False
) -> None:
    """Side-by-side metric diff of two JSON reports. Shows changed figures only, unless --all."""
    from apex.eval.run_eval import compare

    for path in (report_a, report_b):
        if path.suffix != ".json" or not path.is_file():
            raise ConfigError(f"{path} is not a JSON report")
    table = Table("metric", report_a.stem, report_b.stem, "change")
    for name, a, b in compare(report_a, report_b):
        if all_metrics or a != b:
            change = "" if a is None or b is None else f"{b - a:+}"
            table.add_row(name, str(a), str(b), change)
    console.print(table if table.row_count else "No differences.")


@app.command()
def serve(host: str = "127.0.0.1", port: int = 8000) -> None:
    """Start the API and the review UI."""
    import uvicorn

    from apex.api.app import create_app

    uvicorn.run(create_app(), host=host, port=port, log_level="info")


def _root_cause(exc: BaseException) -> BaseException:
    while isinstance(exc, BaseExceptionGroup):
        exc = exc.exceptions[0]
    return exc


def main() -> None:
    try:
        app()
    except Exception as exc:
        import anthropic

        cause = _root_cause(exc)
        if not isinstance(cause, ConfigError | ValueError | anthropic.AnthropicError):
            raise
        typer.secho(f"error: {cause}", fg="red", err=True)
        raise SystemExit(2) from None
