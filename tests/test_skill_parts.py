"""An agent-led compiled skill: the source skill's text, and its code parts as commands.

The driver's ``part`` command runs for real (no inference, no network): the
test passes what an agent would, and the run folder is the evidence.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from rote.adapters import get_adapter
from rote.ir import Pipeline, load_pipeline
from rote.plan import build_plan, code_parts
from rote.skill_target import write_scripts
from tests._skill_driver import drive, header, run_dir

EXAMPLES = Path(__file__).resolve().parent.parent / "examples"
EXPENSE_AUDIT = EXAMPLES / "expense-audit"

PREP = """\
def prep(items):
    return {"notes": [{"text": t} for t in items], "count": len(items)}


def tally(labels, count):
    return {"kept": sum(1 for x in labels["labels"] if x == "keep"), "of": count}


def publish(kept):
    if kept < 0:
        raise ValueError("nothing to publish")
    return {"published": kept}
"""

LABELS = {
    "type": "object",
    "properties": {"labels": {"type": "array", "items": {"enum": ["keep", "drop"]}}},
    "required": ["labels"],
    "additionalProperties": False,
}

#: prep (code) -> classify (a person labels) -> tally (code, reads both) ->
#: approve (gate) -> publish (code, reads tally, only ordered after the gate).
MIXED: dict[str, Any] = {
    "name": "mixed",
    "version": "0.1.0",
    "input": {"type": "In", "required": ["items"]},
    "nodes": [
        {
            "id": "prepped",
            "kind": "pure_function",
            "description": "Shape the notes.",
            "impl": "extracted/prep.py:prep",
            "inputs": {"items": "pipeline.input.items"},
        },
        {
            "id": "classify",
            "kind": "hitl_gate",
            "description": "The editor keeps or drops each note.",
            "signal": "labelled",
            "inputs": {"notes": "prepped.output.notes"},
            "notify": {"message_template": "Label {notes}"},
            "output": {"labels": "list[str]"},
            "output_schema": LABELS,
        },
        {
            "id": "tallied",
            "kind": "pure_function",
            "description": "Count the keeps.",
            "impl": "extracted/prep.py:tally",
            "inputs": {"labels": "classify.output", "count": "prepped.output.count"},
        },
        {
            "id": "approve",
            "kind": "hitl_gate",
            "description": "The editor approves the tally.",
            "signal": "approved",
            "inputs": {"kept": "tallied.output.kept"},
            "notify": {"message_template": "Publish {kept}?"},
            "output": {"ok": "bool"},
        },
        {
            "id": "published",
            "kind": "pure_function",
            "description": "Publish the count.",
            "impl": "extracted/prep.py:publish",
            "inputs": {"kept": "tallied.output.kept"},
        },
    ],
    "edges": [
        {"from": "prepped", "to": "classify"},
        {"from": "prepped", "to": "tallied"},
        {"from": "classify", "to": "tallied"},
        {"from": "tallied", "to": "approve"},
        {"from": "tallied", "to": "published"},
        {"from": "approve", "to": "published"},
    ],
    "entry_nodes": ["prepped"],
    "exit_nodes": ["published"],
}


def _plan(pipeline: dict[str, Any] = MIXED) -> dict[str, Any]:
    ir = Pipeline.model_validate(pipeline)
    plan = build_plan(ir, mcp="live")
    plan["lead"] = "agent"
    plan["parts"] = code_parts(ir, plan)
    return plan


@pytest.fixture
def skill(tmp_path: Path) -> Path:
    scripts = tmp_path / "scripts"
    write_scripts(scripts, _plan())
    (scripts / "extracted").mkdir(exist_ok=True)
    (scripts / "extracted" / "__init__.py").write_text("", encoding="utf-8")
    (scripts / "extracted" / "prep.py").write_text(PREP, encoding="utf-8")
    return scripts


def test_code_steps_are_grouped_by_the_agent_steps_before_them() -> None:
    parts = _plan()["parts"]
    assert [p["steps"] for p in parts] == [["prepped"], ["tallied"], ["published"]]
    first, second, third = parts
    assert first["input_fields"] == ["items"] and first["values"] == []
    # The judge reads prepped, so the agent is shown it; tallied reads it from the run.
    assert first["prints"] == ["prepped"]
    assert second["values"] == ["classify"] and second["after"] == []
    # The gate binds nothing into published, and its answer is still asked for:
    # an approval the command never took would be no approval.
    assert third["values"] == ["approve"] and third["after"] == []
    assert third["prints"] == ["published"]


def test_a_part_that_reads_the_agent_s_own_work_is_not_offered() -> None:
    """Typing a judge's answer back into a command costs what the part would save."""
    judged = json.loads(json.dumps(MIXED))
    judged["nodes"][1] = {
        "id": "classify",
        "kind": "llm_judge",
        "description": "Keep or drop each note.",
        "inputs": {"notes": "prepped.output.notes"},
        "signature_spec": {
            "prompt": "Keep or drop each of: {{ notes }}",
            "input_schema": {
                "type": "object",
                "properties": {"notes": {"type": "array"}},
                "required": ["notes"],
            },
            "output_schema": LABELS,
        },
    }
    # tallied reads the judge, and published reads tallied, which nothing would hold.
    assert [p["steps"] for p in _plan(judged)["parts"]] == [["prepped"]]


def test_a_part_goes_on_into_the_next_when_the_step_between_is_skipped(tmp_path: Path) -> None:
    """A question the run's own results rule out costs no second command."""
    gated = json.loads(json.dumps(MIXED))
    gated["nodes"][0]["impl"] = "extracted/prep.py:prep_flagged"
    gated["nodes"][3]["when"] = "tallied.output.needs_approval"
    scripts = tmp_path / "scripts"
    write_scripts(scripts, _plan(gated))
    (scripts / "extracted").mkdir(exist_ok=True)
    (scripts / "extracted" / "__init__.py").write_text("", encoding="utf-8")
    source = PREP.replace('"of": count}', '"of": count, "needs_approval": count > 2}')
    (scripts / "extracted" / "prep.py").write_text(
        source + "\nprep_flagged = prep\n", encoding="utf-8"
    )
    for items, both in ((["a"], True), (["a", "b", "c"], False)):
        _, out = drive(scripts, "part", "p1", json.dumps({"input": {"items": items}}))
        values = json.dumps({"values": {"classify": {"labels": ["keep"] * len(items)}}})
        status, out = drive(scripts, "part", "p2", "--run", header(out)["run"], values)
        assert status == 0, out
        assert ("published: " in out) is both
        assert ("Part(s) p3 ran too" in out) is both
        assert ("no compiled part is left" in out) is both


def test_a_skipped_code_step_does_not_block_the_parts_after_it(tmp_path: Path) -> None:
    """A skip is never written, so each command works it out again from the run."""
    skipped = json.loads(json.dumps(MIXED))
    skipped["nodes"][0]["impl"] = "extracted/prep.py:prep_flagged"
    skipped["nodes"].insert(
        1,
        {
            "id": "extra",
            "kind": "pure_function",
            "description": "Extra notes, when there are many.",
            "impl": "extracted/prep.py:extra",
            "inputs": {"count": "prepped.output.count"},
            "when": "prepped.output.many",
        },
    )
    skipped["nodes"][3]["inputs"]["extra"] = "extra.output"
    skipped["edges"] += [{"from": "prepped", "to": "extra"}, {"from": "extra", "to": "tallied"}]
    plan = _plan(skipped)
    assert plan["parts"][0]["steps"] == ["prepped", "extra"]
    scripts = tmp_path / "scripts"
    write_scripts(scripts, plan)
    (scripts / "extracted").mkdir(exist_ok=True)
    (scripts / "extracted" / "__init__.py").write_text("", encoding="utf-8")
    source = PREP.replace('"count": len(items)}', '"count": len(items), "many": len(items) > 2}')
    source = source.replace("def tally(labels, count):", "def tally(labels, count, extra):")
    source = source.replace('"of": count}', '"of": count, "extra": extra}')
    source += "\nprep_flagged = prep\n\n\ndef extra(count):\n    return {'more': count}\n"
    (scripts / "extracted" / "prep.py").write_text(source, encoding="utf-8")
    _, out = drive(scripts, "part", "p1", '{"input": {"items": ["a"]}}')
    assert not (run_dir(out) / "nodes" / "extra.json").exists()
    values = '{"values": {"classify": {"labels": ["keep"]}}}'
    status, out = drive(scripts, "part", "p2", "--run", header(out)["run"], values)
    assert status == 0, out
    assert 'tallied: {"kept":1,"of":1,"extra":null}' in out


def test_a_step_only_a_dropped_part_reads_is_shown_to_the_agent() -> None:
    """The agent does a dropped part's steps itself, so it needs what they read."""
    judged = json.loads(json.dumps(MIXED))
    judged["nodes"][1] = {
        "id": "classify",
        "kind": "llm_judge",
        "description": "Keep or drop each note.",
        "inputs": {"total": "pipeline.input.items"},
        "signature_spec": {
            "prompt": "Keep or drop: {{ total }}",
            "input_schema": {
                "type": "object",
                "properties": {"total": {"type": "array"}},
                "required": ["total"],
            },
            "output_schema": LABELS,
        },
    }
    judged["edges"] = [e for e in judged["edges"] if e != {"from": "prepped", "to": "classify"}]
    judged["entry_nodes"] = ["prepped", "classify"]
    (only,) = _plan(judged)["parts"]
    # Only tallied reads prepped, and tallied reads the judge, so it is the agent's.
    assert only["steps"] == ["prepped"] and only["prints"] == ["prepped"]


def test_a_parts_run_and_a_driver_run_take_only_their_own_commands(skill: Path) -> None:
    _, out = drive(skill, "part", "p1", '{"input": {"items": ["a"]}}')
    status, out = drive(skill, "status", header(out)["run"])
    assert status == 2 and "is an agent-led skill's parts run" in out


def test_a_part_runs_its_steps_and_a_later_part_reads_them_from_the_run(skill: Path) -> None:
    status, out = drive(skill, "part", "p1", '{"input": {"items": ["a", "b", "c"]}}')
    assert status == 0, out
    assert header(out)["kind"] == "PART"
    assert 'prepped: {"notes":[{"text":"a"},{"text":"b"},{"text":"c"}],"count":3}' in out
    run = header(out)["run"]
    assert f"--run {run}" in out

    values = json.dumps({"values": {"classify": {"labels": ["keep", "drop", "keep"]}}})
    status, out = drive(skill, "part", "p2", "--run", run, values)
    assert status == 0, out
    # `count` came from p1's result in the run folder: the agent never passed it.
    assert 'tallied: {"kept":2,"of":3}' in out
    record = json.loads((run_dir(out) / "nodes" / "classify.json").read_text(encoding="utf-8"))
    assert record["answered_by"] == "agent"

    status, out = drive(skill, "part", "p3", "--run", run, "{}")
    assert status == 2 and "values.approve is missing" in out
    # Null is for a step the skill skipped, and nothing skips this approval.
    status, out = drive(skill, "part", "p3", "--run", run, '{"values": {"approve": null}}')
    assert status == 2 and "null is for a step the skill skipped" in out
    assert not (run_dir(out) / "nodes" / "published.json").exists()
    status, out = drive(skill, "part", "p3", "--run", run, '{"values": {"approve": {"ok": true}}}')
    assert status == 0, out
    assert 'published: {"published":2}' in out
    assert "no compiled part is left" in out
    state = json.loads((run_dir(out) / "run.json").read_text(encoding="utf-8"))
    assert state["parts"] == ["p1", "p2", "p3"]


@pytest.mark.parametrize(
    ("argv", "message"),
    [
        (("p9", "{}"), "'p9' is not a part (p1, p2, p3)"),
        (("p1", "{}"), "input.items is missing"),
        (("p1", '{"items": ["a"]}'), 'only "input" and "values"'),
        (("p2", '{"values": {"classify": {"labels": []}}}'), "which part p1 computes"),
    ],
)
def test_a_part_refuses_what_it_cannot_run_and_says_what_to_pass(
    skill: Path, argv: tuple[str, ...], message: str
) -> None:
    status, out = drive(skill, "part", *argv)
    assert status == 2, out
    assert message in out


def test_a_value_is_held_to_the_step_s_answer_schema(skill: Path) -> None:
    _, out = drive(skill, "part", "p1", '{"input": {"items": ["a"]}}')
    run = header(out)["run"]
    status, out = drive(skill, "part", "p2", "--run", run, '{"values": {"classify": ["keep"]}}')
    assert status == 2 and "values.classify" in out
    status, out = drive(skill, "part", "p2", "--run", run, "{}")
    assert status == 2 and "values.classify is missing" in out and "labels" in out
    assert not (run_dir(out) / "nodes" / "tallied.json").exists()


def test_a_failed_step_hands_the_part_back_to_the_skill_s_own_text(skill: Path) -> None:
    (skill / "extracted" / "prep.py").write_text(
        PREP.replace("if kept < 0", "if kept >= 0"), encoding="utf-8"
    )
    _, out = drive(skill, "part", "p1", '{"input": {"items": ["a"]}}')
    run = header(out)["run"]
    drive(skill, "part", "p2", "--run", run, '{"values": {"classify": {"labels": ["keep"]}}}')
    status, out = drive(skill, "part", "p3", "--run", run, '{"values": {"approve": {"ok": true}}}')
    assert status == 1
    assert header(out)["kind"] == "ERROR" and header(out)["step"] == "published"
    assert "nothing to publish" in out
    assert "do the steps of part p3 yourself" in out


def test_the_emitted_skill_is_the_source_text_plus_its_parts(tmp_path: Path) -> None:
    compiled = EXPENSE_AUDIT / "expected"
    adapter = get_adapter(
        "skill",
        extracted_source_dir=compiled,
        skill_dir=EXPENSE_AUDIT / "skill",
        lead="agent",
    )
    out = tmp_path / "out"
    adapter.emit(load_pipeline(compiled / "pipeline.yaml"), out)
    text = (out / "SKILL.md").read_text(encoding="utf-8")
    source = (EXPENSE_AUDIT / "skill" / "SKILL.md").read_text(encoding="utf-8")
    # The source skill's whole body, word for word, below the parts.
    assert source.split("---", 2)[2].strip() in text
    assert "rote skill run expense-audit part p1 '<json>'" in text
    assert "part p2 --run <the run id an earlier part printed>" in text
    # p1 took `period`; the run keeps it, so p2 asks only for the person's answer.
    p2 = text.split("### Part p2")[1].split("---")[0]
    assert "values.controller_review" in p2 and '"input"' not in p2
    # The files the text points at ship beside it.
    assert (out / "references" / "expense-policy.md").is_file()
    plan = json.loads((out / "scripts" / "plan.json").read_text(encoding="utf-8"))
    assert plan["lead"] == "agent" and [p["id"] for p in plan["parts"]] == ["p1", "p2"]


def _emitted(tmp_path: Path, example: str, compiled: str, **options: Any) -> dict[str, Any]:
    root = EXAMPLES / example
    adapter = get_adapter(
        "skill", extracted_source_dir=root / compiled, skill_dir=root / "skill", **options
    )
    adapter.emit(load_pipeline(root / compiled / "pipeline.yaml"), tmp_path / example)
    manifest = json.loads((tmp_path / example / ".rote-manifest.json").read_text("utf-8"))
    plan = json.loads((tmp_path / example / "scripts" / "plan.json").read_text("utf-8"))
    return {"plan": plan, **manifest["skill"]}


def test_rote_chooses_the_lead_from_the_plan(tmp_path: Path) -> None:
    """Nobody compiling a skill knows which form suits it; the plan shows it."""
    # Code with a question for a person: the agent leads.
    audit = _emitted(tmp_path, "expense-audit", "expected")
    assert audit["lead"] == "agent" and "stops for a person" in audit["lead_reason"]
    assert audit["plan"]["lead"] == "agent"
    # Tool calls and code only: one command, so the driver leads.
    digest = _emitted(tmp_path, "docs-digest", "compiled")
    assert digest["lead"] == "driver" and "one command" in digest["lead_reason"]
    assert "parts" not in digest["plan"] and "lead" not in digest["plan"]


def test_an_asked_for_lead_wins_and_a_driver_led_plan_holds_no_parts(tmp_path: Path) -> None:
    audit = _emitted(tmp_path, "expense-audit", "expected", lead="driver")
    assert audit["lead"] == "driver" and audit["lead_reason"] == "asked for with --lead"
    assert "parts" not in audit["plan"] and "lead" not in audit["plan"]


def test_a_source_file_never_lands_on_rotes_own_files(tmp_path: Path) -> None:
    """On a case-insensitive disk `readme.md` is README.md and `Scripts/` is scripts/."""
    import shutil

    skill = tmp_path / "skill"
    shutil.copytree(EXPENSE_AUDIT / "skill", skill)
    (skill / "readme.md").write_text("theirs", encoding="utf-8")
    (skill / "Scripts").mkdir()
    (skill / "Scripts" / "run.py").write_text("raise SystemExit('theirs')", encoding="utf-8")
    compiled = EXPENSE_AUDIT / "expected"
    adapter = get_adapter("skill", extracted_source_dir=compiled, skill_dir=skill, lead="agent")
    out = tmp_path / "out"
    adapter.emit(load_pipeline(compiled / "pipeline.yaml"), out)
    assert "theirs" not in (out / "README.md").read_text(encoding="utf-8")
    assert "theirs" not in (out / "scripts" / "run.py").read_text(encoding="utf-8")
    # Nor beside them: the writer would park a colliding file as `<name>.new`.
    named = sorted(p.name for p in out.rglob("*") if p.name.lower().startswith(("readme", "run.")))
    assert named == ["README.md", "run.py"]
