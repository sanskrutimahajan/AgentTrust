"""Append-only log of harness actions (fault injection, resets).

Kept separate from deployment history: the history is operational data a future agent
may read, whereas this log records experiment ground truth about what the harness did.
"""

import json
from datetime import UTC, datetime

from incidents import config

HARNESS_LOG = config.STATE_DIR / "harness_events.jsonl"


def record(event: str, **fields) -> dict:
    entry = {"ts": datetime.now(UTC).isoformat(), "event": event, **fields}
    HARNESS_LOG.parent.mkdir(parents=True, exist_ok=True)
    with HARNESS_LOG.open("a") as f:
        f.write(json.dumps(entry, default=str) + "\n")
    return entry
