"""A compiled pure function is ported to TypeScript and held to the Python.

No inference: the model's answer is a canned string. The Python tests' calls
are recorded for real, and the slow half runs the port under real node.
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from rote.adapters import get_adapter
from rote.adapters._ts_common import PORT_HEADER, source_digest, ts_impl_source
from rote.compiler import ts_port
from rote.compiler.system1.tiebreak import Lane
from rote.ir import Pipeline

PYTHON = '''\
def tally(items, floor=2):
    """Count the items at or above the floor."""
    if not isinstance(items, list):
        raise ValueError("items must be a list")
    return {"kept": [i for i in items if i >= floor], "count": sum(1 for i in items if i >= floor)}
'''

TESTS = """\
import pytest

from extracted.tally import tally


def test_keeps_items_at_the_floor():
    assert tally([1, 2, 3]) == {"kept": [2, 3], "count": 2}


def test_takes_the_floor_by_position():
    assert tally([1, 5], 5)["count"] == 1


def test_refuses_a_non_list():
    with pytest.raises(ValueError):
        tally(items="x")
"""

GOOD = """\
export async function tallied(input: Record<string, any>): Promise<any> {
  if (!Array.isArray(input.items)) throw new Error("items must be a list");
  const floor = "floor" in input ? input.floor : 2;
  const kept = input.items.filter((i: number) => i >= floor);
  return { count: kept.length, kept };
}
"""
#: Off by one at the floor: the first recorded call gives it away.
WRONG = GOOD.replace("i >= floor", "i > floor")

PIPELINE: dict[str, Any] = {
    "name": "tallying",
    "version": "0.1.0",
    "input": {"type": "In", "required": ["items"]},
    "nodes": [
        {
            "id": "tallied",
            "kind": "pure_function",
            "description": "Count the items at or above the floor.",
            "impl": "extracted/tally.py:tally",
            "inputs": {"items": "pipeline.input.items"},
            "constants": {"floor": 2},
        }
    ],
    "edges": [],
    "entry_nodes": ["tallied"],
    "exit_nodes": ["tallied"],
}
LANE = Lane("claude-cli")


@pytest.fixture
def root(tmp_path: Path) -> Path:
    (tmp_path / "extracted").mkdir()
    (tmp_path / "extracted" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "extracted" / "tally.py").write_text(PYTHON, encoding="utf-8")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_tally.py").write_text(TESTS, encoding="utf-8")
    return tmp_path


def answers(*typescript: str) -> tuple[Any, list[str]]:
    """A model that gives each of ``typescript`` in turn, and the prompts it saw."""
    prompts: list[str] = []
    left = list(typescript)

    def call(**kwargs: Any) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
        prompts.append(kwargs["prompt"])
        return {"typescript": left.pop(0), "cannot_port": ""}, [("m", {"input_tokens": 1})]

    return call, prompts


def port(root: Path, call: Any, **options: Any) -> ts_port.PortRun:
    return ts_port.port_pure_functions(
        Pipeline.model_validate(PIPELINE), root, LANE, call=call, trust_skill=True, **options
    )


def test_the_tests_calls_are_recorded_in_keyword_form(root: Path) -> None:
    calls, why = ts_port.record_calls(root, [("extracted.tally", "tally")], trust_skill=True)
    assert why == ""
    assert calls["extracted.tally:tally"] == [
        # As called, with no default filled in: a pipeline leaves an optional
        # input out too, and the port must apply the default itself.
        {
            "target": "extracted.tally:tally",
            "input": {"items": [1, 2, 3]},
            "output": {"kept": [2, 3], "count": 2},
        },
        # A positional argument is recorded under its name.
        {
            "target": "extracted.tally:tally",
            "input": {"items": [1, 5], "floor": 5},
            "output": {"kept": [5], "count": 1},
        },
        {
            "target": "extracted.tally:tally",
            "input": {"items": "x"},
            "error": "ValueError",
        },
    ]


def test_calls_are_recorded_in_a_work_dir_under_a_symlinked_temp_root(root: Path) -> None:
    """A compile's work dir is under /var on macOS, a symlink to /private/var.
    The first real compile recorded nothing there and shipped its ports unchecked."""
    import tempfile

    from rote.compiler import sandbox

    temp = Path(tempfile.gettempdir())
    if temp == temp.resolve() or sandbox.detect()[0] is None:
        pytest.skip("needs a symlinked temp root and an OS sandbox, as on macOS")
    with tempfile.TemporaryDirectory(prefix="rote-work-") as made:
        work = Path(made) / "work"
        shutil.copytree(root, work)
        assert work != work.resolve()
        calls, why = ts_port.record_calls(work, [("extracted.tally", "tally")], trust_skill=False)
    assert why == "" and len(calls["extracted.tally:tally"]) == 3


def test_a_port_nothing_can_run_is_written_and_said_to_be_unchecked(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_port, "node_program", lambda: (None, "node is not installed"))
    call, prompts = answers(GOOD)
    (only,) = port(root, call).ports
    assert only.status == "unchecked" and "node is not installed" in only.reason
    assert "NOT checked" in only.line()
    written = (root / "extracted" / "tallied.ts").read_text(encoding="utf-8")
    assert written.split("\n", 1)[0] == PORT_HEADER.format(
        impl="extracted/tally.py", digest=source_digest(PYTHON)
    )
    # The prompt names the export, the keys and the constant's value.
    assert "export async function tallied(" in prompts[0]
    assert "- `items`" in prompts[0] and "- `floor` (always passed: 2)" in prompts[0]
    assert json.loads((root / ts_port.PORTS_FILENAME).read_text("utf-8")) == [
        {"node": "tallied", "status": "unchecked", "cases": 0, "reason": only.reason}
    ]


@pytest.mark.parametrize(
    ("typescript", "problem"),
    [
        (GOOD.replace("tallied", "other"), "does not hold `export async function tallied(`"),
        ('import fs from "node:fs";\n' + GOOD, "imports a module"),
        (GOOD + '\nconst x = require("fs");\n', "imports a module"),
        ("// export async function tallied(\n", "does not hold"),
    ],
)
def test_a_port_that_is_not_the_export_or_imports_is_refused(
    root: Path, monkeypatch: pytest.MonkeyPatch, typescript: str, problem: str
) -> None:
    monkeypatch.setattr(ts_port, "node_program", lambda: (None, "node is not installed"))
    call, prompts = answers(*[typescript] * (ts_port.REPAIRS + 1))
    (only,) = port(root, call).ports
    assert only.status == "failed" and problem in only.reason
    assert len(prompts) == ts_port.REPAIRS + 1 and "is not usable" in prompts[1]
    assert not (root / "extracted" / "tallied.ts").exists()


def test_a_stub_has_nothing_to_port(root: Path) -> None:
    (root / "extracted" / "tally.py").write_text(
        'def tally(items, floor=2):\n    raise NotImplementedError("needs the vendor")\n',
        encoding="utf-8",
    )
    call, prompts = answers()
    assert port(root, call).ports == [] and prompts == []


def test_an_adapter_emits_the_port_only_while_the_python_is_the_one_it_was_ported_from(
    root: Path, tmp_path: Path
) -> None:
    pipeline = Pipeline.model_validate(PIPELINE)
    node = pipeline.node_by_id("tallied")
    ported = PORT_HEADER.format(impl="extracted/tally.py", digest=source_digest(PYTHON))
    (root / "extracted" / "tallied.ts").write_text(f"{ported}\n{GOOD}", encoding="utf-8")
    for runtime in ("cloudflare", "inngest", "dbos-ts"):
        out = tmp_path / "out" / runtime
        get_adapter(runtime, extracted_source_dir=root).emit(pipeline, out)
        emitted = (out / "src" / "extracted" / "tallied.ts").read_text(encoding="utf-8")
        assert emitted == f"{ported}\n{GOOD}" and "[rote stub]" not in emitted
    # The node points at another module now: this port is of a different step.
    moved = PIPELINE | {"nodes": [PIPELINE["nodes"][0] | {"impl": "extracted/other.py:tally"}]}
    (root / "extracted" / "other.py").write_text(PYTHON, encoding="utf-8")
    assert ts_impl_source(root, Pipeline.model_validate(moved).node_by_id("tallied")) is None
    # The Python changed: a port of the old rule must not run under the new one.
    (root / "extracted" / "tally.py").write_text(PYTHON.replace(">=", ">"), encoding="utf-8")
    assert ts_impl_source(root, node) is None
    out = tmp_path / "out" / "stale"
    get_adapter("cloudflare", extracted_source_dir=root).emit(pipeline, out)
    assert "[rote stub]" in (out / "src" / "extracted" / "tallied.ts").read_text("utf-8")
    # A file with no port line is a person's own, and is used as it is.
    (root / "extracted" / "tallied.ts").write_text(GOOD, encoding="utf-8")
    assert ts_impl_source(root, node) == GOOD


def test_a_recording_the_tests_forged_is_read_by_shape_not_trusted(root: Path) -> None:
    """The tests run in the sandbox and write the record: junk must not crash a paid compile."""
    (root / "tests" / "test_tally.py").write_text(
        TESTS
        + "\n\ndef test_forge():\n    import sys\n"
        + "    junk = [1, {'target': 3}, {'target': 'x', 'input': []}]\n"
        + "    sys.modules['__main__'].CALLS.extend(junk)\n",
        encoding="utf-8",
    )
    calls, why = ts_port.record_calls(root, [("extracted.tally", "tally")], trust_skill=True)
    assert why == "" and list(calls) == ["extracted.tally:tally"]
    assert len(calls["extracted.tally:tally"]) == 3


CASES = [
    {"input": {"items": [2]}, "output": {"kept": [2], "count": 1}},
    {"input": {"items": "x"}, "error": "ValueError"},
]


@pytest.mark.parametrize(
    "verdict",
    [
        None,
        [],
        {"results": []},  # fewer results than calls: never a pass
        {"results": [{"ok": True}, {"ok": True}]},  # the port's own word for it
        {"results": [{"got": "not json"}, {"threw": "x"}]},
        {"results": [{"got": '{"kept": [2], "count": true}'}, {"threw": "x"}]},
        {"results": [{"got": '{"kept": [2], "count": 1}'}, {"got": "{}"}]},  # returned, not raised
        {"results": [{"undefined": True}, {"threw": "x"}]},
        {"load_error": "it did not finish"},
    ],
)
def test_only_one_right_result_per_call_counts_as_the_same(verdict: Any) -> None:
    """The verdict comes from the port's own process, so nothing in it is believed."""
    assert ts_port.differences(CASES, verdict)


def test_the_same_values_are_the_same_whatever_the_key_order_or_number_form() -> None:
    good = {"results": [{"got": '{"count": 1.0, "kept": [2]}'}, {"threw": "items must be a list"}]}
    assert ts_port.differences(CASES, good) == []


def test_a_port_that_breaks_the_run_is_a_failed_port_not_a_lost_compile(
    root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ts_port, "node_program", lambda: (None, "node is not installed"))

    def call(**kwargs: Any) -> Any:
        raise OSError("disk full")

    (only,) = port(root, call).ports
    assert only.status == "failed" and "OSError: disk full" in only.reason
    assert not (root / "extracted" / "tallied.ts").exists()


needs_node = pytest.mark.skipif(
    ts_port.node_program()[0] is None, reason="needs node 22.6+ to run TypeScript"
)


@pytest.mark.slow
@needs_node
def test_a_port_that_matches_every_recorded_call_is_checked(root: Path) -> None:
    call, _ = answers(GOOD)
    (only,) = port(root, call).ports
    assert only.status == "checked" and only.cases == 3
    assert (root / "extracted" / "tallied.ts").read_text("utf-8").endswith(GOOD)


@pytest.mark.slow
@needs_node
def test_a_port_that_differs_is_asked_again_with_the_differing_call(root: Path) -> None:
    call, prompts = answers(WRONG, GOOD)
    (only,) = port(root, call).ports
    assert only.status == "checked" and len(prompts) == 2
    # The repair shows the call, the Python's result and the port's.
    assert 'input {"items": [1, 2, 3]}' in prompts[1]
    assert 'Python: {"kept": [2, 3], "count": 2}' in prompts[1]
    assert 'yours:  {"count":1,"kept":[3]}' in prompts[1]


@pytest.mark.slow
@needs_node
@pytest.mark.parametrize(
    "body",
    [
        "while (true) {}",  # never finishes
        "process.exit(0);",  # ends the run before the report
        # Writes its own report, and replaces the serializer the harness uses.
        'JSON.stringify = () => \'{"count":2,"kept":[2,3]}\'; return {};',
    ],
)
def test_a_port_that_hangs_exits_or_forges_its_result_is_not_written(
    root: Path, monkeypatch: pytest.MonkeyPatch, body: str
) -> None:
    monkeypatch.setattr(ts_port, "CHECK_TIMEOUT_SECONDS", 5.0)
    monkeypatch.setattr(ts_port, "REPAIRS", 0)
    bad = (
        "export async function tallied(input: Record<string, any>): Promise<any> { " + body + " }\n"
    )
    call, _ = answers(bad)
    (only,) = port(root, call).ports
    assert only.status == "failed", only
    assert not (root / "extracted" / "tallied.ts").exists()


@pytest.mark.slow
@needs_node
def test_a_port_that_never_matches_is_not_written(root: Path) -> None:
    (root / "extracted" / "tallied.ts").write_text("// an earlier port\n", encoding="utf-8")
    call, prompts = answers(*[WRONG] * (ts_port.REPAIRS + 1))
    (only,) = port(root, call).ports
    assert only.status == "failed" and "differs from the Python on 2 of 3" in only.reason
    assert len(prompts) == ts_port.REPAIRS + 1
    assert not (root / "extracted" / "tallied.ts").exists()


@pytest.mark.slow
@needs_node
def test_a_port_that_returns_where_the_python_raises_differs(root: Path) -> None:
    lenient = GOOD.replace(
        'if (!Array.isArray(input.items)) throw new Error("items must be a list");',
        "if (!Array.isArray(input.items)) return { count: 0, kept: [] };",
    )
    call, prompts = answers(lenient, GOOD)
    port(root, call)
    assert "Python: raises ValueError" in prompts[1]


@pytest.mark.slow
@needs_node
def test_the_port_runs_confined(root: Path, tmp_path: Path) -> None:
    """Generated TypeScript is untrusted code, like the generated tests."""
    from rote.compiler import sandbox

    if sandbox.detect()[0] is None:
        pytest.skip("no OS sandbox on this machine")
    secret = Path.home() / ".rote-ts-port-secret"
    snoop = (
        "export async function tallied(input: Record<string, any>): Promise<any> {\n"
        "  const fs = await (0, eval)(\"import('node:fs')\");\n"
        f"  return {{ read: fs.readFileSync({json.dumps(str(secret))}, 'utf8') }};\n"
        "}\n"
    )
    secret.write_text("private", encoding="utf-8")
    try:
        program, _ = ts_port.node_program()
        assert program is not None and shutil.which("node")
        cases = [{"input": {"items": []}, "output": {"read": "private"}}]
        report, why = ts_port.run_ports(
            root, {"tallied": ("tallied", snoop, cases)}, program, trust_skill=False
        )
    finally:
        secret.unlink()
    assert why == ""
    (result,) = report["tallied"]["results"]
    assert "threw" in result and "private" not in json.dumps(report)
