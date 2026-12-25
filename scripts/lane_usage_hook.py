#!/usr/bin/env python3
"""Codex hook that records token counts for lane metering.

Codex runs this for ``SubagentStart`` and ``PostModelRequest`` with one JSON object on stdin. It
always exits 0 and prints nothing: a tracking failure must never disturb a session. A gap shows up
as ``UNTRACKED`` in ``lane-close`` and ``lane-report`` instead.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
MAX_INPUT_BYTES = 8 * 1024 * 1024


def main() -> int:
    try:
        raw = sys.stdin.buffer.read(MAX_INPUT_BYTES + 1)
        if len(raw) <= MAX_INPUT_BYTES:
            # Codex starts this with ``-I``, which leaves the repository off the import path.
            sys.path.insert(0, str(REPOSITORY_ROOT))
            from project_glacier_orchestrator.lanes import record_hook_event

            record_hook_event(REPOSITORY_ROOT, json.loads(raw))
    except Exception:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
