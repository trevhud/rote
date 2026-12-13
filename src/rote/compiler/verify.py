"""Check a compiler deliverable before the compile calls itself done.

The agent's deliverable is a directory: ``pipeline.yaml`` plus the
``extracted/`` modules and ``tests/`` it wrote. Each part makes promises
that are cheap to check and expensive to discover later:

* the IR validates (:func:`rote.ir.load_pipeline`);
* every module the IR points at parses on the oldest supported Python,
  defines the named symbol, and can take the node's payload
  (:func:`rote.contracts.check_contracts`);
* every ``pure_function`` is either implemented or a stub that says why
  it is one, and every implemented one is exercised by a generated test;
* the generated tests pass;
* the target runtime's adapter emits it (:func:`emit_findings`, a dry
  emit into a throwaway dir), so a compile never declares success on an
  IR that ``rote emit`` then refuses.

The orchestrator runs this on every natural stop of the agent and feeds
the rendered problems back into the SAME conversation
(:meth:`Verification.repair_instruction`), so the model that wrote the
code fixes it while it still has the skill in context. It runs once more
after the agent is done, and the CLI reports that final verdict.

Running the generated tests executes agent-written code, automatically,
on the machine running ``rote compile``, before anyone has reviewed it.
That is new exposure: the agent wrote that code from a SKILL.md that may
be third-party and is untrusted input (invariant #7), and a skill can
steer the agent into a test that reads a credential and sends it
somewhere. So the tests run in a subprocess with an environment built
from an allowlist (:func:`generated_test_env`): no inherited variables
beyond PATH and locale, so no ``ANTHROPIC_API_KEY``,
``CLOUDFLARE_API_TOKEN``, or ``ROTE_CLOUD_TOKEN``, and a throwaway HOME,
so ``~/.local/share/rote/cloud.json`` and other dotfiles resolve to an
empty directory. That is a credential boundary, not a sandbox: the
process can still open absolute paths and reach the network. For a skill
you do not trust, ``rote compile --no-verify-tests`` skips running them
(the static checks still run), and the tests can be reviewed and run by
hand.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Literal

from rote.compiler.api_docs import WebResearch, api_view, docs_findings
from rote.compiler.boundaries import PASSTHROUGH_UNREAD, boundary_findings
from rote.compiler.env_reads import env_findings
from rote.compiler.grounding import (
    GATE_PAYLOAD_NOT_SKILL_NOUNS,
    ContractQuestion,
    Grounding,
    contract_questions,
    grounding_findings,
)
from rote.compiler.prefix import (
    OPTIONAL_INPUT_REQUIRED,
    PrefixRun,
    omission_findings,
    run_more_samples,
    run_prefix_reading,
)
from rote.compiler.provenance import (
    PROVENANCE_NODE,
    REPORT_FILENAME,
    Assumption,
    assumptions,
    provenance_findings,
)
from rote.compiler.tool_grounding import (
    DECLARED_TOOL_UNBOUND,
    LOOP_TOOL_UNSERVED,
    MCP_ARGS_UNGROUNDED,
    result_field_checks,
    schema_sources,
    stale_bundled,
    tool_findings,
    tool_questions,
    unbound_tool_findings,
    unchecked_tools,
    unsent_constant_findings,
    unserved_loop_tool_findings,
)
from rote.contracts import (
    ContractFinding,
    NodeImplementation,
    check_contracts,
    implementation_status,
)
from rote.eval.sidecar import EVAL_SIDECAR_FILENAME, load_eval_estimates
from rote.ir import Node, NodeKind, Pipeline, load_pipeline
from rote.vendor_specs import RequestCheck, SpecStore, check_deliverable, spec_findings
from rote.vendor_specs.deps import VendorDepsError, install_vendor_deps
from rote.vendor_specs.docs import unfetched_sources

#: Wall-clock cap on one generated-test run. Pure-function tests are
#: millisecond-scale, so hitting this means an infinite loop, which the
#: agent can fix like any other failure.
GENERATED_TESTS_TIMEOUT_SECONDS = 120.0

#: How much pytest output a repair instruction carries. The tail holds the
#: failure summary; the whole log would re-bill every line on each turn.
_TEST_OUTPUT_CHARS = 6000

#: ``unverified``: the tests exist but were not run, because no OS sandbox
#: is available (and the user did not pass ``--trust-skill``) or pytest
#: cannot be imported. Either way the deliverable is unverified, said loudly,
#: never a quiet pass.
TestStatus = Literal["passed", "failed", "unverified"]


@dataclass(frozen=True)
class GeneratedTests:
    """One run of the agent-written ``tests/``."""

    status: TestStatus
    summary: str
    output: str = ""

    @property
    def passed(self) -> bool:
        return self.status == "passed"

    def as_dict(self) -> dict[str, object]:
        return {"passed": self.passed, "status": self.status, "summary": self.summary}


def _pytest_available() -> bool:
    import importlib.util

    return importlib.util.find_spec("pytest") is not None


#: Inherited variables a generated test may see. An allowlist, not a
#: scrub list: ``build_subscription_env`` removes the two Anthropic keys
#: because it must keep everything else a ``claude`` process needs, and
#: the suite's own guard removes the vendor keys it knows about. Neither
#: list knows every secret a developer exports (CLOUDFLARE_API_TOKEN,
#: ROTE_CLOUD_TOKEN, AWS_*, GITHUB_TOKEN...), and agent-written tests need
#: none of them. Pure-function tests need a PATH and a locale.
_INHERITED_TEST_ENV = ("PATH", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "SYSTEMROOT")


def generated_test_env(artifact_dir: Path, home: Path) -> dict[str, str]:
    """The whole environment the generated tests run with.

    ``home`` is an empty throwaway directory, so ``~/.local/share/rote``,
    ``~/.aws`` and every other dotfile resolve to nothing. The rest:

    * ``PYTHONPATH`` is the artifact dir, so ``from extracted.x import f``
      resolves without a conftest;
    * ``PYTHONDONTWRITEBYTECODE``: a repair round can rewrite a module
      within the same second at the same size (``+ 2`` to ``* 2``), and a
      stale .pyc then tests the old code. It also keeps __pycache__ out of
      the compiled output;
    * ``PYTHONNOUSERSITE`` and ``PYTEST_DISABLE_PLUGIN_AUTOLOAD``: the
      tests are plain pytest over the stdlib, so nothing from the user's
      site-packages or pytest plugins needs to load into them.
    """
    env = {k: os.environ[k] for k in _INHERITED_TEST_ENV if k in os.environ}
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        TMPDIR=str(home),
        XDG_CONFIG_HOME=str(home / ".config"),
        XDG_DATA_HOME=str(home / ".local" / "share"),
        PYTHONPATH=str(artifact_dir),
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONNOUSERSITE="1",
        PYTEST_DISABLE_PLUGIN_AUTOLOAD="1",
    )
    return env


def run_generated_tests(
    artifact_dir: Path | str,
    *,
    trust_skill: bool = False,
    extra_paths: tuple[Path, ...] = (),
) -> GeneratedTests | None:
    """Run ``<artifact_dir>/tests`` with pytest, if there is anything to run.

    By default the run happens inside an OS sandbox (:mod:`rote.compiler.sandbox`):
    no network, no reads outside the work dir and the interpreter, no exec
    of anything but the interpreter. With no sandbox available the tests
    are NOT run and the result is ``unverified``, never a pass.
    ``trust_skill`` (``--trust-skill``) runs them without a sandbox,
    with only the environment allowlist and an empty HOME between them and
    the user's machine.

    ``unverified`` (no sandbox, or no pytest) is reported in the compile
    output and the report, never treated as a pass, and never sent to the
    agent: it cannot fix the environment. pytest is a runtime dependency of
    rote-cli; it was dev-only once, and verification was silently off for
    every user, hiding a failing generated test from the repair loop.
    """
    root = Path(artifact_dir).resolve()
    tests_dir = root / "tests"
    if not tests_dir.is_dir() or not any(tests_dir.glob("test_*.py")):
        return None
    if not _pytest_available():
        return GeneratedTests(
            status="unverified",
            summary=(
                f"unverified: pytest not available for {sys.executable}, so the generated "
                f"tests were NOT run. Reinstall rote-cli (pytest is a dependency)"
            ),
        )

    def _pytest_args(scratch: Path) -> list[str]:
        # pytest walks up from the tests looking for a config file and
        # conftest.py files. Above the work dir is the user's project (or
        # their home), which is none of the tests' business and which the
        # sandbox denies reading. Pin the config, rootdir and conftest
        # boundary to what rote controls.
        ini = scratch / "pytest.ini"
        ini.write_text("[pytest]\n", encoding="utf-8")
        return [
            "-m",
            "pytest",
            "tests",
            "-c",
            str(ini),
            "--rootdir",
            str(root),
            "--confcutdir",
            str(root),
            "-q",
            "--no-header",
            "-p",
            "no:cacheprovider",
            "--tb=short",
            # A failed assertion on an overall outcome hides the finding that
            # caused it; the locals show it to the repair. pytest shortens
            # each local's repr when not verbose (-q), so the output budget
            # holds. Locals come from this confined run only: the env is the
            # allowlist above, and anything else a test can reach it could
            # already print.
            "--showlocals",
        ]

    run = run_confined(
        root,
        _pytest_args,
        trust_skill=trust_skill,
        timeout=GENERATED_TESTS_TIMEOUT_SECONDS,
        extra_paths=extra_paths,
    )
    if run.unconfined_reason is not None:
        return GeneratedTests(
            status="unverified",
            summary=(
                f"generated tests NOT run: no OS sandbox ({run.unconfined_reason}). Review "
                f"them, then pass --trust-skill to run them without one"
            ),
        )
    if run.timed_out:
        return GeneratedTests(
            status="failed",
            summary=f"timed out after {GENERATED_TESTS_TIMEOUT_SECONDS:.0f}s",
            output="The generated tests did not finish; look for an unbounded loop.",
        )
    text = run.stdout + run.stderr
    # pytest's summary is the last line of stdout. The last line of the
    # combined text was whatever the interpreter wrote to stderr on its way
    # out: a uv-managed Python's ncurses, finding no terminfo inside the
    # sandbox, prints "using dumb terminal settings." there. stderr is the
    # summary only when pytest never got that far (a crash at startup).
    lines = run.stdout.strip().splitlines() or text.strip().splitlines()
    return GeneratedTests(
        status="passed" if run.returncode == 0 else "failed",
        summary=lines[-1] if lines else f"pytest exited {run.returncode} with no output",
        output=text[-_TEST_OUTPUT_CHARS:],
    )


@dataclass(frozen=True)
class ConfinedRun:
    """One run of agent-written code under :func:`run_confined`."""

    returncode: int | None = None
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False
    #: Set when nothing ran: no OS sandbox, and ``--trust-skill`` was not given.
    unconfined_reason: str | None = None
    #: The scratch files named in ``read_back``, read before the scratch dir
    #: is deleted (``None`` for one the run did not write).
    files: dict[str, str | None] = field(default_factory=dict)


def run_confined(
    root: Path,
    python_args: Callable[[Path], list[str]],
    *,
    trust_skill: bool,
    timeout: float,
    read_back: tuple[str, ...] = (),
    extra_paths: tuple[Path, ...] = (),
    program: Path | None = None,
) -> ConfinedRun:
    """Run the interpreter on agent-written code in ``root``, confined.

    The one way rote executes what the agent wrote: the generated tests
    and the deterministic prefix run both go through here. ``python_args``
    gets a private scratch dir (readable and writable inside the sandbox)
    and returns the interpreter arguments. The environment is
    :func:`generated_test_env`; the OS sandbox is
    :mod:`rote.compiler.sandbox`, skipped only with ``trust_skill``.
    ``read_back`` names scratch files to return in :attr:`ConfinedRun.files`.
    ``extra_paths`` are import roots the code also needs (the app's vendor
    libraries, :mod:`rote.vendor_specs.deps`): on ``PYTHONPATH``, and
    readable inside the sandbox. ``program`` runs that executable in place of
    the interpreter (node, for a TypeScript port's check), confined the same
    way and allowed as one resolved file.
    """
    from rote.compiler import sandbox

    box: sandbox.Sandbox | None = None
    if not trust_skill:
        box, why = sandbox.detect()
        if box is None:
            return ConfinedRun(unconfined_reason=why)
        programs = (program,) if program is not None else ()
        unsafe = sandbox.refusal(
            sandbox.with_programs(sandbox.current_layout(extra_paths), programs)
        )
        if unsafe is not None:
            return ConfinedRun(
                unconfined_reason=f"the vendor libraries cannot be confined: {unsafe}"
            )
    try:
        with tempfile.TemporaryDirectory(prefix="rote-test-") as scratch_str:
            scratch = Path(scratch_str).resolve()
            home = scratch / "home"
            home.mkdir()
            args = python_args(scratch)
            env = generated_test_env(root, home)
            extra = [str(p) for p in extra_paths]
            if box is None:
                env["PYTHONPATH"] = os.pathsep.join([str(root), *extra])
                argv = [str(program) if program is not None else sys.executable, *args]
            elif program is not None:
                argv, env = sandbox.wrap(
                    box,
                    [os.path.realpath(program), *args],
                    root,
                    scratch,
                    env,
                    extra_read_dirs=extra_paths,
                    programs=(program,),
                )
            else:
                # -S: no site processing, so no .pth file (which can point
                # anywhere and run code) is read. The site-packages dirs that
                # hold pytest are passed explicitly instead.
                env["PYTHONPATH"] = os.pathsep.join([str(root), *extra, *sandbox.import_path()])
                argv, env = sandbox.wrap(
                    box,
                    [sandbox.launch_executable(), "-S", *args],
                    root,
                    scratch,
                    env,
                    extra_read_dirs=extra_paths,
                )
            proc = subprocess.run(
                argv, cwd=root, env=env, capture_output=True, text=True, timeout=timeout
            )
            files = {
                name: (scratch / name).read_text(encoding="utf-8")
                if (scratch / name).is_file()
                else None
                for name in read_back
            }
            return ConfinedRun(
                returncode=proc.returncode,
                stdout=proc.stdout or "",
                stderr=proc.stderr or "",
                files=files,
            )
    except subprocess.TimeoutExpired:
        return ConfinedRun(timed_out=True)


def _tested_symbols(artifact_dir: Path) -> set[str]:
    """Every identifier the generated tests mention.

    A deliberately loose reading: a test that names the function at all
    counts. The point is to catch an implementation nobody wrote a test
    for, not to grade the tests.
    """
    names: set[str] = set()
    tests_dir = artifact_dir / "tests"
    if not tests_dir.is_dir():
        return names
    for path in tests_dir.rglob("*.py"):
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
            names.update(re.findall(r"[A-Za-z_][A-Za-z0-9_]*", text))
        except OSError:
            continue
    return names


#: The finding kind for an ``eval.yaml`` that fails its schema. ``rote
#: compile`` skips the scorecard on it rather than raising after the run.
SIDECAR_INVALID = "eval_sidecar_invalid"


def sidecar_findings(artifact_dir: Path) -> list[ContractFinding]:
    """The agent's ``eval.yaml``, checked against the schema ``rote eval`` loads.

    The sidecar is optional, but one that does not validate is not: the
    scorecard ``rote compile`` builds after the run would raise on it,
    killing the compile after the agent was paid, and every later
    ``rote eval`` of the output would fail the same way. Found on two
    committed runs (a per-path ``totals`` block, per-step ``notes``).
    """
    path = artifact_dir / EVAL_SIDECAR_FILENAME
    if not path.is_file():
        return []
    try:
        load_eval_estimates(path)
    except Exception as e:  # noqa: BLE001 (YAML or schema: the agent's to fix either way)
        return [
            ContractFinding(
                node_id=EVAL_SIDECAR_FILENAME,
                kind=SIDECAR_INVALID,
                severity="error",
                message=(
                    f"{path} does not match the eval sidecar schema "
                    f"(references/eval-estimates.md): {e}"
                ),
                path=str(path),
            )
        ]
    return []


def _deliverable_findings(
    pipeline: Pipeline,
    artifact_dir: Path,
    implementations: list[NodeImplementation],
    api_backend: bool = False,
    web_research: WebResearch | None = None,
) -> list[ContractFinding]:
    """The rules that hold for a fresh compile, but not for any IR on disk.

    ``check_contracts`` also runs on hand-written and older pipelines at
    ``rote emit`` time, where an unwritten module is the documented stub
    path. A compile is held to more: a ``pure_function`` is code the
    skill describes, so the agent either writes it or says why not.

    ``api_backend`` (``--backend api``) holds every ``external_call`` to the
    same rules, since its module is the call that runs, and to citing the
    docs page each vendor call was written from
    (:func:`rote.compiler.api_docs.docs_findings`).
    """
    findings: list[ContractFinding] = []
    tested = _tested_symbols(artifact_dir)
    kinds = {n.id: n.kind for n in pipeline.nodes}
    held = {NodeKind.PURE_FUNCTION, *([NodeKind.EXTERNAL_CALL] if api_backend else [])}
    if api_backend:
        findings += docs_findings(pipeline, artifact_dir, implementations, web_research)
    for impl in implementations:
        kind = kinds.get(impl.node_id)
        if kind not in held:
            continue
        assert kind is not None
        vendor = kind is NodeKind.EXTERNAL_CALL
        unstated = (
            "the docs leave a request or response shape unconfirmed"
            if vendor
            else "the skill leaves a fact unstated"
        )
        rel, _, symbol = impl.impl.partition(":")
        if impl.status == "absent" and (artifact_dir / rel).is_file():
            # The module exists but does not parse, decode, or define the
            # symbol; check_contracts already says which.
            continue
        if impl.status == "absent":
            findings.append(
                ContractFinding(
                    node_id=impl.node_id,
                    kind=f"{kind.value}_not_written",
                    severity="error",
                    message=(
                        f"{impl.impl} does not exist. Write the function, or a stub "
                        f"whose NotImplementedError message says what the skill "
                        f"{'or the docs leave' if vendor else 'leaves'} unstated "
                        f"(implementation.md)"
                    ),
                    path=rel,
                )
            )
        elif impl.status == "stub" and not impl.reason:
            findings.append(
                ContractFinding(
                    node_id=impl.node_id,
                    kind="unexplained_stub",
                    severity="error",
                    message=(
                        f"{symbol}() is a stub with no reason. A {kind.value} stays "
                        f"a stub only when {unstated}; raise "
                        f"NotImplementedError('<what is missing and why>') so the "
                        f"decision is reviewable (implementation.md)"
                    ),
                    path=rel,
                )
            )
        elif impl.status == "implemented" and symbol not in tested:
            findings.append(
                ContractFinding(
                    node_id=impl.node_id,
                    kind="untested_implementation",
                    severity="error",
                    message=(
                        f"{symbol}() is implemented but no file under tests/ calls "
                        f"it. Add cases derived from the skill's own rules and "
                        f"examples (implementation.md)"
                    ),
                    path=rel,
                )
            )
    return findings


@dataclass(frozen=True)
class EmitTarget:
    """The runtime a compile will emit for, so verification can emit it first."""

    runtime: str
    external_backend: str | None = None
    #: ``--runtime skill`` only: the skill being compiled (whose name and
    #: description the emitted skill keeps) and who answers its judges.
    skill_dir: Path | None = None
    judges: str | None = None

    def __post_init__(self) -> None:
        from rote.adapters import ADAPTERS

        if self.runtime not in ADAPTERS:
            raise ValueError(
                f"Unknown runtime {self.runtime!r}. Available: {', '.join(sorted(ADAPTERS))}"
            )
        if self.runtime == "skill" and self.skill_dir is None:
            # A dry emit cannot vouch for a work dir's source_skill (no
            # provenance yet), and the agent cannot fix that refusal.
            raise ValueError("EmitTarget('skill') needs the skill_dir being compiled")


def _impl_reads(
    node: Node, root: Path, trees: dict[Path, ast.Module | None]
) -> tuple[ast.FunctionDef | ast.AsyncFunctionDef, set[str]] | None:
    """The node's impl function and every name its body reads, or ``None``
    when that cannot be decided from the code: no impl, a module that does
    not parse, no top-level function by that name, or a body that can read
    a named parameter without naming it (``locals()``, ``vars()``).

    ``**kwargs`` is no such way: it never holds a named parameter, so
    ``def f(x, limit, **kw): return kw`` still never reads ``limit``. An
    exemption for it hid exactly that dead config.
    """
    if node.impl is None:
        return None
    rel, _, symbol = node.impl.partition(":")
    path = root / rel
    if path not in trees:
        try:
            trees[path] = ast.parse(path.read_text(encoding="utf-8"))
        except (OSError, SyntaxError, UnicodeDecodeError):
            trees[path] = None
    tree = trees[path]
    fn = next(
        (
            s
            for s in (tree.body if tree is not None else [])
            if isinstance(s, (ast.FunctionDef, ast.AsyncFunctionDef)) and s.name == symbol
        ),
        None,
    )
    if fn is None:
        return None
    # The body only: a default value or a decorator is not a read.
    used = {n.id for stmt in fn.body for n in ast.walk(stmt) if isinstance(n, ast.Name)}
    if used & {"locals", "vars"}:
        return None
    return fn, used


def _parameters(fn: ast.FunctionDef | ast.AsyncFunctionDef) -> set[str]:
    return {a.arg for a in [*fn.args.posonlyargs, *fn.args.args, *fn.args.kwonlyargs]}


def unused_input_questions(
    pipeline: Pipeline, root: Path, implementations: list[NodeImplementation]
) -> list[ContractQuestion]:
    """Each implemented pure_function input bound to another node that its code never uses.

    A data-flow edge the step does not need is not harmless: the step waits
    on that node, and fails when it fails. A real expense-audit compile made
    its duplicate and late checks read the currency conversion, which the
    skill stops on an unknown currency, so neither check ran. Whether the
    edge is needed is decided by the code, not by the skill's wording: a
    parameter the function body never names. Listed for review, never a
    failure, since the edge may still order the steps on purpose."""
    implemented = {i.node_id for i in implementations if i.status == "implemented"}
    in_loops = {sub for n in pipeline.nodes for sub in (n.loop_body or [])}
    trees: dict[Path, ast.Module | None] = {}
    out: list[ContractQuestion] = []
    for node in pipeline.nodes:
        if node.kind is not NodeKind.PURE_FUNCTION or node.id not in implemented:
            continue
        if node.id in in_loops:
            continue
        found = _impl_reads(node, root, trees)
        if found is None:
            continue
        fn, used = found
        params = _parameters(fn)
        for param, ref in (node.inputs or {}).items():
            source = ref.split(".", 1)[0]
            if source == "pipeline" or param not in params or param in used:
                continue
            out.append(
                ContractQuestion(
                    node.id,
                    f"{node.id} reads {ref} as `{param}`, but its code never uses it: the "
                    f"step waits on {source}, and fails when {source} fails. Remove the "
                    "input if the step does not need it",
                )
            )
    return out


#: A constant the impl takes as a parameter and never reads.
UNUSED_CONSTANT = "unused_constant"
#: A System-1 decision the agent says is wrong, which rote did not apply.
UNAPPLIED_PROPOSAL = "unapplied_proposal"
#: A compiled skill's DO step that cannot tell the agent how to redo the step.
DO_HANDOFF_THIN = "do_handoff_thin"

#: Findings that are repaired like errors and, if they survive, warnings
#: (:attr:`Verification.review_gaps`), besides the provenance ones.
#: A module reported a value its step uses and no input holds, and no binding
#: was added for it (rote.compiler.system1.generate.missing_value_findings).
VALUE_NOT_DELIVERED = "value_not_delivered"

REVIEW_GAP_KINDS = frozenset(
    {
        VALUE_NOT_DELIVERED,
        UNUSED_CONSTANT,
        DECLARED_TOOL_UNBOUND,
        MCP_ARGS_UNGROUNDED,
        LOOP_TOOL_UNSERVED,
        UNAPPLIED_PROPOSAL,
        GATE_PAYLOAD_NOT_SKILL_NOUNS,
        OPTIONAL_INPUT_REQUIRED,
        PASSTHROUGH_UNREAD,
        DO_HANDOFF_THIN,
    }
)


def do_handoff_findings(
    pipeline: Pipeline,
    root: Path,
    target: EmitTarget | None,
    implementations: list[NodeImplementation],
) -> tuple[list[ContractFinding], list[ContractQuestion]]:
    """Each DO step of a compiled skill whose block would not say how to redo it (#336).

    A DO step is the agent redoing what the source skill did, from what the
    block shows: the skill's text for the step (the node's ``source.section``)
    and the stub's docstring, the contract its answer must meet for the steps
    after it. A missing contract is a review gap, sent back to the agent,
    which writes the module. A missing section is too on a full-rubric
    compile, and an Open question on a System-1 one: there rote decides and
    restores ``source``, so asking the agent to change it would spend repair
    rounds on something it cannot touch.
    """
    if target is None or target.runtime != "skill" or target.skill_dir is None:
        return [], []
    from rote.adapters.skill import do_context
    from rote.plan import PlanError, build_plan

    if not (target.skill_dir / "SKILL.md").is_file():
        return [], []
    try:
        plan = build_plan(
            pipeline,
            mcp="live",
            backend="api" if target.external_backend == "api" else "mcp",
            implementations={i.node_id: i.status for i in implementations},
        )
        context = do_context(pipeline, target.skill_dir, root)
    except (PlanError, OSError, ValueError):
        return [], []  # the dry emit and the skill checks report these
    system1 = (root / "system1" / "skeleton.yaml").is_file()
    findings: list[ContractFinding] = []
    questions: list[ContractQuestion] = []
    for step in plan["steps"]:
        if step.get("kind") != "do":
            continue
        node = pipeline.node_by_id(step["id"])
        have = context.get(node.id, {})
        missing = []
        if "instructions" not in have:
            why = have.get("why", "no section")
            if system1:
                questions.append(
                    ContractQuestion(
                        node_id=node.id,
                        text=(
                            f"{node.id} is a DO step and its block cannot show the skill's text "
                            f"for it ({why}): the agent that runs the compiled skill redoes it "
                            "from the description alone"
                        ),
                    )
                )
            else:
                missing.append(
                    f"the skill's text for it ({why}): set the node's `source.section` to "
                    "the one SKILL.md heading the step comes from"
                )
        if "contract" not in have:
            missing.append(
                "its contract: give the stub a docstring saying what its answer must hold "
                "(every field the steps after it read)"
            )
        if not missing:
            continue
        findings.append(
            ContractFinding(
                node_id=node.id,
                kind=DO_HANDOFF_THIN,
                severity="warning",
                message=(
                    f"{node.id} is a DO step (the agent does it with its own tools), and its "
                    f"block cannot tell the agent how to redo the step the way the skill "
                    f"does. It needs {' and '.join(missing)}"
                ),
                path=node.impl,
            )
        )
    return findings, questions


def unapplied_proposal_findings(root: Path) -> list[ContractFinding]:
    """Each proposal in ``system1/proposals.yaml``, as a review gap.

    A proposal is the agent saying the pipeline rote decided differs from the
    skill: a real compile proposed turning a renderer into the tool call the
    skill requires (#310), another a condition on two questions the skill
    asks only sometimes (#309). rote never applies one, since that would be a
    model overriding a decision, so the pipeline ships without it. It used to
    reach only the report's Open questions, and the compile said it
    verified with nothing unresolved. It is a review gap, not an error (the
    user's rule): the agent is asked once to meet the skill without the
    change and withdraw it, and one that survives is listed for a person."""
    from rote.compiler.system1.enforce import PROPOSALS_FILENAME, proposals
    from rote.compiler.system1.skeleton import BRIEF_DIRNAME

    found, unreadable = proposals(root)
    where = f"{BRIEF_DIRNAME}/{PROPOSALS_FILENAME}"
    if unreadable is not None:
        return [
            ContractFinding(
                node_id="(pipeline)",
                kind=UNAPPLIED_PROPOSAL,
                severity="warning",
                message=f"{unreadable}; fix or delete it",
                path=where,
            )
        ]
    return [
        ContractFinding(
            node_id=str(p.node),
            kind=UNAPPLIED_PROPOSAL,
            severity="warning",
            message=(
                f"the agent proposes {p.field} -> {p.value!r} on `{p.node}` ({p.verdict}), "
                f"because: {p.reason or 'no reason given'}. rote does not apply proposals, "
                f"so the compiled pipeline does not do this. A person decides whether the "
                f"skill needs it"
            ),
            path=where,
        )
        for p in found
    ]


def unused_constant_findings(
    pipeline: Pipeline, root: Path, implementations: list[NodeImplementation]
) -> list[ContractFinding]:
    """Each node constant its implementation accepts and never reads.

    Every Python runtime merges a node's ``constants`` into its impl's
    arguments, so a constant the function takes and then ignores is dead
    config: editing it in pipeline.yaml changes nothing. A real
    docs-digest compile took ``result_limit`` and sliced with its own
    module-level ``RESULT_LIMIT = 5``. Decided from the code alone: the
    parameter is named nowhere in the function body, and the body has no
    ``locals()`` or ``vars()`` that could read it unnamed (``**kwargs``
    cannot: it never holds a named parameter). A
    review gap, not an error: it goes back for repair, and a reviewer
    closes it if it survives."""
    implemented = {i.node_id for i in implementations if i.status == "implemented"}
    held = {NodeKind.PURE_FUNCTION, NodeKind.EXTERNAL_CALL}
    trees: dict[Path, ast.Module | None] = {}
    out: list[ContractFinding] = []
    for node in pipeline.nodes:
        if node.kind not in held or node.id not in implemented or not node.constants:
            continue
        found = _impl_reads(node, root, trees)
        if found is None:
            continue
        fn, used = found
        params = _parameters(fn)
        assert node.impl is not None
        rel = node.impl.partition(":")[0]
        for key, value in node.constants.items():
            if key not in params or key in used:
                continue
            out.append(
                ContractFinding(
                    node_id=node.id,
                    kind=UNUSED_CONSTANT,
                    severity="warning",
                    message=(
                        f"{fn.name}() takes the constant `{key}` (pipeline.yaml: "
                        f"{json.dumps(value)}) but never reads it, so editing the constant "
                        f"changes nothing. Make the logic read the parameter: a module-level "
                        f"copy is only the default for a direct call"
                    ),
                    path=rel,
                )
            )
    return out


def judge_spec_findings(pipeline: Pipeline) -> list[ContractFinding]:
    """Every llm_judge whose ``signature_spec`` is missing or still the skeleton's.

    The legacy ``signature`` path only emits on the Python runtimes. The
    TypeScript adapters need the spec, and a logged-in compile emits
    cloudflare by default, so a judge without one is a pipeline that breaks
    the moment it is emitted for another runtime. A real System-1 compile
    shipped exactly that and failed at the cloudflare emit. System-1 now
    writes each spec's input schema itself; the agent owes the prompt and
    the output fields, and an empty one of either is a judge that answers
    nothing useful.
    """
    findings: list[ContractFinding] = []
    for n in pipeline.nodes:
        if n.kind.value != "llm_judge":
            continue
        spec = n.signature_spec
        missing = (
            ["signature_spec"]
            if spec is None
            else [
                part
                for part, empty in (
                    ("a prompt", not spec.prompt.strip()),
                    ("output fields", not spec.output_schema.get("properties")),
                )
                if empty
            ]
        )
        if missing:
            findings.append(
                ContractFinding(
                    node_id=n.id,
                    kind="incomplete_signature_spec",
                    severity="error",
                    message=(
                        f"llm_judge `{n.id}` is missing {' and '.join(missing)}. Write it "
                        "under its signature_spec in system1/text.yaml (prompt, "
                        "output_schema with properties), so the judge emits on every runtime"
                    ),
                    path="pipeline.yaml",
                )
            )
    return findings


def emit_findings(
    pipeline: Pipeline, artifact_dir: Path, target: EmitTarget | None
) -> list[ContractFinding]:
    """What the target adapter refuses, found by emitting into a temp dir.

    An adapter enforces rules no validator states: the python adapter
    refuses a hitl_gate, an MCP-incapable adapter refuses an mcp-only
    node, and emission is template code over an LLM-written IR that can
    fail in ways nobody anticipated. A dry emit runs exactly what
    ``rote emit`` will run, with the same extracted sources, so the repair
    loop sees the refusal while the agent can still fix it. A real
    bdr-outreach compile ($4.46) passed verification and then exited 1 at
    emit; that rule is now IR validation too, and this is what catches
    the next one.
    """
    if target is None:
        return []
    from rote.adapters import get_adapter

    adapter = get_adapter(
        target.runtime,
        external_backend=target.external_backend,
        extracted_source_dir=artifact_dir,
        skill_dir=target.skill_dir,
        judges=target.judges,
        # A stub is the compile's documented path for vendor code it cannot
        # write; the compile-only rules report it, and `rote emit` refuses it
        # (on --runtime skill only a pure_function's: an external_call stub is
        # a DO step there, decided from these same modules, so this dry emit
        # and the real one build one plan). Sent back here, it would ask the
        # agent to write vendor calls from memory.
        allow_stubs=True,
    )
    # A compiled skill keeps its code under scripts/.
    code_dir = "scripts" if target.runtime == "skill" else ""
    with tempfile.TemporaryDirectory(prefix="rote-dry-emit-") as out:
        try:
            adapter.emit(pipeline, Path(out) / "runtime")
            unshipped = unshipped_imports(Path(out) / "runtime" / code_dir)
        except Exception as e:  # noqa: BLE001 (every refusal is the agent's to fix)
            return [
                ContractFinding(
                    node_id="(pipeline)",
                    kind="emit_refused",
                    severity="error",
                    message=(
                        f"`rote emit --runtime {target.runtime}` refuses this "
                        f"pipeline: {type(e).__name__}: {e}"
                    ),
                    path="pipeline.yaml",
                )
            ]
    return [
        ContractFinding(
            node_id="(pipeline)",
            kind="unshipped_module",
            severity="error",
            message=(
                f"{path} imports extracted.{module}, but the emitted runtime has no "
                f"extracted/{module}.py: write it beside pipeline.yaml, or import "
                "only modules that exist"
            ),
            path=path,
        )
        for path, module in unshipped
    ]


def _optional_imports(tree: ast.Module) -> set[int]:
    """``id()`` of every import in a ``try`` body whose handlers catch ImportError."""
    found: set[int] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Try):
            continue
        caught = {name for h in node.handlers for name in _handler_names(h.type)}
        if caught & {"ImportError", "ModuleNotFoundError"}:
            for stmt in node.body:
                found |= {
                    id(n) for n in ast.walk(stmt) if isinstance(n, ast.Import | ast.ImportFrom)
                }
    return found


def _handler_names(expr: ast.expr | None) -> list[str]:
    if isinstance(expr, ast.Name):
        return [expr.id]
    if isinstance(expr, ast.Tuple):
        return [e.id for e in expr.elts if isinstance(e, ast.Name)]
    return []


def unshipped_imports(runtime_dir: Path) -> list[tuple[str, str]]:
    """(file, module) for every ``extracted`` import the emitted runtime cannot satisfy.

    Checked on the EMITTED output, not the work dir: two real --system1
    deliverables passed verification and then crashed at run time on
    ``extracted._common`` / ``extracted.rule_tables``, which the work dir
    had and the emitted runtime did not. Static (AST) resolution, so no
    deliverable code runs outside the test sandbox.

    An import inside a ``try`` that catches ImportError is optional by
    construction and is not counted: the verbatim inference helper imports
    ``extracted._rote_mcp`` that way for agent loops only, and a dbos
    pipeline with a judge and no called MCP binding (every ``--backend api``
    one) was failing verification on it.
    """
    extracted = runtime_dir / "extracted"
    have = {p.stem for p in extracted.glob("*.py")} if extracted.is_dir() else set()
    missing: list[tuple[str, str]] = []
    for path in sorted(runtime_dir.rglob("*.py")):
        rel = str(path.relative_to(runtime_dir))
        try:
            tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
        except SyntaxError:
            continue  # reported by the syntax check, not here
        inside = path.parent == extracted
        optional = _optional_imports(tree)
        for node in ast.walk(tree):
            if id(node) in optional:
                continue
            wanted: list[str] = []
            if isinstance(node, ast.Import):
                wanted = [
                    a.name.split(".")[1] for a in node.names if a.name.startswith("extracted.")
                ]
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if node.level == 0 and mod.startswith("extracted."):
                    wanted = [mod.split(".")[1]]
                elif node.level == 0 and mod == "extracted":
                    wanted = [a.name for a in node.names]
                elif node.level == 1 and inside:
                    wanted = [mod.split(".")[0]] if mod else [a.name for a in node.names]
            for module in wanted:
                if module not in have and (rel, module) not in missing:
                    missing.append((rel, module))
    return missing


#: The rubric's write-once rules, restated in every repair turn. A resumed
#: conversation is far from the rubric: a real ops-report repair round
#: spent three turns on separate Edits to compile-report.md, a file rote
#: now renders itself, and every repair round closed with a 400 to 650
#: token summary that nobody reads (rote prints the verdict).
WRITE_ONCE_RULES = (
    "Do not write or edit compile-report.md: rote renders it from your "
    "pipeline.yaml and code. Do not touch progress.ndjson. Send independent "
    "fixes as parallel tool calls in one turn. When you are done, end your "
    "turn with one short sentence, not a summary: rote reports the result."
)


@dataclass(frozen=True)
class Verification:
    """The verdict on one deliverable directory."""

    pipeline: Pipeline | None
    pipeline_error: str | None = None
    findings: list[ContractFinding] = field(default_factory=list)
    implementations: list[NodeImplementation] = field(default_factory=list)
    tests: GeneratedTests | None = None
    #: Every ``# rote: assumption:`` marker, for review. Never a failure.
    assumptions: list[Assumption] = field(default_factory=list)
    #: The pipeline's deterministic steps run on the sample input, when
    #: there is one (:mod:`rote.compiler.prefix`). Its failures are in
    #: ``findings``.
    prefix: PrefixRun | None = None
    #: Contracts nothing grounded (no sample input, unrecorded tool
    #: results), listed for review. Never a failure.
    questions: list[ContractQuestion] = field(default_factory=list)
    #: ``--backend api``: every vendor request, checked against its spec.
    spec_checks: list[RequestCheck] = field(default_factory=list)
    #: ``{server: [tool, ...]}`` whose arguments no schema checked
    #: (:func:`rote.compiler.tool_grounding.unchecked_tools`).
    unchecked_tools: dict[str, list[str]] = field(default_factory=dict)
    #: ``{server: why}`` for the registered servers rote did not list
    #: (:attr:`rote.compiler.grounding.Grounding.unlisted`).
    unlisted_servers: dict[str, str] = field(default_factory=dict)
    #: ``{server: what grounded its bound tools}``
    #: (:func:`rote.compiler.tool_grounding.schema_sources`).
    tool_sources: dict[str, str] = field(default_factory=dict)
    #: ``server.tool`` whose live schema differs from the skill's bundled
    #: snapshot (:func:`rote.compiler.tool_grounding.stale_bundled`).
    stale_bundled_tools: list[str] = field(default_factory=list)

    @property
    def errors(self) -> list[ContractFinding]:
        return [f for f in self.findings if f.severity == "error"]

    @property
    def review_gaps(self) -> list[ContractFinding]:
        """Findings that are repaired but are not a failure: provenance
        declarations that are missing, not false (see
        :mod:`rote.compiler.provenance`), and :data:`REVIEW_GAP_KINDS`."""
        return [
            f
            for f in self.findings
            if f.severity == "warning"
            and (f.node_id == PROVENANCE_NODE or f.kind in REVIEW_GAP_KINDS)
        ]

    @property
    def provenance_gaps(self) -> list[ContractFinding]:
        return [f for f in self.review_gaps if f.node_id == PROVENANCE_NODE]

    def provenance_report(self) -> dict[str, object]:
        """Counts and lists for ``--json``, progress.jsonl and ``rote analyze``."""
        provenance_errors = [f for f in self.errors if f.node_id == PROVENANCE_NODE]
        return {
            "assumptions": len(self.assumptions),
            "errors": len(provenance_errors),
            "review_gaps": len(self.provenance_gaps),
            "assumption_list": [a.as_dict() for a in self.assumptions],
            "findings": [f.as_dict() for f in provenance_errors + self.provenance_gaps],
        }

    @property
    def ok(self) -> bool:
        return (
            self.pipeline_error is None
            and not self.errors
            and (self.tests is None or self.tests.status != "failed")
        )

    def repair_instruction(self, artifact_dir: Path) -> str | None:
        """The user turn that asks the agent to fix what failed, or ``None``.

        Verbatim problems, the paths they are in, and a scope rule: fix
        only what is named. The scope rule is also the cost rule, since
        every turn of a resumed conversation re-reads the whole context.
        """
        if self.pipeline_error is not None:
            return (
                f"The pipeline.yaml you wrote fails IR validation. Fix "
                f"{artifact_dir / 'pipeline.yaml'} so it validates; change only what "
                f"the errors name, then end your turn. {WRITE_ONCE_RULES}\n\n"
                f"Validation errors:\n{self.pipeline_error}"
            )
        if self.ok and not self.review_gaps:
            return None
        parts = [
            f"rote checked the deliverable in {artifact_dir} and found problems. "
            f"Fix each one; change only what they name, then end your turn. Do not "
            f"weaken an assertion that encodes a rule from the skill, and do not turn "
            f"a working implementation into a stub to silence a failure: if a test "
            f"and the implementation disagree, the skill decides which is wrong. "
            f"{WRITE_ONCE_RULES}"
        ]
        if self.errors:
            parts.append(
                "Contract problems:\n"
                + "\n".join(f"- {f.node_id}: {f.message}" for f in self.errors)
            )
        if self.provenance_gaps:
            parts.append(
                "Provenance gaps (a reviewer needs these declared; close each one):\n"
                + "\n".join(f"- {f.message}" for f in self.provenance_gaps)
            )
        proposed = [f for f in self.review_gaps if f.kind == UNAPPLIED_PROPOSAL]
        if proposed:
            parts.append(
                "Proposals rote will not apply, so the pipeline differs from the skill "
                "where each says. Where your code can meet the skill without the change, "
                "do so and delete the entry from system1/proposals.yaml; where "
                "it cannot, keep the entry and a person decides:\n"
                + "\n".join(f"- {f.node_id}: {f.message}" for f in proposed)
            )
        dead = [
            f
            for f in self.review_gaps
            if f.node_id != PROVENANCE_NODE and f.kind != UNAPPLIED_PROPOSAL
        ]
        if dead:
            parts.append(
                "Dead configuration (close each one):\n"
                + "\n".join(f"- {f.node_id} ({f.path}): {f.message}" for f in dead)
            )
        if self.tests is not None and self.tests.status == "failed":
            parts.append(
                f"The generated tests fail ({self.tests.summary}). pytest output, "
                f"run as `python -m pytest tests` from {artifact_dir}:\n\n"
                f"{self.tests.output}"
            )
        return "\n\n".join(parts)


#: The subdirectories a deliverable's code lives in, and so the ones an
#: update run's partial work dir is overlaid on.
_CODE_DIRS = ("extracted", "signatures", "tests")


def verify_deliverable(
    artifact_dir: Path | str,
    *,
    base_dir: Path | str | None = None,
    run_tests: bool = True,
    skill_dir: Path | str | None = None,
    trust_skill: bool = False,
    emit_target: EmitTarget | None = None,
    strict_provenance: bool = False,
    grounding: Grounding | None = None,
    portable_judges: bool = False,
    web_research: WebResearch | None = None,
    spec_store: SpecStore | None = None,
) -> Verification:
    """Verify the deliverable in ``artifact_dir`` (the dir holding pipeline.yaml).

    ``base_dir`` is for ``compile --update``: the agent's work dir then
    holds only what it rewrote, and the modules it left alone live in the
    previous output. Verifying the work dir alone would report every
    untouched module as missing, so the check runs on the previous code
    with the work dir laid over it, which is exactly what the merge into
    the output will produce.

    ``skill_dir`` is the source skill. With it, every ``# skill: "..."``
    citation in the extracted modules must quote text the skill actually
    contains (see :mod:`rote.compiler.provenance`).

    ``emit_target`` is the runtime the compile emits for. With it, the
    deliverable must also survive that adapter's emit (:func:`emit_findings`).

    ``strict_provenance`` (``--strict-provenance``) makes every provenance
    finding an error, review gaps included.

    ``web_research`` is what the agent fetched so far (``--backend api``):
    with it, a cited docs page the agent never fetched is an error.

    ``spec_store`` (``--backend api``) is where vendor specs come from: every
    vendor request in an external_call module is checked against its
    vendor's machine-readable spec (:mod:`rote.vendor_specs`), and each
    violation is an error. ``spec_checks`` on the result lists every request.

    ``grounding`` is what the compile's contracts are grounded in
    (:mod:`rote.compiler.grounding`). With a sample input, the pipeline's
    input contract and gate payloads must match it, and its deterministic
    prefix must run on it (when ``run_tests``, since that executes the
    agent's code). Without one, the contract the agent chose is listed in
    ``questions``.

    ``portable_judges`` (System-1 compiles) makes a judge without a
    ``signature_spec`` an error (:func:`judge_spec_findings`), whatever the
    runtime emitted now, so the same IR emits on every runtime.
    """
    try:
        return _verify_or_raise(
            artifact_dir,
            base_dir,
            run_tests,
            skill_dir,
            trust_skill,
            emit_target,
            strict_provenance,
            grounding,
            portable_judges,
            web_research,
            spec_store,
        )
    except Exception as e:  # noqa: BLE001 (a crash here must not cost the paid run)
        # Verification runs inside the driver's repair loop, where only
        # DriverError is caught, and before the work dir leaves its temp
        # home. An exception from either place would delete the agent's
        # work. Whatever went wrong becomes one more problem to report and,
        # if it is the agent's doing, to repair.
        return Verification(
            pipeline=None,
            findings=[
                ContractFinding(
                    node_id="(deliverable)",
                    kind="verification_error",
                    severity="error",
                    message=f"rote could not check the deliverable: {type(e).__name__}: {e}",
                )
            ],
        )


def _verify_or_raise(
    artifact_dir: Path | str,
    base_dir: Path | str | None,
    run_tests: bool,
    skill_dir: Path | str | None,
    trust_skill: bool,
    emit_target: EmitTarget | None,
    strict_provenance: bool,
    grounding: Grounding | None,
    portable_judges: bool = False,
    web_research: WebResearch | None = None,
    spec_store: SpecStore | None = None,
) -> Verification:
    skill = Path(skill_dir) if skill_dir is not None else None
    if base_dir is None:
        return _verify(
            Path(artifact_dir),
            run_tests=run_tests,
            skill_dir=skill,
            trust_skill=trust_skill,
            emit_target=emit_target,
            strict_provenance=strict_provenance,
            grounding=grounding,
            portable_judges=portable_judges,
            web_research=web_research,
            spec_store=spec_store,
        )
    import shutil
    import tempfile

    with tempfile.TemporaryDirectory(prefix="rote-verify-") as tmp:
        overlay = Path(tmp)
        for source in (Path(base_dir), Path(artifact_dir)):
            for sub in _CODE_DIRS:
                if (source / sub).is_dir():
                    shutil.copytree(source / sub, overlay / sub, dirs_exist_ok=True)
        for source in (Path(base_dir), Path(artifact_dir)):
            for name in (REPORT_FILENAME, EVAL_SIDECAR_FILENAME):
                if (source / name).is_file():
                    shutil.copy2(source / name, overlay / name)
        produced = Path(artifact_dir) / "pipeline.yaml"
        if produced.is_file():
            shutil.copy2(produced, overlay / "pipeline.yaml")
        return _verify(
            overlay,
            run_tests=run_tests,
            skill_dir=skill,
            trust_skill=trust_skill,
            emit_target=emit_target,
            strict_provenance=strict_provenance,
            grounding=grounding,
            portable_judges=portable_judges,
            web_research=web_research,
            spec_store=spec_store,
        )


def _verify(
    root: Path,
    *,
    run_tests: bool,
    skill_dir: Path | None,
    trust_skill: bool,
    emit_target: EmitTarget | None,
    strict_provenance: bool,
    grounding: Grounding | None = None,
    portable_judges: bool = False,
    web_research: WebResearch | None = None,
    spec_store: SpecStore | None = None,
) -> Verification:
    try:
        pipeline = load_pipeline(root / "pipeline.yaml")
    except Exception as e:  # noqa: BLE001 (any load failure is the agent's to fix)
        return Verification(pipeline=None, pipeline_error=str(e))
    api_backend = emit_target is not None and emit_target.external_backend == "api"
    implementations = implementation_status(
        pipeline,
        root,
        emit_target.runtime if emit_target is not None else "dbos",
        "api" if api_backend else "mcp",
    )
    findings = (
        check_contracts(pipeline, root)
        + _deliverable_findings(
            pipeline,
            root,
            implementations,
            api_backend=api_backend,
            web_research=web_research,
        )
        + provenance_findings(pipeline, root, skill_dir, strict=strict_provenance)
        + emit_findings(pipeline, root, emit_target)
        + (judge_spec_findings(pipeline) if portable_judges else [])
        + sidecar_findings(root)
    )
    # Schema before code before tests: the vendor's own spec decides whether
    # a request is valid, ahead of any test the agent wrote for it.
    spec_checks: list[RequestCheck] = []
    if api_backend and spec_store is not None:
        spec_checks = check_deliverable(pipeline, root, spec_store)
        findings += spec_findings(spec_checks)
        if web_research is not None and web_research.reported:
            findings += unfetched_sources(root, web_research.was_fetched)
    prefix: PrefixRun | None = None
    questions: list[ContractQuestion] = []
    unchecked: dict[str, list[str]] = {}
    tool_sources: dict[str, str] = {}
    stale: list[str] = []
    if grounding is not None:
        # On the api backend no binding is called: its tool's arguments and
        # result shape are not the pipeline's contract, and a recorded tool
        # result cannot stand in for the vendor call in the prefix.
        called = api_view(pipeline) if api_backend else pipeline
        findings += grounding_findings(called, skill_dir, grounding.sample)
        findings += tool_findings(called, grounding.tools)
        findings += unsent_constant_findings(called, grounding.tools)
        unchecked = unchecked_tools(called, grounding.tools)
        tool_sources = schema_sources(called, grounding.tools)
        stale = stale_bundled(called, grounding.tools, grounding.bundled)
        # The full pipeline: on the api backend a binding stays declared
        # even though its impl is what runs.
        findings += unbound_tool_findings(pipeline, skill_dir, grounding.tools)
        field_findings, field_questions = result_field_checks(
            called, grounding.tools, grounding.all_observations()
        )
        findings += field_findings
        findings += unserved_loop_tool_findings(
            pipeline, skill_dir, grounding.tools, grounding.unlisted
        )
        questions = [
            ContractQuestion(node_id, text)
            for node_id, text in [*tool_questions(called, grounding.tools), *field_questions]
        ]
        if run_tests and grounding.sample is not None:
            # Read-only tool calls no baseline recorded are made for real
            # (rote.compiler.live_reads), so the code that reads a tool's
            # answer runs on the answer, and on every sample the skill ships.
            prefix = run_prefix_reading(
                called,
                root,
                grounding.sample,
                implementations,
                observations=grounding.observations,
                reads=grounding.reads,
                trust_skill=trust_skill,
                tools=grounding.tools,
            )
            first = prefix
            prefix = run_more_samples(
                called,
                root,
                grounding.more_samples,
                implementations,
                prefix,
                observations=grounding.observations,
                reads=grounding.reads,
                trust_skill=trust_skill,
                tools=grounding.tools,
            )
            findings += prefix.findings
            if grounding.reads is not None:
                questions += grounding.reads.questions()
                made = grounding.reads.summary()
                if made:
                    prefix = replace(prefix, summary=f"{prefix.summary}; {made}")
            omitted, omission_questions = omission_findings(
                called,
                root,
                grounding.sample,
                implementations,
                first,
                observations=grounding.all_observations(),
                trust_skill=trust_skill,
                tools=grounding.tools,
            )
            findings += omitted
            questions += omission_questions
        # After the prefix run: a tool result the compile read for itself is
        # no longer an unrecorded one.
        questions = contract_questions(called, skill_dir, grounding) + questions
    findings += boundary_findings(pipeline, root)
    env_errors, env_questions = env_findings(pipeline, root)
    findings += env_errors
    questions += env_questions
    questions += unused_input_questions(pipeline, root, implementations)
    findings += unused_constant_findings(pipeline, root, implementations)
    findings += unapplied_proposal_findings(root)
    thin, thin_questions = do_handoff_findings(pipeline, root, emit_target, implementations)
    findings += thin
    questions += thin_questions
    vendor_paths: tuple[Path, ...] = ()
    if api_backend and run_tests:
        # The agent's tests import the vendor's SDK, which rote does not
        # ship: without it they fail on an ImportError, and the agent
        # rewrites working code to satisfy an environment problem.
        try:
            deps = install_vendor_deps(root)
            vendor_paths = (deps,) if deps is not None else ()
        except VendorDepsError as e:
            questions.append(
                ContractQuestion(
                    "(deliverable)",
                    f"the generated tests ran without the app's vendor libraries: {e}",
                )
            )
    tests = (
        run_generated_tests(root, trust_skill=trust_skill, extra_paths=vendor_paths)
        if run_tests
        else None
    )
    return Verification(
        pipeline=pipeline,
        findings=findings,
        implementations=implementations,
        tests=tests,
        assumptions=assumptions(pipeline, root),
        prefix=prefix,
        questions=questions,
        spec_checks=spec_checks,
        unchecked_tools=unchecked,
        unlisted_servers=dict(grounding.unlisted) if grounding is not None else {},
        tool_sources=tool_sources,
        stale_bundled_tools=stale,
    )
