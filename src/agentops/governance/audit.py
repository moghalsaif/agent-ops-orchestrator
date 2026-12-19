"""Append-only, hash-chained audit log.

Each line is a JSON record:
    {"seq", "ts", "case_id", "actor", "event", "data", "prev_hash", "hash"}
where hash = SHA-256 (or HMAC-SHA-256 if a key is configured) over the canonical JSON of
the record without its own hash. Editing, deleting or reordering any line breaks the chain
from that point, which `verify()` reports. Payloads are PII-redacted before they are written.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import threading
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from agentops.governance.redaction import redact_obj

GENESIS = "0" * 64


def _canonical(record: dict[str, Any]) -> bytes:
    return json.dumps(record, sort_keys=True, separators=(",", ":"), default=str).encode()


@dataclass
class VerifyResult:
    ok: bool
    entries: int
    first_bad_seq: int | None = None
    reason: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "entries": self.entries,
            "first_bad_seq": self.first_bad_seq,
            "reason": self.reason,
        }


class AuditLog:
    def __init__(self, path: Path | str, hmac_key: str | None = None):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._key = hmac_key.encode() if hmac_key else None
        self._lock = threading.Lock()
        self._seq, self._last_hash = self._tail()

    # ------------------------------------------------------------------
    def _digest(self, body: dict[str, Any]) -> str:
        data = _canonical(body)
        if self._key:
            return hmac.new(self._key, data, hashlib.sha256).hexdigest()
        return hashlib.sha256(data).hexdigest()

    def _tail(self) -> tuple[int, str]:
        if not self.path.exists():
            return 0, GENESIS
        last = None
        with self.path.open() as fh:
            for line in fh:
                if line.strip():
                    last = line
        if last is None:
            return 0, GENESIS
        rec = json.loads(last)
        return int(rec["seq"]), rec["hash"]

    # ------------------------------------------------------------------
    def append(
        self,
        event: str,
        *,
        actor: str,
        case_id: str | None = None,
        data: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            body = {
                "seq": self._seq + 1,
                "ts": datetime.now(UTC).isoformat(),
                "case_id": case_id,
                "actor": actor,
                "event": event,
                "data": redact_obj(data or {}),
                "prev_hash": self._last_hash,
            }
            record = {**body, "hash": self._digest(body)}
            # "a" mode: the process never rewrites earlier lines.
            with self.path.open("a") as fh:
                fh.write(json.dumps(record, sort_keys=True, default=str) + "\n")
                fh.flush()
            self._seq = body["seq"]
            self._last_hash = record["hash"]
            return record

    def entries(self, case_id: str | None = None, limit: int | None = None) -> list[dict[str, Any]]:
        if not self.path.exists():
            return []
        out = []
        with self.path.open() as fh:
            for line in fh:
                if not line.strip():
                    continue
                rec = json.loads(line)
                if case_id is None or rec.get("case_id") == case_id:
                    out.append(rec)
        return out[-limit:] if limit else out

    def verify(self) -> VerifyResult:
        prev = GENESIS
        n = 0
        if not self.path.exists():
            return VerifyResult(True, 0)
        with self.path.open() as fh:
            for lineno, line in enumerate(fh, start=1):
                if not line.strip():
                    continue
                n += 1
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    return VerifyResult(False, n, lineno, "unparseable line")
                claimed = rec.pop("hash", None)
                seq = rec.get("seq")
                if seq != n:
                    return VerifyResult(False, n, seq, f"sequence gap: expected {n}, got {seq}")
                if rec.get("prev_hash") != prev:
                    return VerifyResult(False, n, seq, "prev_hash does not match previous entry")
                if self._digest(rec) != claimed:
                    return VerifyResult(False, n, seq, "hash mismatch (entry modified)")
                prev = claimed
        return VerifyResult(True, n)
