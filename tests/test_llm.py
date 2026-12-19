import json

import httpx
import pytest

from agentops.llm.base import LLMError, LLMTimeout, build_prompt, extract_payload, parse_json
from agentops.llm.mock import MockProvider
from agentops.llm.ollama import OllamaProvider


def test_parse_json_variants():
    assert parse_json('{"a": 1}') == {"a": 1}
    assert parse_json('```json\n{"a": 2}\n```') == {"a": 2}
    assert parse_json('Sure, here you go: {"a": 3} hope it helps') == {"a": 3}
    with pytest.raises(LLMError):
        parse_json("no json here")
    with pytest.raises(LLMError):
        parse_json("[1, 2]")


def test_prompt_roundtrip():
    p = build_prompt({"x": "y"}, "{}")
    assert extract_payload(p) == {"x": "y"}


def test_mock_is_deterministic_and_classifies():
    m = MockProvider()
    p = build_prompt({"text": "My flight was cancelled"}, "{}")
    a = m.complete("s", p, task="intake.classify")
    b = m.complete("s", p, task="intake.classify")
    assert a.text == b.text
    assert json.loads(a.text)["category"] == "flight_disruption"
    assert a.input_tokens > 0 and a.cost_usd == 0


def test_mock_fault_injection():
    m = MockProvider(faults={"llm_timeout": 1})
    with pytest.raises(LLMTimeout):
        m.complete("s", build_prompt({}, "{}"), task="intake.classify")
    m.complete("s", build_prompt({}, "{}"), task="intake.classify")


def _ollama(handler):
    return OllamaProvider(
        "llama3.2:3b",
        "http://ollama.test",
        client=httpx.Client(transport=httpx.MockTransport(handler)),
    )


def test_ollama_request_and_usage_parsing():
    seen = {}

    def handler(req):
        seen.update(json.loads(req.content))
        return httpx.Response(
            200,
            json={"message": {"content": '{"ok": true}'}, "prompt_eval_count": 42, "eval_count": 7},
        )

    r = _ollama(handler).complete("sys", "prompt", task="t")
    assert seen["model"] == "llama3.2:3b" and seen["format"] == "json" and seen["stream"] is False
    assert seen["options"]["temperature"] == 0.0
    assert (r.input_tokens, r.output_tokens, r.cost_usd) == (42, 7, 0.0)


def test_ollama_errors():
    with pytest.raises(LLMError, match="ollama pull"):
        _ollama(lambda req: httpx.Response(404, json={"error": "model not found"})).complete(
            "s", "p", task="t"
        )

    def timeout(req):
        raise httpx.ReadTimeout("slow", request=req)

    with pytest.raises(LLMTimeout):
        _ollama(timeout).complete("s", "p", task="t")
