"""What every tool server shares: error envelope, read-only switch, idempotent audited writes."""

import functools
import hashlib
import json
import logging
import os
from collections.abc import Callable
from datetime import date, datetime
from decimal import Decimal
from typing import Any

import psycopg

from apex.config import get_settings
from apex.db import Database, Jsonb
from apex.redact import redact

log = logging.getLogger("apex.mcp")
_databases: dict[str, Database] = {}


class ToolError(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code, self.message = code, message

    def as_json(self) -> dict[str, Any]:
        return {"error": {"code": self.code, "message": self.message}}


def database() -> Database:
    url = get_settings().database_url
    if url not in _databases:
        _databases[url] = Database(url)
    return _databases[url]


def close_databases() -> None:
    while _databases:
        _databases.popitem()[1].close()


def _decimal_text(value: Decimal) -> str:
    """Amounts keep their cents; padding zeros of wider columns go: 165.2100 -> 165.21, 20.000 -> 20."""
    if value.as_tuple().exponent >= -2:
        return str(value)
    if value == value.to_integral():
        return format(value.to_integral(), "f")
    short = value.normalize()
    return format(
        short if short.as_tuple().exponent <= -2 else value.quantize(Decimal("0.01")), "f"
    )


def to_json(value: Any) -> Any:
    """Decimals become strings, never floats."""
    if isinstance(value, dict):
        return {k: to_json(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [to_json(v) for v in value]
    if isinstance(value, Decimal):
        return _decimal_text(value)
    if isinstance(value, date | datetime):
        return value.isoformat()
    return value


def tool_errors(fn: Callable[..., Any]) -> Callable[..., Any]:
    """Turns every failure into {"error": {...}}; details go to the server log only."""

    @functools.wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return to_json(fn(*args, **kwargs))
        except ToolError as exc:
            return exc.as_json()
        except psycopg.Error as exc:
            log.error("%s: database error %s", fn.__name__, type(exc).__name__)
            return ToolError("DATABASE_ERROR", "The database rejected the request").as_json()
        except Exception as exc:
            log.error("%s: unexpected %s", fn.__name__, type(exc).__name__)
            return ToolError("INTERNAL_ERROR", "Unexpected server error").as_json()

    return wrapper


def audited_write(
    tool: str,
    args: dict[str, Any],
    idempotency_key: str,
    action: Callable[[psycopg.Connection], dict[str, Any]],
) -> dict[str, Any]:
    """Runs `action` at most once per key. The effect, the key and the audit row commit together."""
    actor = os.environ.get("APEX_ACTOR", "apex-agent")
    audit_args = Jsonb(redact(to_json({**args, "idempotency_key": idempotency_key})))
    insert_audit = (
        "INSERT INTO audit_log (actor, tool, args_json, result_json) VALUES (%s,%s,%s,%s)"
    )
    args_hash = hashlib.sha256(json.dumps(to_json(args), sort_keys=True).encode()).hexdigest()
    db = database()
    try:
        if get_settings().read_only:
            raise ToolError("READ_ONLY", "APEX_READ_ONLY is on: write tools are disabled")
        if not idempotency_key.strip():
            raise ToolError("INVALID_INPUT", "idempotency_key must not be empty")
        with db.tx() as conn:
            conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (idempotency_key,)
            )
            seen = conn.execute(
                "SELECT tool, args_hash, result_json FROM idempotency_keys WHERE key = %s",
                (idempotency_key,),
            ).fetchone()
            if seen:
                if (seen["tool"], seen["args_hash"]) != (tool, args_hash):
                    raise ToolError("IDEMPOTENCY_CONFLICT", "Key already used with other arguments")
                return seen["result_json"]
            result = to_json(action(conn))
            conn.execute(
                "INSERT INTO idempotency_keys (key, tool, args_hash, result_json) "
                "VALUES (%s, %s, %s, %s)",
                (idempotency_key, tool, args_hash, Jsonb(result)),
            )
            conn.execute(insert_audit, (actor, tool, audit_args, Jsonb(redact(result))))
            return result
    except ToolError as exc:  # refusals are part of the audit trail too
        with db.tx() as conn:
            conn.execute(insert_audit, (actor, tool, audit_args, Jsonb(exc.as_json())))
        raise
