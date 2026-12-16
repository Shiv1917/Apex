from decimal import Decimal

import psycopg
import pytest

from apex import db
from apex.models import InvoiceLine


def test_migrate_twice_is_a_no_op(env):
    assert db.migrate(env) == []


def test_audit_log_is_append_only(env, conn):
    with db.connect(env.database_url, autocommit=True) as app:
        app.execute(
            "INSERT INTO audit_log (actor, tool, args_json, result_json) VALUES ('a','t','{}','{}')"
        )
        for statement in (
            "UPDATE audit_log SET actor='x'",
            "DELETE FROM audit_log",
            "TRUNCATE audit_log",
        ):
            with pytest.raises(psycopg.errors.InsufficientPrivilege):
                app.execute(statement)
    with pytest.raises(psycopg.errors.RaiseException):  # not even the owner
        conn.execute("DELETE FROM audit_log")


def test_money_rejects_floats():
    with pytest.raises(ValueError, match="not floats"):
        InvoiceLine(description="x", quantity="1", unit_price=1.5, line_total="1.50")
    assert InvoiceLine(
        description="x", quantity="1", unit_price="1.50", line_total="1.50"
    ).unit_price == Decimal("1.50")
