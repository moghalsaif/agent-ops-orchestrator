"""Case summary store (SQLite). Holds a redacted per-case summary for listing, metrics and
retention. Full step-by-step state lives in the LangGraph checkpointer."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from agentops.governance.redaction import redact_obj

_SCHEMA = """
CREATE TABLE IF NOT EXISTS cases (
    case_id TEXT PRIMARY KEY,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    status TEXT,
    category TEXT,
    priority TEXT,
    steps INTEGER DEFAULT 0,
    approval_requested INTEGER DEFAULT 0,
    approval_decision TEXT,
    input_redacted TEXT,
    summary TEXT
);
"""


class CaseStore:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._conn.executescript(_SCHEMA)

    def create(self, case_id: str, case_input: dict[str, Any]) -> None:
        now = time.time()
        with self._lock:
            self._conn.execute(
                "INSERT INTO cases (case_id, created_at, updated_at, status, input_redacted) "
                "VALUES (?, ?, ?, ?, ?)",
                (case_id, now, now, "queued", json.dumps(redact_obj(case_input))),
            )
            self._conn.commit()

    def update_from_state(self, case_id: str, st: dict[str, Any]) -> None:
        summary = {
            "guardrail_events": st.get("guardrail_events", []),
            "escalation_reason": st.get("escalation_reason"),
            "halt_reason": st.get("halt_reason"),
            "proposed_action": st.get("proposed_action"),
            "risk_score": st.get("risk_score"),
            "llm_calls": st.get("llm_calls", 0),
            "tokens": st.get("tokens", 0),
            "cost_usd": st.get("cost_usd", 0.0),
            "path": [h["node"] for h in st.get("history", [])],
        }
        with self._lock:
            self._conn.execute(
                "UPDATE cases SET updated_at=?, status=?, category=?, priority=?, steps=?, "
                "approval_requested=?, approval_decision=?, summary=? WHERE case_id=?",
                (
                    time.time(),
                    st.get("status"),
                    st.get("category"),
                    st.get("priority"),
                    st.get("steps", 0),
                    int(bool(st.get("approval_requested"))),
                    (st.get("approval") or {}).get("decision")
                    if (st.get("approval") or {}).get("approver") != "policy:auto"
                    else None,
                    json.dumps(redact_obj(summary), default=str),
                    case_id,
                ),
            )
            self._conn.commit()

    def set_status(self, case_id: str, status: str) -> None:
        with self._lock:
            self._conn.execute(
                "UPDATE cases SET status=?, updated_at=? WHERE case_id=?",
                (status, time.time(), case_id),
            )
            self._conn.commit()

    def _row(self, r: sqlite3.Row) -> dict[str, Any]:
        d = dict(r)
        d["input"] = json.loads(d.pop("input_redacted") or "{}")
        d.update(json.loads(d.pop("summary") or "{}"))
        d["approval_requested"] = bool(d["approval_requested"])
        return d

    def get(self, case_id: str) -> dict[str, Any] | None:
        with self._lock:
            r = self._conn.execute("SELECT * FROM cases WHERE case_id=?", (case_id,)).fetchone()
        return self._row(r) if r else None

    def list(self, limit: int = 200) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM cases ORDER BY created_at DESC LIMIT ?", (limit,)
            ).fetchall()
        return [self._row(r) for r in rows]

    def purge_older_than(self, cutoff_ts: float) -> list[str]:
        with self._lock:
            ids = [
                r[0]
                for r in self._conn.execute(
                    "SELECT case_id FROM cases WHERE updated_at < ?", (cutoff_ts,)
                ).fetchall()
            ]
            self._conn.execute("DELETE FROM cases WHERE updated_at < ?", (cutoff_ts,))
            self._conn.commit()
        return ids
