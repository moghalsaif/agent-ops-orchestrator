"""Ollama provider (local models, zero API cost).

The model must already be present locally: run `ollama pull llama3.2:3b` yourself.
This class never pulls or downloads models.
"""

from __future__ import annotations

import time

import httpx

from agentops.llm.base import LLMError, LLMResponse, LLMTimeout, estimate_tokens


class OllamaProvider:
    name = "ollama"

    def __init__(
        self,
        model: str = "llama3.2:3b",
        base_url: str = "http://localhost:11434",
        client: httpx.Client | None = None,
    ):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self._client = client or httpx.Client()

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
    ) -> LLMResponse:
        body = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": system},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if json_mode:
            body["format"] = "json"
        t0 = time.perf_counter()
        try:
            r = self._client.post(f"{self.base_url}/api/chat", json=body, timeout=timeout_s)
        except httpx.TimeoutException as exc:
            raise LLMTimeout(f"ollama timed out after {timeout_s}s") from exc
        except httpx.HTTPError as exc:
            raise LLMError(f"ollama unreachable at {self.base_url}: {exc}") from exc
        if r.status_code == 404:
            raise LLMError(f"model '{self.model}' not found locally; run: ollama pull {self.model}")
        if r.status_code >= 400:
            raise LLMError(f"ollama error {r.status_code}: {r.text[:200]}")
        data = r.json()
        text = data.get("message", {}).get("content", "")
        return LLMResponse(
            text=text,
            model=self.model,
            input_tokens=int(data.get("prompt_eval_count") or estimate_tokens(system + prompt)),
            output_tokens=int(data.get("eval_count") or estimate_tokens(text)),
            latency_ms=round((time.perf_counter() - t0) * 1000, 2),
            cost_usd=0.0,  # local inference
        )
