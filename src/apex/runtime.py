"""Wires settings, database, tool servers, model and policy together."""

from __future__ import annotations

from contextlib import asynccontextmanager

from apex.agent.llm import LLM
from apex.agent.orchestrator import Orchestrator
from apex.agent.toolbox import Toolbox
from apex.config import get_settings, load_policy
from apex.db import Database


@asynccontextmanager
async def open_orchestrator(
    *, workers: int = 1, with_llm: bool = True, in_process_tools: bool = False
):
    settings = get_settings()
    policy = load_policy(settings.policy_file)
    llm = LLM.from_settings(settings) if with_llm else None
    # Each worker keeps one connection for its queue lock and needs others meanwhile.
    db = Database(settings.database_url, max_size=2 * workers + 4)
    try:
        async with Toolbox(in_process=in_process_tools) as tools:
            yield Orchestrator(settings, db, tools, llm, policy)
    finally:
        db.close()
