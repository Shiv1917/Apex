"""Run commands against an embedded PostgreSQL 16, for machines without Docker.

    uv run python scripts/dev_db.py apex db init
    uv run python scripts/dev_db.py apex run --workers 4

Data lives in .devdb/. Not for production.
"""

import os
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
sys.exit(subprocess.run(sys.argv[1:], env=env).returncode)
