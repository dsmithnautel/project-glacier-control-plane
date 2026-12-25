from __future__ import annotations

import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path

from project_glacier_orchestrator import lanes

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CURATOR = "registry_curator"
MARKER = "PRIVATE_MARKER"


class LaneUsageHookTests(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        # A space and a quote in the path are both legal and both easy to break.
        self.root = Path(temporary.name).resolve() / "project 'glacier'"
        self.root.mkdir()
        for name in ("config", "project_glacier_orchestrator"):
            shutil.copytree(
                REPOSITORY_ROOT / name, self.root / name, ignore=shutil.ignore_patterns("__pycache__")
            )
        (self.root / "scripts").mkdir()
        self.hook = self.root / "scripts/lane_usage_hook.py"
        shutil.copy(REPOSITORY_ROOT / "scripts/lane_usage_hook.py", self.hook)
        self.database = self.root / lanes.STATE_DIRECTORY / lanes.DATABASE_NAME

    def run_hook(self, payload: object) -> None:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        result = subprocess.run(
            [sys.executable, "-I", os.fspath(self.hook)], input=raw, capture_output=True, cwd="/", timeout=30
        )
        self.assertEqual((0, b"", b""), (result.returncode, result.stdout, result.stderr))

    def request(self, number: int = 1, **changes: object) -> dict[str, object]:
        return {
            "hook_event_name": "PostModelRequest",
            "kind": "sampling",
            "request_id": f"request-{number}",
            "attempt_number": 1,
            "agent_id": "agent-1",
            "agent_type": CURATOR,
            "model": "gpt-6.2-sol",
            "status": "completed",
            "token_usage": {
                "input_tokens": 120,
                "cached_input_tokens": 20,
                "cache_write_input_tokens": 0,
                "output_tokens": 45,
                "reasoning_output_tokens": 10,
                "total_tokens": 165,
            },
            **changes,
        }

    def rows(self, query: str = "SELECT * FROM requests") -> list[tuple]:
        with closing(sqlite3.connect(self.database)) as connection:
            return connection.execute(query).fetchall()

    def test_binds_the_agent_and_counts_its_tokens(self) -> None:
        opened = lanes.lane_open(self.root, lane=CURATOR)
        start = {"hook_event_name": "SubagentStart", "agent_id": "agent-1", "agent_type": CURATOR}
        self.run_hook(start)
        # A second agent of the same type must not take over the assignment.
        self.run_hook({**start, "agent_id": "agent-2"})
        self.run_hook(self.request())
        # A retried attempt that never got a response has no usage.
        self.run_hook(self.request(attempt_number=2, status="failed", token_usage=None))

        closed = lanes.lane_close(self.root, assignment_id=opened["assignment_id"], disposition="ACCEPTED")

        self.assertEqual(("TRACKED", 165), (closed["tracking"], closed["tokens"]["total_tokens"]))

        # Reusing the same agent for a new assignment must not move or double-count its usage.
        reopened = lanes.lane_open(self.root, lane=CURATOR)
        self.run_hook(start)
        closed = lanes.lane_close(self.root, assignment_id=reopened["assignment_id"], disposition="ACCEPTED")
        self.assertEqual("UNTRACKED", closed["tracking"])

    def test_stores_only_allowlisted_fields(self) -> None:
        extra = {
            name: f"{MARKER} {name}"
            for name in ("error", "cwd", "transcript_path", "last_assistant_message", "prompt", "case_id",
                         "session_id", "thread_id", "turn_id", "response_id", "permission_mode")
        }
        usage = {"input_tokens": 1, "note": f"{MARKER} usage"}
        self.run_hook(self.request(**extra, token_usage=usage))
        # Allowlisted fields are checked too, so free text cannot ride in on one of them.
        dirty = dict.fromkeys(("agent_id", "agent_type", "model", "status", "kind"), f"{MARKER} text")
        self.run_hook(self.request(2, **dirty, token_usage={"input_tokens": f"{MARKER} tokens"}))
        lanes.lane_open(self.root, lane=CURATOR)
        self.run_hook({"hook_event_name": "SubagentStart", "agent_id": "agent-1", "agent_type": CURATOR, **extra})

        self.assertEqual(2, len(self.rows()))
        for path in self.database.parent.iterdir():
            self.assertNotIn(MARKER.encode(), path.read_bytes())

    def test_requests_without_an_agent_belong_to_root(self) -> None:
        payload = self.request()
        del payload["agent_id"], payload["agent_type"]
        self.run_hook(payload)
        self.assertEqual([(None, "root")], self.rows("SELECT agent_id, agent_type FROM requests"))

    def test_bad_input_is_silent(self) -> None:
        for payload in (b"", b"{", b"\xff\xfe", b"[]", b"null", b"[" * 200_000, {}, {"hook_event_name": "Stop"},
                        self.request(request_id=None), self.request(attempt_number="1")):
            self.run_hook(payload)

    def test_missing_unsafe_or_locked_store_is_silent(self) -> None:
        self.assertFalse(self.database.parent.exists())
        self.run_hook(self.request())
        self.assertEqual(1, len(self.rows()))

        with closing(sqlite3.connect(self.database, isolation_level=None)) as connection:
            connection.execute("BEGIN EXCLUSIVE")
            self.run_hook(self.request(2))
            connection.execute("ROLLBACK")
        self.assertEqual(1, len(self.rows()))

        self.database.write_bytes(b"not a database" * 100)
        self.run_hook(self.request(3))

        shutil.rmtree(self.database.parent)
        self.database.parent.write_text("a file, not a directory", encoding="utf-8")
        self.run_hook(self.request(4))

        shutil.rmtree(self.root / "project_glacier_orchestrator")
        self.run_hook(self.request(5))

    def test_parallel_hooks_lose_nothing_and_replays_add_nothing(self) -> None:
        payloads = [self.request(number) for number in range(20)]
        with ThreadPoolExecutor(20) as pool:
            list(pool.map(self.run_hook, payloads))
        self.assertEqual(20, len(self.rows()))
        with ThreadPoolExecutor(20) as pool:
            list(pool.map(self.run_hook, payloads))
        self.assertEqual(20, len(self.rows()))
        # A replay with different contents must not rewrite what was recorded first.
        before = self.rows()
        self.run_hook(self.request(0, model="other", token_usage=None))
        self.assertEqual(before, self.rows())


if __name__ == "__main__":
    unittest.main()
