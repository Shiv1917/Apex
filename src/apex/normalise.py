"""Comparing invoice numbers, company names and descriptions."""

from __future__ import annotations

import re
from difflib import SequenceMatcher


def number_key(number: str | None) -> str:
    """`INV-0042`, `inv 42` and `INV42` all become `INV42`.

    Only zeros that follow a letter are padding; `INV-2026-0042` keeps its inner zeros.
    """
    compact = re.sub(r"[^A-Z0-9]", "", (number or "").upper())
    return re.sub(r"(?<=[A-Z])0+(?=\d)", "", compact) if compact else ""


_LEGAL = re.compile(r"\b(ltd|limited|plc|llp|gmbh|b\.?v\.?|sarl|inc|llc|co)\b\.?", re.I)


def normalise_name(name: str) -> str:
    name = _LEGAL.sub(" ", name.lower().replace("&", " and "))
    return " ".join(re.sub(r"[^a-z0-9]+", " ", name).split())


def name_score(query: str, name: str) -> float:
    a, b = normalise_name(query), normalise_name(name)
    if not a or not b:
        return 0.0
    return 1.0 if a == b else round(SequenceMatcher(None, a, b).ratio(), 4)


def similarity(a: str, b: str) -> float:
    def plain(s: str) -> str:
        return " ".join(re.sub(r"[^a-z0-9]+", " ", s.lower()).split())

    return SequenceMatcher(None, plain(a), plain(b)).ratio()
