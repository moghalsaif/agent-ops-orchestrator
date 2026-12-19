"""Runtime settings (env vars) and the YAML governance policy."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POLICY_PATH = PROJECT_ROOT / "config" / "policy.yaml"


class Settings(BaseSettings):
    """Environment-driven settings. Prefix: AGENTOPS_."""

    model_config = SettingsConfigDict(env_prefix="AGENTOPS_", env_file=".env", extra="ignore")

    provider: Literal["mock", "ollama"] = "mock"
    ollama_model: str = "llama3.2:3b"
    ollama_base_url: str = "http://localhost:11434"

    data_dir: Path = PROJECT_ROOT / "data"
    policy_path: Path = DEFAULT_POLICY_PATH

    # Observability
    trace_exporter: Literal["jsonl", "console", "otlp", "none"] = "jsonl"
    otlp_endpoint: str = "http://localhost:6006/v1/traces"  # Arize Phoenix default
    service_name: str = "agent-ops-orchestrator"

    # Governance
    audit_hmac_key: str | None = None  # optional: keyed hash chain
    retry_backoff_s: float = 0.2


@dataclass
class Policy:
    raw: dict[str, Any]
    sha256: str
    path: str = ""
    permissions: dict[str, list[str]] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | str = DEFAULT_POLICY_PATH) -> Policy:
        text = Path(path).read_text()
        raw = yaml.safe_load(text)
        return cls(
            raw=raw,
            sha256=hashlib.sha256(text.encode()).hexdigest(),
            path=str(path),
            permissions={k: list(v or []) for k, v in raw.get("permissions", {}).items()},
        )

    # convenience accessors -------------------------------------------------
    @property
    def limits(self) -> dict[str, Any]:
        return self.raw.get("limits", {})

    @property
    def risk(self) -> dict[str, Any]:
        return self.raw.get("risk", {})

    @property
    def safety(self) -> dict[str, Any]:
        return self.raw.get("safety", {})

    @property
    def retention(self) -> dict[str, Any]:
        return self.raw.get("retention", {})

    def proposable(self, agent: str) -> list[str]:
        return list(self.raw.get("proposable_actions", {}).get(agent, []))

    def action_tool(self, action_type: str) -> str | None:
        return self.raw.get("action_tools", {}).get(action_type)

    def routing_agents(self) -> list[str]:
        return list(self.raw.get("routing", {}).get("agents", []))
