# Operations

## Fresh installation

1. Confirm Python 3.12 and `uv` are available.
2. Run `uv sync --project mcp_server --dev`.
3. Run `python3 scripts/initialize_workspace.py` once.
4. Complete the local rules dossier with verified authorization context. Keep identifiers local.
5. Run `python3 scripts/configure_codex.py`.
6. If needed, invoke `uv run --project mcp_server project-glacier-store-credential` and enter the
   value only in the native Keychain prompt.
7. Run `python3 scripts/configure_codex.py --check`.
8. Start a new Codex task or restart Codex.

The initializer has no overwrite mode. If any destination exists, it creates nothing and asks you
to reconcile the existing workspace instead.

## Existing workspace migration

Do not replace or regenerate current checkpoints and ledgers. Create the nested MCP environment,
render the new `.codex` registrations with `python3 scripts/configure_codex.py --force` only after
reviewing the local difference, validate the registration, and start a new task.

Changing a TOML file does not move a broker process already owned by a running task. Before closing
an older task or broker, verify that its journal has no unresolved active, pending, prepared, or
unknown-delivery state.

## Normal validation

Run the boundary validator first and last:

```bash
python3 scripts/validate_repository.py
python3 scripts/verify_mcp_snapshot.py
```

Then run the offline suites:

```bash
PYTHONPYCACHEPREFIX=/tmp/project-glacier-pycache \
  python3 -m unittest discover -s tests -v
uv run --project mcp_server ruff check --config mcp_server/pyproject.toml mcp_server
uv run --project mcp_server pytest mcp_server/tests
```

The STDIO protocol tests launch the local server with fake or unavailable broker state; they do
not contact the challenge. The registration test needs
`PROJECT_GLACIER_CODEX_CONFIG="$PWD/.codex/config.toml"`.

## Starting work

For a plain run or resume request, R0 reads the complete master prompt and local durable artifacts,
reconciles them with broker-authoritative state, and remains in `SINGLE_ROOT`.

For multi-root pilot mode, the user must explicitly request the mode and explicitly authorize
creation or reuse of the projectless worker. R0 then follows the repo-local skill and protocol
overlay. No ordinary request should create a second task.

## Lane routing and metering

After upgrading an existing workspace, review the difference, run
`python3 scripts/configure_codex.py --force`, trust the two new hooks when Codex asks, and start a
new task. Codex skips untrusted hooks without saying so.

```bash
python3 -m project_glacier_orchestrator lane-report
```

To let lanes use smaller models, resolve the tiers from the models your Codex offers, then start a
new task. Repeat this when new models are released:

```bash
python3 scripts/configure_codex.py --refresh-models
```

This replaces only the generated tier agents. Plain runs and `--check` reuse the saved result.

The report shows each lane's state, its accepted and rejected outputs, tokens, credits per accepted
output, and every move with its reason. `spend_by_agent` covers all agents, including the root.

A lane never moves down by itself. A lane that is right 90% of the time will still probably move up
within 100 outputs. If the report shows a move that looks like bad luck, the user can ask to undo it,
to pin the lane to the main session's model, or to rerun its baseline:

```bash
python3 -m project_glacier_orchestrator lane-set --lane registry_curator --tier small --user-authorized
python3 -m project_glacier_orchestrator lane-set --lane registry_curator --tier main --user-authorized
python3 -m project_glacier_orchestrator lane-set --lane registry_curator --tier baseline --user-authorized
```

## Common safe recovery actions

### Lane output is `UNTRACKED`

No token counts arrived for that output. The usual cause is that the hooks are not trusted in Codex,
or that the running task started before they were added. Trust them and start a new task. If it
continues, confirm that the agent spawned was exactly the one `lane-open` named. Verdicts still count
while tracking is off; only cost is missing.

### Lane warns `LANE_CONFIG_STALE` or `TIER_UNRESOLVED`

The lane is safe but runs on the main session's model. `LANE_CONFIG_STALE` means the tier's agent file
is missing or does not match the saved models: run `configure_codex.py --refresh-models` and start a
new task. `TIER_UNRESOLVED` means Codex offers no model in that tier's families or above: update
`families` in `config/lane_routing.toml`.

### Lane output is `MODEL_MISMATCH`

The agent ran on a different model than `lane-open` expected. The running task usually predates the
last refresh, so start a new one.

### Lane reports `TOP_TIER_FAILING`

The strongest tier is failing too, and nothing moves automatically. The lane's prompt or inputs are
the likely problem. The top model family is left out on purpose because of its cost.

### Lane is `HELD`

The baseline had at least 3 rejects or a critical error on the main session's model, so the lane's
prompt or inputs are the likely problem. Fix them, then ask for a new baseline with `lane-set`.

### Lane assignment was never closed

`lane-report` lists it under `open_assignment`. Close it with its real verdict, or with `ABANDONED`
if the agent never finished.

### Generated config differs

Run `python3 scripts/configure_codex.py --check`. Review the actual file without exposing secret
values. If the difference is only the intended generated registration, run the renderer with
`--force`, re-run `--check`, and start a new task.

### MCP executable is missing

Recreate it with `uv sync --project mcp_server --dev`. Do not point configuration at a copied
virtual environment.

### Broker already running

Do not kill it automatically. Identify the owning task and verify that the journal has no live or
ambiguous state. A second process is blocked intentionally.

### Checkpoint or artifact digest drift

Stop task dispatch and challenge mutation. Read the current prompt, checkpoint, rules, and ledger;
determine whether the change was intentional; then use only the helper’s reviewed reconciliation
path with the latest version/hash fence.

### Unknown delivery

Preserve the exact operation ID and state. Use only the broker’s permitted reconciliation read.
Never resend the mutation. Unknown clear or submission delivery requires manual reconciliation.

### Offline worker cleanup

Stop new assignments, send a durably planned `STOP_ALL` with reason `CLEANUP`, validate a
correlated `STOP_ACK`, prove zero running children and an inactive worker task, archive it, record
the archive outcome, and only then restore `SINGLE_ROOT`.

## Live smoke test

`scripts/live_mcp_smoke.py` authenticates and can create and reset a real case. It is not an
install check, unit test, or CI command. It refuses to run without
`--acknowledge-live-mutation`. Use it only when the user has explicitly authorized the live
workflow, all base-protocol reconciliation gates pass, and no current case is unresolved.
