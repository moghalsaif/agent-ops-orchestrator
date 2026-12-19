"""Global kill switch.

Backed by a file so it survives restarts and can be flipped by an operator from outside the
process (`agentops kill-switch on`, the API, or simply `touch data/KILL_SWITCH`). Checked
before every graph node and before every tool call; when engaged, running cases halt and
no sandboxed side effect is executed.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path


class KillSwitchEngaged(RuntimeError):
    pass


class KillSwitch:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    def engaged(self) -> bool:
        return self.path.exists()

    def status(self) -> dict:
        if not self.path.exists():
            return {"engaged": False}
        try:
            info = json.loads(self.path.read_text() or "{}")
        except json.JSONDecodeError:
            info = {}
        return {"engaged": True, **info}

    def engage(self, reason: str, actor: str) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(
            json.dumps({"reason": reason, "actor": actor, "ts": datetime.now(UTC).isoformat()})
        )

    def release(self) -> None:
        self.path.unlink(missing_ok=True)

    def check(self) -> None:
        if self.engaged():
            raise KillSwitchEngaged(self.status().get("reason", "kill switch engaged"))
