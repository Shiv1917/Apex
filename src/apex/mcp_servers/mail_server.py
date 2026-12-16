"""Inbox access: the data/inbox folder, optionally fed from an IMAP mailbox."""

import email
import hashlib
import html
import imaplib
import os
import re
from datetime import UTC, datetime
from email.message import EmailMessage
from email.policy import default
from pathlib import Path
from typing import Any

import psycopg
from mcp.server.mcpserver import MCPServer

from apex.config import get_settings
from apex.mcp_servers.common import ToolError, audited_write, database, tool_errors
from apex.models import Attachment, InboundMessage

mcp = MCPServer("apex-mail", log_level="ERROR")

_index: dict[Path, tuple[float, dict[str, Any]]] = {}  # path -> (mtime, header summary)


def message_id_of(raw: bytes) -> str:
    return "msg_" + hashlib.sha256(raw).hexdigest()[:24]


def _parse(raw: bytes) -> EmailMessage:
    return email.message_from_bytes(raw, policy=default)  # type: ignore[return-value]


def _received_at(msg: EmailMessage, path: Path) -> datetime:
    try:
        when = msg["Date"].datetime
    except Exception:  # missing or malformed header
        when = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _scan() -> dict[str, dict[str, Any]]:
    found = {}
    for path in sorted(get_settings().inbox_dir.glob("*.eml")):
        mtime = path.stat().st_mtime
        if path not in _index or _index[path][0] != mtime:
            raw = path.read_bytes()
            msg = _parse(raw)
            _index[path] = (
                mtime,
                {
                    "message_id": message_id_of(raw),
                    "from_address": str(msg["From"] or ""),
                    "subject": str(msg["Subject"] or ""),
                    "received_at": _received_at(msg, path),
                    "path": path,
                },
            )
        entry = _index[path][1]
        found[entry["message_id"]] = entry
    return found


def sync_imap() -> None:
    """Copies new mailbox messages into the inbox folder. Reads with PEEK: the mailbox is unchanged."""
    host = os.environ.get("APEX_IMAP_HOST")
    if not host:
        return
    use_ssl = os.environ.get("APEX_IMAP_SSL", "true").lower() != "false"
    box = (imaplib.IMAP4_SSL if use_ssl else imaplib.IMAP4)(
        host, int(os.environ.get("APEX_IMAP_PORT") or 993)
    )
    inbox = get_settings().inbox_dir
    inbox.mkdir(parents=True, exist_ok=True)
    try:
        box.login(os.environ["APEX_IMAP_USER"], os.environ["APEX_IMAP_PASSWORD"])
        box.select(os.environ.get("APEX_IMAP_MAILBOX") or "INBOX", readonly=True)
        _, data = box.uid("SEARCH", None, "ALL")
        for uid in data[0].decode().split():
            target = inbox / f"imap_{uid}.eml"
            if not target.exists():
                _, parts = box.uid("FETCH", uid, "(BODY.PEEK[])")
                temporary = target.with_suffix(".part")
                temporary.write_bytes(parts[0][1])
                temporary.rename(target)
    finally:
        box.logout()


def _body_text(msg: EmailMessage) -> str:
    part = msg.get_body(preferencelist=("plain", "html"))
    if part is None:
        return ""
    text = part.get_content()
    if part.get_content_type() == "text/html":
        text = re.sub(r"(?is)<(script|style).*?</\1>", "", text)
        text = html.unescape(
            re.sub(r"<[^>]+>", " ", re.sub(r"(?i)<br\s*/?>|</p>|</tr>", "\n", text))
        )
    return text.replace("\r\n", "\n").strip()


def _save_attachment(part: EmailMessage) -> Attachment:
    content = part.get_content()
    data = content if isinstance(content, bytes) else str(content).encode()
    digest = hashlib.sha256(data).hexdigest()
    # The sender controls the file name: keep only harmless characters.
    name = re.sub(r"[^A-Za-z0-9._-]", "_", Path(part.get_filename() or "attachment").name).lstrip(
        "."
    )
    target = get_settings().data_dir / "attachments" / digest / (name[-100:] or "attachment")
    if not target.exists():
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    return Attachment(
        filename=target.name,
        content_type=part.get_content_type(),
        sha256=digest,
        path=str(target.resolve()),
    )


@mcp.tool()
@tool_errors
def list_unprocessed(limit: int = 20) -> list[dict[str, Any]] | dict[str, Any]:
    """Messages not yet marked as processed, oldest first."""
    sync_imap()
    with database().tx() as conn:
        done = {r["message_id"] for r in conn.execute("SELECT message_id FROM processed_messages")}
    todo = [e for mid, e in _scan().items() if mid not in done]
    todo.sort(key=lambda e: (e["received_at"], e["message_id"]))
    keys = ("message_id", "from_address", "subject", "received_at")
    return [{k: e[k] for k in keys} for e in todo[: max(1, limit)]]


@mcp.tool()
@tool_errors
def get_message(message_id: str) -> dict[str, Any]:
    """One message with its body text and saved attachments."""
    entry = _scan().get(message_id)
    if not entry:
        raise ToolError("NOT_FOUND", f"No message {message_id}")
    msg = _parse(entry["path"].read_bytes())
    return InboundMessage(
        message_id=message_id,
        received_at=entry["received_at"],
        from_address=entry["from_address"],
        subject=entry["subject"],
        body_text=_body_text(msg),
        attachments=[_save_attachment(p) for p in msg.iter_attachments()],
    ).model_dump(mode="json")


@mcp.tool()
@tool_errors
def mark_processed(message_id: str, invoice_id: str, idempotency_key: str) -> dict[str, Any]:
    """Remove a message from the unprocessed list."""

    def action(conn: psycopg.Connection) -> dict[str, Any]:
        conn.execute(
            "INSERT INTO processed_messages (message_id, invoice_id) VALUES (%s, %s) "
            "ON CONFLICT DO NOTHING",
            (message_id, invoice_id),
        )
        return {"ok": True}

    args = {"message_id": message_id, "invoice_id": invoice_id}
    return audited_write("mark_processed", args, idempotency_key, action)


if __name__ == "__main__":
    mcp.run()
