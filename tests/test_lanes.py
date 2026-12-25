from __future__ import annotations

import io
import json
import os
import random
import shutil
import sqlite3
import stat
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from project_glacier_orchestrator import cli, lanes
from project_glacier_orchestrator.errors import OrchestratorError
from project_glacier_orchestrator.lanes import LaneState, Output, RoutingConfig, TierSpec, decide

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CURATOR = "registry_curator"
CAPACITY = "capacity_bottleneck_optimizer"
MODELS = {"small": "model-s", "medium": "model-m", "large": "model-l"}
CONFIG = RoutingConfig(
    baseline_outputs=10,
    window_outputs=10,
    window_rejects=3,
    tiers=tuple(TierSpec(name, (name,), "high") for name in lanes.TIER_NAMES),
    lanes={CURATOR: ("WRONG_DROP",)},
)


def outputs(pattern: str, tier: str = "small", model: str | None = None) -> tuple[Output, ...]:
    """A=accepted, R=rejected, C=critical, X=abandoned, F=spawn failed."""

    names = {"A": "ACCEPTED", "R": "REJECTED", "C": "REJECTED", "X": "ABANDONED", "F": "SPAWN_FAILED"}
    model = model or MODELS.get(tier)
    return tuple(Output(tier, model, names[letter], letter == "C") for letter in pattern)


def decision(pattern: str, tier: str = "small", models: dict[str, str | None] | None = None):
    return decide(LaneState(tier, outputs(pattern, tier)), CONFIG, MODELS if models is None else models)


class MoveUpRuleTests(unittest.TestCase):
    def test_reject_window(self) -> None:
        for pattern, moves in (
            ("RRAAAAAAAA", False),
            ("RRRAAAAAAA", True),
            ("RRR", True),
            ("RR", False),
            ("AAAAAAARRR", True),
            # The first reject has left the 10-output window.
            ("RAAAAAAAARR", False),
            ("ARAAAAAAARR", True),
        ):
            with self.subTest(pattern=pattern):
                result = decision(pattern)
                self.assertEqual("medium" if moves else None, result.to_state)
                self.assertEqual("REJECT_WINDOW" if moves else None, result.reason)

    def test_one_critical_moves_at_once(self) -> None:
        self.assertEqual(lanes.Decision("medium", "CRITICAL"), decision("C"))
        self.assertEqual(lanes.Decision("large", "CRITICAL"), decision("AAAC", "medium"))

    def test_uncounted_outputs_neither_count_nor_age_the_window(self) -> None:
        self.assertIsNone(decision("RXXRXX").to_state)
        self.assertEqual("medium", decision("R" + "X" * 12 + "RR").to_state)

    def test_second_spawn_failure_in_a_row_moves_up(self) -> None:
        self.assertIsNone(decision("F").to_state)
        self.assertIsNone(decision("FAF").to_state)
        self.assertEqual(lanes.Decision("medium", "UNAVAILABLE"), decision("AFF"))

    def test_top_tier_alerts_and_stays(self) -> None:
        for pattern, reason in (("RRR", "REJECT_WINDOW"), ("C", "CRITICAL"), ("FF", "UNAVAILABLE")):
            with self.subTest(pattern=pattern):
                self.assertEqual(
                    lanes.Decision(reason=reason, alert="TOP_TIER_FAILING"), decision(pattern, "large")
                )

    def test_model_change_restarts_the_window(self) -> None:
        state = LaneState("small", outputs("RR", model="old") + outputs("R", model="new"))
        self.assertIsNone(decide(state, CONFIG, MODELS).to_state)

    def test_outputs_from_the_fallback_agent_do_not_count_against_the_tier(self) -> None:
        state = LaneState("small", outputs("RR") + outputs("RRRC", "main"))
        self.assertIsNone(decide(state, CONFIG, MODELS).to_state)

    def test_move_skips_a_tier_that_resolves_to_the_model_that_failed(self) -> None:
        same = {"small": "model-s", "medium": "model-s", "large": "model-l"}
        self.assertEqual("large", decision("RRR", models=same).to_state)
        everything_same = dict.fromkeys(lanes.TIER_NAMES, "model-s")
        self.assertEqual("TOP_TIER_FAILING", decision("RRR", models=everything_same).alert)

    def test_tier_never_drops_over_random_closes(self) -> None:
        order = (lanes.BASELINE, lanes.HELD, *lanes.TIER_NAMES)
        for seed in range(300):
            generator = random.Random(seed)
            state = LaneState(generator.choice(lanes.TIER_NAMES))
            for _ in range(80):
                letter = generator.choices("ARCXF", weights=(60, 25, 3, 6, 6))[0]
                state = LaneState(state.name, state.outputs + outputs(letter, state.name))
                target = decide(state, CONFIG, MODELS).to_state
                if target is not None:
                    self.assertGreater(order.index(target), order.index(state.name))
                    state = LaneState(target)

    def test_user_pinned_and_held_lanes_never_move(self) -> None:
        for name in (lanes.MAIN, lanes.HELD):
            state = LaneState(name, outputs("RRRCFF", "main"))
            self.assertEqual(lanes.Decision(), decide(state, CONFIG, MODELS))

    def test_baseline_decides_only_when_complete(self) -> None:
        for pattern, target in (
            ("RRRAAAAAA", None),
            ("RRRAAAAAAA", lanes.HELD),
            ("CAAAAAAAAA", lanes.HELD),
            ("RRAAAAAAAXFXF", None),
        ):
            with self.subTest(pattern=pattern):
                self.assertEqual(target, decision(pattern, lanes.BASELINE).to_state)


class LaneWorkspace(unittest.TestCase):
    def setUp(self) -> None:
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name).resolve()
        shutil.copytree(REPOSITORY_ROOT / "config", self.root / "config")
        self.agents = 0

    @property
    def database(self) -> Path:
        return self.root / lanes.STATE_DIRECTORY / lanes.DATABASE_NAME

    def assert_error(self, code: str, function, *args, **kwargs) -> OrchestratorError:
        with self.assertRaises(OrchestratorError) as caught:
            function(*args, **kwargs)
        self.assertEqual(code, caught.exception.code)
        return caught.exception

    def request(self, agent_id: str | None, agent_type: str | None, model: str, **usage: int) -> None:
        self.agents += 1
        payload = {
            "hook_event_name": "PostModelRequest",
            "request_id": f"request-{self.agents}",
            "attempt_number": 1,
            "model": model,
            "status": "completed",
            "kind": "sampling",
            "token_usage": {"input_tokens": 1000, "cached_input_tokens": 200, "output_tokens": 100,
                            "reasoning_output_tokens": 40, "total_tokens": 1100, **usage},
        }
        if agent_id is not None:
            payload |= {"agent_id": agent_id, "agent_type": agent_type}
        lanes.record_hook_event(self.root, payload)

    def run_output(
        self,
        disposition: str = "ACCEPTED",
        *,
        lane: str = CURATOR,
        reason: str | None = None,
        model: str = "gpt-6.2-sol",
        tracked: bool = True,
    ) -> dict:
        opened = lanes.lane_open(self.root, lane=lane)
        if tracked:
            self.agents += 1
            agent_id = f"agent-{self.agents}"
            lanes.record_hook_event(
                self.root,
                {"hook_event_name": "SubagentStart", "agent_id": agent_id, "agent_type": opened["agent_name"]},
            )
            self.request(agent_id, opened["agent_name"], opened["expected_model"] or model)
        return lanes.lane_close(
            self.root, assignment_id=opened["assignment_id"], disposition=disposition, reason_code=reason
        )

    def state(self, lane: str = CURATOR) -> str:
        return lanes.lane_report(self.root, lane=lane)["lanes"][lane]["state"]


class LaneCommandTests(LaneWorkspace):
    def test_open_names_the_unpinned_agent_and_store_is_private(self) -> None:
        opened = lanes.lane_open(self.root, lane=CURATOR)

        self.assertEqual((CURATOR, None), (opened["agent_name"], opened["expected_model"]))
        self.assertEqual((lanes.BASELINE, lanes.BASELINE), (opened["state"], opened["tier"]))
        self.assertIn("WRONG_DROP", opened["critical_reasons"])
        self.assertEqual(0o600, stat.S_IMODE(self.database.stat().st_mode))
        self.assertEqual(0o700, stat.S_IMODE(self.database.parent.stat().st_mode))

    def test_one_open_assignment_per_lane(self) -> None:
        lanes.lane_open(self.root, lane=CURATOR)
        self.assert_error("LANE_ASSIGNMENT_OPEN", lanes.lane_open, self.root, lane=CURATOR)
        lanes.lane_open(self.root, lane=CAPACITY)

    def test_close_reports_tracking_and_tokens(self) -> None:
        closed = self.run_output()
        self.assertEqual("TRACKED", closed["tracking"])
        self.assertEqual(1100, closed["tokens"]["total_tokens"])
        self.assertEqual("UNTRACKED", self.run_output(tracked=False)["tracking"])
        self.assertEqual("NO_USAGE", self.run_output("SPAWN_FAILED", tracked=False)["tracking"])

    def test_close_rejects_bad_input_without_recording_it(self) -> None:
        opened = lanes.lane_open(self.root, lane=CURATOR)["assignment_id"]
        close = lanes.lane_close
        self.assert_error("LANE_ASSIGNMENT_UNKNOWN", close, self.root, assignment_id="x", disposition="ACCEPTED")
        self.assert_error("LANE_DISPOSITION_INVALID", close, self.root, assignment_id=opened, disposition="OK")
        # A typo in a critical reason must fail loudly, and so must another lane's critical reason.
        for reason in ("WRONG_DORP", "WRONG_BUDGET"):
            self.assert_error(
                "LANE_REASON_INVALID", close, self.root,
                assignment_id=opened, disposition="REJECTED", reason_code=reason,
            )
        self.assert_error(
            "LANE_REASON_INVALID", close, self.root,
            assignment_id=opened, disposition="ACCEPTED", reason_code="WRONG_DROP",
        )
        close(self.root, assignment_id=opened, disposition="ACCEPTED")
        self.assert_error("LANE_ASSIGNMENT_CLOSED", close, self.root, assignment_id=opened, disposition="REJECTED")
        self.assertEqual(1, lanes.lane_report(self.root)["lanes"][CURATOR]["baseline"]["counted"])

    def test_unknown_lane_and_unauthorized_set_are_refused(self) -> None:
        self.assert_error("LANE_UNKNOWN", lanes.lane_open, self.root, lane="live_operator")
        self.assert_error(
            "LANE_AUTHORIZATION_REQUIRED", lanes.lane_set,
            self.root, lane=CURATOR, tier="main", user_authorized=False,
        )

    def test_baseline_with_rejects_or_a_critical_is_held(self) -> None:
        for lane, verdicts in (
            (CURATOR, [("REJECTED", None)] * 3 + [("ACCEPTED", None)] * 7),
            (CAPACITY, [("REJECTED", "WRONG_BUDGET")] + [("ACCEPTED", None)] * 9),
        ):
            with self.subTest(lane=lane):
                for index, (disposition, reason) in enumerate(verdicts, 1):
                    closed = self.run_output(disposition, lane=lane, reason=reason)
                    self.assertEqual(lanes.HELD if index == 10 else lanes.BASELINE, closed["next_state"])
                self.assertEqual(["LANE_HELD"], closed["alerts"])
                self.assertEqual(lanes.MAIN, lanes.lane_open(self.root, lane=lane)["tier"])

    def test_lanes_are_independent(self) -> None:
        self.run_output("REJECTED", reason="WRONG_DROP")
        self.assertEqual(0, lanes.lane_report(self.root)["lanes"][CAPACITY]["baseline"]["counted"])

    def test_user_can_pin_to_main_and_rerun_the_baseline(self) -> None:
        self.run_output()
        lanes.lane_set(self.root, lane=CURATOR, tier="main", user_authorized=True)
        self.assertEqual(lanes.MAIN, self.state())
        result = lanes.lane_set(self.root, lane=CURATOR, tier="baseline", user_authorized=True)
        self.assertEqual((lanes.MAIN, lanes.BASELINE), (result["previous_state"], result["state"]))
        self.assertEqual(0, lanes.lane_report(self.root)["lanes"][CURATOR]["baseline"]["counted"])

    def test_set_waits_for_the_open_assignment(self) -> None:
        lanes.lane_open(self.root, lane=CURATOR)
        self.assert_error(
            "LANE_ASSIGNMENT_OPEN", lanes.lane_set,
            self.root, lane=CURATOR, tier="main", user_authorized=True,
        )

    def test_findings_link_once_and_only_to_accepted_outputs(self) -> None:
        accepted = self.run_output()["assignment_id"]
        rejected = self.run_output("REJECTED")["assignment_id"]
        link = lanes.lane_link_finding
        for _ in range(2):
            self.assertEqual(1, link(self.root, assignment_id=accepted, finding_id="F-7")["linked_findings"])
        self.assert_error("LANE_FINDING_INVALID", link, self.root, assignment_id=rejected, finding_id="F-7")
        self.assert_error("LANE_FINDING_INVALID", link, self.root, assignment_id=accepted, finding_id="a b")

    def test_unsafe_store_paths_are_refused(self) -> None:
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        (self.root / lanes.STATE_DIRECTORY).symlink_to(elsewhere, target_is_directory=True)
        self.assert_error("LANE_STORE_UNSAFE", lanes.lane_open, self.root, lane=CURATOR)
        self.assertEqual([], list(elsewhere.iterdir()))

        (self.root / lanes.STATE_DIRECTORY).unlink()
        (self.root / lanes.STATE_DIRECTORY).mkdir()
        self.database.symlink_to(elsewhere / "target")
        self.assert_error("LANE_STORE_UNSAFE", lanes.lane_open, self.root, lane=CURATOR)
        self.assertEqual([], list(elsewhere.iterdir()))

    def test_store_from_another_version_is_refused(self) -> None:
        lanes.lane_report(self.root)
        connection = sqlite3.connect(self.database)
        connection.execute("PRAGMA user_version=99")
        connection.close()
        self.assert_error("LANE_STORE_VERSION", lanes.lane_report, self.root)

    def test_cli_round_trip(self) -> None:
        def run(*arguments: str) -> tuple[int, dict]:
            stream = io.StringIO()
            with redirect_stdout(stream):
                code = cli.main(["--workspace", os.fspath(self.root), *arguments])
            return code, json.loads(stream.getvalue())

        _, opened = run("lane-open", "--lane", CURATOR)
        identifier = opened["assignment_id"]
        code, closed = run("lane-close", "--assignment-id", identifier, "--disposition", "ACCEPTED")
        self.assertEqual((0, "UNTRACKED"), (code, closed["tracking"]))
        self.assertEqual(0, run("lane-link-finding", "--assignment-id", identifier, "--finding-id", "F-1")[0])
        self.assertEqual(0, run("lane-set", "--lane", CURATOR, "--tier", "main", "--user-authorized")[0])
        self.assertEqual(lanes.MAIN, run("lane-report")[1]["lanes"][CURATOR]["state"])
        code, failed = run("lane-open", "--lane", "nope")
        self.assertEqual((2, "LANE_UNKNOWN"), (code, failed["error"]["code"]))


class LaneReportTests(LaneWorkspace):
    def test_cost_uses_published_rates_and_counts_rejected_work(self) -> None:
        self.run_output()
        self.run_output("REJECTED")

        tier = lanes.lane_report(self.root)["lanes"][CURATOR]["tiers"][lanes.BASELINE]

        # (800 * 50000 + 200 * 2500 + 100 * 250000) nanocredits per output.
        self.assertEqual("0.131000000", tier["credits"])
        self.assertEqual("0.131000000", tier["credits_per_accepted_output"])
        self.assertEqual("7.633587786", tier["accepted_outputs_per_credit"])
        self.assertEqual((1, 1), (tier["accepted"], tier["rejected"]))

    def test_unknown_model_is_unpriced_and_does_not_block(self) -> None:
        closed = self.run_output(model="brand-new-model")
        self.assertEqual("TRACKED", closed["tracking"])
        tier = lanes.lane_report(self.root)["lanes"][CURATOR]["tiers"][lanes.BASELINE]
        self.assertEqual("UNPRICED", tier["credits"])
        self.assertIsNone(tier["credits_per_accepted_output"])
        self.assertEqual(1100, tier["tokens"]["total_tokens"])

    def test_untracked_outputs_are_visible_and_do_not_make_a_lane_look_cheap(self) -> None:
        self.run_output()
        self.run_output(tracked=False)
        tier = lanes.lane_report(self.root)["lanes"][CURATOR]["tiers"][lanes.BASELINE]
        self.assertEqual((2, 1), (tier["accepted"], tier["untracked_outputs"]))
        self.assertEqual("0.065500000", tier["credits_per_accepted_output"])

    def test_spend_covers_agents_that_are_not_routed(self) -> None:
        self.request(None, None, "gpt-6.2-sol")
        self.request("scout-1", "research_scout", "gpt-6.2-sol")
        spend = {row["agent_type"]: row for row in lanes.lane_report(self.root)["spend_by_agent"]}
        self.assertEqual({"root", "research_scout"}, set(spend))
        self.assertEqual("0.065500000", spend["root"]["credits"])

    def test_rates_never_change_a_decision(self) -> None:
        def play(root: Path) -> list[str]:
            self.root = root
            return [self.run_output(verdict)["next_state"] for verdict in ["REJECTED"] * 3 + ["ACCEPTED"] * 8]

        expensive = self.root / "copy"
        shutil.copytree(self.root / "config", expensive / "config")
        rates = expensive / "config/lane_rates.toml"
        rates.write_text(rates.read_text(encoding="utf-8").replace("0\n", "0000\n"), encoding="utf-8")
        first = play(self.root)
        self.assertEqual(first, play(expensive))
        rates.unlink()
        lanes.lane_open(expensive, lane=CURATOR)

    def test_configuration_is_closed(self) -> None:
        routing = self.root / "config/lane_routing.toml"
        original = routing.read_text(encoding="utf-8")
        for old, new in (
            ("window_rejects = 3", "window_rejects = 11"),
            ("window_rejects = 3", "window_rejects = 3\nyield_floor = 2"),
            ('name = "small"', 'name = "tiny"'),
            ('"WRONG_DROP"', '"OTHER"'),
            ("schema_version = 1", "schema_version = ["),
        ):
            with self.subTest(new=new):
                routing.write_text(original.replace(old, new), encoding="utf-8")
                self.assert_error("LANE_ROUTING_INVALID", lanes.lane_open, self.root, lane=CURATOR)

    def test_no_model_name_in_routing_logic(self) -> None:
        for relative in ("project_glacier_orchestrator/lanes.py", "config/lane_routing.toml"):
            self.assertNotIn("gpt-", (REPOSITORY_ROOT / relative).read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
