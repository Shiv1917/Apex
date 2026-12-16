"""Invoice-number normalisation, shared by the ERP and the generator."""

from __future__ import annotations

import re


def number_key(number: str | None) -> str:
    """`INV-0042`, `inv 42` and `INV42` all become `INV42`.

    Only zeros that follow a letter are padding; `INV-2026-0042` keeps its inner zeros.
    """
    compact = re.sub(r"[^A-Z0-9]", "", (number or "").upper())
    return re.sub(r"(?<=[A-Z])0+(?=\d)", "", compact) if compact else ""
