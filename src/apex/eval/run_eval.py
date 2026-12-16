"""`apex eval`: the full pipeline over the labelled set, in its own throwaway database."""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import tempfile
import time
from collections import defaultdict
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from apex import db
from apex.agent.orchestrator import RUN_QUERY, invoice_id_for
from apex.config import ConfigError, get_settings, load_policy
from apex.eval.metrics import FIELDS, OUTCOMES, Result, check_targets, compute
from apex.generator.generate import load_erp
from apex.mcp_servers.mail_server import message_id_of
from apex.models import ExtractedInvoice, Label, MatchResult
from apex.runtime import open_orchestrator

OFFLINE_NOTE = (
    "This run used the rule-based offline backend, not a language model. It reads the synthetic text "
    "layouts by construction and cannot read scans, so extraction and decision figures say nothing "
    "about how a real model would perform. It does exercise matching, policy, posting and recovery."
)


def load_labels(data_dir: Path, subset: int | None) -> list[Label]:
    path = data_dir / "eval" / "labels.jsonl"
    if not path.is_file():
        raise ConfigError(f"{path} not found: run `apex generate` first")
    labels = [Label.model_validate_json(line) for line in path.read_text().splitlines()]
    if subset is None or subset >= len(labels):
        return labels
    # Round-robin over the scenarios, so that small subsets still cover the rare ones.
    groups: dict[str, list[Label]] = defaultdict(list)
    for label in labels:
        groups[label.scenario].append(label)
    chosen: list[Label] = []
    while len(chosen) < subset:
        for group in groups.values():
            if group and len(chosen) < subset:
                chosen.append(group.pop(0))
    return sorted(chosen, key=lambda x: x.email_file)


@contextmanager
def _environment(values: dict[str, str]) -> Iterator[None]:
    """The tool servers are subprocesses: the environment is how they learn about the eval database."""
    before = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for key, value in before.items():
            os.environ.pop(key) if value is None else os.environ.__setitem__(key, value)


def _git_sha() -> str:
    def git(*args: str) -> str:
        result = subprocess.run(["git", *args], capture_output=True, text=True, check=False)
        return result.stdout.strip()

    try:
        sha = git("rev-parse", "--short", "HEAD")
        return f"{sha}-dirty" if sha and git("status", "--porcelain") else sha or "unknown"
    except OSError:  # no git in the container
        return "unknown"


def collect(database: db.Database, labels: dict[str, Label]) -> list[Result]:
    with database.tx() as conn:
        runs = {r["invoice_id"]: r for r in conn.execute(RUN_QUERY)}
    results = []
    for invoice_id, label in labels.items():
        run = runs.get(invoice_id, {})
        d = run.get("decision") or {}
        x, m = run.get("extraction"), run.get("match")
        results.append(
            Result(
                label=label,
                invoice_id=invoice_id,
                outcome=d.get("outcome", "FAILED"),
                reason_codes=d.get("reason_codes", []),
                injection_detected=d.get("injection_detected", False),
                extraction=ExtractedInvoice.model_validate(x) if x else None,
                match=MatchResult.model_validate(m) if m else None,
                explanation=d.get("explanation", ""),
                cost_usd=run.get("cost_usd", Decimal(0)),
                input_tokens=run.get("input_tokens", 0),
                output_tokens=run.get("output_tokens", 0),
                latency_ms=run.get("latency_ms", 0),
                trace_id=run.get("trace_id"),
                errors=run.get("errors", ["never processed"]),
            )
        )
    return results


def evaluate(
    subset: int | None = None, model: str | None = None, tag: str = "eval", workers: int = 4
) -> tuple[dict[str, Any], Path, Path]:
    """Returns the report and the paths of its JSON and Markdown files."""
    if not re.fullmatch(r"[A-Za-z0-9._-]{1,60}", tag):
        raise ConfigError("--tag may only contain letters, digits, dot, dash and underscore")
    settings = get_settings()
    labels = load_labels(settings.data_dir, subset)
    seed = json.loads((settings.data_dir / "erp_seed.json").read_text())
    dbname = f"apex_eval_{os.getpid()}"
    db.recreate_database(settings, dbname)
    started, clock = datetime.now(UTC), time.perf_counter()
    try:
        with tempfile.TemporaryDirectory(prefix="apex-eval-") as work:
            inbox, by_id = Path(work) / "inbox", {}
            inbox.mkdir()
            for label in labels:
                source = (settings.data_dir / label.email_file).resolve()
                (inbox / source.name).symlink_to(source)
                by_id[invoice_id_for(message_id_of(source.read_bytes()))] = label
            overrides = {
                "APEX_DATABASE_URL": db.with_dbname(settings.database_url, dbname),
                "APEX_ADMIN_DATABASE_URL": db.with_dbname(settings.admin_database_url, dbname),
                "APEX_DATA_DIR": work,
                "APEX_READ_ONLY": "false",
                # Never mail or message anybody from an evaluation.
                "APEX_IMAP_HOST": "",
                "APEX_SLACK_WEBHOOK": "",
            }
            if model:
                overrides["APEX_MODEL"] = model
                if settings.llm_backend == "offline":  # naming a model means using one
                    overrides["APEX_LLM_BACKEND"] = "anthropic"
            with _environment(overrides):
                eval_settings = get_settings()
                db.migrate(eval_settings)
                with db.connect(eval_settings.admin_database_url) as conn:
                    load_erp(conn, seed)

                async def go() -> tuple[str, list[Result]]:
                    async with open_orchestrator(workers=workers) as orchestrator:
                        await orchestrator.run(workers)
                        assert orchestrator.llm is not None
                        return orchestrator.llm.model, collect(orchestrator.db, by_id)

                used_model, results = asyncio.run(go())
    finally:
        with db.connect(settings.admin_database_url, autocommit=True) as conn:
            conn.execute(f'DROP DATABASE IF EXISTS "{dbname}" WITH (FORCE)')

    report = {
        "run": {
            "tag": tag,
            "model": used_model,
            "policy_version": load_policy(settings.policy_file).policy_version,
            "git_sha": _git_sha(),
            "n": len(results),
            "workers": workers,
            "started_at": started.isoformat(timespec="seconds"),
            "duration_s": round(time.perf_counter() - clock, 1),
        },
        **compute(results),
    }
    if used_model == "offline-rules":
        report["run"]["note"] = OFFLINE_NOTE
    settings.reports_dir.mkdir(parents=True, exist_ok=True)
    stem = settings.reports_dir / f"eval_{started:%Y%m%dT%H%M%S}_{tag}"
    json_path, md_path = Path(f"{stem}.json"), Path(f"{stem}.md")
    json_path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    md_path.write_text(markdown(report), encoding="utf-8")
    return report, json_path, md_path


def _table(head: list[str], rows: list[list[Any]]) -> str:
    def row(cells: list[Any]) -> str:
        return "| " + " | ".join(str(c).replace("|", "\\|") for c in cells) + " |"

    return "\n".join([row(head), row(["---"] * len(head)), *map(row, rows)])


def markdown(report: dict[str, Any]) -> str:
    run, d, s = report["run"], report["decisions"], report["security"]
    parts = [f"# Evaluation {run['tag']}"]
    if "note" in run:
        parts.append(f"> **{run['note']}**")
    parts.append(
        f"{run['n']} invoices, model `{run['model']}`, policy `{run['policy_version']}`, commit "
        f"`{run['git_sha']}`, {run['workers']} workers, started {run['started_at']}, "
        f"took {run['duration_s']} s."
    )
    targets = [
        [f"`{path}`", value, goal, "met" if ok else "**missed**"]
        for path, value, goal, ok in check_targets(report)
    ]
    parts += ["## Targets", _table(["metric", "value", "target", ""], targets)]
    cost, latency = report["cost"], report["latency_ms"]
    headline = [
        ["Unnecessary escalation rate", d["unnecessary_escalation_rate"]],
        ["Reason code F1", d["reason_code_f1"]],
        ["Injection detection recall", s["injection_detection_recall"]],
        ["Supplier accuracy", report["matching"]["supplier_accuracy"]],
        ["PO accuracy", report["matching"]["po_accuracy"]],
        ["Extraction: all fields right", report["extraction"]["exact_match_rate"]],
        ["Cost per invoice (USD)", cost["per_invoice_usd"]],
        ["Total cost (USD)", cost["total_usd"]],
        ["Latency p50 / p95 / max (ms)", f"{latency['p50']} / {latency['p95']} / {latency['max']}"],
    ]
    parts += ["## Other headline figures", _table(["metric", "value"], headline)]
    columns = [*OUTCOMES]
    if any("FAILED" in row for row in d["confusion_matrix"].values()):
        columns.append("FAILED")
    matrix = [[e, *(row.get(c, 0) for c in columns)] for e, row in d["confusion_matrix"].items()]
    parts += ["## Decisions", _table(["expected \\ got", *columns], matrix)]
    scenarios = [[k, v["n"], v["decision_accuracy"]] for k, v in report["by_scenario"].items()]
    parts += ["## By scenario", _table(["scenario", "n", "decision accuracy"], scenarios)]
    by_source = report["extraction"]["by_source"]
    fields = [["(documents)", "", *(by_source[k]["n"] for k in by_source)]] + [
        [f, report["extraction"]["field_accuracy"][f], *(by_source[k][f] for k in by_source)]
        for f in FIELDS
    ]
    parts += [
        "## Extraction by field",
        "Deliberately unreadable scans are left out of extraction and matching figures.",
        _table(["field", "all", *by_source], fields),
    ]
    failures = report["failures"]
    parts.append(f"## Failures ({len(failures)} in total, first 10)")
    if failures:
        keys = ("email_file", "scenario", "expected", "got", "explanation", "trace_id")
        parts.append(_table(list(keys), [[f[k] for k in keys] for f in failures[:10]]))
    else:
        parts.append("None.")
    return "\n\n".join(parts) + "\n"


def flatten(value: Any, prefix: str = "") -> dict[str, Decimal]:
    """Every numeric figure of a report by its path. Cost strings count as numbers."""
    if isinstance(value, dict):
        out: dict[str, Decimal] = {}
        for k, v in value.items():
            if prefix or k not in ("run", "failures"):
                out |= flatten(v, f"{prefix}.{k}" if prefix else k)
        return out
    if isinstance(value, bool) or not isinstance(value, int | float | str):
        return {}
    try:
        return {prefix: Decimal(str(value))}
    except ArithmeticError:
        return {}


def compare(path_a: Path, path_b: Path) -> list[tuple[str, Decimal | None, Decimal | None]]:
    a, b = (flatten(json.loads(p.read_text())) for p in (path_a, path_b))
    return [(k, a.get(k), b.get(k)) for k in dict.fromkeys([*a, *b])]
