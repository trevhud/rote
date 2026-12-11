"""Empirical eval mode: run both sides for real and measure.

Phase 1 (:mod:`rote.eval.estimate`) predicts; this module verifies.
``rote eval --run`` executes the source skill as raw agent
instructions K times (via ``claude -p``, subscription-billed, same
env rules as :class:`rote.compiler.drivers.claude.ClaudeDriver`) and
the emitted pipeline K times (python-adapter script or DBOS app), then
reports measured wall clock, token usage, notional cost, and output
agreement across trials.

Measurement honesty rules, same spirit as the static side:

* The skill side's ``total_cost_usd`` is Claude Code's list-price
  notional even on subscription auth — labeled as such.
* The pipeline side's LLM usage is *measured*, not estimated: emitted
  signature modules append real per-call token usage to
  ``$ROTE_USAGE_LOG`` (see ``rote.adapters._py_common``).
* Agreement is exact-match on canonicalized JSON — no LLM judging the
  LLM in v1. Divergent runs are reported per-field, not averaged away.
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from statistics import mean
from typing import TYPE_CHECKING, Any

from rote._dbos import dbos_system_database_url as _dbos_system_database_url
from rote.eval.gate_server import GATE_SERVER, GATE_TOOL
from rote.eval.pricing import PricingCatalog
from rote.eval.priors import Priors
from rote.extras import dependency_hint, missing_module_in
from rote.inference import CLI_CONTEXT_ISOLATION_FLAGS, build_subscription_env
from rote.ir import NodeKind, Pipeline
from rote.xdg import data_home

if TYPE_CHECKING:
    from rote.mcp.parked import ParkWatchFactory

RESULT_FILENAME = "result.json"
MCP_CONFIG_FILENAME = "mcp-config.json"

#: The built-in tools a skill run has, and the only ones: read the skill
#: and its references, write ``result.json``. Nothing that runs code or
#: reaches the network (no Bash, WebSearch, WebFetch), so the MCP gate is
#: the run's only way out. Passed as ``--tools``, which removes every other
#: built-in from the model's context, not just from its permissions.
SKILL_RUN_TOOLS = ("Read", "Write", "Edit", "Glob", "Grep")

#: Characters a permission rule's path reads as a pattern, or that end the
#: rule early: ``--allowedTools`` splits on commas and whitespace outside a
#: rule's parentheses, so a ``)`` in the path can close the rule and leave a
#: bare, unscoped ``Read``. A skill dir holding one cannot be scoped exactly,
#: so it is refused, never widened. A plain space is kept: a probe on Claude
#: Code 2.1.308 scoped a dir with a space in its name correctly, and refusing
#: it would refuse common paths. Other whitespace (tab, newline) is refused.
_RULE_PATTERN_CHARS = frozenset("*?[]{}!\\,()\t\n\r\v\f")


def skill_run_file_rules(skill_dir: Path) -> list[str]:
    """What the built-in tools may do without asking: the cwd and the skill.

    Reads are scoped, not open: a third-party SKILL.md can tell the agent to
    read ``~/.ssh`` or a token store and send the secret out as the argument
    of a read-only MCP tool (a search query, a repository name). Measured on
    Claude Code 2.1.308 under ``dontAsk``: a bare ``Read,Glob,Grep`` let all
    three reach a directory outside the run; ``Read(./**)`` plus
    ``Read(//<skill dir>/**)`` lets SKILL.md, references/, and Glob and Grep
    inside the skill through, and denies all three outside.

    * ``Read(path)`` rules are what Glob and Grep are checked against too; a
      ``Glob(path)`` or ``Grep(path)`` rule is accepted and never matches,
      and a bare ``Glob`` / ``Grep`` would allow them anywhere.
    * ``Edit(path)`` covers Write as well (a ``Write(path)`` rule never
      matches), so writes stay under the run's own temp cwd.
    * ``./**`` is anchored at the cwd, ``//`` starts an absolute path.
    """
    resolved = skill_dir.resolve()
    if _RULE_PATTERN_CHARS & set(str(resolved)):
        raise EmpiricalError(
            f"cannot scope a skill run's reads to {resolved}: the path holds a "
            "character permission rules read as a pattern. Move or rename the skill dir"
        )
    return ["Read(./**)", f"Read(/{resolved.as_posix()}/**)", "Edit(./**)"]


def skill_run_isolation_args(
    workdir: Path,
    skill_dir: Path,
    mcp_servers: Mapping[str, Mapping[str, Any]] | None,
    allowed_mcp_tools: Sequence[str],
    denied_mcp_tools: Sequence[str] = (),
    extra_tools: Sequence[str] = (),
) -> list[str]:
    """The ``claude -p`` flags that keep a skill run inside rote's gate.

    ``extra_tools`` loads more built-ins than :data:`SKILL_RUN_TOOLS` into the
    model's context. Loaded is not allowed: under ``dontAsk`` a tool runs
    only where ``allowed_mcp_tools`` names a rule for it. ``rote eval --run
    --runtime skill`` loads Bash on both sides this way, as a real Claude
    Code session does, and allows it only for ``rote skill run <name>``.

    One function for every skill run (``rote run <skill>``, the baseline,
    ``rote eval --run``, the bench's fidelity references), because each
    flag closes a hole a real run went through:

    * :data:`rote.inference.CLI_CONTEXT_ISOLATION_FLAGS`: the user's
      settings, hooks, plugins, CLAUDE.md and permission mode stay out
      (a ``defaultMode: auto`` in them approved calls the allowlist did not
      name), and ``--strict-mcp-config`` is ALWAYS on, with an empty
      ``--mcp-config`` when nothing is wired. Without it an empty registry
      meant the run saw every MCP server the user has in Claude Code,
      work servers and claude.ai connectors included.
    * ``--permission-mode dontAsk``: anything ``--allowedTools`` does not
      name is denied, not prompted (``-p`` cannot prompt) or classified.
      ``--allowedTools`` alone only pre-approves; it denies nothing.
    * ``--disallowedTools``: the wired servers' tools the read-only gate
      excludes. ``dontAsk`` already denies them; a deny rule also takes
      them out of the model's context, so it never plans around them.
    * :func:`skill_run_file_rules`: file access only in the cwd and the
      skill dir, so nothing else on the machine can become a tool argument.
    """
    config_path = workdir / MCP_CONFIG_FILENAME
    config_path.write_text(
        json.dumps({"mcpServers": dict(mcp_servers or {})}, indent=2), encoding="utf-8"
    )
    args = [
        *CLI_CONTEXT_ISOLATION_FLAGS,
        "--mcp-config",
        str(config_path),
        "--tools",
        ",".join(dict.fromkeys([*SKILL_RUN_TOOLS, *extra_tools])),
        "--permission-mode",
        "dontAsk",
        "--allowedTools",
        ",".join([*skill_run_file_rules(skill_dir), *allowed_mcp_tools]),
    ]
    if denied_mcp_tools:
        args += ["--disallowedTools", ",".join(denied_mcp_tools)]
    return args


def permission_denials(meta: Mapping[str, Any]) -> tuple[str, ...]:
    """The tools the run tried and the gate refused, from the result envelope."""
    denials = meta.get("permission_denials")
    if not isinstance(denials, list):
        return ()
    return tuple(str(d["tool_name"]) for d in denials if isinstance(d, dict) and d.get("tool_name"))


# IR transport values → Claude Code mcp-config `type` values. The CLI
# spells Streamable HTTP as plain "http" (verified against the current
# docs at code.claude.com/docs/en/mcp — July 2026, CLI v2.1.205).
_TRANSPORT_TO_MCP_TYPE = {"streamable-http": "http", "sse": "sse"}


class EmpiricalError(RuntimeError):
    """A trial could not be started (misconfiguration, missing deps)."""


#: How much of a failed process's output an error message carries.
FAILURE_EXCERPT_CHARS = 1500

#: A JS error header line, ``Error: ...`` or ``NonRetryableError: ...``,
#: which a Node stack prints before its ``    at ...`` frames.
_NODE_ERROR_HEADER = re.compile(r"^(?:[A-Z]\w*)?Error: .+$", re.MULTILINE)


#: The prefix an emitted app puts on a usage error (bad input) before
#: exiting 2. See ``rote.adapters._py_common.cli_input_check``.
USAGE_ERROR_PREFIX = "error: "


def usage_error(output: str) -> str | None:
    """An emitted app's own one-line error (a bad input, a missing MCP
    endpoint, a write refused by a read-only run), without its prefix.

    The app prints it on its own line and exits 2. It already says what to
    fix, so it replaces the whole failure message: the runtime's log lines
    are noise, and temporal (in-process) reports the same error as one
    line too. It is the last such line, not the last line: a DBOS child
    workflow still finishing when the app shuts down logs after it.
    """
    for line in reversed(output.strip().splitlines()):
        if line.startswith(USAGE_ERROR_PREFIX):
            return line[len(USAGE_ERROR_PREFIX) :]
    return None


def failure_excerpt(stderr: str, stdout: str = "", limit: int = FAILURE_EXCERPT_CHARS) -> str:
    """The useful part of a failed process's output, for an error message.

    That is the END: a Python traceback, a DBOS retry exhaustion, or a
    Node stack all finish with the exception that killed the process,
    and runtime log lines pile up in front of it. A head slice of the
    same output showed a newcomer DBOS's startup banner cut off
    mid-word and hid the ``NotImplementedError`` entirely. When the tail
    is a ``ModuleNotFoundError`` for a module one of rote's extras
    provides, the install hint is appended.
    """
    text = (stderr or stdout).strip()
    if len(text) > limit:
        cut = text[-limit:]
        newline = cut.find("\n")
        if 0 <= newline < len(cut) - 1:
            cut = cut[newline + 1 :]
        omitted = f"[... {len(text) - len(cut)} earlier characters omitted ...]"
        # A Node error prints its message FIRST and the stack after it, so
        # a long stack pushes the message out of the tail. Keep the last
        # `Name: message` header line when the tail lost it.
        headers = _NODE_ERROR_HEADER.findall(text)
        if headers and headers[-1] not in cut:
            text = f"{headers[-1]}\n{omitted}\n{cut}"
        else:
            text = f"{omitted}\n{cut}"
    missing = missing_module_in(stderr or stdout)
    if missing is not None:
        text += f"\nhint: the app imports {dependency_hint(missing)}"
    return text


# ───────── MCP auto-wiring ─────────


def mcp_servers_for_pipeline(pipeline: Pipeline) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Build the ``claude -p`` MCP server config from the pipeline's bindings.

    The compiled pipeline's ``mcp:`` bindings name exactly the servers the
    source skill uses, so wiring them into the skill trial makes the
    "before" measurement representative: the agent pulls real data over the
    same tools instead of erroring out or improvising. URL resolution is
    the one rote-wide rule — an explicit ``mcp.url`` wins, else the rote
    registry entry (``rote mcp add``), else ``ROTE_MCP_<SERVER>_URL``.

    Auth rides along: a registry entry with static headers contributes a
    ``headers`` block verbatim; a server the user has logged into
    (``rote mcp login``) contributes a ``headersHelper`` invoking
    ``rote mcp headers`` through the current interpreter — Claude Code
    re-runs the helper per connection and once more on a 401, so tokens
    refresh mid-run on long trials instead of expiring under the agent.

    Returns ``(mcp_servers, missing)``: the ``mcpServers`` mapping for the
    config file, and the servers the pipeline binds that could not be
    resolved to an endpoint (a trial run without them is flagged
    unrepresentative rather than silently measured).
    """
    from rote.mcp import access_token_state, load_registry, read_token_file
    from rote.mcp.registry import has_references

    registry = load_registry()
    servers: dict[str, dict[str, Any]] = {}
    missing: list[str] = []
    for node in pipeline.nodes:
        if node.mcp is None or node.mcp.server in servers or node.mcp.server in missing:
            continue
        binding = node.mcp
        entry = registry.servers.get(binding.server)
        url = (
            binding.url
            or (entry.url if entry is not None else None)
            or os.environ.get(f"ROTE_MCP_{binding.server.upper()}_URL")
        )
        if not url:
            missing.append(binding.server)
            continue
        config: dict[str, Any] = {
            "type": _TRANSPORT_TO_MCP_TYPE[binding.transport],
            "url": url,
        }
        if entry is not None and entry.headers and not has_references(entry.headers):
            config["headers"] = dict(entry.headers)
        elif entry is not None and entry.headers:
            # Filled when the client connects (the runtime helpers' rule).
            config["headersHelper"] = (
                f"{shlex.quote(sys.executable)} -m rote mcp headers {shlex.quote(binding.server)}"
            )
        else:
            doc = read_token_file(binding.server)
            if doc is not None and access_token_state(doc)[0] is not None:
                config["headersHelper"] = (
                    f"{shlex.quote(sys.executable)} -m rote mcp headers "
                    f"{shlex.quote(binding.server)}"
                )
        servers[binding.server] = config
    return servers, missing


def min_expected_turns_for(pipeline: Pipeline) -> int:
    """The floor below which a skill run cannot have done the work.

    Each ``external_call`` node is a data pull the source skill also
    performs; an agent run with fewer turns than data pulls necessarily
    skipped sources (auth failure, refusal, early error) and would poison
    the calibration corpus if fitted as a real measurement.
    """
    pulls = sum(1 for n in pipeline.nodes if n.kind is NodeKind.EXTERNAL_CALL)
    return max(3, pulls)


@dataclass(frozen=True)
class MeasuredRun:
    """One executed trial, either side."""

    wall_seconds: float
    output: dict[str, Any] | None
    error: str | None = None
    # Agent (skill) side:
    turns: int | None = None
    cost_usd: float | None = None
    input_tokens: int | None = None
    cache_read_tokens: int | None = None
    cache_creation_tokens: int | None = None
    output_tokens: int | None = None
    model: str | None = None
    # Pipeline side (from the emitted $ROTE_USAGE_LOG hook):
    judge_usage: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    flags: tuple[str, ...] = ()
    """Reliability flags: why this run should not calibrate priors.
    ``errored`` / ``hit_max_turns`` (truncated — its cost is a floor, not
    a measurement) / ``suspiciously_few_turns`` (fewer turns than the
    pipeline has data pulls — the agent never did the work) /
    ``missing_mcp_servers`` (the skill's tools weren't all available)."""
    #: Skill side: ``{server: why}`` for each MCP server the skill names that
    #: the run never called (not registered, excluded by the gate, or
    #: simply not reached). A run without them did a different task, often
    #: on data the agent substituted.
    missing_mcp_servers: Mapping[str, str] = field(default_factory=dict)
    #: Skill side: tools the run reached for and the gate refused
    #: (Claude Code's ``permission_denials``), one entry per refusal.
    denied_tools: tuple[str, ...] = ()
    #: Skill side: which CLI ran the skill (``claude`` or ``codex``). A
    #: Codex run is on the user's plan, so it has no dollar figure: its
    #: ``cost_usd`` stays None, never zero.
    agent: str = "claude"

    @property
    def succeeded(self) -> bool:
        return self.error is None

    @property
    def representative(self) -> bool:
        """Safe to fit priors from: succeeded and nothing flagged."""
        return self.succeeded and not self.flags


# ───────── Skill (before) trials ─────────


#: What a skill run is told about its gates. One wording for ``rote run
#: <skill> --signal`` and the compile bench's fidelity references, so the
#: two prompts a side-by-side demo compares are byte-identical. The answers
#: themselves are not in it: the agent gets each one from ``ask_person``
#: (:mod:`rote.eval.gate_server`) when it reaches the gate, as a person
#: would answer then and not before.
GATE_INSTRUCTIONS = (
    f"`{GATE_TOOL}` (server `{GATE_SERVER}`) is the person at this skill's own "
    "review or approval steps: the steps where the skill hands its work to "
    "someone to approve, decide or supply input before it goes on. When the "
    "skill reaches one of those steps, call it with what you would ask, and "
    "continue with its answer. Do not ask in text, do not wait, and do not "
    "call it before the skill reaches that step. It is for nothing else: when "
    "the skill says to stop because information is missing or invalid (ask "
    "someone for a rate, a file, a fix), stop as the skill says and report "
    "why. Do not call it for that."
)


def gate_answers_server(answers: Sequence[Any], work: Path) -> tuple[dict[str, Any], str]:
    """The MCP config entry that serves ``answers`` to a skill run, and its tool id.

    A stdio server the agent's MCP client launches (:mod:`rote.eval.gate_server`),
    logging each ask to ``work/calls.jsonl``, the file the bench's fixture
    servers log to, so asks and reads interleave in call order.
    """
    work.mkdir(parents=True, exist_ok=True)
    answers_file = work / "gate-answers.json"
    answers_file.write_text(json.dumps(list(answers)), encoding="utf-8")
    entry = {
        "type": "stdio",
        "command": sys.executable,
        "args": ["-m", "rote.eval.gate_server", str(answers_file), str(work / "calls.jsonl")],
    }
    return entry, f"mcp__{GATE_SERVER}__{GATE_TOOL}"


def split_task(pipeline: Pipeline, task: Any) -> tuple[Any, dict[str, Any]]:
    """``(input, signals)`` from ``rote eval --run``'s task file.

    Envelope form: ``{"input": {...}, "signals": {...}}``. An explicit
    ``signals`` key always means the envelope; otherwise ``input`` reads as
    the envelope only when the pipeline's declared input contract has no
    field of that name, since a payload may legitimately have one."""
    declared = set(pipeline.input.required) | set(pipeline.input.optional)
    if pipeline.input.input_schema is not None:
        props = pipeline.input.input_schema.get("properties")
        if isinstance(props, dict):
            declared |= set(props.keys())
    is_envelope = (
        isinstance(task, dict)
        and "input" in task
        and set(task) <= {"input", "signals"}
        and ("signals" in task or "input" not in declared)
    )
    if is_envelope:
        return task["input"], dict(task.get("signals") or {})
    return task, {}


def _skill_prompt(
    skill_dir: Path,
    input_payload: dict[str, Any],
    output_fields: list[str] | None,
    extra_instructions: str | None = None,
) -> str:
    skill_md = (skill_dir / "SKILL.md").read_text(encoding="utf-8")
    fields_clause = (
        " containing at least the fields: " + ", ".join(f"`{f}`" for f in output_fields)
        if output_fields
        else ""
    )
    return (
        "You are executing a skill exactly as written, as a background "
        "job. Do not ask the user anything; make reasonable choices and "
        "proceed.\n\n"
        "The skill definition:\n\n"
        "<skill>\n"
        f"{skill_md}\n"
        "</skill>\n\n"
        f"Reference files live under {skill_dir} — read them with the "
        "Read tool exactly when the skill directs you to.\n\n"
        "Execute the skill now for this input:\n\n"
        f"```json\n{json.dumps(input_payload, indent=2)}\n```\n\n"
        + (f"{extra_instructions}\n\n" if extra_instructions else "")
        + "When the skill is complete, write your final structured result "
        f"as a single JSON object to a file named {RESULT_FILENAME} in "
        f"the current working directory{fields_clause}. Write nothing "
        "else to that file."
    )


def run_skill_trial(
    skill_dir: str | Path,
    input_payload: dict[str, Any],
    *,
    model: str | None,
    max_turns: int = 60,
    executable: str = "claude",
    timeout_seconds: float = 1800.0,
    output_fields: list[str] | None = None,
    mcp_servers: dict[str, dict[str, Any]] | None = None,
    missing_mcp_servers: list[str] | None = None,
    min_expected_turns: int | None = None,
    agent: str = "claude",
) -> MeasuredRun:
    """Run the raw skill once under ``claude -p`` and measure it.

    With ``agent="codex"`` it runs under ``codex exec`` on the user's Codex
    login instead, through the baseline's Codex trial
    (:func:`rote.eval.baseline._codex_trial`), with the same servers wired and
    the same wholesale allowlist.

    Billing follows the ClaudeDriver rules: API-key env vars are
    scrubbed so the run uses the subscription OAuth session, and the
    reported ``total_cost_usd`` is Claude Code's list-price notional.

    ``mcp_servers`` (from :func:`mcp_servers_for_pipeline`) is written to
    a config file and passed via ``--mcp-config`` under
    :func:`skill_run_isolation_args` (strict even when empty), so the trial
    exercises exactly the pipeline-declared servers, never whatever happens
    to be configured on the host. Each wired
    server's tools are allowlisted wholesale (``mcp__<server>__*``): the
    skill may legitimately use more of a server's tools than the pipeline
    binds. ``missing_mcp_servers`` and ``min_expected_turns`` feed the
    reliability flags on the returned run.
    """
    skill_path = Path(skill_dir).resolve()
    if not (skill_path / "SKILL.md").is_file():
        raise EmpiricalError(f"{skill_path} does not contain a SKILL.md")
    if agent == "codex":
        from rote.eval.baseline import _codex_trial

        run, _, _ = _codex_trial(
            skill_path,
            _skill_prompt(skill_path, input_payload, output_fields),
            model=model or None,
            mcp_tool_ids=[f"mcp__{name}__*" for name in sorted(mcp_servers or {})],
            mcp_servers=dict(mcp_servers or {}),
            servers_skipped={
                name: "the pipeline binds it, and no endpoint resolves"
                for name in missing_mcp_servers or ()
            },
            timeout_seconds=timeout_seconds,
            min_expected_turns=min_expected_turns,
        )
        return run
    if agent != "claude":
        raise EmpiricalError(f"no skill-run lane named {agent!r} (claude or codex)")
    if shutil.which(executable) is None:
        raise EmpiricalError(
            f"`{executable}` CLI not found — install Claude Code or pass a different executable"
        )

    prompt = _skill_prompt(skill_path, input_payload, output_fields)
    with tempfile.TemporaryDirectory(prefix="rote-eval-skill-") as workdir_str:
        workdir = Path(workdir_str)
        args = [
            executable,
            "-p",
            prompt,
            *(["--model", model] if model else []),
            "--add-dir",
            str(skill_path),
            *skill_run_isolation_args(
                workdir,
                skill_path,
                mcp_servers,
                [f"mcp__{name}__*" for name in sorted(mcp_servers or {})],
            ),
            "--output-format",
            "json",
            "--max-turns",
            str(max_turns),
        ]
        started = time.monotonic()
        try:
            proc = subprocess.run(
                args,
                cwd=workdir,
                env=build_subscription_env(),
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired:
            return MeasuredRun(
                wall_seconds=time.monotonic() - started,
                output=None,
                error=f"timed out after {timeout_seconds:g}s",
                model=model,
                flags=_reliability_flags(
                    error="timeout",
                    subtype=None,
                    turns=None,
                    min_expected_turns=min_expected_turns,
                    missing_mcp_servers=missing_mcp_servers,
                ),
            )
        wall = time.monotonic() - started

        result_path = workdir / RESULT_FILENAME
        output: dict[str, Any] | None = None
        parse_error: str | None = f"agent did not write {RESULT_FILENAME}"
        if result_path.is_file():
            try:
                loaded = json.loads(result_path.read_text(encoding="utf-8"))
                output = loaded if isinstance(loaded, dict) else {"result": loaded}
                parse_error = None
            except json.JSONDecodeError as e:
                parse_error = f"{RESULT_FILENAME} was not valid JSON: {e}"

    meta: dict[str, Any] = {}
    # A malformed stdout costs us metadata, not the trial itself —
    # result.json is the deliverable.
    with contextlib.suppress(json.JSONDecodeError):
        meta = json.loads(proc.stdout)

    usage = meta.get("usage") or {}
    error: str | None = None
    if proc.returncode != 0 and output is None:
        error = f"claude exited {proc.returncode}: {failure_excerpt(proc.stderr, proc.stdout)}"
    elif output is None:
        error = parse_error
    turns = meta.get("num_turns")
    return MeasuredRun(
        wall_seconds=wall,
        output=output,
        error=error,
        turns=turns,
        cost_usd=meta.get("total_cost_usd"),
        input_tokens=usage.get("input_tokens"),
        cache_read_tokens=usage.get("cache_read_input_tokens"),
        cache_creation_tokens=usage.get("cache_creation_input_tokens"),
        output_tokens=usage.get("output_tokens"),
        model=model,
        flags=_reliability_flags(
            error=error,
            subtype=meta.get("subtype"),
            turns=turns,
            min_expected_turns=min_expected_turns,
            missing_mcp_servers=missing_mcp_servers,
        ),
        missing_mcp_servers={
            s: f"the pipeline binds it and no endpoint resolves (set ROTE_MCP_{s.upper()}_URL)"
            for s in missing_mcp_servers or ()
        },
        denied_tools=permission_denials(meta),
    )


def _reliability_flags(
    *,
    error: str | None,
    subtype: str | None,
    turns: int | None,
    min_expected_turns: int | None,
    missing_mcp_servers: list[str] | None,
) -> tuple[str, ...]:
    """Why a run must not calibrate priors (empty = representative).

    Flags are additive and deliberately structural — no LLM judges the
    run. A truncated run's cost is a floor, not a measurement; a run
    with fewer turns than the pipeline has data pulls never did the
    work; a run whose skill lacked its tools measured a different task.
    """
    flags: list[str] = []
    if error is not None:
        flags.append("errored")
    if subtype == "error_max_turns":
        flags.append("hit_max_turns")
    if (
        min_expected_turns is not None
        and turns is not None
        and turns < min_expected_turns
        and subtype != "error_max_turns"
    ):
        flags.append("suspiciously_few_turns")
    if missing_mcp_servers:
        flags.append("missing_mcp_servers")
    return tuple(flags)


# ───────── Pipeline (after) trials ─────────


# _dbos_system_database_url (imported at top from rote._dbos) resolves the
# system database URL a spawned DBOS app will actually use — shared with
# the MCP auth-release path, which needs the identical resolution.


def _wait_for_workflow_id(stderr_path: Path, proc: subprocess.Popen[Any], deadline: float) -> str:
    """Poll the app's stderr file for the ``workflow started: <id>`` line."""
    marker = "workflow started: "
    while time.monotonic() < deadline:
        text = stderr_path.read_text(encoding="utf-8", errors="replace")
        for line in text.splitlines():
            if line.startswith(marker):
                return line[len(marker) :].strip()
        if proc.poll() is not None:
            usage = usage_error(text)
            if usage is not None:
                raise EmpiricalError(usage)
            raise EmpiricalError(
                f"DBOS app exited (code {proc.returncode}) before starting "
                f"a workflow:\n{failure_excerpt(text)}"
            )
        time.sleep(0.2)
    raise EmpiricalError("timed out waiting for the DBOS app to report a workflow id")


def _send_dbos_signals(system_database_url: str, workflow_id: str, signals: dict[str, Any]) -> None:
    try:
        from dbos import DBOSClient
    except ImportError as e:
        raise EmpiricalError(f"signaling a gated pipeline needs {dependency_hint('dbos')}") from e
    client = DBOSClient(system_database_url=system_database_url)
    # DBOS notifications persist per-topic, so sending before the
    # workflow reaches its recv() is safe — the gate picks the payload
    # up when it parks (empirically validated in tests/test_dbos_e2e.py).
    for signal, payload in signals.items():
        client.send(workflow_id, payload, topic=signal)


def run_pipeline_trial(
    app_dir: str | Path,
    input_payload: dict[str, Any],
    *,
    signals: dict[str, Any] | None = None,
    python_executable: str | None = None,
    timeout_seconds: float = 600.0,
    park_watch: ParkWatchFactory | None = None,
    extra_env: dict[str, str] | None = None,
    base_env: Mapping[str, str] | None = None,
) -> MeasuredRun:
    """Run the emitted pipeline once and measure it.

    ``app_dir`` is an emitted runtime directory: the python adapter's
    plain script or a DBOS app (detected by ``dbos-config.yaml``). For
    gated DBOS pipelines, ``signals`` maps each gate's signal name to
    its resume payload — delivered cross-process via ``DBOSClient``
    against the app's SQLite system database. Real judge usage is
    captured via the emitted ``$ROTE_USAGE_LOG`` hook. ``park_watch``
    (``rote run``) builds an :class:`rote.mcp.parked.AuthParkWatcher`
    that reports and resolves MCP auth parks of a DBOS app while it runs.
    ``extra_env`` is laid over the inherited environment for this run only
    (the compile bench points ``ROTE_MCP_<SERVER>_URL`` at fixture servers
    per case, from concurrent threads, so it cannot touch ``os.environ``).
    ``base_env`` replaces the inherited environment (the fidelity bench
    passes an allowlist, so a pipeline never sees the user's vendor
    credentials).
    """
    from rote.mcp.parked import DbosAuthChannel, wait_for_exit, watches_park

    app_path = Path(app_dir).resolve()
    main_py = app_path / "main.py"
    if not main_py.is_file():
        raise EmpiricalError(f"{app_path} has no main.py — pass an emitted runtime directory")
    python = python_executable or sys.executable
    is_dbos = (app_path / "dbos-config.yaml").is_file()
    if signals and not is_dbos:
        raise EmpiricalError(
            "signals were provided but the app is not a DBOS app — the plain "
            "python runtime cannot park on HITL gates"
        )

    with tempfile.TemporaryDirectory(prefix="rote-eval-pipeline-") as workdir_str:
        workdir = Path(workdir_str)
        usage_log = workdir / "usage.jsonl"
        # Unlike the skill side, the pipeline subprocess keeps the full
        # environment: emitted judges construct anthropic.Anthropic() /
        # openai.OpenAI() directly and NEED their API keys. Only the
        # `claude -p` spawn scrubs keys (subscription billing).
        env = dict(os.environ if base_env is None else base_env)
        env.update(extra_env or {})
        env["ROTE_USAGE_LOG"] = str(usage_log)
        args = [python, str(main_py), json.dumps(input_payload)]

        stdout_path = workdir / "stdout.txt"
        stderr_path = workdir / "stderr.txt"
        started = time.monotonic()
        with (
            stdout_path.open("w", encoding="utf-8") as out_f,
            stderr_path.open("w", encoding="utf-8") as err_f,
        ):
            proc = subprocess.Popen(
                args, cwd=app_path, env=env, stdout=out_f, stderr=err_f, text=True
            )
            watcher = (
                park_watch(DbosAuthChannel(_dbos_system_database_url(app_path), stderr_path))
                if park_watch is not None and is_dbos and watches_park(app_path)
                else None
            )
            try:
                if is_dbos and signals:
                    workflow_id = _wait_for_workflow_id(
                        stderr_path, proc, deadline=started + min(60.0, timeout_seconds)
                    )
                    _send_dbos_signals(_dbos_system_database_url(app_path), workflow_id, signals)
                wait_for_exit(proc, deadline=started + timeout_seconds, watcher=watcher)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
                return MeasuredRun(
                    wall_seconds=time.monotonic() - started,
                    output=None,
                    error=f"timed out after {timeout_seconds:g}s",
                )
            except BaseException:
                # Signal delivery / id-harvest failures must not orphan
                # the child — a gated DBOS app parked on recv() with no
                # signal coming would otherwise live until its IR gate
                # timeout (hours to days).
                proc.kill()
                proc.wait()
                raise
            finally:
                if watcher is not None:
                    watcher.close()
        wall = time.monotonic() - started

        stdout = stdout_path.read_text(encoding="utf-8", errors="replace")
        stderr = stderr_path.read_text(encoding="utf-8", errors="replace")
        usage_rows: list[dict[str, Any]] = []
        if usage_log.is_file():
            for line in usage_log.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                # One torn/malformed line (e.g. two judges racing the
                # append) costs us that row, not the whole trial.
                with contextlib.suppress(json.JSONDecodeError):
                    usage_rows.append(json.loads(line))

    if proc.returncode != 0:
        return MeasuredRun(
            wall_seconds=wall,
            output=None,
            error=usage_error(stderr)
            or f"pipeline exited {proc.returncode}:\n{failure_excerpt(stderr, stdout)}",
            judge_usage=tuple(usage_rows),
        )
    try:
        parsed = json.loads(stdout)
        output = parsed if isinstance(parsed, dict) else {"result": parsed}
        error = None
    except json.JSONDecodeError:
        output = None
        error = f"pipeline stdout was not JSON:\n{failure_excerpt(stdout)}"
    return MeasuredRun(wall_seconds=wall, output=output, error=error, judge_usage=tuple(usage_rows))


# ───────── Agreement ─────────


@dataclass(frozen=True)
class Agreement:
    """Exact-match agreement across a trial set's outputs."""

    total: int
    successful: int
    modal_count: int
    """How many successful runs produced the single most common output."""
    field_agreement: dict[str, float]
    """Per top-level field: fraction of successful runs matching that
    field's most common value (missing counts as its own value)."""

    @property
    def identical_fraction(self) -> float:
        return self.modal_count / self.successful if self.successful else 0.0


def compute_agreement(outputs: list[dict[str, Any] | None]) -> Agreement:
    present = [o for o in outputs if o is not None]
    if not present:
        return Agreement(total=len(outputs), successful=0, modal_count=0, field_agreement={})
    canonical = [json.dumps(o, sort_keys=True, default=str) for o in present]
    modal_count = max(Counter(canonical).values())

    fields_union: set[str] = set()
    for o in present:
        fields_union.update(o.keys())
    field_agreement: dict[str, float] = {}
    for key in sorted(fields_union):
        values = [
            json.dumps(o.get(key, "__rote_missing__"), sort_keys=True, default=str) for o in present
        ]
        field_agreement[key] = max(Counter(values).values()) / len(present)
    return Agreement(
        total=len(outputs),
        successful=len(present),
        modal_count=modal_count,
        field_agreement=field_agreement,
    )


# ───────── Aggregation + rendering ─────────


@dataclass(frozen=True)
class EmpiricalResult:
    trials: int
    skill_runs: tuple[MeasuredRun, ...]
    pipeline_runs: tuple[MeasuredRun, ...]
    skill_model: str | None

    @property
    def skill_agreement(self) -> Agreement:
        return compute_agreement([r.output for r in self.skill_runs])

    @property
    def pipeline_agreement(self) -> Agreement:
        return compute_agreement([r.output for r in self.pipeline_runs])


def measured_pipeline_cost_usd(
    runs: tuple[MeasuredRun, ...], catalog: PricingCatalog
) -> tuple[float, list[str]]:
    """Price the measured judge usage at live rates.

    Returns (mean cost per run in USD, list of model ids that had no
    price in the catalog — their tokens are excluded and flagged).

    All four usage buckets are priced. A ``claude -p`` judge is always
    prompt-cached, so its ``input_tokens`` is a handful of tokens and the
    real volume sits in ``cache_write_tokens`` / ``cache_read_tokens``;
    pricing the plain pair alone reported such a call at a few hundredths
    of a cent. A row that used the cache for a model with no published
    cache rate counts as unpriced, the same as a model with no price at
    all: billing cache reads at the plain input rate would overstate them
    roughly tenfold, and dropping them understates the run by orders of
    magnitude. Rows from emitted apps that predate the cache buckets
    simply have none.
    """
    unpriced: set[str] = set()
    per_run: list[float] = []
    for run in runs:
        total, missing = judge_usage_cost_usd(run.judge_usage, catalog)
        unpriced |= missing
        per_run.append(total)
    return (mean(per_run) if per_run else 0.0, sorted(unpriced))


def judge_usage_cost_usd(
    rows: Iterable[Mapping[str, Any]], catalog: PricingCatalog | None
) -> tuple[float, set[str]]:
    """Dollars for one run's judge usage rows, plus the models left unpriced.

    A row carrying ``cost_usd`` (the ``claude -p`` lane logs the CLI's own
    estimate per concrete model) is taken as is: the CLI knows what the
    catalog cannot, such as a 1h cache write billing at twice the 5m rate.
    Every other row is priced from ``catalog``. A model the catalog does
    not list (an alias like ``sonnet``), or a cache bucket with no
    published rate, leaves the row unpriced rather than guessed, and so
    does a missing catalog.
    """
    total = 0.0
    unpriced: set[str] = set()
    for row in rows:
        model = str(row.get("model", ""))
        reported = row.get("cost_usd")
        if isinstance(reported, (int, float)) and not isinstance(reported, bool):
            total += float(reported)
            continue
        rates = catalog.rates_for(model) if catalog is not None else None
        if rates is None:
            unpriced.add(model)
            continue
        in_rate, out_rate, read_rate, write_rate = rates
        cache_write = row.get("cache_write_tokens") or 0
        cache_read = row.get("cache_read_tokens") or 0
        if (cache_write and write_rate is None) or (cache_read and read_rate is None):
            unpriced.add(model)
            continue
        total += (row.get("input_tokens") or 0) * in_rate / 1_000_000
        total += (row.get("output_tokens") or 0) * out_rate / 1_000_000
        total += cache_write * (write_rate or 0.0) / 1_000_000
        total += cache_read * (read_rate or 0.0) / 1_000_000
    return total, unpriced


def suggested_priors(
    skill_runs: tuple[MeasuredRun, ...], priors: Priors | None = None
) -> dict[str, float]:
    """Prior values re-fitted from measured agent runs (reported, never
    silently applied — the static model's constants stay explicit).

    Only representative runs participate: a flagged run (errored,
    truncated at max-turns, too few turns to have done the work, or
    missing its MCP servers) measured something other than the skill
    executing normally, and fitting it would poison the calibration.
    """
    priors = priors or Priors()
    skill_runs = tuple(r for r in skill_runs if r.representative)
    fitted: dict[str, float] = {}
    timed = [r for r in skill_runs if r.turns and r.wall_seconds]
    if timed:
        fitted["seconds_per_turn"] = round(
            mean(r.wall_seconds / r.turns for r in timed if r.turns), 2
        )
    with_output = [r for r in skill_runs if r.turns and r.output_tokens]
    if with_output:
        fitted["output_tokens_per_turn"] = round(
            mean(r.output_tokens / r.turns for r in with_output if r.turns and r.output_tokens),
            1,
        )
    # Effective transcript growth Δ, inverted from the measured cache-read
    # under the quadratic model: cached ≈ (N−1)·C₀ + Δ·(N−2)(N−1)/2, with
    # C₀ = system_overhead prior. This is *payload-inclusive* — a value far
    # above the text-only default flags a data-heavy skill whose
    # tokens_per_external_call_result should be raised. Needs N ≥ 3.
    c0 = float(priors.system_overhead_tokens)
    deltas = [
        max(0.0, 2.0 * (r.cache_read_tokens - (r.turns - 1) * c0) / ((r.turns - 2) * (r.turns - 1)))
        for r in skill_runs
        if r.turns and r.turns >= 3 and r.cache_read_tokens
    ]
    if deltas:
        fitted["transcript_growth_per_turn"] = round(mean(deltas), 1)
    return fitted


def measured_run_record(r: MeasuredRun) -> dict[str, Any]:
    """A skill-side run's JSON-safe measurement record (corpus + baseline)."""
    return {
        "wall_seconds": r.wall_seconds,
        "turns": r.turns,
        "cost_usd": r.cost_usd,
        "input_tokens": r.input_tokens,
        "cache_read_tokens": r.cache_read_tokens,
        "cache_creation_tokens": r.cache_creation_tokens,
        "output_tokens": r.output_tokens,
        "succeeded": r.succeeded,
        "flags": list(r.flags),
        "missing_mcp_servers": dict(r.missing_mcp_servers),
        "denied_tools": list(r.denied_tools),
        "agent": r.agent,
        "model": r.model,
    }


def default_corpus_path() -> Path:
    """Where ``rote eval --run`` appends its measurements.

    ``ROTE_EVAL_CORPUS_PATH`` > ``$XDG_DATA_HOME/rote/eval-corpus.jsonl`` >
    ``~/.local/share/rote/eval-corpus.jsonl``.
    """
    override = os.environ.get("ROTE_EVAL_CORPUS_PATH")
    if override:
        return Path(override)
    return data_home() / "rote" / "eval-corpus.jsonl"


def append_corpus(result: EmpiricalResult, *, generated_at: str, path: Path | None = None) -> Path:
    """Append this measurement to the local calibration corpus (JSONL)."""
    corpus_path = path or default_corpus_path()
    corpus_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "generated_at": generated_at,
        "trials": result.trials,
        "skill_model": result.skill_model,
        "skill_runs": [measured_run_record(r) for r in result.skill_runs],
        "pipeline_runs": [
            {
                "wall_seconds": r.wall_seconds,
                "judge_usage": list(r.judge_usage),
                "succeeded": r.succeeded,
            }
            for r in result.pipeline_runs
        ],
    }
    with corpus_path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record) + "\n")
    return corpus_path


def _mean_range(values: list[float]) -> str:
    if not values:
        return "—"
    if len(values) == 1:
        return f"{values[0]:.1f}"
    return f"{mean(values):.1f} (min {min(values):.1f}, max {max(values):.1f})"


def run_tokens(run: MeasuredRun, *, pipeline: bool) -> int | None:
    """Every model token one run used: input, cache writes, cache reads, output.

    An agent run reports its own four buckets (a prompt-cached run holds
    almost all of its input in the two cache buckets), and ``None`` when it
    reported none of them: an unknown is never shown as zero. A pipeline
    run's tokens are its judges' and agent loops' usage rows, so a pipeline
    with no model step is 0, and one with a row that reports no count is
    unknown too.
    """
    if pipeline:
        keys = ("input_tokens", "cache_write_tokens", "cache_read_tokens", "output_tokens")
        if any(all(row.get(key) is None for key in keys) for row in run.judge_usage):
            return None  # a model call that reported no usage
        return sum(row.get(key) or 0 for row in run.judge_usage for key in keys)
    own = (run.input_tokens, run.cache_creation_tokens, run.cache_read_tokens, run.output_tokens)
    if all(count is None for count in own):
        return None
    return sum(count or 0 for count in own)


def _token_range(runs: Sequence[MeasuredRun], *, pipeline: bool) -> str:
    counts = [c for c in (run_tokens(run, pipeline=pipeline) for run in runs) if c is not None]
    if not counts:
        return "—"
    if len(counts) == 1:
        return f"{counts[0]:,}"
    return f"{mean(counts):,.0f} (min {min(counts):,}, max {max(counts):,})"


def render_measured_markdown(result: EmpiricalResult, catalog: PricingCatalog) -> str:
    """The scorecard's measured section, appended after the static one."""
    lines = [f"## Measured ({result.trials} trial{'s' if result.trials != 1 else ''} per side)", ""]

    lines.append("| Metric | As agent instructions | As compiled pipeline |")
    lines.append("|---|---|---|")
    skill_ok = [r for r in result.skill_runs if r.succeeded]
    pipe_ok = [r for r in result.pipeline_runs if r.succeeded]
    lines.append(
        f"| Successful runs | {len(skill_ok)}/{len(result.skill_runs)} | "
        f"{len(pipe_ok)}/{len(result.pipeline_runs)} |"
    )
    lines.append(
        "| Wall clock (s) | "
        f"{_mean_range([r.wall_seconds for r in skill_ok])} | "
        f"{_mean_range([r.wall_seconds for r in pipe_ok])} |"
    )
    skill_costs = [r.cost_usd for r in skill_ok if r.cost_usd is not None]
    pipe_cost, unpriced = measured_pipeline_cost_usd(tuple(pipe_ok), catalog)
    lines.append(
        "| Cost per run (USD) | "
        + (f"{mean(skill_costs):.3f} (list-price notional)" if skill_costs else "—")
        + f" | {pipe_cost:.4f} (measured judge usage, live prices) |"
    )
    lines.append(
        "| Model tokens per run | "
        f"{_token_range(skill_ok, pipeline=False)} | {_token_range(pipe_ok, pipeline=True)} |"
    )
    skill_turns = [float(r.turns) for r in skill_ok if r.turns]
    lines.append(f"| Agent turns | {_mean_range(skill_turns)} | — |")
    sa, pa = result.skill_agreement, result.pipeline_agreement
    lines.append(
        "| Identical outputs | "
        f"{sa.modal_count}/{sa.successful} | {pa.modal_count}/{pa.successful} |"
    )
    lines.append("")

    diverging = {k: v for k, v in sa.field_agreement.items() if v < 1.0}
    if diverging:
        lines.append("Agent-side fields that diverged across runs:")
        for key, frac in sorted(diverging.items(), key=lambda kv: kv[1]):
            lines.append(f"- `{key}`: {frac:.0%} of runs agree")
        lines.append("")
    p_diverging = {k: v for k, v in pa.field_agreement.items() if v < 1.0}
    if p_diverging:
        lines.append("Pipeline-side fields that diverged across runs:")
        for key, frac in sorted(p_diverging.items(), key=lambda kv: kv[1]):
            lines.append(f"- `{key}`: {frac:.0%} of runs agree")
        lines.append("")
    if unpriced:
        lines.append(
            "Unpriced judge models (tokens excluded from measured cost): "
            + ", ".join(f"`{m}`" for m in unpriced)
        )
        lines.append("")

    flagged = [r for r in result.skill_runs if r.flags]
    if flagged:
        lines.append(
            "Unrepresentative agent runs (excluded from prior fits and "
            "not safe to read as the skill's real cost):"
        )
        for i, r in enumerate(result.skill_runs, 1):
            if r.flags:
                lines.append(f"- trial {i}: {', '.join(r.flags)}")
        lines.append("")

    fitted = suggested_priors(result.skill_runs)
    if fitted:
        lines.append("Suggested prior re-fits from these runs (not auto-applied):")
        for name, value in fitted.items():
            lines.append(f"- `{name}` ≈ {value}")
        lines.append("")

    errors = [r.error for r in (*result.skill_runs, *result.pipeline_runs) if r.error]
    if errors:
        lines.append("Trial errors:")
        for e in errors:
            lines.append(f"- {e}")
        lines.append("")
    return "\n".join(lines)


def measured_to_dict(result: EmpiricalResult, catalog: PricingCatalog) -> dict[str, Any]:
    """JSON form of the measured section."""
    pipe_cost, unpriced = measured_pipeline_cost_usd(
        tuple(r for r in result.pipeline_runs if r.succeeded), catalog
    )
    sa, pa = result.skill_agreement, result.pipeline_agreement
    return {
        "trials": result.trials,
        "skill_model": result.skill_model,
        "skill": {
            "runs": [
                {
                    "wall_seconds": r.wall_seconds,
                    "turns": r.turns,
                    "cost_usd": r.cost_usd,
                    "output_tokens": r.output_tokens,
                    "error": r.error,
                    "flags": list(r.flags),
                }
                for r in result.skill_runs
            ],
            "identical_fraction": sa.identical_fraction,
            "field_agreement": sa.field_agreement,
        },
        "pipeline": {
            "runs": [
                {
                    "wall_seconds": r.wall_seconds,
                    "judge_usage": list(r.judge_usage),
                    "error": r.error,
                }
                for r in result.pipeline_runs
            ],
            "mean_cost_usd": pipe_cost,
            "unpriced_models": unpriced,
            "identical_fraction": pa.identical_fraction,
            "field_agreement": pa.field_agreement,
        },
        "suggested_priors": suggested_priors(result.skill_runs),
    }
