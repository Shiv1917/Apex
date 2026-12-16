"""Run commands against an embedded PostgreSQL 16, for machines without Docker.

    uv run python scripts/dev_db.py apex db init
    uv run python scripts/dev_db.py apex run --workers 4

Data lives in .devdb/. Not for production.
"""

import os
import signal
import subprocess
import sys
from pathlib import Path

import pgserver
from psycopg.conninfo import make_conninfo

server = pgserver.get_server(Path(__file__).resolve().parent.parent / ".devdb")
owner = server.get_uri()
env = {
    **os.environ,
    "APEX_ADMIN_DATABASE_URL": make_conninfo(owner),
    "APEX_DATABASE_URL": make_conninfo(owner, user="apex_app"),
}
child = subprocess.Popen(sys.argv[1:], env=env)
# Set after the child starts, so that it does not inherit them.
signal.signal(signal.SIGTERM, lambda *_: child.terminate())
signal.signal(signal.SIGINT, signal.SIG_IGN)  # Ctrl-C reaches the child directly
sys.exit(child.wait())
