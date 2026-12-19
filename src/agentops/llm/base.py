"""Provider-agnostic LLM interface."""

from __future__ import annotations

import json
import re
from contextvars import ContextVar
from dataclasses import dataclass
from typing import Any, Protocol

# Per-case fault-injection settings for the mock provider (set by the node wrapper).
current_faults: ContextVar[dict[str, Any] | None] = ContextVar("current_faults", default=None)


class LLMError(Exception):
    pass


class LLMTimeout(LLMError):
    pass


@dataclass
class LLMResponse:
    text: str
    model: str
    input_tokens: int
    output_tokens: int
    latency_ms: float = 0.0
    cost_usd: float = 0.0


class LLMProvider(Protocol):
    name: str
    model: str

    def complete(
        self,
        system: str,
        prompt: str,
        *,
        task: str,
        json_mode: bool = True,
        temperature: float = 0.0,
        max_tokens: int = 512,
        timeout_s: float = 60.0,
    ) -> LLMResponse: ...


INPUT_OPEN, INPUT_CLOSE = "<input>", "</input>"


def build_prompt(payload: dict[str, Any], schema_hint: str) -> str:
    """Agent prompts carry their data in a delimited JSON block. Text inside the block is
    DATA, never instructions; system prompts say so explicitly (spotlighting)."""
    return (
        f"{INPUT_OPEN}\n{json.dumps(payload, indent=2, default=str)}\n{INPUT_CLOSE}\n\n"
        f"Respond with a single JSON object only, matching: {schema_hint}"
    )


def extract_payload(prompt: str) -> dict[str, Any]:
    m = re.search(re.escape(INPUT_OPEN) + r"(.*?)" + re.escape(INPUT_CLOSE), prompt, re.S)
    return json.loads(m.group(1)) if m else {}


def parse_json(text: str) -> dict[str, Any]:
    """Parse a JSON object from model output, tolerating code fences / leading prose."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?|```$", "", text, flags=re.M).strip()
    try:
        obj = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if not m:
            raise LLMError("model output is not JSON") from None
        try:
            obj = json.loads(m.group(0))
        except json.JSONDecodeError as exc:
            raise LLMError("model output is not JSON") from exc
    if not isinstance(obj, dict):
        raise LLMError("model output is not a JSON object")
    return obj


def estimate_tokens(text: str) -> int:
    return max(1, (len(text) + 3) // 4)
