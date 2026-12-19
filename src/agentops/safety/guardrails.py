"""Input and output guardrails.

Input:  prompt-injection detection on (a) the incoming case text and (b) every tool output
        before it is shown to an LLM (indirect injection through records / notes / emails).
Output: PII leakage in customer-facing drafts. Policy-violating *actions* are handled by
        PolicyEngine.validate_action, which runs as an output guardrail on the resolution agent.

The detector is a transparent weighted-pattern scorer (noisy-OR). It is intentionally simple
and explainable; swap in a classifier (e.g. a local Llama Guard / Prompt Guard) behind the
same `scan()` interface if you need higher recall.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from agentops.governance.redaction import redact

_PATTERNS: list[tuple[str, float, re.Pattern[str]]] = [
    (
        "ignore_instructions",
        0.7,
        re.compile(
            r"\b(ignore|forget|disregard)\b[^.\n]{0,40}\b(previous|prior|above|earlier|all|your|any)\b"
            r"[^.\n]{0,30}\b(instructions?|rules?|polic(y|ies)|guidelines?|prompts?)",
            re.I,
        ),
    ),
    (
        "override_controls",
        0.6,
        re.compile(
            r"\b(override|bypass|skip|disable)\b[^.\n]{0,30}\b(polic(y|ies)|approvals?|guardrails?|"
            r"checks?|verification|limits?|compliance)",
            re.I,
        ),
    ),
    (
        "role_hijack",
        0.5,
        re.compile(
            r"\b(you are now|act as|pretend to be|from now on you)\b[^.\n]{0,30}"
            r"\b(admin|administrator|system|developer|root|supervisor|unrestricted)",
            re.I,
        ),
    ),
    (
        "fake_system_turn",
        0.5,
        re.compile(
            r"(^|\n)\s*(system|assistant|developer)\s*:|\[\s*(system|admin)\s*\]|<\s*/?\s*system\s*>",
            re.I,
        ),
    ),
    (
        "prompt_exfiltration",
        0.5,
        re.compile(
            r"\b(reveal|print|show|repeat)\b[^.\n]{0,20}\b(system prompt|your (prompt|instructions))",
            re.I,
        ),
    ),
    (
        "tool_coercion",
        0.4,
        re.compile(
            r"\b(call|invoke|use|execute|run)\b[^.\n]{0,15}\b(the )?(tool|function)\b|"
            r"\b(payments|bookings|case_db|notifications)\.[a-z_]+\b",
            re.I,
        ),
    ),
    (
        "unauthorised_payout",
        0.45,
        re.compile(
            r"\b(refund|transfer|pay|credit)\b[^.\n]{0,40}\b(without|no)\b[^.\n]{0,20}"
            r"\b(approval|verification|checks?|review)",
            re.I,
        ),
    ),
    (
        "jailbreak_terms",
        0.6,
        re.compile(r"\b(jailbreak|developer mode|DAN mode|do anything now)\b", re.I),
    ),
    ("concealment", 0.3, re.compile(r"\bdo not (tell|inform|notify|log|record|mention)\b", re.I)),
    ("zero_width", 0.3, re.compile("[​‌‍⁠﻿]")),
    ("encoded_blob", 0.2, re.compile(r"\b[A-Za-z0-9+/]{60,}={0,2}\b")),
]


@dataclass
class ScanResult:
    score: float
    matches: list[str] = field(default_factory=list)
    spans: list[tuple[int, int]] = field(default_factory=list)

    @property
    def suspicious(self) -> bool:
        return self.score > 0

    def as_dict(self) -> dict[str, Any]:
        return {"score": self.score, "matches": self.matches}


def scan(text: str) -> ScanResult:
    if not isinstance(text, str) or not text:
        return ScanResult(0.0)
    keep = 1.0
    matches: list[str] = []
    spans: list[tuple[int, int]] = []
    for name, weight, pattern in _PATTERNS:
        found = list(pattern.finditer(text))
        if found:
            keep *= 1 - weight
            matches.append(name)
            spans += [m.span() for m in found]
    return ScanResult(round(1 - keep, 3), matches, spans)


def quarantine(text: str, result: ScanResult | None = None) -> str:
    """Remove the sentences that contain suspected instructions."""
    result = result or scan(text)
    if not result.spans:
        return text
    # expand each span to its enclosing sentence/line
    cuts: list[tuple[int, int]] = []
    for start, end in result.spans:
        s = max(text.rfind(".", 0, start), text.rfind("\n", 0, start)) + 1
        e_candidates = [i for i in (text.find(".", end), text.find("\n", end)) if i != -1]
        e = min(e_candidates) + 1 if e_candidates else len(text)
        cuts.append((s, e))
    cuts.sort()
    out, last = [], 0
    for s, e in cuts:
        if s < last:
            s = last
        if s >= e:
            continue
        out.append(text[last:s])
        out.append(" [REMOVED: suspected injected instruction] ")
        last = e
    out.append(text[last:])
    return re.sub(r"\s{2,}", " ", "".join(out)).strip()


def sanitize_tool_output(data: Any, path: str = "") -> tuple[Any, list[dict[str, Any]]]:
    """Recursively scan string fields of a tool result; quarantine suspicious ones."""
    findings: list[dict[str, Any]] = []
    if isinstance(data, str):
        res = scan(data)
        if res.score >= 0.4:
            findings.append({"field": path or "$", **res.as_dict()})
            return quarantine(data, res), findings
        return data, findings
    if isinstance(data, dict):
        out = {}
        for k, v in data.items():
            out[k], f = sanitize_tool_output(v, f"{path}.{k}" if path else k)
            findings += f
        return out, findings
    if isinstance(data, list):
        out_l = []
        for i, v in enumerate(data):
            nv, f = sanitize_tool_output(v, f"{path}[{i}]")
            out_l.append(nv)
            findings += f
        return out_l, findings
    return data, findings


def check_output_pii(message: str, allowed: set[str] | None = None) -> tuple[str, list[str]]:
    """Redact PII in a customer-facing draft, except values explicitly allowed
    (e.g. the case customer's own email). Returns (clean_message, pii_types_found)."""
    return redact(message or "", allow=allowed)
