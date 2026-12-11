"""Compiled-skill adapter (``--runtime skill``): a pipeline as a skill any agent client loads.

Layer 3 of rote, for the one runtime whose "orchestrator" is the agent that
loaded the skill. The emitted directory is a skill: the original skill's
``name`` and ``description`` (so every client triggers on it exactly as it
did on the original), a short SKILL.md body that says how to start a run
and answer what it asks, and a ``scripts/`` dir that does the work in code.
See ``docs/design/compiled-skill-target.md``.

Output layout::

    <skill>/
        SKILL.md                    # original name + description; a ~12-line body
        README.md                   # for people: what it runs, how to run and test it
        .rote-manifest.json         # EmitWriter's hashes for every file, plus the
                                    # skill's name and judge mode
        scripts/
            run.py                  # entry point (PEP 723 header): argv -> _rote_skill.main
            plan.json               # rote.plan.build_plan, live: data, no code
            _rote_skill.py          # verbatim rote.skill_target._driver
            _rote_inference.py      # verbatim rote.inference._runtime_helper: the schema
                                    # validator, and the judges under --judges helper
            _rote_mcp.py            # verbatim rote.mcp._runtime_helper, when a step calls MCP
            extracted/<module>.py   # the compile's real implementations

There is no generated workflow code. The driver interprets ``plan.json``,
which the one plan builder writes (:mod:`rote.plan`), so the program a
compiled skill runs is the one compile-time verification checked.

The manifest covers SKILL.md and README.md too, not only the scripts: a
skill's instructions are as much its program as its code.

Refused at emit, before any file is written:

- a skill identity rote cannot vouch for (:func:`identity_for`);
- a plan the driver cannot run: a :class:`rote.plan.PlanError` (a legacy
  ``signature:`` judge, in a loop body as anywhere, or a node with nothing
  to run on the backend), naming the node;
- an ``extracted/`` module that is still a stub, unless ``allow_stubs``
  (the preflight ``rote run`` applies, moved to emit because a compiled
  skill is run by an agent that cannot fix one). An external_call's stub is
  not refused: that step becomes ``do``, which the agent does with its own
  tools as the source skill did (:mod:`rote.plan`). A pure_function's is: a
  missing pure function is a compile defect, not agent work;
- impls that cannot take their node's constants (a ``do`` step's impl is
  never called, so it is not checked);
- under ``--judges helper``, a judge output schema structured outputs
  cannot express (as every Python runtime refuses it).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlparse

from rote.adapters._common import (
    MANIFEST_NAME,
    EmitWriter,
    _is_stub_module,
    escape_invisible,
    mcp_backed,
    py_str_literal,
    safe_docstring_line,
)
from rote.adapters._py_common import (
    _extracted_layout,
    _impl_path_parts,
    emit_extracted_module,
    helper_module_names,
    require_constant_parameters,
    resolve_extracted_source,
    spec_judges,
    vendor_sdk_requirements,
    write_extracted_package,
)
from rote.contracts import ImplStatus, impl_status
from rote.ir import Node, NodeKind, Pipeline, is_field_name
from rote.plan import (
    JUDGE_MODES,
    JudgeMode,
    Lead,
    PlanError,
    build_plan,
    choose_lead,
    code_parts,
    plan_hash,
    plan_text,
)

#: The manifest's record of what this emit decided (:func:`emitted_skill`).
MANIFEST_KEY = "skill"
SKILL_FILE = "SKILL.md"
GENERATED_BY = "rote.adapters.skill"
_CALLER_NOTE = (
    "the compiled skill's driver (scripts/_rote_skill.py)\ncalls these with the step "
    "payload as keyword arguments."
)
#: agentskills.io caps ``compatibility`` at 500 characters.
COMPATIBILITY_MAX = 500


class SkillIdentityError(ValueError):
    """rote cannot say which skill this pipeline was compiled from."""


@dataclass(frozen=True)
class SkillIdentity:
    """What the compiled skill keeps of the original: its name and description."""

    name: str
    description: str
    skill_md: Path


@dataclass(frozen=True)
class SkillAdapterConfig:
    #: The source skill's directory, when the caller knows it (``compile``
    #: does; ``emit --skill``). Otherwise the pipeline's ``source_skill``,
    #: vouched for by the provenance beside pipeline.yaml (:func:`identity_for`).
    skill_dir: Path | None = None
    #: Directory of the pipeline.yaml: its ``extracted/`` modules ship
    #: verbatim, and its ``provenance.json`` vouches for ``source_skill``.
    extracted_source_dir: Path | None = None
    external_backend: Literal["mcp", "api"] = "mcp"
    judges: JudgeMode = "session"
    allow_stubs: bool = False
    #: Who leads a run (:data:`rote.plan.Lead`). ``agent``: SKILL.md is the
    #: source skill's own text plus one command per code part, and the agent
    #: does every other step as the source skill says.
    #: None: rote chooses from the plan (:func:`rote.plan.choose_lead`).
    lead: Lead | None = None


# ───────── the source skill's identity ─────────


def read_identity(skill_dir: Path) -> SkillIdentity:
    """The ``name`` and ``description`` of the SKILL.md in ``skill_dir``.

    Refused, never guessed: a missing SKILL.md, a frontmatter that does not
    parse, a missing name (a client would fall back to the folder's name,
    which is not something a compiled skill should copy), a name the
    agentskills.io rule rejects (it is a folder under the run root and a
    word in the shell command the SKILL.md gives), or no description.
    """
    from rote.skill_target._driver import SKILL_NAME, SKILL_NAME_MAX
    from rote.skills.discovery import read_frontmatter

    skill_md = Path(skill_dir) / SKILL_FILE
    if not skill_md.is_file():
        raise SkillIdentityError(f"{skill_md} does not exist")
    meta, problem = read_frontmatter(skill_md)
    if problem:
        raise SkillIdentityError(f"{skill_md}: {problem}")
    name, description = meta.get("name"), meta.get("description")
    if not isinstance(name, str) or not name:
        raise SkillIdentityError(
            f"{skill_md} has no `name:` in its frontmatter, and a compiled skill keeps the "
            "original's name"
        )
    if len(name) > SKILL_NAME_MAX or not SKILL_NAME.fullmatch(name):
        raise SkillIdentityError(
            f"{skill_md}: name {name!r} is not a skill name: lowercase letters, digits and "
            f"single hyphens, at most {SKILL_NAME_MAX} characters (the agentskills.io rule)"
        )
    if not isinstance(description, str) or not description.strip():
        raise SkillIdentityError(
            f"{skill_md} has no `description:` in its frontmatter, and a compiled skill "
            "keeps the original's description"
        )
    return SkillIdentity(name=name, description=description, skill_md=skill_md)


def _skill_md_sha256(skill_md: Path) -> str:
    """The digest ``provenance.json`` records (rote.skill_source.build_provenance)."""
    from rote.skill_files import read_skill_md

    return hashlib.sha256(read_skill_md(skill_md.parent).encode("utf-8")).hexdigest()


def _recorded_sha256(provenance: Path) -> str:
    try:
        data = json.loads(provenance.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise SkillIdentityError(f"{provenance} cannot be read: {e}") from e
    digest = data.get("skill_md_sha256") if isinstance(data, dict) else None
    if not isinstance(digest, str):
        raise SkillIdentityError(f"{provenance} records no skill_md_sha256")
    return digest


def identity_for(
    pipeline: Pipeline, *, skill_dir: Path | None, source_dir: Path | None
) -> SkillIdentity:
    """The source skill's identity, from a SKILL.md rote can vouch for.

    With ``skill_dir`` (``rote compile``, or ``rote emit --skill <dir>``),
    that SKILL.md, held to the ``provenance.json`` beside pipeline.yaml when
    there is one: a skill edited since the compile is refused, because the
    compiled skill would claim a name and description its pipeline was not
    compiled from. Without it, the pipeline's ``source_skill`` resolved from
    pipeline.yaml's directory, and then the provenance is required: the
    path is written by the compile agent, so only the digest rote recorded
    says it is the skill this pipeline came from.
    """
    from rote.skill_source import PROVENANCE_FILENAME

    provenance = source_dir / PROVENANCE_FILENAME if source_dir is not None else None
    if skill_dir is not None:
        identity = read_identity(skill_dir)
        if (
            provenance is not None
            and provenance.is_file()
            and _skill_md_sha256(identity.skill_md) != _recorded_sha256(provenance)
        ):
            raise SkillIdentityError(
                f"{identity.skill_md} has changed since this pipeline was compiled "
                f"(its digest is not the one {provenance} records), so the compiled skill "
                "would carry a name and description it was not compiled from. Recompile "
                "it (rote compile --update)"
            )
        return identity
    fix = "pass the source skill's directory with --skill <dir>"
    if source_dir is None or not pipeline.source_skill:
        raise SkillIdentityError(
            f"the compiled skill keeps the source skill's name and description, and this "
            f"pipeline does not say where its source skill is: {fix}"
        )
    candidate = (source_dir / pipeline.source_skill).resolve()
    assert provenance is not None
    if not provenance.is_file():
        raise SkillIdentityError(
            f"pipeline.yaml names its source skill as {pipeline.source_skill!r}, but no "
            f"{PROVENANCE_FILENAME} beside it records which SKILL.md it was compiled from, so "
            f"rote cannot vouch for that path: {fix}"
        )
    if not (candidate / SKILL_FILE).is_file():
        raise SkillIdentityError(
            f"pipeline.yaml names its source skill as {pipeline.source_skill!r}, and "
            f"{candidate / SKILL_FILE} does not exist: {fix}"
        )
    identity = read_identity(candidate)
    if _skill_md_sha256(identity.skill_md) != _recorded_sha256(provenance):
        raise SkillIdentityError(
            f"{identity.skill_md} is not the SKILL.md this pipeline was compiled from (its "
            f"digest is not the one {provenance} records): {fix}, or recompile"
        )
    return identity


# ───────── what a plan can print ─────────


def refusal(pipeline: Pipeline, backend: Literal["mcp", "api"] = "mcp") -> str | None:
    """Why the skill runtime refuses ``pipeline`` whatever skill it came from; or None.

    ``rote analyze`` lists the runtime as untargetable with this reason.
    """
    try:
        plan = build_plan(pipeline, mcp="live", backend=backend)
    except PlanError as e:
        return str(e)
    from rote.skill_target._driver import unrunnable_step

    return unrunnable_step(plan)


def shipped_module(source_dir: Path | None, module: str, nodes: list[Node]) -> str:
    """``extracted/<module>.py`` as a compile's skill emit ships it: the agent's
    module beside the pipeline, else the stub rote writes for ``nodes``."""
    return resolve_extracted_source(source_dir, module) or emit_extracted_module(
        module, nodes, generated_by=GENERATED_BY, caller_note=_CALLER_NOTE
    )


def implementations(
    pipeline: Pipeline,
    backend: Literal["mcp", "api"],
    module_text: Callable[[str, list[Node]], str],
) -> dict[str, ImplStatus]:
    """Each external_call whose impl a step would call, by whether that function,
    in the module text ``module_text(module, nodes)`` ships, does real work
    (:mod:`rote.plan` makes a ``stub`` one a ``do`` step; an ``absent`` one is
    shipped code it cannot read, such as a re-export, and stays a call). The
    emit and compile-report.md's Stops both decide which steps are the agent's
    here, so the report cannot count a stop the run does not take."""
    found: dict[str, ImplStatus] = {}
    for module, nodes in _extracted_layout(pipeline).items():
        calls = [
            n
            for n in nodes
            if n.kind is NodeKind.EXTERNAL_CALL
            and n.impl is not None
            and not mcp_backed(n, "skill", backend)
        ]
        if calls:
            text = module_text(module, nodes)
            for n in calls:
                assert n.impl is not None
                found[n.id] = impl_status(text, _impl_path_parts(n.impl)[1])
    return found


@dataclass(frozen=True)
class _Kinds:
    decide: bool
    do: bool
    loop: bool
    gate: bool
    login: bool


def agent_steps(plan: dict[str, Any]) -> set[str]:
    """The ids of the ``do`` steps in ``plan``, an agent loop's sub-nodes included."""
    found: set[str] = set()
    for step in plan["steps"]:
        if step["kind"] == "do":
            found.add(step["id"])
        if step["kind"] == "loop":
            found.update(b["id"] for b in step["body"] if b["kind"] == "do")
    return found


def _kinds(plan: dict[str, Any]) -> _Kinds:
    from rote.skill_target import calls_mcp

    steps = plan["steps"]
    return _Kinds(
        decide=plan.get("judges") != "helper" and any(s["kind"] == "judge" for s in steps),
        do=any(s["kind"] == "do" for s in steps),
        loop=any(s["kind"] == "loop" for s in steps),
        gate=any(s["kind"] == "gate" for s in steps),
        login=calls_mcp(plan),
    )


# ───────── SKILL.md ─────────

_PLACEHOLDER_BY_TYPE = {
    "string": "...",
    "integer": 0,
    "number": 0,
    "boolean": True,
    "array": [],
    "object": {},
}


def _field_type(schema: dict[str, Any], name: str) -> str:
    prop = (schema.get("properties") or {}).get(name)
    kind = prop.get("type") if isinstance(prop, dict) else None
    if isinstance(kind, str) and kind in _PLACEHOLDER_BY_TYPE:
        return kind
    if isinstance(kind, list) and kind and all(k in (*_PLACEHOLDER_BY_TYPE, "null") for k in kind):
        return " or ".join(kind)
    return "any"


def _input_lines(pipeline: Pipeline) -> tuple[str, str]:
    """``(the input line, the start example's JSON)`` for the SKILL.md body.

    Only identifier-shaped field names appear (every name a node can bind
    is one), and the example is JSON with every ``'`` spelled ``\\u0027``,
    so it is safe inside the single-quoted shell argument it is shown in.
    """
    schema = pipeline.input.input_schema or {}
    required = list(pipeline.required_input_fields)
    optional = sorted(n for n in pipeline.optional_input_fields if is_field_name(n))
    shape = ", ".join(f"{json.dumps(n)}: {_field_type(schema, n)}" for n in [*required, *optional])
    parts = [f"Input, one JSON object: {{{shape}}}."]
    if required:
        parts.append("Required: " + ", ".join(required) + ".")
    if optional:
        parts.append("Optional: " + ", ".join(optional) + ".")
    if not required and not optional:
        parts = ["Input: one JSON object (`{}` when there is nothing to pass)."]
    example = {n: _PLACEHOLDER_BY_TYPE.get(_field_type(schema, n), "...") for n in required}
    shown = json.dumps(example, ensure_ascii=True).replace("'", "\\u0027")
    return " ".join(parts), shown


def _servers(plan: dict[str, Any]) -> list[str]:
    """Where a run's tool calls go: each endpoint's host, else the server's name."""
    found: dict[str, None] = {}
    for step in plan["steps"]:
        if step["kind"] != "mcp":
            continue
        host = urlparse(step.get("url") or "").hostname
        safe = host if host and all(c.isalnum() or c in ".-" for c in host) else None
        found.setdefault(safe or f"the {step['server']} MCP server", None)
    return list(found)


def _compatibility(plan: dict[str, Any]) -> str:
    from rote.extras import DISTRIBUTION

    text = f"Needs rote (pip install {DISTRIBUTION})"
    servers = _servers(plan)
    if servers:
        text += " and network access to " + ", ".join(servers)
    text += "."
    return text if len(text) <= COMPATIBILITY_MAX else text[: COMPATIBILITY_MAX - 1] + "…"


def skill_md(identity: SkillIdentity, pipeline: Pipeline, plan: dict[str, Any]) -> str:
    """The compiled skill's SKILL.md: the original's name and description, and a short body.

    The body is all the agent reads before its first call, and it stays in
    context for the rest of the session, so it says only how to start a
    run and what to do with each block this plan can print. Each block
    names its own next command in full. The description is a YAML
    double-quoted scalar that parses to the original's exact value, with
    invisible characters spelled out (invariant #7: a bidi override in it
    cannot hide a line of this file from a reviewer).
    """
    name = identity.name
    command = f"rote skill run {name}"
    digest = plan_hash(plan_text(plan))
    input_line, example = _input_lines(pipeline)
    kinds = _kinds(plan)
    frontmatter = [
        "---",
        f"name: {name}",
        f"description: {py_str_literal(identity.description)}",
        f"allowed-tools: Bash({command} *)",
        f"compatibility: {py_str_literal(_compatibility(plan))}",
        "metadata:",
        "  rote-compiled: " + py_str_literal(f"{pipeline.name} {pipeline.version} {digest[:12]}"),
        "---",
    ]
    blocks = [
        "- DONE: give the user the result it prints. When it prints only a summary, "
        "read the result.json it names if they need more.",
        "- ERROR: tell the user what it says. Do not work around it.",
    ]
    if kinds.decide:
        blocks.append(
            "- DECIDE: yours to answer. Decide it yourself, as it asks; do not ask the user. "
            "Then run its `answer` command."
        )
    if kinds.do:
        # Said through DECIDE when there is one: the body stays in context all session.
        blocks.append(
            "- DO: as DECIDE, but do the step with your own tools."
            if kinds.decide
            else "- DO: yours to do. Do the step yourself with your own tools; do not ask the "
            "user. Then run its `answer` command."
        )
    if kinds.loop:
        blocks.append(
            "- LOOP: yours to do. Do the task yourself with only the tools it lists; do not "
            "ask the user. Then run its `answer` command."
        )
    if kinds.gate:
        blocks.append(
            "- HUMAN: for the user, never for you. Ask them, then run its command with "
            "`--said '<their exact words>'`."
        )
    elif kinds.login:
        blocks.append(
            "- HUMAN: for the user (a login), never for you. Ask them to do it, then run its "
            "command."
        )
    if kinds.decide or kinds.do or kinds.loop or kinds.gate or kinds.login:
        blocks.append(f"- Lost track? `{command} status` prints the pending block again.")
    from rote.skill_target._driver import MAX_ARGUMENT_CHARS

    body = [
        f"# {name} (compiled by rote)",
        "",
        f"Run this skill only through `{command}`. Do not do its steps yourself.",
        "",
        input_line,
        "",
        "Start with one shell command, the input as one single-quoted argument:",
        "",
        f"    {command} start '{example}'",
        "",
        # The command has a ceiling: Claude Code stops approving the allow rule
        # near 10,000 characters, so a run handed its data as input (a 12 KB
        # export) was denied at this first command, twice out of two.
        f"Past about {MAX_ARGUMENT_CHARS:,} characters that command is refused. Then, or when "
        "the input is in a file, pass `--file <path>` (write it in the current "
        "directory first).",
        "",
        "It prints one block, and each block gives its next command in full:",
        *blocks,
    ]
    return "\n".join([*frontmatter, "", *body]) + "\n"


#: What rote writes at the top of a compiled skill: a source file of the same
#: name is not shipped over it.
_OWN_PATHS = frozenset({SKILL_FILE, "README.md", "scripts", MANIFEST_NAME})


def source_files(skill_dir: Path) -> dict[str, str]:
    """``{relative path: text}`` for the files a source skill ships beside its SKILL.md.

    Every regular UTF-8 file inside the skill dir: a skill names its
    reference files however it likes (``reference/``, ``templates/x.csv``),
    and an agent following its text opens them by those paths. Hidden files,
    symlinks and anything not text are left out, and the whole set is held
    to the size rote reads of a skill's references.
    """
    import os

    from rote.skill_files import REFERENCES_MAX_BYTES, SkillTooLarge

    found: dict[str, str] = {}
    total = 0
    for directory, dirs, files in os.walk(skill_dir, followlinks=False):
        dirs[:] = sorted(d for d in dirs if not d.startswith(".") and d != "__pycache__")
        for name in sorted(files):
            path = Path(directory) / name
            if name.startswith(".") or path.is_symlink() or not path.is_file():
                continue
            total += path.stat().st_size
            if total > REFERENCES_MAX_BYTES:
                raise SkillTooLarge(
                    f"{skill_dir} holds more than {REFERENCES_MAX_BYTES // (1024 * 1024)} MB "
                    "of files to ship with an agent-led skill"
                )
            try:
                found[path.relative_to(skill_dir).as_posix()] = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                continue
    return found


def _source_body(text: str) -> str:
    """A SKILL.md's text below its YAML frontmatter."""
    lines = text.splitlines()
    if lines and lines[0].strip() == "---":
        for i in range(1, len(lines)):
            if lines[i].strip() == "---":
                return "\n".join(lines[i + 1 :]).lstrip("\n")
    return text


def _part_lines(
    part: dict[str, Any], known: set[str], command: str, pipeline: Pipeline, plan: dict[str, Any]
) -> list[str]:
    """One code part's entry in an agent-led SKILL.md: what it replaces and its command.

    ``known`` holds the input fields earlier parts took (``""`` in it: the
    whole input). The run keeps them, so a later part does not ask for them again."""
    from rote.inference import passthrough_answer_schema
    from rote.skill_target._driver import _brief, _first_line

    def answer_schema(step: dict[str, Any]) -> Any:
        """The driver's ``answer_schema``, without the helper module it loads at run time."""
        if step["kind"] == "judge":
            return passthrough_answer_schema(step["output_schema"], step.get("passthrough"))
        return step.get("answer_schema") or step["output_schema"]

    by_id = {s["id"]: s for s in plan["steps"]}
    nodes = {n.id: n for n in pipeline.nodes}
    schema = pipeline.input.input_schema or {}
    sources = [nodes[i].source for i in part["steps"]]
    sections = list(dict.fromkeys(src.section for src in sources if src is not None))
    lines = [f"### Part {part['id']}", ""]
    if sections:
        lines.append("Replaces, in the skill below: " + "; ".join(f'"{h}"' for h in sections) + ".")
    # The whole section stays in context all session, so a step gets one short line.
    lines += [f"- `{i}`: {_first_line(nodes[i].description, 100)}" for i in part["steps"]]
    arg: dict[str, str] = {}
    first = not known
    fields = [n for n in part["input_fields"] if n not in known]
    if part["whole_input"] and "" not in known:
        arg["input"] = "the whole input you were given"
        known.add("")
    elif fields and "" not in known:
        arg["input"] = "{" + ", ".join(f"{n}: {_field_type(schema, n)}" for n in fields) + "}"
    known.update(fields)
    if part["values"]:
        arg["values"] = (
            "{" + ", ".join(f"{i}: {_brief(answer_schema(by_id[i]))}" for i in part["values"]) + "}"
        )
    shape = "{" + ", ".join(f'"{k}": {v}' for k, v in arg.items()) + "}"
    run = "" if first else " --run <the run id an earlier part printed>"
    lines += ["", f"    {command} part {part['id']}{run} '<json>'", "", f"JSON: `{shape}`"]
    for i in part["values"]:
        skipped = " Pass null when the skill did not reach it." if by_id[i].get("when") else ""
        lines.append(
            f"- `values.{i}` is your result for: {_first_line(nodes[i].description)}{skipped}"
        )
    if part["after"]:
        lines.append(
            "Run it only after: "
            + "; ".join(_first_line(nodes[i].description) for i in part["after"])
            + "."
        )
    lines.append("")
    return lines


def agent_led_skill_md(identity: SkillIdentity, pipeline: Pipeline, plan: dict[str, Any]) -> str:
    """An agent-led compiled skill's SKILL.md: the source skill's text, and its code parts.

    The agent follows the source skill as written. Where the text reaches
    steps rote compiled, it runs that part's command (``plan["parts"]``) and
    uses what it prints. Nothing else changes, so a judgment, a question for
    the person or a step with no code costs what it cost in the original: no
    block, no extra round trip.
    """
    from rote.skill_files import read_skill_md
    from rote.skill_target._driver import MAX_ARGUMENT_CHARS

    name = identity.name
    command = f"rote skill run {name}"
    digest = plan_hash(plan_text(plan))
    frontmatter = [
        "---",
        f"name: {name}",
        f"description: {py_str_literal(identity.description)}",
        f"allowed-tools: Bash({command} *)",
        f"compatibility: {py_str_literal(_compatibility(plan))}",
        "metadata:",
        "  rote-compiled: " + py_str_literal(f"{pipeline.name} {pipeline.version} {digest[:12]}"),
        "---",
    ]
    parts = plan["parts"]
    count = sum(len(p["steps"]) for p in parts)
    head = [
        "## Steps rote compiled",
        "",
        f"{count} of this skill's steps run as code, in {len(parts)} part(s). Follow the skill "
        "below as written, with one change: where it reaches the steps a part lists, run that "
        "part's command instead of doing them, and use what it prints as their result. Do "
        "every other step yourself, as the skill says. The code already applies the rules "
        "and reference files of the steps it replaces: open a reference file only for a "
        "step you do yourself.",
        "",
        "Pass the JSON as the command's one single-quoted argument, an apostrophe inside it "
        f"as \\u0027. Past about {MAX_ARGUMENT_CHARS:,} characters the command is refused: "
        "write the JSON to a file in the current directory and pass `--file <path>`. Run "
        "the command exactly as shown and nothing else in the shell: only it is approved, "
        "and a refused other command does not mean this one is.",
        "",
    ]
    known: set[str] = set()
    for part in parts:
        head += _part_lines(part, known, command, pipeline, plan)
    body = _source_body(read_skill_md(identity.skill_md.parent))
    return "\n".join([*frontmatter, "", *head, "---", "", body.rstrip("\n")]) + "\n"


# ───────── README.md and run.py ─────────


def _runs_as(step: dict[str, Any], plan: dict[str, Any]) -> str:
    kind = step["kind"]
    if kind == "call":
        return f"code: `extracted/{step['module'].split('.')[-1]}.py:{step['symbol']}`"
    if kind == "mcp":
        return f"MCP tool `{step['server']}.{step['tool']}`"
    if kind == "judge":
        if plan.get("judges") == "helper":
            return f"inference helper, `{step['lane']['model']}`"
        return "the agent decides (DECIDE)"
    if kind == "gate":
        return "the person answers (HUMAN)"
    if kind == "do":
        return "the agent, with its own tools (DO)"
    return "the agent, with the loop's tools (LOOP)"


def readme(identity: SkillIdentity, pipeline: Pipeline, plan: dict[str, Any]) -> str:
    """For people: what the compiled skill runs, how to run it, and what it guarantees."""
    name = identity.name
    command = f"rote skill run {name}"
    _, example = _input_lines(pipeline)
    by_id = {n.id: n for n in pipeline.nodes}
    rows = [
        f"| `{s['id']}` | {s['node_kind']} | {_runs_as(s, plan)} | "
        f"{safe_docstring_line(by_id[s['id']].description).replace('|', '/')} |"
        for s in plan["steps"]
    ]
    helper = plan.get("judges") == "helper" and any(s["kind"] == "judge" for s in plan["steps"])
    lines = [
        f"# {name}, compiled by rote",
        "",
        escape_invisible(identity.description.strip()),
        "",
        f"This directory is a skill, compiled by rote from `{pipeline.name}` "
        f"v{pipeline.version}. It keeps the original skill's name and description, so a "
        "client triggers on it as it did on the original. Its steps run in code "
        "(`scripts/`); the agent that loaded it answers only what needs a model or its "
        "own tools (DO), and a person only what needs a person.",
        "",
        "## What it runs",
        "",
        "| Step | Kind | Runs as | What it does |",
        "| --- | --- | --- | --- |",
        *rows,
        "",
        "## Running it",
        "",
        "Install it once. rote records the hash of every file here, and `rote skill run` "
        "runs nothing else:",
        "",
        "    rote skill install <this directory>",
        "",
        "Then an agent runs it the way SKILL.md says, one command per block:",
        "",
        f"    {command} start '{example}'",
        "",
        "Without rote installed, for a skill whose servers need no login, `uv` runs the "
        "same driver (the PEP 723 header in `scripts/run.py` names its dependencies):",
        "",
        f"    uv run scripts/run.py start '{example}'",
        "",
        "Runs live under `$ROTE_SKILL_RUN_DIR`, else "
        f"`$XDG_STATE_HOME/rote/skill-runs/{name}/`, else "
        f"`~/.local/state/rote/skill-runs/{name}/`, one folder per run, mode 0700.",
        "",
        "## What holds",
        "",
        "Steps run as compiled. Whether the agent runs the skill through its driver, and "
        "what it answers at DECIDE, is up to the agent. HUMAN answers are recorded with "
        "the person's words.",
        "",
        f"- Every tool call the driver makes is read-only unless the user lets it write "
        f"(`rote skill trust {name} --allow-writes`, at their own terminal).",
        "- A tool call that finished is never repeated; one interrupted mid-call runs again "
        "on `resume` (at least once).",
    ]
    if any(s["kind"] == "loop" for s in plan["steps"]):
        lines.append(
            "- An agent loop's tools are reached only through the driver (`tool`): the "
            "loop's declared tools, each on its own server, arguments checked first, and "
            "at most the loop's `max_iterations` calls, counted across resumes."
        )
    if agent_steps(plan):
        lines.append(
            "- A DO step is an external call with no code yet: the agent does it with its own "
            "tools, as the original skill did, and the driver checks its answer. The block "
            "grants nothing, so the agent's client approves any write as it always does; "
            "`--allow-writes` covers only the driver's own calls, and a DO step needs no "
            "consent from rote."
        )
    if helper:
        lines.append(
            "- Judges run in code through `scripts/_rote_inference.py` on the IR's model, "
            "one call per element (`--judges helper`). Who pays is resolved at run time: "
            "the Claude subscription, an API key, or rote cloud (`ROTE_INFERENCE`)."
        )
    lines += [
        "",
        "## Files",
        "",
        f"`{MANIFEST_NAME}` holds the hash of every file rote wrote here. Do not edit them: "
        "re-emit instead (`rote emit --runtime skill`). `rote skill run` refuses a file "
        "that differs from what was installed, or one that was added, until "
        f"`rote skill trust {name}` has shown the change and recorded it.",
        "",
    ]
    return "\n".join(lines)


def run_py(identity: SkillIdentity, pipeline: Pipeline, plan: dict[str, Any]) -> str:
    """``scripts/run.py``: the entry point, with the dependencies a bare ``uv run`` needs."""
    from rote.mcp._runtime_helper import FASTMCP_REQUIREMENT
    from rote.skill_target import calls_mcp, helper_judges

    deps: list[str] = []
    if calls_mcp(plan):
        deps.append(FASTMCP_REQUIREMENT)
    if helper_judges(plan):
        deps += vendor_sdk_requirements(pipeline)
    return (
        "# /// script\n"
        '# requires-python = ">=3.11"\n'
        f"# dependencies = {json.dumps(deps)}\n"
        "# ///\n"
        f'"""The compiled skill {identity.name}: run one driver command.\n'
        "\n"
        f"    rote skill run {identity.name} <command> ...\n"
        "\n"
        f"Generated by {GENERATED_BY}; do not edit (the manifest check refuses it).\n"
        '"""\n'
        "\n"
        "import sys\n"
        "from pathlib import Path\n"
        "\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent))\n"
        "\n"
        "from _rote_skill import main  # noqa: E402 (after the path it imports from)\n"
        "\n"
        'if __name__ == "__main__":\n'
        f"    sys.exit(main(sys.argv[1:], skill={py_str_literal(identity.name)}))\n"
    )


# ───────── the adapter ─────────


def emitted_skill(output_dir: str | Path) -> dict[str, Any] | None:
    """What a skill emit recorded in ``output_dir``'s manifest (name, judges, plan), or None."""
    manifest = Path(output_dir) / MANIFEST_NAME
    if not manifest.is_file():
        return None
    record = json.loads(manifest.read_text(encoding="utf-8")).get(MANIFEST_KEY)
    return record if isinstance(record, dict) else None


#: The most of a skill section, and of a stub's contract, a DO block carries.
#: A step's section is a few paragraphs; a longer one is cut, and says so,
#: rather than flooding a block whose every byte stays in the agent's context.
MAX_DO_INSTRUCTIONS = 6000
MAX_DO_CONTRACT = 4000

_FENCE = ("```", "~~~")
_HEADING = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")


def step_section(skill_text: str, heading: str) -> tuple[str | None, str | None]:
    """``(the section under heading, None)``, or ``(None, why there is none)``.

    The section is the heading's subtree: down to the next heading of the
    same or a higher level, so a step's query under a ``### SQL`` subheading
    stays with it. A heading that occurs twice (a ``### Query`` under two
    steps) is ambiguous: neither is chosen, since the wrong one hands the
    agent another step's query. A heading with no text under it is no
    instructions. Headings inside a fenced block (backticks or tildes) are
    content.
    """
    lines = skill_text.splitlines()
    fenced = False
    headings: list[tuple[int, int, str]] = []
    for i, line in enumerate(lines):
        if line.lstrip().startswith(_FENCE):
            fenced = not fenced
            continue
        m = None if fenced else _HEADING.match(line)
        if m:
            headings.append((i, len(m.group(1)), m.group(2)))
    matches = [(i, level) for i, level, text in headings if text == heading]
    if not matches:
        return None, f"no heading {heading!r} in SKILL.md"
    if len(matches) > 1:
        return None, f"the heading {heading!r} occurs {len(matches)} times in SKILL.md"
    start, level = matches[0]
    stop = next((i for i, lvl, _ in headings if i > start and lvl <= level), len(lines))
    section = "\n".join(lines[start:stop]).strip()
    if not "\n".join(lines[start + 1 : stop]).strip():
        return None, f"the section {heading!r} has no text under its heading"
    return section, None


def _capped(text: str, limit: int, rest: str) -> str:
    """``text``, cut at ``limit`` with a note, and any code fence it opened closed."""
    if len(text) <= limit:
        return text
    cut = text[:limit]
    open_fence = sum(1 for line in cut.splitlines() if line.lstrip().startswith(_FENCE)) % 2
    return cut + ("\n```" if open_fence else "") + f"\n[... cut: the rest is in {rest}]"


def do_context(
    pipeline: Pipeline, skill_dir: Path, source_dir: Path | None
) -> dict[str, dict[str, str]]:
    """What each external call hands the agent if it becomes a DO step (#336).

    A DO step is the agent doing what the source skill did, so it gets the
    skill's own text for the step (:func:`step_section` of the node's
    ``source.section``, verbatim: an exact query lives there) and the stub's
    docstring, the contract its answer must meet for the steps after it.
    Before this the block carried a one-line description and a loose answer
    shape, and a reconciliation read lost its SQL and the six row columns its
    consumer validates. ``"why"`` says why a node has no instructions.
    """
    import ast

    from rote.adapters._py_common import resolve_extracted_source
    from rote.skill_files import read_skill_md

    skill_text = read_skill_md(skill_dir)
    context: dict[str, dict[str, str]] = {}
    for node in pipeline.nodes:
        if node.kind is not NodeKind.EXTERNAL_CALL:
            continue
        entry: dict[str, str] = {}
        if node.source is None:
            entry["why"] = "the node names no source section"
        else:
            text, why = step_section(skill_text, node.source.section)
            if text is not None:
                entry["instructions"] = _capped(text, MAX_DO_INSTRUCTIONS, "the skill's SKILL.md")
            else:
                entry["why"] = str(why)
        if node.impl:
            module, _, symbol = node.impl.partition(":")
            try:
                source = resolve_extracted_source(source_dir, Path(module).stem)
                tree = ast.parse(source) if source else None
            except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
                tree = None  # verification reports an unreadable module itself
            fn = next(
                (
                    stmt
                    for stmt in (tree.body if tree else [])
                    if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef)
                    and stmt.name == symbol
                ),
                None,
            )
            doc = ast.get_docstring(fn) if fn is not None else None
            if doc and doc.strip():
                entry["contract"] = _capped(doc.strip(), MAX_DO_CONTRACT, "the stub's docstring")
        context[node.id] = entry
    return context


class SkillAdapter:
    """Emit a compiled skill from a :class:`rote.ir.Pipeline`."""

    def __init__(self, config: SkillAdapterConfig | None = None) -> None:
        self.config = config or SkillAdapterConfig()
        #: Why the last plan built here has the lead it has (the manifest records it).
        self.lead_reason = ""
        if self.config.judges not in JUDGE_MODES:
            raise ValueError(
                f"judges must be one of {', '.join(JUDGE_MODES)}, got {self.config.judges!r}"
            )

    def _plan(
        self,
        pipeline: Pipeline,
        implementations: dict[str, ImplStatus] | None = None,
        do_context: dict[str, dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        from rote.skill_target._driver import unrunnable_step

        cfg = self.config
        try:
            plan = build_plan(
                pipeline,
                mcp="live",
                backend=cfg.external_backend,
                judges=cfg.judges,
                implementations=dict(implementations or {}),
                do_context=do_context,
            )
        except PlanError as e:
            raise PlanError(f"the skill runtime cannot run this pipeline: {e}") from e
        parts = code_parts(pipeline, plan)
        lead, self.lead_reason = (
            choose_lead(plan, parts) if cfg.lead is None else (cfg.lead, "asked for with --lead")
        )
        if lead == "agent":
            # Present only on an agent-led skill, so a driver-led plan is byte
            # for byte what it was.
            plan["lead"] = "agent"
            plan["parts"] = parts
        problem = unrunnable_step(plan)
        if problem:
            raise PlanError(
                f"the skill runtime cannot run this pipeline: {problem} Compile it for a "
                "workflow runtime (--runtime dbos)"
            )
        if cfg.judges == "helper":
            from rote.inference import passthrough_answer_schema, structured_output_schema

            for node in spec_judges(pipeline):
                assert node.signature_spec is not None
                if node.signature_spec.client == "anthropic":
                    # The helper's request schema, refused here the way every
                    # Python runtime refuses it at emit. The helper raises a
                    # plain RuntimeError (it must pickle); an emit refusal is
                    # a ValueError, which `rote emit` reports as one.
                    spec = node.signature_spec
                    try:
                        structured_output_schema(
                            passthrough_answer_schema(spec.output_schema, spec.passthrough),
                            node_id=node.id,
                        )
                    except RuntimeError as e:
                        raise ValueError(f"{e} (--judges helper)") from e
        return plan

    def _landed(self, module: str, nodes: list[Node], scripts: EmitWriter) -> str:
        """``extracted/<module>.py`` as ``write_extracted_package`` would write it: the
        agent's module, a user edit the writer keeps, or a stub."""
        fresh = shipped_module(self.config.extracted_source_dir, module, nodes)
        return scripts.landed_content("extracted", f"{module}.py", content=fresh)

    def _implementations(self, pipeline: Pipeline, scripts: EmitWriter) -> dict[str, ImplStatus]:
        return implementations(
            pipeline,
            self.config.external_backend,
            lambda module, nodes: self._landed(module, nodes, scripts),
        )

    def _uncalled(self, nodes: list[Node], agent: set[str]) -> frozenset[str]:
        """The functions in a module no step calls: each one only nodes that call
        their MCP binding, or ``agent`` steps (``do``), point at."""
        called: set[str] = set()
        uncalled: set[str] = set()
        for n in nodes:
            if n.impl is None:
                continue
            skip = n.id in agent or mcp_backed(n, "skill", self.config.external_backend)
            (uncalled if skip else called).add(_impl_path_parts(n.impl)[1])
        return frozenset(uncalled - called)

    def _stubs(self, pipeline: Pipeline, scripts: EmitWriter, agent: set[str]) -> list[str]:
        """The ``extracted/`` modules this emit would leave as stubs that a step calls.

        A function only bound nodes call (via MCP) or only ``agent`` steps
        name (``do``: the agent does them) is never called, so it does not count.
        """
        cfg = self.config
        layout = _extracted_layout(pipeline)
        found = []
        for module, nodes in sorted(layout.items()):
            text = self._landed(module, nodes, scripts)
            if _is_stub_module(Path(f"{module}.py"), text, self._uncalled(nodes, agent)):
                found.append(f"scripts/extracted/{module}.py")
        for module in helper_module_names(cfg.extracted_source_dir, set(layout)):
            fresh = resolve_extracted_source(cfg.extracted_source_dir, module) or ""
            text = scripts.landed_content("extracted", f"{module}.py", content=fresh)
            if _is_stub_module(Path(f"{module}.py"), text):
                found.append(f"scripts/extracted/{module}.py")
        return found

    def emit(self, pipeline: Pipeline, output_dir: str | Path) -> dict[str, Path]:
        cfg = self.config
        # Everything that can refuse runs before the first write.
        identity = identity_for(
            pipeline, skill_dir=cfg.skill_dir, source_dir=cfg.extracted_source_dir
        )
        writer = EmitWriter(output_dir)
        scripts = writer.scoped("scripts")
        plan = self._plan(
            pipeline,
            self._implementations(pipeline, scripts),
            do_context(pipeline, identity.skill_md.parent, cfg.extracted_source_dir),
        )
        agent = agent_steps(plan)
        require_constant_parameters(pipeline, scripts, cfg.extracted_source_dir, agent)
        stubs = [] if cfg.allow_stubs else self._stubs(pipeline, scripts, agent)
        if stubs:
            raise ValueError(
                f"{len(stubs)} extracted/ module(s) would still be stubs, and a compiled skill "
                f"stops on its first call to one: {', '.join(stubs)}. Implement them beside "
                "pipeline.yaml (or rote compile again), then re-emit. If no run reaches them, "
                "pass --allow-stubs"
            )

        from rote.skill_target import HELPER_FILES, script_files

        agent_led = plan.get("lead") == "agent"
        if agent_led and not plan["parts"]:
            raise ValueError(
                "no step of this pipeline runs as code, so an agent-led compiled skill would "
                "be the source skill unchanged"
            )
        render = agent_led_skill_md if agent_led else skill_md
        written: dict[str, Path] = {
            "SKILL": writer.write(SKILL_FILE, content=render(identity, pipeline, plan)),
            "README": writer.write("README.md", content=readme(identity, pipeline, plan)),
            "run": scripts.write("run.py", content=run_py(identity, pipeline, plan)),
        }
        shipped = script_files(plan)
        for name, text in shipped.items():
            written[name.removesuffix(".py").removesuffix(".json")] = scripts.write(
                name, content=text
            )
        if agent_led:
            # The source skill's text is the body, so the files it points at
            # ship beside it, at the paths it names.
            own = {name.casefold() for name in _OWN_PATHS}
            taken: set[str] = set()
            for rel, text in source_files(identity.skill_md.parent).items():
                # Compared without case: on a case-insensitive disk `readme.md`
                # or `Scripts/x.py` would land on rote's own files.
                if rel.split("/")[0].casefold() not in own and rel.casefold() not in taken:
                    taken.add(rel.casefold())
                    written[rel] = writer.write(*rel.split("/"), content=text)
        for name in HELPER_FILES.keys() - shipped.keys():
            # A helper an earlier emit shipped and this plan does not need
            # (re-emitted with --judges session, or with no MCP step left):
            # a leftover would be code the skill can import but nothing vouches for.
            scripts.retire(name)
        written.update(
            {
                f"scripts/{label}": path
                for label, path in write_extracted_package(
                    scripts,
                    pipeline,
                    source_dir=cfg.extracted_source_dir,
                    generated_by=GENERATED_BY,
                    caller_note=_CALLER_NOTE,
                ).items()
            }
        )
        for module, nodes in _extracted_layout(pipeline).items():
            # The manifest's list of functions no step calls, so `rote emit`
            # does not report a DO step's stub as one that stops a run.
            uncalled = self._uncalled(nodes, agent)
            if uncalled:
                scripts.record_mcp_backed("extracted", f"{module}.py", functions=uncalled)
        writer.record(
            MANIFEST_KEY,
            {
                "name": identity.name,
                "pipeline": pipeline.name,
                "judges": cfg.judges,
                "backend": cfg.external_backend,
                "plan_sha256": plan_hash(plan_text(plan)),
                "lead": plan.get("lead", "driver"),
                "lead_reason": self.lead_reason,
            },
        )
        writer.finalize()
        return written


def run_stops(
    pipeline: Pipeline,
    root: Path,
    *,
    judges: JudgeMode = "session",
    backend: Literal["mcp", "api"] = "mcp",
) -> list[dict[str, Any]]:
    """The blocks a compiled skill's run stops at, from the plan its emit builds.

    ``root`` holds the deliverable's modules (``extracted/``), which decide
    which external calls are agent work. Raises :class:`rote.plan.PlanError`
    when the skill runtime cannot run the pipeline. One derivation for
    compile-report.md's Stops section and the scorecard's compiled side.
    """
    from rote.plan import build_plan
    from rote.skill_target._driver import stops

    plan = build_plan(
        pipeline,
        mcp="live",
        backend=backend,
        judges=judges,
        implementations=dict(
            implementations(
                pipeline, backend, lambda module, nodes: shipped_module(root, module, nodes)
            )
        ),
    )
    return stops(plan["steps"], helper_judges=judges == "helper")


def planned_stops(
    pipeline: Pipeline,
    *,
    judges: JudgeMode = "session",
    backend: Literal["mcp", "api"] = "mcp",
    code: Collection[str] = (),
) -> list[dict[str, Any]]:
    """The blocks a run would stop at, from a skeleton no module is written for yet.

    :func:`run_stops` reads the shipped modules to tell agent work from code.
    Before generation there are none, so the caller says which external calls
    the compile will write as ``code``; every other call with no tool the
    backend calls is the agent's (a DO block), as it is when left a stub. On
    the ``api`` backend every call is code: that compile writes each one as a
    researched vendor call.
    Raises :class:`rote.plan.PlanError` like :func:`run_stops`.
    """
    from rote.plan import build_plan
    from rote.skill_target._driver import stops

    unbacked = implementations(pipeline, backend, lambda _module, _nodes: "")
    status: dict[str, str] = {
        node: "implemented" if backend == "api" or node in code else "stub" for node in unbacked
    }
    plan = build_plan(pipeline, mcp="live", backend=backend, judges=judges, implementations=status)
    return stops(plan["steps"], helper_judges=judges == "helper")
