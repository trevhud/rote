"""A compiled pure function, written again in TypeScript and held to the Python.

The compile writes and tests each ``pure_function`` in Python. Three runtimes
run TypeScript (cloudflare, inngest, dbos-ts), and until this module every
such step reached them as a stub: a skill compiled for rote cloud deployed
and raised on its first run. So for a TypeScript runtime the compile ports
each implemented module, one schema-locked call on the compile's own lane
per node, and checks the port by running it:

* The generated tests run once more with every call to the function recorded
  (:mod:`rote.compiler._call_tracer`): its arguments, and its result or the
  fact that it raised.
* The port runs on the same arguments under node, confined like the tests
  (:func:`rote.compiler.verify.run_confined`), and must give the same JSON
  result, or throw where the Python raised.
* A port that differs is asked again with the differing cases, up to
  ``REPAIRS`` times. One that still differs is not written: the step stays a
  stub, and the report says so. A wrong port would be worse than none.

A port nothing could run (no node, no sandbox, no test called the function)
is written and reported as not checked, as an unverified test run is. The
file is ``extracted/<node id>.ts`` beside ``pipeline.yaml``, and its first
line names the Python source it was ported from by hash, so an adapter never
emits a port of a module that has since changed
(:func:`rote.adapters._ts_common.ts_impl_source`).
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from rote.adapters._common import _to_camel_case, strip_ts_comments
from rote.adapters._ts_common import PORT_HEADER, source_digest
from rote.contracts import impl_status
from rote.ir import NodeKind, Pipeline

Call = Callable[..., tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]]

NODE_ID = "ts_port"
#: The model that writes a port (:data:`rote.compiler.system1.structure.MODELS`):
#: accuracy first, and a port is one short answer per function.
MODEL_CHOICE = "sonnet"
#: Times a port that differs from the Python is asked again.
REPAIRS = 2
MAX_TOKENS = 16000
CHECK_TIMEOUT_SECONDS = 60.0
MAX_PARALLEL = 6
TRACE_TIMEOUT_SECONDS = 120.0
#: Cases shown in the prompt, and differing cases shown in a repair.
SHOWN_CASES = 3
SHOWN_CASE_CHARS = 1500
#: The first node that runs a ``.ts`` file itself (``--experimental-strip-types``).
MIN_NODE = (22, 6)

ANSWER_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "typescript": {"type": "string"},
        "cannot_port": {"type": "string"},
    },
    "required": ["typescript", "cannot_port"],
    "additionalProperties": False,
}

PROMPT = """\
Port one Python function to TypeScript. The TypeScript must return the same
JSON value as the Python for every input, and throw where the Python raises.
It will be run on the inputs the Python's own tests use and compared.

The file must hold exactly this export, and may hold helper functions:

    export async function {name}(input: Record<string, any>): Promise<any>

`input` is one object. Its keys are the Python function's keyword arguments:
{keys}

A key the caller left out takes the Python parameter's own default.

Rules:
- No imports and no require: the file runs in a Cloudflare Worker and in
  node. No file system, no network, no process, no Buffer. Standard
  JavaScript globals only (Intl, Date, Math, JSON, URL, TextEncoder).
- Type annotations only where they erase: no enum, no namespace, no
  parameter properties, no decorators.
- Throw `new Error(<the Python message>)` where the Python raises. An error
  Python itself would raise on a malformed input (TypeError, KeyError) only
  has to throw: do not reproduce its message.
- Return plain JSON values. Python None is null, never undefined, and a key
  the Python returns is always present.

Python and JavaScript differ where it matters here. Match the Python:
- `x or y`, `if x`, `not x`: "", 0, [], {{}} and None are false in Python.
  [] and {{}} are true in JavaScript.
- `isinstance(x, dict)` is false for a list. `typeof [] === "object"`.
- `//` floors toward negative infinity, `%` takes the divisor's sign, and
  `round()` rounds half to even. `int / int` is a float.
- `sorted` and `list.sort` are stable and compare tuples element by element.
  `Array.prototype.sort` without a comparator compares as strings.
- `len(s)` and string indexing count code points, not UTF-16 units.
- `str()` and f-strings of a float (`1.0`, `1e-05`) and of a bool (`True`)
  differ from JavaScript's. Format them as Python does.
- `in` on a dict tests keys; `dict.get(k, d)` returns `d` only when the key
  is absent, not when its value is None.
- Dict and set iteration order is insertion order.

If the function cannot be ported under these rules (it reads a file, or
needs a library), set `cannot_port` to one sentence saying why and leave
`typescript` empty. Otherwise leave `cannot_port` empty.

The Python module ({impl}):

```python
{source}
```
{cases}{repair}"""


@dataclass(frozen=True)
class Port:
    """What became of one node's port."""

    node_id: str
    status: Literal["checked", "unchecked", "failed"]
    #: Cases the port reproduced (``checked``), else 0.
    cases: int = 0
    #: Why it was not checked, or why no file was written.
    reason: str = ""

    def line(self) -> str:
        if self.status == "checked":
            return f"{self.node_id}: ported, same result as the Python on {self.cases} test call(s)"
        if self.status == "unchecked":
            return f"{self.node_id}: ported, NOT checked against the Python ({self.reason})"
        return f"{self.node_id}: not ported, the step stays a stub ({self.reason})"


@dataclass
class PortRun:
    ports: list[Port] = field(default_factory=list)
    usage: list[tuple[str, dict[str, Any]]] = field(default_factory=list)

    def as_dict(self) -> list[dict[str, Any]]:
        return [
            {"node": p.node_id, "status": p.status, "cases": p.cases, "reason": p.reason}
            for p in self.ports
        ]


def targets(pipeline: Pipeline, root: Path) -> list[tuple[str, str, str, str]]:
    """``(node id, impl path, symbol, Python source)`` for each pure function
    the compile implemented. A stub or a missing module has nothing to port."""
    found: list[tuple[str, str, str, str]] = []
    for node in pipeline.nodes:
        if node.kind is not NodeKind.PURE_FUNCTION or not node.impl:
            continue
        path, _, symbol = node.impl.partition(":")
        file = root / path
        if not file.is_file():
            continue
        try:
            source = file.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if impl_status(source, symbol) == "implemented":
            found.append((node.id, path, symbol, source))
    return found


def shape_problem(typescript: str, name: str) -> str | None:
    """Why ``typescript`` cannot be the port, read from its text alone."""
    code = strip_ts_comments(typescript)
    if not re.search(rf"\bexport\s+async\s+function\s+{re.escape(name)}\s*\(", code):
        return f"it does not hold `export async function {name}(`"
    if re.search(r"^\s*import\b|\brequire\s*\(|\bimport\s*\(", code, flags=re.MULTILINE):
        return "it imports a module, and the file must stand alone"
    return None


# ── recording the Python's own test calls ─────────────────────────────────


def record_calls(
    root: Path, wanted: list[tuple[str, str]], *, trust_skill: bool
) -> tuple[dict[str, list[dict[str, Any]]], str]:
    """``({"module:symbol": [case, ...]}, why nothing was recorded)``.

    Runs the generated tests once more with :mod:`_call_tracer` wrapping each
    ``(module, symbol)`` in ``wanted``."""
    from rote.compiler.verify import run_confined

    root = root.resolve()
    tests = root / "tests"
    if not tests.is_dir() or not any(tests.glob("test_*.py")):
        return {}, "the compile wrote no tests"
    tracer = Path(__file__).with_name("_call_tracer.py")

    def _args(scratch: Path) -> list[str]:
        launcher = scratch / tracer.name
        launcher.write_text(tracer.read_text(encoding="utf-8"), encoding="utf-8")
        (scratch / "rote-trace.json").write_text(json.dumps(wanted), encoding="utf-8")
        ini = scratch / "pytest.ini"
        ini.write_text("[pytest]\n", encoding="utf-8")
        return [
            str(launcher),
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
        ]

    run = run_confined(
        root,
        _args,
        trust_skill=trust_skill,
        timeout=TRACE_TIMEOUT_SECONDS,
        read_back=("rote-calls.json",),
    )
    if run.unconfined_reason is not None:
        return {}, f"no OS sandbox to run the tests in ({run.unconfined_reason})"
    if run.timed_out:
        return {}, "the tests did not finish"
    written = run.files.get("rote-calls.json")
    if not written:
        return {}, "the test run recorded nothing"
    # The tests wrote this file, so its shape is checked, never assumed.
    try:
        records = json.loads(written)
    except ValueError:
        return {}, "the test run's record is not JSON"
    calls: dict[str, list[dict[str, Any]]] = {}
    for record in records if isinstance(records, list) else []:
        if (
            isinstance(record, dict)
            and isinstance(record.get("target"), str)
            and isinstance(record.get("input"), dict)
            and (("output" in record) != isinstance(record.get("error"), str))
        ):
            calls.setdefault(record["target"], []).append(record)
    return calls, ""


# ── running the port ──────────────────────────────────────────────────────

#: Runs each input through the port and writes what came back. It is never
#: given the expected results: the port shares this process, so a comparison
#: made here could be forged (a port that replaces ``JSON.stringify``, or
#: writes the report itself). :func:`differences` compares, in rote's process.
HARNESS = r"""
import { readFileSync, writeFileSync } from "node:fs";
import { pathToFileURL } from "node:url";

const [, , planPath, outPath] = process.argv;
const plan = JSON.parse(readFileSync(planPath, "utf8"));
const report = {};
for (const port of plan) {
  let fn;
  try {
    fn = (await import(pathToFileURL(port.file).href))[port.name];
    if (typeof fn !== "function") throw new Error(`no export named ${port.name}`);
  } catch (e) {
    report[port.node] = { load_error: String(e && e.message ? e.message : e).slice(0, 2000) };
    continue;
  }
  const results = [];
  for (const input of port.inputs) {
    try {
      const got = await fn(structuredClone(input));
      const text = JSON.stringify(got);
      results.push(text === undefined ? { undefined: true } : { got: text });
    } catch (e) {
      results.push({ threw: String(e && e.message ? e.message : e).slice(0, 500) });
    }
  }
  report[port.node] = { results };
}
writeFileSync(outPath, JSON.stringify(report));
"""


def node_program() -> tuple[Path | None, str]:
    """``(node, "")`` when a node that runs TypeScript is on PATH, else why not."""
    found = shutil.which("node")
    if found is None:
        return None, "node is not installed"
    try:
        out = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=20)
        version = tuple(int(x) for x in out.stdout.strip().lstrip("v").split(".")[:2])
    except (OSError, ValueError, subprocess.TimeoutExpired):
        return None, "node --version did not answer"
    if version < MIN_NODE:
        return None, f"node {out.stdout.strip()} cannot run TypeScript (needs 22.6 or newer)"
    return Path(found), ""


def run_ports(
    root: Path,
    ports: Mapping[str, tuple[str, str, list[dict[str, Any]]]],
    program: Path,
    *,
    trust_skill: bool,
) -> tuple[dict[str, dict[str, Any]], str]:
    """Run ``{node id: (name, typescript, cases)}`` under node, confined.

    ``({node id: {"results": [...]} | {"load_error": ...}}, why it did not
    run)``. The ports are written to the scratch dir, never the deliverable."""
    from rote.compiler.verify import run_confined

    def _args(scratch: Path) -> list[str]:
        plan = []
        for node_id, (name, typescript, cases) in ports.items():
            file = scratch / f"{node_id}.ts"
            file.write_text(typescript, encoding="utf-8")
            inputs = [c["input"] for c in cases]
            plan.append({"node": node_id, "name": name, "file": str(file), "inputs": inputs})
        harness = scratch / "rote-ts-check.mjs"
        harness.write_text(HARNESS, encoding="utf-8")
        (scratch / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
        return [
            "--experimental-strip-types",
            "--no-warnings",
            str(harness),
            str(scratch / "plan.json"),
            str(scratch / "report.json"),
        ]

    run = run_confined(
        root,
        _args,
        trust_skill=trust_skill,
        timeout=CHECK_TIMEOUT_SECONDS,
        read_back=("report.json",),
        program=program,
    )
    if run.unconfined_reason is not None:
        return {}, f"no OS sandbox to run it in ({run.unconfined_reason})"
    if run.timed_out:
        return {node_id: {"load_error": "it did not finish"} for node_id in ports}, ""
    try:
        report = json.loads(run.files.get("report.json") or "")
    except ValueError:
        report = None
    if not isinstance(report, dict):
        detail = (run.stderr or run.stdout).strip()[-300:]
        crashed = {"load_error": f"node exited {run.returncode} with no report: {detail}"}
        return {node_id: dict(crashed) for node_id in ports}, ""
    return report, ""


def same_json(a: Any, b: Any) -> bool:
    """Whether two JSON values are equal: 1 and 1.0 are, True and 1 are not."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(same_json(x, y) for x, y in zip(a, b, strict=True))
    if isinstance(a, dict) and isinstance(b, dict):
        return a.keys() == b.keys() and all(same_json(v, b[k]) for k, v in a.items())
    return type(a) is type(b) and a == b


def differences(cases: list[dict[str, Any]], verdict: Any) -> list[str]:
    """Each case the port got wrong, as text for a repair and the report.

    ``verdict`` is what the port's process wrote, so nothing in it is trusted:
    any shape but one result per case counts as every case wrong."""
    if not isinstance(verdict, dict):
        return ["it wrote no result"]
    if "load_error" in verdict:
        return [f"the file does not run: {str(verdict['load_error'])[:2000]}"]
    results = verdict.get("results")
    if not isinstance(results, list) or len(results) != len(cases):
        return ["it did not report one result per call"]
    found = []
    for case, result in zip(cases, results, strict=True):
        got = "nothing readable"
        if isinstance(result, dict) and isinstance(result.get("threw"), str):
            if "error" in case:
                continue
            got = f"threw {result['threw']}"
        elif isinstance(result, dict) and result.get("undefined") is True:
            got = "undefined"
        elif isinstance(result, dict) and isinstance(result.get("got"), str):
            got = _clip(result["got"])
            try:
                value = json.loads(result["got"])
            except ValueError:
                value = _MISSING
            if "error" not in case and value is not _MISSING and same_json(value, case["output"]):
                continue
        given = _clip(json.dumps(case["input"]))
        want = f"raises {case['error']}" if "error" in case else _clip(json.dumps(case["output"]))
        found.append(f"input {given}\n  Python: {want}\n  yours:  {got}")
    return found


_MISSING = object()


def _clip(text: str) -> str:
    return text if len(text) <= SHOWN_CASE_CHARS else text[:SHOWN_CASE_CHARS] + "..."


# ── the port ──────────────────────────────────────────────────────────────


def _prompt(
    pipeline: Pipeline,
    node_id: str,
    impl: str,
    source: str,
    cases: list[dict[str, Any]],
    repair: tuple[str, list[str]] | None,
) -> str:
    node = pipeline.node_by_id(node_id)
    keys = [f"- `{name}`" for name in (node.inputs or {})]
    keys += [
        f"- `{name}` (always passed: {json.dumps(value)})"
        for name, value in (node.constants or {}).items()
    ]
    shown = ""
    if cases:
        examples = [
            f"input {_clip(json.dumps(c['input']))}\n  result: "
            + (f"raises {c['error']}" if "error" in c else _clip(json.dumps(c["output"])))
            for c in cases[:SHOWN_CASES]
        ]
        shown = "\nSome of the calls it will be compared on:\n\n" + "\n".join(examples) + "\n"
    again = ""
    if repair is not None:
        previous, wrong = repair
        again = (
            "\nYour last answer was:\n\n```typescript\n"
            + previous
            + "\n```\n\nIt differs from the Python on these calls. Fix it:\n\n"
            + "\n".join(wrong[:SHOWN_CASES])
            + "\n"
        )
    return PROMPT.format(
        name=_to_camel_case(node_id),
        keys="\n".join(keys) or "(none)",
        impl=impl,
        source=source,
        cases=shown,
        repair=again,
    )


def port_pure_functions(
    pipeline: Pipeline,
    root: Path,
    lane: Any,
    *,
    trust_skill: bool = False,
    run_tests: bool = True,
    call: Call | None = None,
    sdk_client: Any = None,
    log: Callable[[str], None] = lambda _line: None,
) -> PortRun:
    """Write ``extracted/<node id>.ts`` for each implemented pure function.

    ``lane`` is the compile's own (:func:`rote.compiler.system1.structure.lane_for`),
    ``sdk_client`` its client with a timeout. Never raises on a port that
    fails: the node is reported and the compile goes on."""
    if call is None:
        from rote.compiler.system1.lane_call import structured_call

        call = structured_call
    # The real path, as the generated tests' own run uses: a compile's work
    # dir sits under a symlinked temp root on macOS, and through the symlink
    # the tests import a second copy of each module, which no call reaches.
    root = root.resolve()
    todo = targets(pipeline, root)
    done = PortRun()
    if not todo:
        return done

    wanted = sorted({(path[:-3].replace("/", "."), symbol) for _, path, symbol, _ in todo})
    calls: dict[str, list[dict[str, Any]]] = {}
    unchecked = "the generated tests were not run (--no-verify-tests)"
    program: Path | None = None
    if run_tests:
        program, unchecked = node_program()
        if program is not None:
            # With nothing to run, a report says node itself starts in the
            # sandbox. After that, a port that leaves no report is the port's
            # own failure (it hung, or ended the process), not the machine's.
            started, unchecked = run_ports(root, {}, program, trust_skill=trust_skill)
            if not unchecked and started != {}:
                unchecked = "node does not start inside the sandbox"
            if unchecked:
                program = None
        if program is not None:
            calls, unchecked = record_calls(root, wanted, trust_skill=trust_skill)

    def one(target_: tuple[str, str, str, str]) -> tuple[Port, list[tuple[str, dict[str, Any]]]]:
        try:
            return attempt(target_)
        except Exception as e:  # noqa: BLE001 (a port must never cost the compile)
            (root / "extracted" / f"{target_[0]}.ts").unlink(missing_ok=True)
            failed = Port(target_[0], "failed", reason=f"{type(e).__name__}: {str(e)[:200]}")
            log("typescript: " + failed.line())
            return failed, []

    def attempt(
        target_: tuple[str, str, str, str],
    ) -> tuple[Port, list[tuple[str, dict[str, Any]]]]:
        node_id, path, symbol, source = target_
        usage: list[tuple[str, dict[str, Any]]] = []
        name = _to_camel_case(node_id)
        cases = calls.get(f"{path[:-3].replace('/', '.')}:{symbol}", [])
        repair: tuple[str, list[str]] | None = None
        outcome: Port | None = None
        typescript = ""
        for _attempt in range(REPAIRS + 1):
            try:
                answer, rows = call(
                    node_id=NODE_ID,
                    provider=lane.provider,
                    client=lane.client,
                    model=lane.model,
                    prompt=_prompt(pipeline, node_id, path, source, cases, repair),
                    output_schema=ANSWER_SCHEMA,
                    sdk_client=sdk_client,
                    max_tokens=MAX_TOKENS,
                )
            except RuntimeError as e:
                usage += getattr(e, "usage_rows", None) or []
                outcome = Port(node_id, "failed", reason=f"the model call failed: {e}")
                break
            usage += rows
            if answer.get("cannot_port"):
                outcome = Port(node_id, "failed", reason=str(answer["cannot_port"])[:300])
                break
            typescript = str(answer.get("typescript") or "")
            problem = shape_problem(typescript, name)
            if problem is not None:
                repair = (typescript, [f"The file is not usable: {problem}."])
                outcome = Port(node_id, "failed", reason=problem)
                continue
            if program is None or not cases:
                why = unchecked or "no generated test calls this function"
                outcome = Port(node_id, "unchecked", reason=why)
                break
            report, why = run_ports(
                root, {node_id: (name, typescript, cases)}, program, trust_skill=trust_skill
            )
            if why:
                outcome = Port(node_id, "unchecked", reason=why)
                break
            wrong = differences(cases, report.get(node_id))
            if not wrong:
                outcome = Port(node_id, "checked", cases=len(cases))
                break
            repair = (typescript, wrong)
            outcome = Port(
                node_id,
                "failed",
                reason=f"it differs from the Python on {len(wrong)} of {len(cases)} test call(s)",
            )
        assert outcome is not None
        file = root / "extracted" / f"{node_id}.ts"
        if outcome.status == "failed":
            file.unlink(missing_ok=True)
        else:
            file.parent.mkdir(parents=True, exist_ok=True)
            header = PORT_HEADER.format(impl=path, digest=source_digest(source))
            file.write_text(f"{header}\n{typescript.rstrip()}\n", encoding="utf-8")
        log("typescript: " + outcome.line())
        return outcome, usage

    # One call per function and nothing shared between them, so they run together.
    with ThreadPoolExecutor(max_workers=min(MAX_PARALLEL, len(todo))) as pool:
        for outcome, rows in pool.map(one, todo):
            done.ports.append(outcome)
            done.usage += rows
    (root / PORTS_FILENAME).write_text(
        json.dumps(done.as_dict(), indent=2) + "\n", encoding="utf-8"
    )
    return done


#: The record of the compile's ports, beside ``pipeline.yaml``.
PORTS_FILENAME = "ts-ports.json"
