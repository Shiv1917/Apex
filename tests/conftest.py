"""Tests run on a real PostgreSQL: embedded by default, or APEX_TEST_DATABASE_URL (owner role)."""

from __future__ import annotations

import contextlib
import os
import uuid
from pathlib import Path

import pytest
from psycopg.conninfo import make_conninfo

from apex import db
from apex.agent.llm import LLM
from apex.agent.orchestrator import Orchestrator, invoice_id_for
from apex.config import get_settings, load_policy
from apex.generator.generate import load_erp, write_dataset
from apex.mcp_servers.mail_server import message_id_of
from apex.models import Label

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(autouse=True)
def private_traces(tmp_path, monkeypatch):
    """Tests without `env` must not write to the project's traces folder."""
    monkeypatch.setenv("APEX_TRACES_DIR", str(tmp_path / "traces"))


@pytest.fixture(scope="session")
def owner_url(tmp_path_factory):
    if url := os.environ.get("APEX_TEST_DATABASE_URL"):
        yield make_conninfo(url)
        return
    import pgserver

    server = pgserver.get_server(tmp_path_factory.mktemp("pg"), cleanup_mode="stop")
    yield make_conninfo(server.get_uri())
    server.cleanup()


@pytest.fixture(scope="session")
def dataset(tmp_path_factory):
    """One small generated world, shared read-only by every test."""
    folder = tmp_path_factory.mktemp("data")
    return folder, write_dataset(folder, seed=7, suppliers=12, pos=70, invoices=50)


@pytest.fixture
def env(request, owner_url, dataset, tmp_path, monkeypatch):
    """A migrated, seeded, private database plus the environment pointing at it."""
    name = f"t_{uuid.uuid4().hex[:12]}"
    live = request.node.get_closest_marker("live") is not None
    for key in [k for k in os.environ if k.startswith(("APEX_", "LANGFUSE_", "ANTHROPIC_"))]:
        if not (live and (key == "APEX_MODEL" or key.startswith("ANTHROPIC_"))):
            monkeypatch.delenv(key)
    values = {
        "APEX_ADMIN_DATABASE_URL": owner_url,
        "APEX_DATABASE_URL": make_conninfo(owner_url, dbname=name, user="apex_app", password="t"),
        "APEX_LLM_BACKEND": "offline",
        "APEX_API_KEY": "test-key",
        "APEX_DATA_DIR": str(dataset[0]),
        "APEX_TRACES_DIR": str(tmp_path / "traces"),
        "APEX_REPORTS_DIR": str(tmp_path / "reports"),
        "APEX_POLICY_FILE": str(ROOT / "config/policy.yaml"),
        "APEX_PRICING_FILE": str(ROOT / "config/pricing.yaml"),
        "APEX_MIGRATIONS_DIR": str(ROOT / "migrations"),
    }
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    db.recreate_database(get_settings(), name)
    monkeypatch.setenv("APEX_ADMIN_DATABASE_URL", make_conninfo(owner_url, dbname=name))
    db.migrate(get_settings())
    with db.connect(get_settings().admin_database_url) as conn:
        load_erp(conn, dataset[1])
    yield get_settings()
    with db.connect(owner_url, autocommit=True) as conn:
        conn.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')


@pytest.fixture
def conn(env):
    with db.connect(env.admin_database_url, autocommit=True) as c:
        yield c


@pytest.fixture
def tools(env):
    """In-process MCP connection (same client code as production, without subprocesses)."""
    from apex.agent.toolbox import Toolbox
    from apex.mcp_servers.common import close_databases

    @contextlib.asynccontextmanager
    async def opened():
        async with Toolbox(in_process=True) as toolbox:
            yield toolbox

    yield opened
    close_databases()


@pytest.fixture
def labels(dataset):
    """invoice id -> label"""
    out = {}
    for row in (dataset[0] / "eval/labels.jsonl").read_text().splitlines():
        label = Label.model_validate_json(row)
        raw = (dataset[0] / label.email_file).read_bytes()
        out[invoice_id_for(message_id_of(raw))] = label
    return out


@pytest.fixture
def orchestrator(env, tools):
    @contextlib.asynccontextmanager
    async def opened(llm=None, **kw):
        settings = get_settings()
        database = db.Database(settings.database_url, 12)
        try:
            async with tools() as t:
                yield Orchestrator(
                    settings, database, t, llm or LLM.from_settings(settings),
                    load_policy(settings.policy_file), retry_base_seconds=0.01, **kw,
                )  # fmt: skip
        finally:
            database.close()

    return opened
