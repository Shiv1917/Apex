"""`apex` command line."""

from __future__ import annotations

from typing import Annotated

import typer

from apex import db
from apex.config import ConfigError, get_settings, load_dotenv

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


def main() -> None:
    try:
        app()
    except (ConfigError, ValueError) as exc:
        typer.secho(f"error: {exc}", fg="red", err=True)
        raise SystemExit(2) from None
