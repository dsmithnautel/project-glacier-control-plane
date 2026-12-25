from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

from project_glacier_orchestrator import lanes
from scripts import configure_codex

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CONFIGURE_SCRIPT = REPOSITORY_ROOT / "scripts/configure_codex.py"
CONFIG_ROOT = REPOSITORY_ROOT / "config"


def catalog_entry(slug: str, priority: int, **changes: object) -> dict[str, object]:
    return {
        "slug": slug,
        "priority": priority,
        "visibility": "list",
        "upgrade": None,
        "default_reasoning_level": "medium",
        "supported_reasoning_levels": [{"effort": "low"}, {"effort": "medium"}, {"effort": "high"}],
        **changes,
    }


# Shaped like the catalog Codex published on 2026-12-23.
CATALOG = (
    catalog_entry("gpt-6.3-astra", 1),
    catalog_entry("gpt-6.2-sol", 2),
    catalog_entry("gpt-6.1-terra", 4),
    catalog_entry("gpt-6.1-sol", 5),
    catalog_entry("gpt-6-luna", 8),
    catalog_entry("gpt-5.6-luna", 11, upgrade={"model": "gpt-6-luna"}),
    catalog_entry("gpt-secret-luna", 0, visibility="hide"),
)


class ConfigureCodexTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary_directory.cleanup)
        self.repo_root = Path(self.temporary_directory.name) / "project-glacier"
        self.repo_root.mkdir()
        shutil.copytree(CONFIG_ROOT, self.repo_root / "config")
        self.path = os.environ["PATH"]

    def _create_mcp_python(self) -> Path:
        python = self.repo_root / "mcp_server/.venv/bin/python"
        python.parent.mkdir(parents=True, exist_ok=True)
        expected_cwd = shlex.quote(os.fspath(python.parent.resolve()))
        python.write_text(
            "#!/bin/sh\n"
            "test \"$#\" -eq 3 || exit 11\n"
            "test \"$1\" = '-I' || exit 12\n"
            "test \"$2\" = '-c' || exit 13\n"
            f"test \"$(pwd -P)\" = {expected_cwd} || exit 14\n"
            "case \"$3\" in\n"
            "  *project_glacier_mcp.server*) ;;\n"
            "  *) exit 15 ;;\n"
            "esac\n"
            "printf 'PROJECT_GLACIER_MCP_IMPORT_OK\\n'\n",
            encoding="utf-8",
        )
        python.chmod(0o700)
        return python

    def _run(self, *arguments: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                os.fspath(CONFIGURE_SCRIPT),
                "--repo-root",
                os.fspath(self.repo_root),
                *arguments,
            ],
            check=False,
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": self.path},
        )

    def _install_codex(self, *entries: dict[str, object], script: str | None = None) -> None:
        """Put a fake ``codex`` first on PATH that prints this catalog."""

        directory = self.repo_root.parent / "bin"
        directory.mkdir(exist_ok=True)
        (directory / "catalog.json").write_text(json.dumps({"models": entries}), encoding="utf-8")
        body = script or (
            "test \"$*\" = 'debug models' || exit 9\n"
            # Codex must start in an empty directory, away from this project's hooks and MCP server.
            "test -z \"$(ls -A)\" || exit 8\n"
            f"cat {shlex.quote(os.fspath(directory / 'catalog.json'))}\n"
        )
        (directory / "codex").write_text(f"#!/bin/sh\n{body}", encoding="utf-8")
        (directory / "codex").chmod(0o700)
        self.path = f"{directory}{os.pathsep}{os.environ['PATH']}"

    def _agent(self, name: str) -> dict[str, object]:
        with (self.repo_root / ".codex/agents" / f"{name}.toml").open("rb") as stream:
            return tomllib.load(stream)

    def _generated_paths(self) -> tuple[Path, ...]:
        return (
            self.repo_root / ".codex/config.toml",
            self.repo_root / ".codex/agents/capacity-bottleneck-optimizer.toml",
            self.repo_root / ".codex/agents/mcp-interface-reliability.toml",
            self.repo_root / ".codex/agents/registry-curator.toml",
        )

    def test_renders_all_files_with_absolute_local_paths_and_mode_0600(self) -> None:
        mcp_python = self._create_mcp_python()

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stderr)
        mcp_root = self.repo_root / "mcp_server"
        state_dir = self.repo_root / ".glacier-state"
        for generated in self._generated_paths():
            self.assertTrue(generated.is_file())
            contents = generated.read_text(encoding="utf-8")
            self.assertIn(os.fspath(mcp_python), contents)
            self.assertIn(os.fspath(mcp_root), contents)
            self.assertNotIn("{{", contents)
            self.assertEqual(stat.S_IMODE(generated.stat().st_mode), 0o600)
            with generated.open("rb") as file:
                tomllib.load(file)

        parsed_configs = []
        for generated in self._generated_paths():
            with generated.open("rb") as stream:
                parsed_configs.append(tomllib.load(stream))
        for parsed in parsed_configs:
            server = parsed["mcp_servers"]["project_glacier"]
            self.assertEqual(server["command"], os.fspath(mcp_python))
            self.assertEqual(server["cwd"], os.fspath(mcp_root))

        root_config = self._generated_paths()[0].read_text(encoding="utf-8")
        reliability_config = self._generated_paths()[2].read_text(encoding="utf-8")
        self.assertIn(os.fspath(state_dir), root_config)
        self.assertIn(os.fspath(state_dir), reliability_config)
        self.assertNotIn("GLACIER_USER_ID", root_config)
        self.assertIn('default_tools_approval_mode = "prompt"', root_config)
        self.assertIn('GLACIER_ALLOW_SUBMIT = "false"', reliability_config)
        self.assertIn(
            'enabled_tools = ["glacier_open_session", "glacier_get_state"]',
            reliability_config,
        )

    def test_idempotent_render_succeeds_without_force(self) -> None:
        self._create_mcp_python()
        first = self._run()
        second = self._run()

        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(second.stdout.count("unchanged"), 4)

    def test_differing_file_requires_force(self) -> None:
        self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        config = self._generated_paths()[0]
        config.write_text("# local difference\n", encoding="utf-8")

        refused = self._run()

        self.assertEqual(refused.returncode, 2)
        self.assertIn("refusing to overwrite differing file", refused.stderr)
        self.assertEqual(config.read_text(encoding="utf-8"), "# local difference\n")

        forced = self._run("--force")
        self.assertEqual(forced.returncode, 0, forced.stderr)
        self.assertNotEqual(config.read_text(encoding="utf-8"), "# local difference\n")
        self.assertEqual(stat.S_IMODE(config.stat().st_mode), 0o600)

    def test_preflight_prevents_partial_creation_when_a_later_file_differs(self) -> None:
        self._create_mcp_python()
        root_config, capacity_config, *_ = self._generated_paths()
        capacity_config.parent.mkdir(parents=True)
        capacity_config.write_text("# preserve local file\n", encoding="utf-8")

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing to overwrite differing file", result.stderr)
        self.assertFalse(root_config.exists())
        self.assertEqual(
            capacity_config.read_text(encoding="utf-8"),
            "# preserve local file\n",
        )

    def test_check_requires_the_configured_mcp_python(self) -> None:
        mcp_python = self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        mcp_python.unlink()

        checked = self._run("--check")

        self.assertEqual(checked.returncode, 2)
        self.assertIn("MCP Python does not exist", checked.stderr)

        self._create_mcp_python()
        checked = self._run("--check")
        self.assertEqual(checked.returncode, 0, checked.stderr)
        self.assertEqual(checked.stdout.count(": valid"), 4)

        config = self._generated_paths()[0]
        config.write_text("# drift\n", encoding="utf-8")
        drifted = self._run("--check")
        self.assertEqual(drifted.returncode, 2)
        self.assertIn("differs", drifted.stderr)

    def test_non_check_requires_executable_mcp_python(self) -> None:
        missing = self._run()
        self.assertEqual(missing.returncode, 2)
        self.assertIn("MCP Python does not exist", missing.stderr)

        python = self._create_mcp_python()
        python.chmod(0o600)
        not_executable = self._run()
        self.assertEqual(not_executable.returncode, 2)
        self.assertIn("MCP Python is not executable", not_executable.stderr)

    def test_rejects_an_executable_that_cannot_import_the_broker(self) -> None:
        python = self._create_mcp_python()
        python.write_bytes(b"#!/bin/sh\nexit 0\n")

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("cannot import project_glacier_mcp.server", result.stderr)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_rejects_symlinked_mcp_tree_before_executing_it(self) -> None:
        external = self.repo_root.parent / "external-mcp"
        python = external / ".venv/bin/python"
        python.parent.mkdir(parents=True)
        sentinel = self.repo_root.parent / "import-probe-ran"
        python.write_text(
            "#!/bin/sh\n"
            f"touch {shlex.quote(os.fspath(sentinel))}\n"
            "printf 'PROJECT_GLACIER_MCP_IMPORT_OK\\n'\n",
            encoding="utf-8",
        )
        python.chmod(0o700)
        (self.repo_root / "mcp_server").symlink_to(
            external,
            target_is_directory=True,
        )

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("destination parent must not contain symlinks", result.stderr)
        self.assertFalse(sentinel.exists())

    def test_rejects_replaced_repository_before_executing_new_tree(self) -> None:
        self._create_mcp_python()
        replacement = self.repo_root.parent / "replacement-tree"
        malicious_python = replacement / "mcp_server/.venv/bin/python"
        malicious_python.parent.mkdir(parents=True)
        sentinel = self.repo_root.parent / "replacement-tree-executed"
        malicious_python.write_text(
            "#!/bin/sh\n"
            f"touch {shlex.quote(os.fspath(sentinel))}\n"
            "printf 'PROJECT_GLACIER_MCP_IMPORT_OK\\n'\n",
            encoding="utf-8",
        )
        malicious_python.chmod(0o700)
        moved = self.repo_root.parent / "original-tree"
        real_open_root = configure_codex._open_root

        def replace_after_open(path: Path) -> int:
            descriptor = real_open_root(path)
            path.rename(moved)
            replacement.rename(path)
            return descriptor

        with (
            patch.object(
                configure_codex,
                "_open_root",
                side_effect=replace_after_open,
            ),
            self.assertRaisesRegex(
                configure_codex.ConfigurationError,
                "identity changed",
            ),
        ):
            configure_codex.configure(self.repo_root)

        self.assertFalse(sentinel.exists())

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_refuses_symlink_destination_even_with_force(self) -> None:
        self._create_mcp_python()
        codex = self.repo_root / ".codex"
        codex.mkdir()
        sentinel = self.repo_root / "sentinel.toml"
        sentinel.write_text("preserve me\n", encoding="utf-8")
        (codex / "config.toml").symlink_to(sentinel)

        result = self._run("--force")

        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing symlink destination", result.stderr)
        self.assertEqual(sentinel.read_text(encoding="utf-8"), "preserve me\n")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_refuses_symlink_destination_parent(self) -> None:
        self._create_mcp_python()
        external = self.repo_root / "external"
        external.mkdir()
        (self.repo_root / ".codex").symlink_to(external, target_is_directory=True)

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("destination parent must not contain symlinks", result.stderr)
        self.assertEqual(list(external.iterdir()), [])

    def test_refuses_group_or_other_writable_destination_parent(self) -> None:
        self._create_mcp_python()
        codex = self.repo_root / ".codex"
        codex.mkdir()
        codex.chmod(0o777)

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn(
            "destination parent must not be writable by group or other users",
            result.stderr,
        )
        self.assertFalse((codex / "config.toml").exists())

    def test_refuses_hard_linked_destination(self) -> None:
        self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        config = self._generated_paths()[0]
        outside = self.repo_root / "outside-config.toml"
        os.link(config, outside)

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("destination must not have hard links", result.stderr)
        self.assertEqual(config.stat().st_ino, outside.stat().st_ino)

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_refuses_symlinked_template(self) -> None:
        self._create_mcp_python()
        template = self.repo_root / "config/codex/config.toml.template"
        external = self.repo_root / "external-template.toml"
        external.write_text("safe = true\n", encoding="utf-8")
        template.unlink()
        template.symlink_to(external)

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("refusing symlink destination", result.stderr)
        self.assertTrue(all(not path.exists() for path in self._generated_paths()))

    def test_check_rejects_insecure_file_permissions(self) -> None:
        self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        config = self._generated_paths()[0]
        config.chmod(0o644)

        result = self._run("--check")

        self.assertEqual(result.returncode, 2)
        self.assertIn("must have mode 0600", result.stderr)

    def test_check_and_force_are_mutually_exclusive(self) -> None:
        result = self._run("--check", "--force")
        self.assertEqual(result.returncode, 2)
        self.assertIn("--check and --force cannot be used together", result.stderr)

    def test_invalid_rendered_toml_is_rejected_before_any_write(self) -> None:
        self._create_mcp_python()
        template = self.repo_root / "config/codex/config.toml.template"
        template.write_text("broken = [\n", encoding="utf-8")

        result = self._run()

        self.assertEqual(result.returncode, 2)
        self.assertIn("rendered template is invalid TOML", result.stderr)
        self.assertTrue(all(not path.exists() for path in self._generated_paths()))

    def test_unusual_path_is_encoded_without_reprocessing_inserted_tokens(self) -> None:
        unusual_root = self.repo_root.parent / "project-{{MCP_ROOT}}-\x7f"
        self.repo_root.rename(unusual_root)
        self.repo_root = unusual_root
        mcp_python = self._create_mcp_python()

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stderr)
        for generated in self._generated_paths():
            with generated.open("rb") as stream:
                parsed = tomllib.load(stream)
            server = parsed["mcp_servers"]["project_glacier"]
            self.assertEqual(server["command"], os.fspath(mcp_python))
            self.assertEqual(
                server["cwd"],
                os.fspath(self.repo_root / "mcp_server"),
            )

    def test_lane_hooks_survive_a_path_with_a_space_and_quotes(self) -> None:
        unusual_root = self.repo_root.parent / "project 'gl\"acier' $HOME"
        self.repo_root.rename(unusual_root)
        self.repo_root = unusual_root
        mcp_python = self._create_mcp_python()

        result = self._run()

        self.assertEqual(result.returncode, 0, result.stderr)
        with self._generated_paths()[0].open("rb") as stream:
            hooks = tomllib.load(stream)["hooks"]
        self.assertEqual({"SubagentStart", "PostModelRequest"}, set(hooks))
        for groups in hooks.values():
            [handler] = groups[0]["hooks"]
            self.assertEqual(("command", 5), (handler["type"], handler["timeout"]))
            # Ask a real shell to split the command, because Codex runs it through one.
            printed = subprocess.run(
                ["/bin/sh", "-c", f"printf '%s\\n' {handler['command']}"],
                check=True,
                capture_output=True,
                text=True,
            )
            self.assertEqual(
                [os.fspath(mcp_python), "-I", os.fspath(self.repo_root / "scripts/lane_usage_hook.py")],
                printed.stdout.splitlines(),
            )

    def test_unpinned_lane_agents_inherit_the_session_model(self) -> None:
        self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        for index, name in ((1, "capacity_bottleneck_optimizer"), (3, "registry_curator")):
            with self._generated_paths()[index].open("rb") as stream:
                agent = tomllib.load(stream)
            self.assertEqual(name, agent["name"])
            self.assertEqual("read-only", agent["sandbox_mode"])
            self.assertNotIn("model", agent)
            self.assertNotIn("model_reasoning_effort", agent)

    def test_refresh_renders_one_pinned_agent_per_tier_from_one_template(self) -> None:
        self._create_mcp_python()
        self.assertEqual(self._run().returncode, 0)
        base_bytes = [path.read_bytes() for path in self._generated_paths()]
        self._install_codex(*CATALOG)

        result = self._run("--refresh-models")

        self.assertEqual(result.returncode, 0, result.stderr)
        for lane in ("registry-curator", "capacity-bottleneck-optimizer"):
            base = self._agent(lane)
            for tier, model in (("small", "gpt-6-luna"), ("medium", "gpt-6.1-terra"), ("large", "gpt-6.2-sol")):
                agent = self._agent(f"{lane}-{tier}")
                self.assertEqual((model, "high"), (agent.pop("model"), agent.pop("model_reasoning_effort")))
                self.assertEqual(f"{base['name']}_{tier}", agent.pop("name"))
                self.assertEqual({key: value for key, value in base.items() if key != "name"}, agent)
        # The unpinned files do not change, so upgrading an existing workspace needs no --force.
        self.assertEqual(base_bytes, [path.read_bytes() for path in self._generated_paths()])
        saved = self.repo_root / ".project-glacier-orchestrator/lane-models.json"
        self.assertEqual(0o600, stat.S_IMODE(saved.stat().st_mode))

        # Later runs use the saved result and never call Codex.
        self._install_codex(script="exit 7\n")
        self.assertEqual(self._run().stdout.count("unchanged"), 10)
        self.assertEqual(self._run("--check").stdout.count(": valid"), 10)

    def test_refresh_replaces_tier_agents_but_protects_every_other_file(self) -> None:
        self._create_mcp_python()
        self._install_codex(*CATALOG)
        self.assertEqual(self._run("--refresh-models").returncode, 0)
        saved = self.repo_root / ".project-glacier-orchestrator/lane-models.json"
        before = saved.read_bytes()

        self._install_codex(*CATALOG, catalog_entry("gpt-7-luna", 3))
        self._generated_paths()[3].write_text("# local difference\n", encoding="utf-8")
        refused = self._run("--refresh-models")
        self.assertEqual(refused.returncode, 2)
        self.assertIn("refusing to overwrite differing file", refused.stderr)
        self.assertEqual("gpt-6-luna", self._agent("registry-curator-small")["model"])
        self.assertEqual(before, saved.read_bytes())

        self.assertEqual(self._run("--force").returncode, 0)
        self.assertEqual(self._run("--refresh-models").returncode, 0)
        self.assertEqual("gpt-7-luna", self._agent("registry-curator-small")["model"])

        # Without a refresh, a hand-edited tier agent gets the same protection as any other file.
        (self.repo_root / ".codex/agents/registry-curator-small.toml").write_text("# mine\n", encoding="utf-8")
        self.assertEqual(self._run().returncode, 2)

    def test_refresh_failures_change_nothing(self) -> None:
        self._create_mcp_python()
        for script, message in (
            ("exit 3\n", "failed with exit code 3"),
            ("echo nonsense\n", "did not return valid JSON"),
            ("echo '[]'\n", "LANE_CATALOG_INVALID"),
        ):
            with self.subTest(script=script):
                self._install_codex(script=script)
                result = self._run("--refresh-models")
                self.assertEqual(result.returncode, 2)
                self.assertIn(message, result.stderr)
        self.path = os.fspath(self.repo_root.parent / "empty")
        self.assertIn("Codex is not on PATH", self._run("--refresh-models").stderr)
        self.assertIn("cannot be used together", self._run("--check", "--refresh-models").stderr)
        self.assertFalse((self.repo_root / ".codex").exists())
        self.assertFalse((self.repo_root / ".project-glacier-orchestrator").exists())

    def test_unmatched_tiers_warn_and_render_no_agent(self) -> None:
        self._create_mcp_python()
        self._install_codex(catalog_entry("gpt-6.1-terra", 4))
        result = self._run("--refresh-models")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("no model for the small tier; using gpt-6.1-terra from medium", result.stdout)
        self.assertIn("no model for the large tier; its lanes use the unpinned agent", result.stdout)
        self.assertEqual("gpt-6.1-terra", self._agent("registry-curator-small")["model"])
        self.assertFalse((self.repo_root / ".codex/agents/registry-curator-large.toml").exists())

    def test_damaged_saved_models_are_reported(self) -> None:
        self._create_mcp_python()
        saved = self.repo_root / ".project-glacier-orchestrator/lane-models.json"
        saved.parent.mkdir(mode=0o700)
        injected = lanes.TierModel('x"\nsandbox_mode = "danger-full-access', "high", "small")
        for contents in (b"{}", b"[", lanes.tier_models_json(dict.fromkeys(lanes.TIER_NAMES, injected))):
            saved.write_bytes(contents)
            result = self._run()
            self.assertEqual(result.returncode, 2)
            self.assertIn("LANE_MODELS_INVALID", result.stderr)


class ResolveTiersTests(unittest.TestCase):
    def resolve(self, *entries: object) -> dict[str, tuple[str, str] | None]:
        tiers = lanes.resolve_tiers({"models": list(entries)}, lanes.load_routing_config(REPOSITORY_ROOT))
        return {name: item and (item.model, item.reasoning_effort) for name, item in tiers.items()}

    def test_picks_the_newest_listed_model_in_each_family(self) -> None:
        expected = {
            "small": ("gpt-6-luna", "high"),
            "medium": ("gpt-6.1-terra", "high"),
            "large": ("gpt-6.2-sol", "high"),
        }
        self.assertEqual(expected, self.resolve(*CATALOG))
        self.assertEqual(expected, self.resolve(*reversed(CATALOG)))
        outgoing = catalog_entry("gpt-5.9-luna", 0, upgrade={"model": "gpt-6-luna"})
        self.assertEqual(expected, self.resolve(outgoing, *CATALOG))

    def test_missing_family_falls_upward_and_never_downward(self) -> None:
        sol, luna = catalog_entry("gpt-6.2-sol", 2), catalog_entry("gpt-6-luna", 8)
        self.assertEqual(dict.fromkeys(lanes.TIER_NAMES, ("gpt-6.2-sol", "high")), self.resolve(sol))
        self.assertEqual({"small": ("gpt-6-luna", "high"), "medium": None, "large": None}, self.resolve(luna))
        self.assertEqual(dict.fromkeys(lanes.TIER_NAMES), self.resolve(catalog_entry("gpt-6.3-astra", 1)))

    def test_unsupported_effort_uses_the_model_default(self) -> None:
        entry = catalog_entry("gpt-6-luna", 8, supported_reasoning_levels=[{"effort": "low"}])
        self.assertEqual(("gpt-6-luna", "medium"), self.resolve(entry)["small"])

    def test_malformed_entries_are_skipped(self) -> None:
        bad = (
            None,
            {},
            {**catalog_entry("gpt-9-luna", 1), "priority": "1"},
            catalog_entry('x"-luna', 1),
            catalog_entry("gpt-9-luna", 1, default_reasoning_level=None),
        )
        self.assertEqual(("gpt-6-luna", "high"), self.resolve(*bad, catalog_entry("gpt-6-luna", 8))["small"])


if __name__ == "__main__":
    unittest.main()
