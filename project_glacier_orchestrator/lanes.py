"""Lane routing and metering for low-stakes subagents: which model tier runs, and what it yields.

A lane's state is never stored. It is replayed from the append-only ``events`` table, so there is
no "current tier" field that can drift. Routing decisions read dispositions only. Tokens, rates,
and yield are for reporting and must never reach :func:`decide`.

This module is local bookkeeping. It never calls Codex, Glacier, a subprocess, or the network.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import sqlite3
import stat
import tomllib
from collections.abc import Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from .checkpoint import secure_read_text
from .errors import OrchestratorError

STATE_DIRECTORY: Final = ".project-glacier-orchestrator"
DATABASE_NAME: Final = "lane-metrics.sqlite3"
MODELS_NAME: Final = "lane-models.json"
AGENTS_DIRECTORY: Final = Path(".codex/agents")
ROUTING_CONFIG: Final = Path("config/lane_routing.toml")
RATES_CONFIG: Final = Path("config/lane_rates.toml")
SCHEMA_VERSION: Final = 1
BUSY_TIMEOUT_SECONDS: Final = 2
MAX_CONFIG_BYTES: Final = 64 * 1024
MAX_TOKEN_COUNT: Final = 2**53

BASELINE: Final = "BASELINE"
HELD: Final = "HELD"
MAIN: Final = "main"
TIER_NAMES: Final = ("small", "medium", "large")
SETTABLE_STATES: Final = {"baseline": BASELINE, **{name: name for name in TIER_NAMES}, "main": MAIN}

ACCEPTED: Final = "ACCEPTED"
REJECTED: Final = "REJECTED"
ABANDONED: Final = "ABANDONED"
SPAWN_FAILED: Final = "SPAWN_FAILED"
DISPOSITIONS: Final = (ACCEPTED, REJECTED, ABANDONED, SPAWN_FAILED)
COUNTED_DISPOSITIONS: Final = frozenset({ACCEPTED, REJECTED})
# Non-critical reject reasons. The vocabulary is closed so that a mistyped critical reason is an
# error instead of a silent downgrade to an ordinary reject.
ORDINARY_REJECT_REASONS: Final = ("INACCURATE", "INCOMPLETE", "OFF_TASK", "UNSUPPORTED_CLAIM", "OTHER")

EVENT_CLOSED: Final = "CLOSED"
EVENT_MOVED: Final = "MOVED"
EVENT_SET: Final = "SET"
CRITICAL_MARK: Final = "CRITICAL"

LANE_PATTERN: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")
REASON_PATTERN: Final = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
IDENTIFIER_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
MODEL_PATTERN: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
TOKEN_COLUMNS: Final = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)

_SCHEMA: Final = (
    """
    CREATE TABLE assignments (
        assignment_id TEXT PRIMARY KEY,
        lane TEXT NOT NULL,
        tier TEXT NOT NULL,
        agent_name TEXT NOT NULL,
        expected_model TEXT,
        agent_id TEXT UNIQUE,
        opened_at TEXT NOT NULL,
        closed_at TEXT,
        disposition TEXT,
        reason_code TEXT
    )
    """,
    "CREATE UNIQUE INDEX one_open_assignment_per_lane ON assignments (lane) WHERE closed_at IS NULL",
    """
    CREATE TABLE requests (
        request_id TEXT NOT NULL,
        attempt_number INTEGER NOT NULL,
        agent_id TEXT,
        agent_type TEXT NOT NULL,
        model TEXT NOT NULL,
        status TEXT NOT NULL,
        kind TEXT NOT NULL,
        input_tokens INTEGER,
        cached_input_tokens INTEGER,
        output_tokens INTEGER,
        reasoning_output_tokens INTEGER,
        total_tokens INTEGER,
        recorded_at TEXT NOT NULL,
        PRIMARY KEY (request_id, attempt_number)
    )
    """,
    "CREATE INDEX requests_by_agent ON requests (agent_id)",
    """
    CREATE TABLE events (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        at TEXT NOT NULL,
        lane TEXT NOT NULL,
        type TEXT NOT NULL,
        from_tier TEXT,
        to_tier TEXT,
        reason TEXT,
        assignment_id TEXT
    )
    """,
    """
    CREATE TABLE findings (
        assignment_id TEXT NOT NULL,
        finding_id TEXT NOT NULL,
        PRIMARY KEY (assignment_id, finding_id)
    )
    """,
)


# --- Configuration -------------------------------------------------------------------------------


@dataclass(frozen=True)
class TierSpec:
    name: str
    families: tuple[str, ...]
    reasoning_effort: str


@dataclass(frozen=True)
class RoutingConfig:
    baseline_outputs: int
    window_outputs: int
    window_rejects: int
    tiers: tuple[TierSpec, ...]
    lanes: Mapping[str, tuple[str, ...]]

    def critical_reasons(self, lane: str) -> tuple[str, ...]:
        if lane not in self.lanes:
            raise OrchestratorError(
                "LANE_UNKNOWN", f"The lane is not configured. Known lanes: {', '.join(sorted(self.lanes))}."
            )
        return self.lanes[lane]


@dataclass(frozen=True)
class Rate:
    """Millicredits per one million tokens, which equals nanocredits per token."""

    input: int
    cached_input: int
    output: int


def _load_toml(root: Path, relative: Path, code: str) -> dict[str, Any]:
    try:
        return tomllib.loads(secure_read_text(root / relative, max_bytes=MAX_CONFIG_BYTES))
    except tomllib.TOMLDecodeError as exc:
        raise OrchestratorError(code, f"{relative} is not valid TOML.") from exc


def _is_count(value: object, *, minimum: int = 0) -> bool:
    return type(value) is int and minimum <= value <= MAX_TOKEN_COUNT


def _is_name_list(value: object, pattern: re.Pattern[str]) -> bool:
    return (
        isinstance(value, list)
        and bool(value)
        and all(isinstance(item, str) and pattern.fullmatch(item) for item in value)
        and len(set(value)) == len(value)
    )


def load_routing_config(root: Path) -> RoutingConfig:
    """Read the closed-schema routing policy."""

    def invalid(detail: str) -> OrchestratorError:
        return OrchestratorError("LANE_ROUTING_INVALID", f"{ROUTING_CONFIG} is invalid: {detail}.")

    raw = _load_toml(root, ROUTING_CONFIG, "LANE_ROUTING_INVALID")
    counts = ("baseline_outputs", "window_outputs", "window_rejects")
    if set(raw) != {"schema_version", "tiers", "lanes", *counts} or raw["schema_version"] != 1:
        raise invalid("unexpected keys or schema version")
    if not all(_is_count(raw[name], minimum=1) for name in counts):
        raise invalid("counts must be positive integers")
    if raw["window_rejects"] > min(raw["window_outputs"], raw["baseline_outputs"]):
        raise invalid("window_rejects can never be reached")

    tiers: list[TierSpec] = []
    for entry in raw["tiers"] if isinstance(raw["tiers"], list) else ():
        if (
            not isinstance(entry, dict)
            or set(entry) != {"name", "families", "reasoning_effort"}
            or not _is_name_list(entry["families"], LANE_PATTERN)
            or not isinstance(entry["reasoning_effort"], str)
            or LANE_PATTERN.fullmatch(entry["reasoning_effort"]) is None
        ):
            raise invalid("a tier has an unexpected shape")
        tiers.append(TierSpec(entry["name"], tuple(entry["families"]), entry["reasoning_effort"]))
    if tuple(tier.name for tier in tiers) != TIER_NAMES:
        raise invalid(f"tiers must be exactly {', '.join(TIER_NAMES)}, weakest first")

    lanes: dict[str, tuple[str, ...]] = {}
    for name, entry in raw["lanes"].items() if isinstance(raw["lanes"], dict) else ():
        if (
            LANE_PATTERN.fullmatch(name) is None
            or not isinstance(entry, dict)
            or set(entry) != {"critical_reasons"}
            or not _is_name_list(entry["critical_reasons"], REASON_PATTERN)
            or set(entry["critical_reasons"]) & set(ORDINARY_REJECT_REASONS)
        ):
            raise invalid("a lane has an unexpected shape")
        lanes[name] = tuple(entry["critical_reasons"])
    if not lanes:
        raise invalid("no lanes are configured")
    return RoutingConfig(
        raw["baseline_outputs"], raw["window_outputs"], raw["window_rejects"], tuple(tiers), lanes
    )


def load_rates(root: Path) -> dict[str, Rate]:
    """Read published credit rates. Only reporting uses them."""

    raw = _load_toml(root, RATES_CONFIG, "LANE_RATES_INVALID")
    fields = {"input", "cached_input", "output"}
    rates = raw.get("rates")
    if (
        set(raw) != {"schema_version", "as_of", "source", "rates"}
        or raw["schema_version"] != 1
        or not isinstance(rates, dict)
        or not all(
            isinstance(entry, dict) and set(entry) == fields and all(_is_count(entry[f]) for f in fields)
            for entry in rates.values()
        )
    ):
        raise OrchestratorError("LANE_RATES_INVALID", f"{RATES_CONFIG} does not match its closed schema.")
    return {model: Rate(**entry) for model, entry in rates.items()}


# --- Tier models ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class TierModel:
    model: str
    reasoning_effort: str
    # The tier whose family matched. It differs from the requested tier after falling upward.
    resolved_from: str


def _is_match(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def resolve_tiers(catalog: object, config: RoutingConfig) -> dict[str, TierModel | None]:
    """Choose each tier's model by family from the catalog that Codex reports.

    A tier with no match uses the next tier up. ``None`` means that nothing at or above the tier
    matched, so its lanes run on the unpinned agent.
    """

    entries = catalog.get("models") if isinstance(catalog, dict) else None
    if not isinstance(entries, list):
        raise OrchestratorError("LANE_CATALOG_INVALID", "The Codex model catalog has an unexpected shape.")
    current = [
        entry
        for entry in entries
        if isinstance(entry, dict)
        and entry.get("visibility") == "list"
        # An upgrade target marks a model that is being replaced.
        and entry.get("upgrade") is None
        and _is_match(entry.get("slug"), MODEL_PATTERN)
        and _is_match(entry.get("default_reasoning_level"), LANE_PATTERN)
        and type(entry.get("priority")) is int
    ]
    resolved: dict[str, TierModel | None] = {}
    above: TierModel | None = None
    for tier in reversed(config.tiers):
        matches = [entry for entry in current if entry["slug"].rsplit("-", 1)[-1] in tier.families]
        if matches:
            best = min(matches, key=lambda entry: (entry["priority"], entry["slug"]))
            levels = best.get("supported_reasoning_levels")
            has_effort = isinstance(levels, list) and any(
                isinstance(level, dict) and level.get("effort") == tier.reasoning_effort for level in levels
            )
            effort = tier.reasoning_effort if has_effort else best["default_reasoning_level"]
            above = TierModel(best["slug"], effort, tier.name)
        resolved[tier.name] = above
    return {name: resolved[name] for name in TIER_NAMES}


def tier_models_json(tiers: Mapping[str, TierModel | None]) -> bytes:
    document = {
        "schema_version": 1,
        "resolved_at": _utc_now(),
        "tiers": {name: None if item is None else asdict(item) for name, item in tiers.items()},
    }
    return (json.dumps(document, indent=2, sort_keys=True) + "\n").encode("ascii")


def load_tier_models(root: Path) -> dict[str, TierModel | None]:
    """Read the models saved by ``configure_codex.py --refresh-models``."""

    invalid = OrchestratorError("LANE_MODELS_INVALID", "The saved lane models do not match their schema.")
    raw = secure_read_text(root / STATE_DIRECTORY / MODELS_NAME, max_bytes=MAX_CONFIG_BYTES)
    try:
        document = json.loads(raw)
    except ValueError as exc:
        raise invalid from exc
    if (
        not isinstance(document, dict)
        or set(document) != {"schema_version", "resolved_at", "tiers"}
        or document["schema_version"] != 1
        or not isinstance(document["tiers"], dict)
        or set(document["tiers"]) != set(TIER_NAMES)
    ):
        raise invalid
    tiers: dict[str, TierModel | None] = {}
    for name in TIER_NAMES:
        entry = document["tiers"][name]
        if entry is None:
            tiers[name] = None
        elif (
            isinstance(entry, dict)
            and set(entry) == {"model", "reasoning_effort", "resolved_from"}
            and _is_match(entry["model"], MODEL_PATTERN)
            and _is_match(entry["reasoning_effort"], LANE_PATTERN)
            and entry["resolved_from"] in TIER_NAMES
        ):
            tiers[name] = TierModel(**entry)
        else:
            raise invalid
    return tiers


def agent_file(lane: str, tier: str | None = None) -> Path:
    """Return the rendered Codex agent file for a lane, or for one of its tiers."""

    name = lane if tier is None else f"{lane}_{tier}"
    return AGENTS_DIRECTORY / f"{name.replace('_', '-')}.toml"


def _agent_is_rendered(root: Path, lane: str, tier: str, expected: TierModel) -> bool:
    try:
        agent = tomllib.loads(secure_read_text(root / agent_file(lane, tier)))
    except (OrchestratorError, tomllib.TOMLDecodeError):
        return False
    return (
        agent.get("name") == f"{lane}_{tier}"
        and agent.get("model") == expected.model
        and agent.get("model_reasoning_effort") == expected.reasoning_effort
    )


# --- State and the move-up rule --------------------------------------------------------------------


@dataclass(frozen=True)
class Output:
    """One closed assignment, as the move-up rule sees it."""

    tier: str
    model: str | None
    disposition: str
    critical: bool = False


@dataclass(frozen=True)
class LaneState:
    """The lane's current state and every output closed since it entered that state."""

    name: str = BASELINE
    outputs: tuple[Output, ...] = ()


@dataclass(frozen=True)
class Decision:
    to_state: str | None = None
    reason: str | None = None
    alert: str | None = None


def baseline_outputs(state: LaneState) -> tuple[Output, ...]:
    return tuple(
        item for item in state.outputs if item.tier == BASELINE and item.disposition in COUNTED_DISPOSITIONS
    )


def current_run(state: LaneState) -> tuple[Output, ...]:
    """Outputs this tier produced on its current model. A model change restarts the window."""

    run: list[Output] = []
    for item in reversed(state.outputs):
        if item.tier != state.name:
            continue
        if run and item.model != run[0].model:
            break
        run.append(item)
    return tuple(reversed(run))


def current_window(state: LaneState, config: RoutingConfig) -> tuple[Output, ...]:
    counted = [item for item in current_run(state) if item.disposition in COUNTED_DISPOSITIONS]
    return tuple(counted[-config.window_outputs :])


def _rejects(outputs: Sequence[Output]) -> int:
    return sum(item.disposition == REJECTED for item in outputs)


def _trip_reason(state: LaneState, config: RoutingConfig) -> str | None:
    window = current_window(state, config)
    if any(item.critical for item in window):
        return "CRITICAL"
    if _rejects(window) >= config.window_rejects:
        return "REJECT_WINDOW"
    if [item.disposition for item in current_run(state)[-2:]] == [SPAWN_FAILED, SPAWN_FAILED]:
        return "UNAVAILABLE"
    return None


def _next_tier(state: LaneState, tier_models: Mapping[str, str | None]) -> str | None:
    """Return the next tier up that is not just another name for the model that failed."""

    run = current_run(state)
    failed_model = run[-1].model if run else None
    for name in TIER_NAMES[TIER_NAMES.index(state.name) + 1 :]:
        if failed_model is None or tier_models.get(name) != failed_model:
            return name
    return None


def decide(
    state: LaneState,
    config: RoutingConfig,
    tier_models: Mapping[str, str | None],
) -> Decision:
    """Apply the owner's standing rule. Movement is only ever toward a stronger tier."""

    if state.name == BASELINE:
        outputs = baseline_outputs(state)[: config.baseline_outputs]
        if len(outputs) < config.baseline_outputs:
            return Decision()
        if any(item.critical for item in outputs):
            return Decision(HELD, "BASELINE_CRITICAL")
        if _rejects(outputs) >= config.window_rejects:
            return Decision(HELD, "BASELINE_REJECTS")
        return Decision(TIER_NAMES[0], "BASELINE_COMPLETE")
    if state.name not in TIER_NAMES:
        return Decision()
    reason = _trip_reason(state, config)
    if reason is None:
        return Decision()
    target = _next_tier(state, tier_models)
    if target is None:
        return Decision(reason=reason, alert="TOP_TIER_FAILING")
    return Decision(target, reason)


# --- Storage -------------------------------------------------------------------------------------


def _utc_now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prepare_database(root: Path) -> Path:
    """Create or verify the owner-only state directory and database file."""

    unsafe = OrchestratorError("LANE_STORE_UNSAFE", "The lane metrics store is not a private regular file.")
    directory = root / STATE_DIRECTORY
    try:
        directory.mkdir(mode=0o700, exist_ok=True)
        directory_fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as exc:
        raise unsafe from exc
    try:
        if os.fstat(directory_fd).st_uid != os.getuid():
            raise unsafe
        os.fchmod(directory_fd, 0o700)
        flags = os.O_RDWR | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC
        try:
            os.close(os.open(DATABASE_NAME, flags, 0o600, dir_fd=directory_fd))
        except FileExistsError:
            # Inspect by name only: closing a second descriptor would drop SQLite's POSIX locks.
            pass
        metadata = os.stat(DATABASE_NAME, dir_fd=directory_fd, follow_symlinks=False)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_nlink != 1 or metadata.st_uid != os.getuid():
            raise unsafe
        if stat.S_IMODE(metadata.st_mode) != 0o600:
            os.chmod(DATABASE_NAME, 0o600, dir_fd=directory_fd)
    except OSError as exc:
        raise unsafe from exc
    finally:
        os.close(directory_fd)
    return directory / DATABASE_NAME


@contextmanager
def _transaction(root: Path) -> Iterator[sqlite3.Connection]:
    """Open the store and hold one write transaction for the whole operation."""

    try:
        connection = sqlite3.connect(
            _prepare_database(root), isolation_level=None, timeout=BUSY_TIMEOUT_SECONDS
        )
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA journal_mode=DELETE")
            connection.execute("PRAGMA synchronous=FULL")
            connection.execute("BEGIN IMMEDIATE")
            try:
                version = connection.execute("PRAGMA user_version").fetchone()[0]
                if version == 0:
                    for statement in _SCHEMA:
                        connection.execute(statement)
                    connection.execute(f"PRAGMA user_version={SCHEMA_VERSION}")
                elif version != SCHEMA_VERSION:
                    raise OrchestratorError(
                        "LANE_STORE_VERSION", "The lane metrics store was written by a different version."
                    )
                yield connection
            except BaseException:
                if connection.in_transaction:
                    connection.execute("ROLLBACK")
                raise
            connection.execute("COMMIT")
        finally:
            connection.close()
    except sqlite3.Error as exc:
        raise OrchestratorError(
            "LANE_STORE_FAILED", "The lane metrics store could not be read or updated."
        ) from exc


def _replay(connection: sqlite3.Connection, lane: str) -> LaneState:
    state = LaneState()
    rows = connection.execute(
        """
        SELECT events.type, events.to_tier, events.reason, assignments.tier, assignments.expected_model
          FROM events LEFT JOIN assignments USING (assignment_id)
         WHERE events.lane = ? ORDER BY events.seq
        """,
        (lane,),
    )
    for row in rows:
        if row["type"] == EVENT_CLOSED:
            critical = row["reason"] == CRITICAL_MARK
            output = Output(
                row["tier"], row["expected_model"], REJECTED if critical else row["reason"], critical
            )
            state = LaneState(state.name, (*state.outputs, output))
        else:
            state = LaneState(row["to_tier"])
    return state


def _append_event(
    connection: sqlite3.Connection,
    lane: str,
    event_type: str,
    *,
    from_tier: str | None = None,
    to_tier: str | None = None,
    reason: str | None = None,
    assignment_id: str | None = None,
) -> None:
    connection.execute(
        "INSERT INTO events (at, lane, type, from_tier, to_tier, reason, assignment_id)"
        " VALUES (?, ?, ?, ?, ?, ?, ?)",
        (_utc_now(), lane, event_type, from_tier, to_tier, reason, assignment_id),
    )


def _open_assignment(connection: sqlite3.Connection, lane: str) -> sqlite3.Row | None:
    return connection.execute(
        "SELECT * FROM assignments WHERE lane = ? AND closed_at IS NULL", (lane,)
    ).fetchone()


# --- Usage capture -------------------------------------------------------------------------------


def _clean(value: object, pattern: re.Pattern[str], default: str) -> str:
    return value if isinstance(value, str) and pattern.fullmatch(value) else default


def record_hook_event(root: Path, payload: object) -> None:
    """Store the allowlisted fields of one Codex hook payload and ignore everything else."""

    if not isinstance(payload, dict):
        return
    event = payload.get("hook_event_name")
    agent_id = _clean(payload.get("agent_id"), IDENTIFIER_PATTERN, "")
    if event == "SubagentStart":
        agent_type = _clean(payload.get("agent_type"), IDENTIFIER_PATTERN, "")
        if agent_id and agent_type:
            with _transaction(root) as connection:
                # Agents are single-use. OR IGNORE plus the unique agent_id keeps a resumed agent
                # on its first assignment.
                connection.execute(
                    "UPDATE OR IGNORE assignments SET agent_id = ?"
                    " WHERE agent_name = ? AND closed_at IS NULL AND agent_id IS NULL",
                    (agent_id, agent_type),
                )
    elif event == "PostModelRequest":
        request_id = _clean(payload.get("request_id"), IDENTIFIER_PATTERN, "")
        attempt = payload.get("attempt_number")
        if not request_id or not _is_count(attempt):
            return
        usage = payload.get("token_usage")
        usage = usage if isinstance(usage, dict) else {}
        tokens = [usage.get(name) if _is_count(usage.get(name)) else None for name in TOKEN_COLUMNS]
        raw_type = payload.get("agent_type")
        if raw_type is None and not agent_id:
            agent_type = "root"
        else:
            agent_type = _clean(raw_type, IDENTIFIER_PATTERN, "unknown")
        with _transaction(root) as connection:
            connection.execute(
                f"""
                INSERT OR IGNORE INTO requests (
                    request_id, attempt_number, agent_id, agent_type, model, status, kind,
                    {", ".join(TOKEN_COLUMNS)}, recorded_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    request_id,
                    attempt,
                    agent_id or None,
                    agent_type,
                    _clean(payload.get("model"), MODEL_PATTERN, "unknown"),
                    _clean(payload.get("status"), LANE_PATTERN, "unknown"),
                    _clean(payload.get("kind"), LANE_PATTERN, "unknown"),
                    *tokens,
                    _utc_now(),
                ),
            )


# --- Commands ------------------------------------------------------------------------------------


def _baseline_summary(state: LaneState, config: RoutingConfig) -> dict[str, Any] | None:
    if state.name != BASELINE:
        return None
    outputs = baseline_outputs(state)
    return {
        "counted": len(outputs),
        "required": config.baseline_outputs,
        "rejected": _rejects(outputs),
        "critical": sum(item.critical for item in outputs),
        "complete": len(outputs) >= config.baseline_outputs,
    }


def _alerts(state: LaneState, config: RoutingConfig, tier_models: Mapping[str, str | None]) -> list[str]:
    if state.name == HELD:
        return ["LANE_HELD"]
    alert = decide(state, config, tier_models).alert
    return [alert] if alert else []


def _saved_tiers(root: Path) -> dict[str, TierModel | None]:
    """Return the saved tier models, or nothing when they are missing or unreadable."""

    try:
        return load_tier_models(root)
    except OrchestratorError:
        return {}


def _model_names(tiers: Mapping[str, TierModel | None]) -> dict[str, str | None]:
    return {name: None if item is None else item.model for name, item in tiers.items()}


@dataclass(frozen=True)
class Selection:
    tier: str
    agent_name: str
    expected_model: str | None = None
    warnings: tuple[str, ...] = ()


def _select_agent(
    root: Path,
    lane: str,
    state: LaneState,
    config: RoutingConfig,
    tiers: Mapping[str, TierModel | None],
) -> Selection:
    """Name the agent for the next output. Any doubt falls back to the main session's model."""

    if state.name == BASELINE and len(baseline_outputs(state)) < config.baseline_outputs:
        return Selection(BASELINE, lane)
    if state.name not in TIER_NAMES:
        return Selection(MAIN, lane)
    if state.name in tiers and tiers[state.name] is None:
        return Selection(MAIN, lane, warnings=("TIER_UNRESOLVED",))
    expected = tiers.get(state.name)
    if expected is None or not _agent_is_rendered(root, lane, state.name, expected):
        return Selection(MAIN, lane, warnings=("LANE_CONFIG_STALE",))
    return Selection(state.name, f"{lane}_{state.name}", expected.model)


def _apply_rule(
    connection: sqlite3.Connection,
    lane: str,
    state: LaneState,
    config: RoutingConfig,
    tier_models: Mapping[str, str | None],
    assignment_id: str | None = None,
) -> tuple[LaneState, dict[str, Any] | None]:
    """Record the move that the rule calls for, if any."""

    decision = decide(state, config, tier_models)
    if decision.to_state is None:
        return state, None
    _append_event(
        connection,
        lane,
        EVENT_MOVED,
        from_tier=state.name,
        to_tier=decision.to_state,
        reason=decision.reason,
        assignment_id=assignment_id,
    )
    moved = {"from": state.name, "to": decision.to_state, "reason": decision.reason}
    return _replay(connection, lane), moved


def lane_open(root: Path, *, lane: str) -> dict[str, Any]:
    """Open one assignment and name exactly the agent to spawn for it."""

    config = load_routing_config(root)
    critical_reasons = config.critical_reasons(lane)
    tiers = _saved_tiers(root)
    assignment_id = f"lane-{secrets.token_hex(8)}"
    with _transaction(root) as connection:
        if _open_assignment(connection, lane) is not None:
            raise OrchestratorError(
                "LANE_ASSIGNMENT_OPEN",
                "This lane already has an open assignment. Find it with lane-report and close it first; "
                "use ABANDONED if it never finished.",
            )
        state = _replay(connection, lane)
        moved = None
        if state.name == BASELINE:
            # A baseline that finished before routing was installed graduates here.
            state, moved = _apply_rule(connection, lane, state, config, _model_names(tiers))
        selected = _select_agent(root, lane, state, config, tiers)
        connection.execute(
            "INSERT INTO assignments (assignment_id, lane, tier, agent_name, expected_model, opened_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (
                assignment_id,
                lane,
                selected.tier,
                selected.agent_name,
                selected.expected_model,
                _utc_now(),
            ),
        )
    return {
        "ok": True,
        "assignment_id": assignment_id,
        "lane": lane,
        "state": state.name,
        "tier": selected.tier,
        "agent_name": selected.agent_name,
        "expected_model": selected.expected_model,
        "moved": moved,
        "critical_reasons": list(critical_reasons),
        "ordinary_reasons": list(ORDINARY_REJECT_REASONS),
        "baseline": _baseline_summary(state, config),
        "warnings": list(selected.warnings),
        "alerts": _alerts(state, config, _model_names(tiers)),
    }


def _assignment(connection: sqlite3.Connection, assignment_id: str) -> sqlite3.Row:
    row = connection.execute(
        "SELECT * FROM assignments WHERE assignment_id = ?", (assignment_id,)
    ).fetchone()
    if row is None:
        raise OrchestratorError("LANE_ASSIGNMENT_UNKNOWN", "No lane assignment has this ID.")
    return row


def _requests_for(connection: sqlite3.Connection, assignment: sqlite3.Row) -> list[sqlite3.Row]:
    if assignment["agent_id"] is None:
        return []
    return connection.execute(
        "SELECT * FROM requests WHERE agent_id = ?", (assignment["agent_id"],)
    ).fetchall()


def _tracking(assignment: sqlite3.Row, requests: Sequence[sqlite3.Row]) -> str:
    if not any(row["input_tokens"] is not None for row in requests):
        return "NO_USAGE" if assignment["disposition"] == SPAWN_FAILED else "UNTRACKED"
    expected = assignment["expected_model"]
    if expected is not None and any(row["model"] != expected for row in requests):
        return "MODEL_MISMATCH"
    return "TRACKED"


def _token_totals(requests: Sequence[sqlite3.Row]) -> dict[str, int]:
    return {name: sum(row[name] or 0 for row in requests) for name in TOKEN_COLUMNS}


def lane_close(
    root: Path,
    *,
    assignment_id: str,
    disposition: str,
    reason_code: str | None = None,
) -> dict[str, Any]:
    """Record root's verdict on one output, then apply the move-up rule."""

    config = load_routing_config(root)
    if disposition not in DISPOSITIONS:
        raise OrchestratorError("LANE_DISPOSITION_INVALID", "The disposition is not supported.")
    tier_models = _model_names(_saved_tiers(root))
    with _transaction(root) as connection:
        assignment = _assignment(connection, assignment_id)
        lane = assignment["lane"]
        if assignment["closed_at"] is not None:
            raise OrchestratorError(
                "LANE_ASSIGNMENT_CLOSED", "This lane assignment is already closed and cannot be changed."
            )
        critical_reasons = config.critical_reasons(lane)
        if reason_code is not None:
            if disposition != REJECTED:
                raise OrchestratorError("LANE_REASON_INVALID", "Only a REJECTED output takes a reason code.")
            allowed = (*critical_reasons, *ORDINARY_REJECT_REASONS)
            if reason_code not in allowed:
                raise OrchestratorError(
                    "LANE_REASON_INVALID", f"Unknown reason code. Use one of: {', '.join(allowed)}."
                )
        critical = reason_code in critical_reasons
        connection.execute(
            "UPDATE assignments SET closed_at = ?, disposition = ?, reason_code = ? WHERE assignment_id = ?",
            (_utc_now(), disposition, reason_code, assignment_id),
        )
        _append_event(
            connection,
            lane,
            EVENT_CLOSED,
            from_tier=assignment["tier"],
            reason=CRITICAL_MARK if critical else disposition,
            assignment_id=assignment_id,
        )
        state, moved = _apply_rule(
            connection, lane, _replay(connection, lane), config, tier_models, assignment_id
        )
        requests = _requests_for(connection, assignment)
        tracking = _tracking(_assignment(connection, assignment_id), requests)
    return {
        "ok": True,
        "assignment_id": assignment_id,
        "lane": lane,
        "tier": assignment["tier"],
        "disposition": disposition,
        "critical": critical,
        "tracking": tracking,
        "tokens": _token_totals(requests),
        "moved": moved,
        "next_state": state.name,
        "baseline": _baseline_summary(state, config),
        "alerts": _alerts(state, config, tier_models),
    }


def lane_link_finding(root: Path, *, assignment_id: str, finding_id: str) -> dict[str, Any]:
    """Link a validated finding to the accepted lane output that led to its experiment."""

    if IDENTIFIER_PATTERN.fullmatch(finding_id) is None:
        raise OrchestratorError("LANE_FINDING_INVALID", "The finding ID has an invalid format.")
    with _transaction(root) as connection:
        if _assignment(connection, assignment_id)["disposition"] != ACCEPTED:
            raise OrchestratorError(
                "LANE_FINDING_INVALID", "Only an ACCEPTED lane output can have led to a finding."
            )
        connection.execute(
            "INSERT OR IGNORE INTO findings (assignment_id, finding_id) VALUES (?, ?)",
            (assignment_id, finding_id),
        )
        linked = connection.execute(
            "SELECT COUNT(*) FROM findings WHERE assignment_id = ?", (assignment_id,)
        ).fetchone()[0]
    return {"ok": True, "assignment_id": assignment_id, "finding_id": finding_id, "linked_findings": linked}


def lane_set(root: Path, *, lane: str, tier: str, user_authorized: bool) -> dict[str, Any]:
    """Apply an explicit user override. This is the only way down and the only baseline rerun."""

    config = load_routing_config(root)
    config.critical_reasons(lane)
    if not user_authorized:
        raise OrchestratorError(
            "LANE_AUTHORIZATION_REQUIRED", "Setting a lane requires the user's explicit request."
        )
    if tier not in SETTABLE_STATES:
        raise OrchestratorError("LANE_TIER_INVALID", "The requested tier is not supported.")
    target = SETTABLE_STATES[tier]
    with _transaction(root) as connection:
        if _open_assignment(connection, lane) is not None:
            raise OrchestratorError(
                "LANE_ASSIGNMENT_OPEN", "Close this lane's open assignment before setting its tier."
            )
        previous = _replay(connection, lane).name
        _append_event(
            connection, lane, EVENT_SET, from_tier=previous, to_tier=target, reason="USER_AUTHORIZED"
        )
    return {"ok": True, "lane": lane, "previous_state": previous, "state": target}


# --- Reporting -----------------------------------------------------------------------------------


def format_credits(nanocredits: int) -> str:
    """Render an integer nanocredit amount as an exact decimal string."""

    whole, fraction = divmod(nanocredits, 10**9)
    return f"{whole}.{fraction:09d}"


def _nanocredits(requests: Sequence[sqlite3.Row], rates: Mapping[str, Rate]) -> int | None:
    """Price requests, or return None when any used model has no published rate."""

    total = 0
    for row in requests:
        if row["input_tokens"] is None:
            continue
        rate = rates.get(row["model"])
        if rate is None:
            return None
        cached = min(row["cached_input_tokens"] or 0, row["input_tokens"])
        total += (row["input_tokens"] - cached) * rate.input
        total += cached * rate.cached_input + (row["output_tokens"] or 0) * rate.output
    return total


def _credit_label(requests: Sequence[sqlite3.Row], rates: Mapping[str, Rate]) -> str:
    if not any(row["input_tokens"] is not None for row in requests):
        return "UNTRACKED"
    nanocredits = _nanocredits(requests, rates)
    return "UNPRICED" if nanocredits is None else format_credits(nanocredits)


def _tier_report(
    connection: sqlite3.Connection,
    assignments: Sequence[sqlite3.Row],
    rates: Mapping[str, Rate],
) -> dict[str, Any]:
    dispositions = [row["disposition"] for row in assignments]
    requests: list[sqlite3.Row] = []
    mismatched = untracked = tracked_accepted = 0
    for assignment in assignments:
        rows = _requests_for(connection, assignment)
        requests.extend(rows)
        tracking = _tracking(assignment, rows)
        mismatched += tracking == "MODEL_MISMATCH"
        if tracking == "UNTRACKED":
            untracked += assignment["disposition"] in COUNTED_DISPOSITIONS
        elif assignment["disposition"] == ACCEPTED:
            tracked_accepted += 1
    nanocredits = _nanocredits(requests, rates)
    placeholders = ",".join("?" * len(assignments))
    return {
        "accepted": dispositions.count(ACCEPTED),
        "rejected": dispositions.count(REJECTED),
        "abandoned": dispositions.count(ABANDONED),
        "spawn_failed": dispositions.count(SPAWN_FAILED),
        "untracked_outputs": untracked,
        "model_mismatches": mismatched,
        "models": sorted({row["model"] for row in requests}),
        "tokens": _token_totals(requests),
        "credits": _credit_label(requests, rates),
        # Both ratios use tracked outputs only, so a gap in tracking cannot make a lane look cheap.
        "credits_per_accepted_output": (
            format_credits(nanocredits // tracked_accepted) if nanocredits and tracked_accepted else None
        ),
        "accepted_outputs_per_credit": (
            format_credits(tracked_accepted * 10**18 // nanocredits)
            if nanocredits and tracked_accepted
            else None
        ),
        "linked_findings_informational": connection.execute(
            f"SELECT COUNT(DISTINCT finding_id) FROM findings WHERE assignment_id IN ({placeholders})",
            [row["assignment_id"] for row in assignments],
        ).fetchone()[0],
    }


def lane_report(root: Path, *, lane: str | None = None) -> dict[str, Any]:
    """Summarize state, yield, and moves per lane, plus where all recorded spend went."""

    config = load_routing_config(root)
    rates = load_rates(root)
    tiers = _saved_tiers(root)
    if lane is not None:
        config.critical_reasons(lane)
    lanes: dict[str, Any] = {}
    with _transaction(root) as connection:
        for name in [lane] if lane is not None else sorted(config.lanes):
            state = _replay(connection, name)
            window = current_window(state, config) if state.name in TIER_NAMES else None
            closed: dict[str, list[sqlite3.Row]] = {}
            for row in connection.execute(
                "SELECT * FROM assignments WHERE lane = ? AND closed_at IS NOT NULL ORDER BY opened_at",
                (name,),
            ).fetchall():
                closed.setdefault(row["tier"], []).append(row)
            pending = _open_assignment(connection, name)
            lanes[name] = {
                "state": state.name,
                "alerts": _alerts(state, config, _model_names(tiers)),
                "baseline": _baseline_summary(state, config),
                "window": None if window is None else {"outputs": len(window), "rejected": _rejects(window)},
                "open_assignment": None
                if pending is None
                else {key: pending[key] for key in ("assignment_id", "agent_name", "opened_at")},
                "tiers": {
                    tier: _tier_report(connection, closed[tier], rates)
                    for tier in (BASELINE, MAIN, *TIER_NAMES)
                    if tier in closed
                },
                "moves": [
                    dict(row)
                    for row in connection.execute(
                        "SELECT at, type, from_tier, to_tier, reason FROM events"
                        " WHERE lane = ? AND type != ? ORDER BY seq",
                        (name, EVENT_CLOSED),
                    )
                ],
            }
        spend: dict[tuple[str, str], list[sqlite3.Row]] = {}
        for row in connection.execute("SELECT * FROM requests ORDER BY agent_type, model").fetchall():
            spend.setdefault((row["agent_type"], row["model"]), []).append(row)
    return {
        "ok": True,
        "tier_models": {name: None if item is None else asdict(item) for name, item in tiers.items()},
        "lanes": lanes,
        "spend_by_agent": [
            {
                "agent_type": agent_type,
                "model": model,
                "requests": len({row["request_id"] for row in rows}),
                "tokens": _token_totals(rows),
                "credits": _credit_label(rows, rates),
            }
            for (agent_type, model), rows in spend.items()
        ],
    }
