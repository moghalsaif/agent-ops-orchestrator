"""PII detection and redaction.

Used in three places:
  * before anything is written to traces, the audit log or the case store;
  * by the output guardrail, to stop PII leaking into customer-facing drafts;
  * by the API when returning stored case input.

Regex-based on purpose: deterministic, dependency-free and auditable. For production you
would layer a NER model (e.g. Microsoft Presidio) on top; the interface stays the same.
"""

from __future__ import annotations

import re
from typing import Any

_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_EMIRATES_ID = re.compile(r"\b784[-\s]?\d{4}[-\s]?\d{7}[-\s]?\d\b")
_IBAN = re.compile(r"\b[A-Z]{2}\d{2}(?:\s?[A-Z0-9]{4}){3,7}(?:\s?[A-Z0-9]{1,4})?\b")
_CARD = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")
_PHONE = re.compile(
    r"(?<![\w-])(?:(?:\+|00)\d{1,3}[\s-]?\d{1,4}[\s-]?\d{3,4}[\s-]?\d{3,4}|05\d[\s-]?\d{3}[\s-]?\d{4})(?![\w-])"
)
_PASSPORT = re.compile(r"(?i)(passport(?:\s*(?:no\.?|number|#))?\s*[:#]?\s*)([A-Z0-9]{6,9})\b")

PII_TYPES = ("EMAIL", "EMIRATES_ID", "IBAN", "CARD", "PHONE", "PASSPORT")


def _luhn_ok(digits: str) -> bool:
    nums = [int(c) for c in digits if c.isdigit()]
    if not 13 <= len(nums) <= 19:
        return False
    total = 0
    for i, n in enumerate(reversed(nums)):
        if i % 2 == 1:
            n *= 2
            if n > 9:
                n -= 9
        total += n
    return total % 10 == 0


def find_pii(text: str) -> list[tuple[str, str]]:
    """Return (type, matched_text) pairs found in text."""
    if not text:
        return []
    found: list[tuple[str, str]] = []
    found += [("EMAIL", m.group(0)) for m in _EMAIL.finditer(text)]
    found += [("EMIRATES_ID", m.group(0)) for m in _EMIRATES_ID.finditer(text)]
    found += [("IBAN", m.group(0)) for m in _IBAN.finditer(text)]
    found += [("CARD", m.group(0)) for m in _CARD.finditer(text) if _luhn_ok(m.group(0))]
    found += [("PASSPORT", m.group(2)) for m in _PASSPORT.finditer(text)]
    taken = {v for _, v in found}
    found += [
        ("PHONE", m.group(0))
        for m in _PHONE.finditer(text)
        if not any(m.group(0) in t or t in m.group(0) for t in taken)
    ]
    return found


def redact(text: str, allow: set[str] | None = None) -> tuple[str, list[str]]:
    """Replace PII with [TYPE] placeholders. Values in `allow` are kept verbatim."""
    if not isinstance(text, str) or not text:
        return text, []
    allow = {a.lower() for a in (allow or set())}
    types: list[str] = []
    out = text
    for kind, value in find_pii(text):
        if value.lower() in allow:
            continue
        if kind == "PASSPORT":
            out = re.sub(re.escape(value), f"[{kind}]", out)
        else:
            out = out.replace(value, f"[{kind}]")
        types.append(kind)
    return out, types


def redact_obj(obj: Any) -> Any:
    """Recursively redact strings inside dicts / lists."""
    if isinstance(obj, str):
        return redact(obj)[0]
    if isinstance(obj, dict):
        return {k: redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list | tuple):
        return [redact_obj(v) for v in obj]
    return obj
