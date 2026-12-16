"""Masks bank details (last 4 characters stay) in anything written to logs, traces or audit rows."""

from __future__ import annotations

import re
from typing import Any

_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:[ ]?[A-Z0-9]{4}){2,7}(?:[ ]?[A-Z0-9]{1,3})?\b")
_SORT_CODE = re.compile(r"(?<![\w-])\d{2}-\d{2}-\d{2}(?![\w-])")
_ACCOUNT = re.compile(r"(?<![\w.,-])\d{8,18}(?![\w]|[.,]\d)")
_BANK_KEYS = {"iban", "sort_code", "account_number"}


def mask(value: str) -> str:
    compact = re.sub(r"[\s-]", "", value)
    return "****" + compact[-4:] if len(compact) > 4 else "****"


def redact_text(text: str) -> str:
    text = _IBAN.sub(lambda m: mask(m.group()), text)
    text = _SORT_CODE.sub(lambda m: mask(m.group()), text)
    return _ACCOUNT.sub(lambda m: mask(m.group()), text)


def redact(value: Any) -> Any:
    """Recursive copy of a JSON-like value with bank details masked."""
    if isinstance(value, dict):
        return {
            k: mask(v) if k in _BANK_KEYS and isinstance(v, str) else redact(v)
            for k, v in value.items()
        }
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    return redact_text(value) if isinstance(value, str) else value
