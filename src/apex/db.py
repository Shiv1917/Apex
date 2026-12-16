"""Connections and migrations. Plain SQL, no ORM."""

from __future__ import annotations

from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
from psycopg import sql
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg_pool import ConnectionPool

from apex.config import ConfigError, Settings

APP_ROLE = "apex_app"


def connect(url: str, *, autocommit: bool = False) -> psycopg.Connection[dict[str, Any]]:
    if not url:
        raise ConfigError(
            "APEX_DATABASE_URL / APEX_ADMIN_DATABASE_URL is not set (see .env.example)"
        )
    return psycopg.connect(url, row_factory=dict_row, autocommit=autocommit)


class Database:
    """Small pool; each `tx()` is one committed transaction."""

    def __init__(self, url: str, max_size: int = 8):
        if not url:
            raise ConfigError("APEX_DATABASE_URL is not set (see .env.example)")
        self.url = url
        self.pool = ConnectionPool(
            url, min_size=1, max_size=max_size, kwargs={"row_factory": dict_row}, open=True
        )

    @contextmanager
    def tx(self):
        with self.pool.connection() as conn:
            yield conn

    def close(self) -> None:
        self.pool.close()


def with_dbname(url: str, dbname: str) -> str:
    return make_conninfo(url, dbname=dbname)


def migrate(settings: Settings) -> list[str]:
    """Apply pending migrations as the owner, then let the runtime role log in."""
    applied = []
    with connect(settings.admin_database_url) as conn:
        conn.execute("SELECT pg_advisory_xact_lock(7239001)")
        conn.execute(
            "CREATE TABLE IF NOT EXISTS schema_migrations "
            "(name text PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now())"
        )
        done = {r["name"] for r in conn.execute("SELECT name FROM schema_migrations")}
        files = sorted(Path(settings.migrations_dir).glob("*.sql"))
        if not files:
            raise ConfigError(f"No migrations found in {settings.migrations_dir}")
        for file in files:
            if file.name not in done:
                conn.execute(file.read_text())
                conn.execute("INSERT INTO schema_migrations (name) VALUES (%s)", (file.name,))
                applied.append(file.name)
        app = conninfo_to_dict(settings.database_url)
        if app.get("user") == APP_ROLE:
            conn.execute(
                sql.SQL("ALTER ROLE {} LOGIN PASSWORD {}").format(
                    sql.Identifier(APP_ROLE), sql.Literal(app.get("password") or None)
                )
            )
    return applied


def recreate_database(settings: Settings, dbname: str) -> None:
    """Used by `apex eval`, which always runs in its own throwaway database."""
    with connect(settings.admin_database_url, autocommit=True) as conn:
        name = sql.Identifier(dbname)
        conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(name))
        conn.execute(sql.SQL("CREATE DATABASE {}").format(name))


__all__ = ["Database", "Jsonb", "connect", "migrate", "recreate_database", "with_dbname"]
