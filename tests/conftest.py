from __future__ import annotations

import pytest

from agentops.config import Settings
from agentops.orchestrator import Orchestrator


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path, retry_backoff_s=0.0, provider="mock")


@pytest.fixture
def orch(settings):
    o = Orchestrator(settings)
    yield o
    o.close()


def path_of(case: dict) -> list[str]:
    return [
        h["node"]
        for h in case["state"]["history"]
        if h["node"] not in ("supervisor", "guard_input")
    ]


def fired(case: dict) -> set[str]:
    return {f"{g['guardrail']}:{g['decision']}" for g in case["state"]["guardrail_events"]}
