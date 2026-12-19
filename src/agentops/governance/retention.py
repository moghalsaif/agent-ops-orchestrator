"""Data retention: prune traces, case summaries and checkpoints older than policy allows.

The audit log is append-only and is NOT pruned here; deleting lines would break the hash
chain. Rotate it as an operational step (archive the file, start a new one) per
`retention.audit_days`.
"""

from __future__ import annotations

import json
import sqlite3
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from agentops.config import Policy
from agentops.governance.audit import AuditLog
from agentops.store import CaseStore


def _prune_traces(path: Path, cutoff_ts: float) -> int:
    if not path.exists():
        return 0
    kept, removed = [], 0
    for line in path.read_text().splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        ts = datetime.fromisoformat(rec["start"]).timestamp()
        if ts < cutoff_ts:
            removed += 1
        else:
            kept.append(line)
    tmp = path.with_suffix(".tmp")
    tmp.write_text("\n".join(kept) + ("\n" if kept else ""))
    tmp.replace(path)
    return removed


def _prune_checkpoints(db: Path, case_ids: list[str]) -> int:
    if not db.exists() or not case_ids:
        return 0
    conn = sqlite3.connect(str(db))
    n = 0
    try:
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for t in ("checkpoints", "writes"):
            if t in tables:
                for cid in case_ids:
                    n += conn.execute(f"DELETE FROM {t} WHERE thread_id=?", (cid,)).rowcount
        conn.commit()
    finally:
        conn.close()
    return n


def apply_retention(
    data_dir: Path, policy: Policy, now: float | None = None, audit: AuditLog | None = None
) -> dict[str, Any]:
    now = now or time.time()
    ret = policy.retention
    day = 86400
    traces_removed = _prune_traces(
        data_dir / "traces.jsonl", now - ret.get("traces_days", 30) * day
    )
    store = CaseStore(data_dir / "cases.sqlite")
    expired = store.purge_older_than(now - ret.get("cases_days", 90) * day)
    ck_cutoff_ids = [
        c["case_id"]
        for c in store.list(limit=10**6)
        if c["updated_at"] < now - ret.get("checkpoints_days", 30) * day
    ]
    ckpt_removed = _prune_checkpoints(data_dir / "checkpoints.sqlite", expired + ck_cutoff_ids)
    report = {
        "traces_removed": traces_removed,
        "cases_removed": len(expired),
        "checkpoint_rows_removed": ckpt_removed,
        "audit_log": "retained (append-only)",
    }
    (audit or AuditLog(data_dir / "audit.jsonl")).append(
        "retention_applied", actor="system", data=report
    )
    return report
