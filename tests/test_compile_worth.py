"""A skill-runtime compile stops before generation when it would not pay off."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from rote.compiler import Compiler, CompilerError
from rote.compiler.verify import EmitTarget
from rote.compiler.worth import MAX_MODEL_STOPS, MAX_TOKEN_RATIO, NoPrediction, predict, worth
from rote.eval.baseline import BASELINE_DIRNAME, METRICS_FILENAME, recorded_runs


@dataclass
class _Node:
    id: str
    kind: str
    in_loop: str | None = None
    mcp: dict[str, Any] | None = None
    decisions: list[Any] = field(default_factory=list)


@dataclass
class _Decision:
    field: str
    value: Any


@dataclass
class _Structure:
    cost_usd: float | None = 0.0123


@dataclass
class _Plan:
    nodes: list[_Node] = field(default_factory=list)
    structure: _Structure | None = field(default_factory=_Structure)


def _judges(n: int) -> list[_Node]:
    return [_Node(f"judge_{i}", "llm_judge") for i in range(n)]


def test_judges_and_loops_stop_for_the_model_and_nothing_else_does() -> None:
    nodes = [
        _Node("fetch", "external_call"),
        _Node("total", "pure_function"),
        _Node("approve", "hitl_gate"),
        _Node("pick", "llm_judge"),
        _Node("research", "agent_loop"),
        _Node("vet", "llm_judge", in_loop="research"),
    ]
    assert worth(nodes, "session").stops == (("pick", "llm_judge"), ("research", "agent_loop"))
    # Judges the inference helper answers are API calls, not round trips.
    assert worth(nodes, "helper").stops == (("research", "agent_loop"),)


def test_the_line_is_at_two_model_stops() -> None:
    assert MAX_MODEL_STOPS == 2
    assert worth(_judges(2), "session").pays_off
    assert not worth(_judges(3), "session").pays_off


def _compiler(runtime: str, *, anyway: bool = False, judges: str = "session") -> Compiler:
    target = EmitTarget(
        runtime=runtime,
        skill_dir=Path("skill") if runtime == "skill" else None,
        judges=judges if runtime == "skill" else None,
    )
    return Compiler(emit_target=target, compile_anyway=anyway)


def test_a_skill_compile_that_would_not_pay_off_stops_naming_the_steps() -> None:
    with pytest.raises(CompilerError) as e:
        _compiler("skill")._refuse_if_not_worth_it(_Plan(_judges(4)))  # type: ignore[arg-type]
    message = str(e.value)
    assert "stop for the model 4 times (judge_0 (llm_judge)" in message
    assert "--compile-anyway" in message
    assert message.endswith("(spent so far: $0.0123)")


def test_the_refusal_names_helper_judges_only_when_they_would_pass() -> None:
    """Four judges pass the check once the driver answers them, so the refusal
    says so and what it trades. Loops stay stops under the helper: with three
    of them the option would be refused too, and naming it would send the
    user into a second refusal."""
    loops = [_Node(f"loop_{i}", "agent_loop") for i in range(3)]
    names = worth(_judges(4), "session").explain()
    assert (
        "Or compile it with `rote compile --judges helper`: the driver then answers the 4 judge"
        in names
    )
    assert "took over twice as long" in names and "higher dollar cost" in names
    assert worth(_judges(4), "helper").pays_off  # what the message promises
    for nodes in (loops, [*loops, *_judges(2)]):
        refused = worth(nodes, "session")
        assert not refused.pays_off and "--judges helper" not in refused.explain()
        assert not worth(nodes, "helper").pays_off
    # Two loops and two judges: over the line now, under it with the helper.
    mixed = [*loops[:2], *_judges(2)]
    assert "the 2 judge step(s)" in worth(mixed, "session").explain()
    assert worth(mixed, "helper").pays_off


@pytest.mark.parametrize(
    "compiler",
    [
        _compiler("skill", anyway=True),
        _compiler("skill", judges="helper"),
        _compiler("dbos"),
    ],
    ids=["anyway", "helper-judges", "workflow-runtime"],
)
def test_the_override_helper_judges_and_workflow_runtimes_compile(compiler: Any) -> None:
    compiler._refuse_if_not_worth_it(_Plan(_judges(4)))


# ── with the skill's own measured run ──

EXPENSE_AUDIT = Path(__file__).parent.parent / "examples/expense-audit/expected/pipeline.yaml"
#: What the plan above is predicted to use compiled: its one unbound call
#: (saving the report) written as code, and left to the agent as a DO block.
AS_CODE, AS_AGENT_WORK = 65_000, 118_000


def _run(total: int, **changes: Any) -> dict[str, Any]:
    run = {
        "succeeded": True,
        "flags": [],
        "turns": 5,
        "input_tokens": 10,
        "cache_creation_tokens": 4_000,
        "cache_read_tokens": total - 8_000,
        "output_tokens": 3_990,
    }
    return {**run, **changes}


def _predict(total: int, code: tuple[str, ...] = ("file_report",)) -> Any:
    return predict(EXPENSE_AUDIT, [_run(total)], judges="session", backend="mcp", code=code)


def test_the_plan_is_priced_as_a_conversation_against_the_measured_run() -> None:
    found = _predict(114_000)
    assert found.measured == 114_000 and found.runs == 1
    assert found.compiled[0] == pytest.approx(AS_CODE, rel=0.02)
    assert found.pays_off
    assert "predicted at 65k to 65k tokens (4 to 4 requests)" in found.summary()
    assert "measured run used 114k in 5 turns" in found.summary()


def test_a_call_generation_does_not_write_as_code_is_a_do_block() -> None:
    """The same plan costs nearly twice as much when the agent saves the file."""
    found = _predict(114_000, code=())
    assert found.compiled[0] == pytest.approx(AS_AGENT_WORK, rel=0.02)
    assert found.requests == (6.0, 6.0)


def test_the_line_is_a_multiple_of_the_measured_run() -> None:
    assert MAX_TOKEN_RATIO == 1.5
    low = _predict(114_000).compiled[0]
    assert _predict(int(low / MAX_TOKEN_RATIO) + 1_000).pays_off
    assert not _predict(int(low / MAX_TOKEN_RATIO) - 1_000).pays_off


def test_a_skill_that_already_runs_in_fewer_requests_does_not_pay_off() -> None:
    """Each compiled stop is a request that re-reads the conversation. The
    plan is predicted at 4 requests: a run of the skill that took 4 or more
    turns passes, one that took 3 does not, at a token count that passes."""

    def at(turns: int) -> Any:
        run = _run(400_000, turns=turns)
        return predict(EXPENSE_AUDIT, [run], judges="session", backend="mcp", code=("file_report",))

    assert at(4).requests[0] == 4.0
    assert at(5).pays_off and at(4).pays_off
    fewer = at(3)
    assert fewer.compiled[0] <= fewer.measured * MAX_TOKEN_RATIO  # the token line passes it
    assert not fewer.pays_off
    assert "already runs in fewer requests" in fewer.explain()
    assert "already this cheap" in _predict(20_000).explain()


@pytest.mark.parametrize(
    "runs",
    [[], [_run(30_000, succeeded=False)], [_run(30_000, flags=["truncated"])]],
    ids=["none", "failed", "flagged"],
)
def test_a_run_that_is_not_the_skills_cost_predicts_nothing(runs: list[dict[str, Any]]) -> None:
    with pytest.raises(NoPrediction, match="no baseline run succeeded"):
        predict(EXPENSE_AUDIT, runs, judges="session", backend="mcp", code=())


def test_on_the_api_backend_every_call_is_code() -> None:
    """That compile writes each external call as a researched vendor call,
    so none is a DO block, whatever ``code`` names."""
    found = predict(EXPENSE_AUDIT, [_run(114_000)], judges="session", backend="api", code=())
    assert found.compiled[0] == pytest.approx(AS_CODE, rel=0.02)


def test_a_skeleton_the_skill_runtime_cannot_plan_says_why(tmp_path: Path) -> None:
    """Before generation an agent loop's tools are pinned to no server."""
    bdr = Path(__file__).parent.parent / "examples/bdr-outreach/expected/pipeline.yaml"
    text = re.sub(r"(?m)^    tool_servers:\n(      .*\n)+", "", bdr.read_text("utf-8"))
    assert "tool_servers" not in text
    (tmp_path / "pipeline.yaml").write_text(text, "utf-8")
    with pytest.raises(NoPrediction, match="cannot plan the skeleton yet"):
        predict(
            tmp_path / "pipeline.yaml", [_run(114_000)], judges="session", backend="mcp", code=()
        )
    (tmp_path / "pipeline.yaml").write_text("name: x\nnodes: 3\n", "utf-8")
    with pytest.raises(NoPrediction, match="not valid IR yet"):
        predict(
            tmp_path / "pipeline.yaml", [_run(114_000)], judges="session", backend="mcp", code=()
        )


class _Parallel:
    """A driver whose pieces write a local-file step as code."""

    def generate(self) -> None: ...


def _skeleton(tmp_path: Path) -> Path:
    (tmp_path / "pipeline.yaml").write_text(EXPENSE_AUDIT.read_text("utf-8"), "utf-8")
    return tmp_path


def _saves_a_file() -> _Node:
    return _Node(
        "file_report", "external_call", decisions=[_Decision("system", {"how": "local_file"})]
    )


def test_a_compile_predicted_to_cost_more_than_the_skill_stops(tmp_path: Path) -> None:
    plan = _Plan([_saves_a_file()])
    with pytest.raises(CompilerError) as e:
        _compiler("skill")._refuse_if_not_worth_it(
            plan, _skeleton(tmp_path), [_run(30_000)], _Parallel()
        )  # type: ignore[arg-type]
    message = str(e.value)
    assert "predicted at 65k to 65k tokens" in message
    assert "measured run used 30k" in message
    assert "--compile-anyway" in message
    assert message.endswith("(spent so far: $0.0123)")

    _compiler("skill", anyway=True)._refuse_if_not_worth_it(
        plan, tmp_path, [_run(30_000)], _Parallel()
    )  # type: ignore[arg-type]


def test_a_measured_run_replaces_the_count_of_stops(tmp_path: Path) -> None:
    """Four judges would stop the compile on the count; the skill's own run
    says it pays off, and how much work the original does is what the count
    cannot see."""
    plan = _Plan([*_judges(4), _saves_a_file()])
    logged: list[str] = []
    compiler = _compiler("skill")
    compiler.on_event = lambda event: logged.append(str(event))
    compiler._refuse_if_not_worth_it(plan, _skeleton(tmp_path), [_run(114_000)], _Parallel())  # type: ignore[arg-type]
    assert any("worth compiling: a compiled run is predicted at 65k" in line for line in logged)
    # A single-session driver leaves the same step a stub, so it is the
    # agent's: 118k against a 70k run is past the line.
    with pytest.raises(CompilerError, match="predicted at 118k"):
        compiler._refuse_if_not_worth_it(plan, tmp_path, [_run(70_000)], object())  # type: ignore[arg-type]
    compiler._refuse_if_not_worth_it(plan, tmp_path, [_run(70_000)], _Parallel())  # type: ignore[arg-type]


def test_without_a_usable_run_the_stops_are_counted_and_the_log_says_why(tmp_path: Path) -> None:
    logged: list[str] = []
    compiler = _compiler("skill")
    compiler.on_event = lambda event: logged.append(str(event))
    with pytest.raises(CompilerError, match="stop for the model 4 times"):
        compiler._refuse_if_not_worth_it(
            _Plan(_judges(4)),  # type: ignore[arg-type]
            _skeleton(tmp_path),
            [_run(900_000, flags=["missing_mcp_servers"])],
        )
    assert any("not predicted, counting model stops: no baseline run" in line for line in logged)


def test_a_baseline_of_another_skill_is_not_this_skills_cost(tmp_path: Path) -> None:
    """An --out dir used again for another skill still holds the first one's runs."""
    mine, other = tmp_path / "mine", tmp_path / "other"
    (tmp_path / "out" / BASELINE_DIRNAME).mkdir(parents=True)
    (tmp_path / "out" / BASELINE_DIRNAME / METRICS_FILENAME).write_text(
        json.dumps({"skill_dir": str(mine), "runs": [_run(30_000)]}), "utf-8"
    )
    assert recorded_runs(tmp_path / "out", mine) == [_run(30_000)]
    assert recorded_runs(tmp_path / "out", other) == []
    assert recorded_runs(tmp_path / "out") == [_run(30_000)]
