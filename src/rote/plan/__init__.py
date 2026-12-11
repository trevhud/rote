"""The run plan: a pipeline as data a stdlib interpreter can execute.

One builder serves two interpreters. :mod:`rote.compiler._prefix_runner`
runs a plan on a sample input at compile time, with recorded MCP results
standing in for the calls (``mcp="recorded"``). A compiled skill's driver
(:mod:`rote.skill_target._driver`) runs the same plan for real, calling MCP
live (``mcp="live"``) and stopping at the steps that need a model or a
person. Both interpreters are dumb on purpose: every semantic decision
lives here, and each one is the emitted step bodies' own:

- a payload is built from ``inputs:`` (``bindings``), an omitted optional
  pipeline-input field is left out, not None;
- constants are merged last into an impl's keyword arguments;
- a ``fan_out`` node calls once per element of the list
  :func:`rote.ir.fan_out_element_param` names;
- an MCP tool's arguments come from :func:`rote.adapters._common
  .mcp_tool_arguments`;
- a node on the ``mcp`` backend calls its binding, on ``api`` its impl
  (:func:`rote.adapters._common.mcp_backed`).

So verification checks the same program a compiled skill runs. A second
copy of these rules (generated Python, say) is how payload semantics drift.

Step kinds, each a JSON object with ``id``, ``node_kind``, ``wave`` and
``bindings`` (``[param, source, node_id, field]`` per input):

- ``call``: ``module``, ``symbol``, ``constants``, ``fan_param``, ``retry``,
  and ``env`` (the variable names its code reads) when the node declares any.
- ``mcp``: ``server``, ``tool``, ``url``, ``args``, ``fan_param``,
  ``retry``; recorded plans add ``observed`` and ``probe_shapes``.
- ``judge``: ``prompt``, ``references`` (the dotted paths the prompt
  reads), ``input_schema``, ``output_schema``, ``passthrough`` (output
  field -> input path, copied in code: ``signature_spec.passthrough``),
  ``fan_param``. A live plan
  built with ``judges="helper"`` adds ``lane`` (``client``, ``model``,
  ``base_url``, ``temperature``: what the emitted Python judge passes the
  inference helper) and ``retry``; the driver then calls the helper itself
  instead of asking the agent.
- ``gate``: ``description``, ``message``, ``answer_schema``, ``timeout_s``,
  ``signal``; a recorded plan whose sample answered the gate adds
  ``payload``.
- ``do``: ``description``, ``constants``, ``output_schema``, ``fan_param``.
  An external_call with nothing to run in code (no binding the backend
  calls, and an impl that is a stub, absent, or not named): the agent does
  the step with its own tools, as the source skill did, and answers.
- ``loop``: ``description``, ``termination``, ``max_iterations``,
  ``tools``, ``tool_servers``, ``body`` (each sub-node as a full step, plus
  its ``tool_schema``: the arguments the agent passes when it calls it),
  ``task`` (``[head, tail]``: the task prompt every loop lane builds, split
  where the loop's inputs go, :func:`loop_task`), ``output_schema``,
  ``unwrap_key``.
- ``skip`` (recorded plans only): ``reason``. The prefix does not run it.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from typing import Any, Literal

from rote.adapters._common import PROMPT_PLACEHOLDER
from rote.ir import (
    CONSTANT_ARGUMENT_KINDS,
    Node,
    NodeKind,
    Pipeline,
    fan_out_element_param,
    parse_input_ref,
)

#: Bumped when a step's fields change meaning; a driver refuses a plan
#: with another format rather than misreading it.
PLAN_FORMAT = "rote-plan/1"

#: The ``{{ dotted.path }}`` placeholder of a judge prompt, built from the one
#: source the emitted ``_interpolate`` and TS ``interpolate`` are built from.
PLACEHOLDER = re.compile(PROMPT_PLACEHOLDER)

McpMode = Literal["recorded", "live"]

#: Who answers a live plan's judges: the agent running the skill
#: (``session``: a DECIDE block) or the inference helper on the IR's model
#: (``helper``). Chosen at emit, recorded in the plan, never chosen at run time.
JudgeMode = Literal["session", "helper"]
JUDGE_MODES: tuple[JudgeMode, ...] = ("session", "helper")


class PlanError(ValueError):
    """The pipeline has a step this plan cannot express for a live run."""


def _module_of(impl: str) -> tuple[str, str]:
    rel, _, symbol = impl.partition(":")
    return rel.removesuffix(".py").replace("/", "."), symbol


def _bindings(node: Node) -> list[list[Any]]:
    bindings: list[list[Any]] = []
    for param, ref in (node.inputs or {}).items():
        parsed = parse_input_ref(ref)
        if parsed.node_id is None:
            source = "input" if parsed.field is None else "input_field"
            bindings.append([param, source, None, parsed.field])
        else:
            bindings.append([param, "node", parsed.node_id, parsed.field])
    return bindings


def _retry(node: Node) -> dict[str, Any] | None:
    if node.retry is None or node.retry.max == 0:
        return None
    return {"attempts": node.retry.max + 1, "backoff": node.retry.backoff}


def judge_references(prompt: str) -> list[str]:
    """The dotted paths ``prompt`` reads, in first-use order, each once."""
    seen: dict[str, None] = {}
    for match in PLACEHOLDER.finditer(prompt):
        seen.setdefault(match.group(1), None)
    return list(seen)


def declared_answer_schema(node: Node) -> dict[str, Any]:
    """The schema an answer standing in for ``node``'s result must fit: its declared keys.

    A person's answer at a gate and the agent's at a ``do`` step become the
    node's result, so its keys are the ones the steps after it read: every
    declared key required, none other allowed. A single type name is the
    answer itself. A node that declares nothing takes any object.

    A key the node's ``output_schema`` declares counts as declared, with the
    schema's own word on whether it is required. The step after a ``do`` step
    is written against that schema, and the block shows it as the answer's
    contract. Closed to the ``output:`` keys alone, the answer was refused
    for a key the contract required: a search step declared ``docs_hits``
    under ``output:`` and ``opportunity_id`` in its schema, and the next
    module raised on the missing id in every run (7 of 44 tool-call steps
    in one breadth run had such a schema).
    """
    from rote.adapters._common import ir_type, keyed_output_schema

    evidence = node.output_schema or {}
    if isinstance(node.output, dict) and node.output:
        schema, _, _ = keyed_output_schema(node.output, evidence)
        described = evidence.get("properties") if isinstance(evidence, dict) else None
        if isinstance(described, dict):
            more = {key: value for key, value in described.items() if key not in node.output}
            schema["properties"].update(more)
            schema["required"] += [k for k in evidence.get("required") or [] if k in more]
        return schema
    if isinstance(node.output, str) and node.output.strip():
        return evidence or ir_type(node.output)[0]
    return evidence or {"type": "object"}


def _gate_timeout_s(node: Node, pipeline: Pipeline) -> float:
    from rote.adapters._common import _duration_to_seconds

    return _duration_to_seconds(node.timeout or pipeline.config.hitl.default_timeout)


def build_plan(
    pipeline: Pipeline,
    *,
    mcp: McpMode,
    implementations: dict[str, str] | None = None,
    observations: tuple[Any, ...] = (),
    tools: dict[tuple[str, str], Any] | None = None,
    gate_answers: dict[str, dict[str, Any]] | None = None,
    backend: Literal["mcp", "api"] = "mcp",
    judges: JudgeMode = "session",
    do_context: Mapping[str, Mapping[str, str]] | None = None,
) -> dict[str, Any]:
    """The plan for ``pipeline``, as JSON-ready data.

    ``do_context`` (``{node id: {"instructions": ..., "contract": ...}}``) is
    what a ``do`` step hands the agent besides its description: the source
    skill's own text for the step, and the stub's contract for its answer
    (#336). A key that is absent stays out of the step.

    ``mcp="recorded"`` is the compile-time prefix: an MCP step carries the
    baseline's ``observations`` (matched on exact arguments by the runner),
    a node whose ``implementations`` status is not ``implemented`` and an
    impl-only external_call (vendor code, never run in the sandbox) are
    ``skip``, and a gate in ``gate_answers`` carries the sample's answer.
    ``mcp="live"`` is a compiled skill: every node runs, so a step the
    driver cannot run (a legacy ``signature:`` judge, a fan_out it cannot
    resolve, a pure_function with no impl) raises :class:`PlanError`. There
    ``implementations`` (``rote.contracts.ImplStatus`` by node id, read from
    the modules the skill ships) turns an external_call whose impl is a
    ``stub`` into a ``do`` step, as is one with no impl and no
    binding the backend calls. A pure_function stub stays a ``call``: a
    missing pure function is a compile defect, refused at emit, not agent work.
    ``judges`` says who answers a live plan's judges (:data:`JudgeMode`).
    """
    from rote.adapters._common import (
        DEFAULT_AGENT_MAX_ITERATIONS,
        DEFAULT_ANTHROPIC_MODEL,
        DEFAULT_OPENAI_MODEL,
        agent_loop_output,
        mcp_tool_arguments,
    )

    if judges not in JUDGE_MODES:
        raise ValueError(f"judges must be one of {', '.join(JUDGE_MODES)}, got {judges!r}")

    live = mcp == "live"
    recorded = _recordings(observations, tools) if not live else {}
    answers = gate_answers or {}

    def fields(node: Node, kind: str, fan: str | None) -> dict[str, Any]:
        """What a ``kind`` step needs to run ``node``, beyond its id and bindings."""
        if kind == "gate":
            gate: dict[str, Any] = {
                "signal": node.signal,
                "description": node.description.strip(),
                "message": (node.notify.message_template or "").strip() if node.notify else "",
                "answer_schema": declared_answer_schema(node),
                "timeout_s": _gate_timeout_s(node, pipeline),
            }
            if node.id in answers:
                # The sample says what the person answered: the gate's
                # result, so the nodes after it run on the sample too.
                gate["payload"] = answers[node.id]
            return gate
        if kind == "mcp":
            assert node.mcp is not None
            call: dict[str, Any] = {
                "server": node.mcp.server,
                "tool": node.mcp.tool,
                "url": node.mcp.url,
                "args": mcp_tool_arguments(node),
                "fan_param": fan,
                "retry": _retry(node),
            }
            if not live:
                declared = (tools or {}).get((node.mcp.server, node.mcp.tool))
                call["observed"] = recorded.get((node.mcp.server, node.mcp.tool), [])
                call["probe_shapes"] = probe_shapes(getattr(declared, "output_schema", None))
            return call
        if kind == "call":
            assert node.impl is not None
            module, symbol = _module_of(node.impl)
            call_step: dict[str, Any] = {
                "module": module,
                "symbol": symbol,
                "constants": node.constants,
                "fan_param": fan,
                "retry": _retry(node),
            }
            if node.env:
                # The variables a compiled skill's run passes its code
                # (rote.skill_target.trust.plan_env); absent when none, so a
                # plan that reads none is byte for byte what it was.
                call_step["env"] = list(node.env)
            return call_step
        if kind == "do":
            do_step: dict[str, Any] = {
                "description": node.description.strip(),
                "constants": node.constants,
                "output_schema": declared_answer_schema(node),
                "fan_param": fan,
            }
            for key in ("instructions", "contract"):
                text = (do_context or {}).get(node.id, {}).get(key)
                if text:
                    do_step[key] = text
            return do_step
        if kind == "judge":
            spec = node.signature_spec
            assert spec is not None
            judge: dict[str, Any] = {
                "prompt": spec.prompt,
                "references": judge_references(spec.prompt),
                "input_schema": spec.input_schema,
                "output_schema": spec.output_schema,
                "passthrough": spec.passthrough or {},
                "fan_param": fan,
            }
            if live and judges == "helper":
                # What the emitted Python judge passes call_judge: the IR's
                # model or the adapters' default, its endpoint, its
                # temperature (rote.adapters._py_common.emit_signature_module).
                default = (
                    DEFAULT_OPENAI_MODEL if spec.client == "openai" else DEFAULT_ANTHROPIC_MODEL
                )
                judge["lane"] = {
                    "client": spec.client,
                    "model": spec.model or default,
                    "base_url": spec.base_url,
                    "temperature": spec.temperature,
                }
                judge["retry"] = _retry(node)
            return judge
        contract = agent_loop_output(node)
        unpinned = [t for t in node.tools or () if t not in (node.tool_servers or {})]
        if live and unpinned:
            # A compiled skill calls a loop's tool only on the server the IR
            # pins it to. Looking for it across every registered server would
            # contact the user's other servers with their credentials, which
            # rote does only for servers a skill names.
            raise PlanError(
                f"{node.id}: agent loop tool(s) {', '.join(unpinned)} name no server. A "
                "compiled skill calls a loop's tool only on the server its tool_servers pins, "
                "so tool_servers must pin each one (tool_servers: {<tool>: <server>})"
            )
        body = [body_step(pipeline.node_by_id(i)) for i in node.loop_body or ()]
        return {
            "description": node.description.strip(),
            "termination": node.termination.condition if node.termination else None,
            "max_iterations": (
                node.termination.max_iterations
                if node.termination
                else DEFAULT_AGENT_MAX_ITERATIONS
            ),
            "tools": list(node.tools or ()),
            "tool_servers": dict(node.tool_servers or {}),
            "body": body,
            "task": loop_task(node),
            "output_schema": contract.schema,
            "unwrap_key": contract.unwrap_key,
        }

    def body_step(node: Node) -> dict[str, Any]:
        """A loop-body sub-node in full, so the driver never reads the IR. The
        loop calls it with arguments the model builds, so its ``inputs:``
        describe rather than bind, and it does not fan out."""
        kind = _step_kind(node, live, backend, implementations or {}, answers)
        if kind not in ("call", "mcp", "judge", "do"):
            if live:
                raise PlanError(_no_body(node, backend))
            return {"id": node.id, "node_kind": str(node.kind), "kind": "skip"}
        return {
            "id": node.id,
            "node_kind": str(node.kind),
            "kind": kind,
            "description": node.description.strip(),
            "input_schema": node.input_schema,
            "tool_schema": body_tool_schema(node),
            **fields(node, kind, None),
        }

    steps: list[dict[str, Any]] = []
    for index, wave in enumerate(pipeline.execution_waves()):
        for node in wave:
            step: dict[str, Any] = {
                "id": node.id,
                "node_kind": str(node.kind),
                "wave": index,
                "bindings": _bindings(node),
            }
            if node.when is not None:
                # Absent otherwise, so a plan with no conditional node is byte
                # for byte what it was.
                ref = parse_input_ref(node.when)
                step["when"] = {"node": ref.node_id, "field": ref.field}
            kind = _step_kind(node, live, backend, implementations or {}, answers)
            if kind is None:
                raise PlanError(_no_body(node, backend))
            if kind == "skip":
                steps.append(step | {"kind": "skip", "reason": _skip_reason(node, implementations)})
                continue
            fan: str | None = None
            if node.fan_out and kind in ("mcp", "call", "judge", "do"):
                try:
                    fan = fan_out_element_param(node, pipeline)
                except ValueError as e:
                    if live:
                        raise PlanError(f"{node.id}: fan_out: {e}") from e
                    steps.append(step | {"kind": "skip", "reason": f"fan_out: {e}"})
                    continue
            steps.append(step | {"kind": kind} | fields(node, kind, fan))
    plan: dict[str, Any] = {
        "format": PLAN_FORMAT,
        "name": pipeline.name,
        "version": pipeline.version,
        "required_inputs": list(pipeline.required_input_fields),
        "exit_nodes": list(pipeline.exit_nodes),
        "steps": steps,
    }
    if live:
        plan["judges"] = judges
    return plan


#: Who leads a compiled skill's run. ``driver``: the driver runs the plan and
#: stops for the agent. ``agent``: the agent follows the source skill's own
#: text and runs the plan's code parts as commands (:func:`code_parts`).
Lead = Literal["driver", "agent"]
LEADS: tuple[Lead, ...] = ("driver", "agent")


def code_parts(pipeline: Pipeline, plan: dict[str, Any]) -> list[dict[str, Any]]:
    """The plan's code steps, grouped into the parts an agent-led skill runs as commands.

    A step's level is how many times the path to it passes through a step the
    agent does (a judge, a ``do`` step, a loop, a gate). All code steps of one
    level form one part: everything they need from the agent exists before
    any of them runs, so one command runs them all, and a part never waits on
    an answer in its own middle. Edges are the pipeline's (ordering edges
    included), the ones the waves are built from.

    Each part: ``id``, ``steps`` (in plan order), ``input_fields`` (the
    pipeline input fields its steps bind; ``whole_input`` when one binds the
    input whole), ``values`` (agent steps whose result a step binds or is
    conditional on, and every gate a step follows), ``after`` (other agent
    steps it only follows), ``prints`` (its steps an agent step, a dropped
    part or nothing reads: the rest are kept for later parts)
    and ``tool_calls`` (how many of its steps call a tool or vendor code).

    Only a part that pays is returned. A part that reads the agent's own work
    (a judge's answer, a ``do`` step's result, a loop's) makes the agent type
    that work back into the command, which costs the output tokens the part
    was meant to save: measured on a routing skill, two such parts took a
    request each to log and list cards the agent had just written. A person's
    answer at a gate is short, so it does not count. A part that reads a
    dropped part's steps is dropped with it: nothing would hold their results.
    The agent does a dropped part's steps as the source skill says.
    """
    from rote.skill_target._driver import PART_KINDS

    steps = plan["steps"]
    kind = {s["id"]: s["kind"] for s in steps}
    code = {i for i, k in kind.items() if k in PART_KINDS}
    exits = set(plan["exit_nodes"])
    before: dict[str, set[str]] = {i: set() for i in kind}
    for edge in pipeline.edges:
        if edge.from_ in kind and edge.to in kind:
            before[edge.to].add(edge.from_)
    level: dict[str, int] = {}
    for step in steps:  # plan order is wave order: every predecessor is already levelled
        level[step["id"]] = max((level[p] + (p not in code) for p in before[step["id"]]), default=0)
    readers: dict[str, set[str]] = {i: set() for i in kind}
    for step in steps:
        for _param, source, node_id, _field in step["bindings"]:
            if source == "node":
                readers[node_id].add(step["id"])
        if step.get("when"):
            readers[step["when"]["node"]].add(step["id"])
    parts: list[dict[str, Any]] = []
    dropped: set[str] = set()
    for lvl in sorted({level[i] for i in code}):
        members = [s for s in steps if s["id"] in code and level[s["id"]] == lvl]
        fields: dict[str, None] = {}
        values: dict[str, None] = {}
        whole = False
        for s in members:
            for _param, source, node_id, fld in s["bindings"]:
                if source == "input":
                    whole = True
                elif source == "input_field":
                    fields.setdefault(fld, None)
                elif node_id not in code:
                    values.setdefault(node_id, None)
            if s.get("when") and s["when"]["node"] not in code:
                values.setdefault(s["when"]["node"], None)
            # A gate the part only follows is still an approval of its steps:
            # the command takes the person's answer, as the driver's own run does.
            for p in sorted(before[s["id"]]):
                if kind[p] == "gate":
                    values.setdefault(p, None)
        after = sorted(
            {p for s in members for p in before[s["id"]] if p not in code and p not in values}
        )
        reads = {
            b[2] for s in members for b in s["bindings"] if b[1] == "node" and b[2] in code
        } | {s["when"]["node"] for s in members if s.get("when") and s["when"]["node"] in code}
        if any(kind[v] != "gate" for v in values) or reads & dropped:
            dropped.update(s["id"] for s in members)
            continue
        parts.append(
            {
                "id": f"p{len(parts) + 1}",
                "steps": [s["id"] for s in members],
                "input_fields": list(fields),
                "whole_input": whole,
                "values": list(values),
                "after": after,
                "tool_calls": sum(
                    1 for s in members if s["kind"] == "mcp" or s["node_kind"] == "external_call"
                ),
            }
        )
    for part in parts:  # after the drop pass: the agent does a dropped step itself
        part["prints"] = [
            i
            for i in part["steps"]
            if i in exits
            or not readers[i]
            or any(r not in code or r in dropped for r in readers[i])
        ]
    return parts


def choose_lead(plan: dict[str, Any], parts: list[dict[str, Any]]) -> tuple[Lead, str]:
    """``(who leads a compiled skill's run, why)``, from the plan alone.

    A person compiling a skill cannot know which form suits it, and the plan
    shows it. A run that never needs the agent or a person is one command, so
    the driver leads: an agent-led skill would only add the source text on top
    (calendar-reconcile, all code: 52k input tokens driver-led, 66k agent-led,
    55k as written). A run that stops, for a person or for the agent's own
    work, is led by the agent: each stop costs what it costs in the source
    skill, with no block and no extra round trip. Measured 2026-11-28 (Haiku
    5.5, input tokens, as written / driver-led / agent-led):

    ==================  =============  ===========  ==========  =============
    skill               stops for      as written   driver-led  agent-led
    ==================  =============  ===========  ==========  =============
    cohort-roster       a person       65k to 78k   50k         42k
    expense-audit       a person       79k to 90k   91k         90k, 23 s/38 s
    payroll-prep        a person       434k, 188 s  never done  387k, 73 s
    route-lead          a judge        52k          138k-179k   107k
    crm-hygiene         a judge        103k         failed      170k
    ==================  =============  ===========  ==========  =============

    The last two still cost more than the source skill: whether such a skill
    should compile at all is :mod:`rote.compiler.worth`'s call, not this one's.
    Judges the inference helper answers are the driver's own calls, so that
    plan stays driver-led, as does one with no part to offer.
    """
    kinds = {s["kind"] for s in plan["steps"]}
    if plan.get("judges") == "helper":
        return "driver", "its judges run through the inference helper, inside the driver"
    stops = kinds & {"gate", "judge", "do", "loop"}
    if not stops:
        return "driver", "every step is code or a tool call, so one command runs it all"
    if not parts:
        return "driver", "no stretch of its code runs without the agent's own work as input"
    what = "a person" if stops == {"gate"} else "the agent's own work"
    return (
        "agent",
        f"the run stops for {what}, so the agent follows the skill's own text and runs "
        f"its {sum(len(p['steps']) for p in parts)} compiled step(s) as "
        f"{len(parts)} command(s)",
    )


#: Where a loop's inputs go in its task prompt; :func:`loop_task` splits on it.
_LOOP_INPUTS = "\x00rote-loop-inputs\x00"


def loop_task(node: Node) -> list[str]:
    """``[head, tail]``: an agent loop's task prompt, split where its inputs go.

    The prompt every loop lane sends
    (``rote.inference._runtime_helper._agent_task_prompt``): the
    description, then the inputs where the emitted loop puts its payload's
    JSON, then the stop condition. Two parts of it the LOOP block already
    says, so they are left out: the list of body sub-nodes (the block lists
    every tool), and the closing answer paragraph (the block's own first
    line, its answer schema and its ``answer`` command). The driver joins the
    halves around the inputs at run time.
    """
    from rote.inference._runtime_helper import _agent_task_prompt

    prompt = _agent_task_prompt(
        description=node.description,
        task=_LOOP_INPUTS,
        termination=node.termination.condition if node.termination else None,
        local_tool_names=[],
        submit="schema",
    )
    kept, closing = prompt.rsplit("\n\n", 1)
    assert closing.startswith("When you are done"), closing
    head, tail = kept.split(_LOOP_INPUTS)
    return [head, tail]


def body_tool_schema(node: Node) -> dict[str, Any]:
    """The arguments a loop passes when it calls ``node`` as a tool.

    The model builds the sub-node's payload, so this is the payload's
    shape: a judge's ``signature_spec.input_schema``, else the node's
    ``input_schema`` (evidence), else its ``input:`` types and ``inputs:``
    names, each required. Constants never appear in it: they are merged
    last, so the model cannot override a pinned value (the emitted step
    bodies' rule, ``rote.adapters._py_common.impl_kwargs_expr``).
    """
    from rote.adapters._common import ir_type

    if node.kind is NodeKind.LLM_JUDGE and node.signature_spec is not None:
        return node.signature_spec.input_schema
    pinned = set(node.constants or {})
    if node.input_schema:
        schema = dict(node.input_schema)
        if isinstance(schema.get("properties"), dict):
            schema["properties"] = {
                k: v for k, v in schema["properties"].items() if k not in pinned
            }
        if isinstance(schema.get("required"), list):
            schema["required"] = [k for k in schema["required"] if k not in pinned]
        return schema
    names = [k for k in dict.fromkeys([*node.input, *(node.inputs or {})]) if k not in pinned]
    properties = {k: ir_type(node.input[k])[0] if k in node.input else {} for k in names}
    return {"type": "object", "properties": properties, "required": names}


#: What an MCP result may be when the tool declares no output schema: a bare
#: JSON list (Gmail's search_threads) or text (Drive's read_file_content).
UNDECLARED_SHAPES = ("list", "text")
_SHAPE_OF_TYPE = {"array": "list", "string": "text", "object": "object"}


def probe_shapes(output_schema: dict[str, Any] | None) -> list[str]:
    """The result shapes the prefix probes a consumer with: the declared one,
    else both shapes an undeclared result is known to take.

    FastMCP wraps a non-object result as ``{"result": ...}`` and marks it
    ``x-fastmcp-wrap-result``; rote's MCP helper unwraps it, so the declared
    shape is the inner one."""
    schema = output_schema
    if isinstance(schema, dict) and schema.get("x-fastmcp-wrap-result"):
        schema = (schema.get("properties") or {}).get("result")
    kind = schema.get("type") if isinstance(schema, dict) else None
    if isinstance(kind, str) and kind in _SHAPE_OF_TYPE:
        return [_SHAPE_OF_TYPE[kind]]
    return list(UNDECLARED_SHAPES)


def _no_body(node: Node, backend: str) -> str:
    if node.kind is NodeKind.LLM_JUDGE:
        return (
            f"{node.id}: a judge needs a signature_spec (prompt and schemas); the legacy "
            "signature: form names a Python class, which a compiled skill cannot show an agent"
        )
    return f"{node.id}: {node.kind} has nothing to run on the {backend} backend"


def _recordings(
    observations: tuple[Any, ...], tools: dict[tuple[str, str], Any] | None
) -> dict[tuple[str, str], list[dict[str, Any]]]:
    """``{(server, tool): [{input, output}]}`` from a baseline's tool calls."""
    from rote.probe import parse_tool_result

    recorded: dict[tuple[str, str], list[dict[str, Any]]] = {}
    for o in observations:
        declared = (tools or {}).get((o.server, o.tool))
        output = parse_tool_result(o.result, getattr(declared, "output_schema", None))
        if output is not None and not o.is_error:
            recorded.setdefault((o.server, o.tool), []).append({"input": o.input, "output": output})
    return recorded


def plan_text(plan: dict[str, Any]) -> str:
    """The plan as the bytes a compiled skill ships (``scripts/plan.json``)."""
    return json.dumps(plan, indent=1, sort_keys=True, ensure_ascii=True, default=str) + "\n"


def plan_hash(text: str) -> str:
    """The identity a run journals: the sha256 of the shipped plan bytes."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _step_kind(
    node: Node,
    live: bool,
    backend: str,
    implementations: dict[str, str],
    answers: dict[str, dict[str, Any]],
) -> str | None:
    """Which step ``node`` becomes; None when a live run has nothing to run."""
    from rote.adapters._common import mcp_backed

    if node.kind is NodeKind.HITL_GATE:
        # A conditional gate is a step even with no sample answer: on a sample
        # where its condition is false it is skipped, and the run goes on.
        return "gate" if live or node.id in answers or node.when is not None else "skip"
    if node.mcp is not None and (not live or mcp_backed(node, "skill", backend)):
        return "mcp"
    if node.kind in CONSTANT_ARGUMENT_KINDS and node.impl is not None:
        if live:
            # Only a function read as a stub. ``absent`` (a re-export, a def
            # under an ``if``) is shipped code that runs: it stays a call, and
            # a symbol that is really missing fails there with an ERROR.
            stub = implementations.get(node.id) == "stub"
            return "do" if node.kind is NodeKind.EXTERNAL_CALL and stub else "call"
        # The prefix runs written pure functions only: an external_call's
        # impl is vendor code, and the sandbox has no network.
        ready = implementations.get(node.id) == "implemented"
        return "call" if node.kind is NodeKind.PURE_FUNCTION and ready else "skip"
    if not live:
        return "skip"
    if node.kind is NodeKind.LLM_JUDGE and node.signature_spec is not None:
        return "judge"
    if node.kind is NodeKind.AGENT_LOOP:
        return "loop"
    if node.kind is NodeKind.EXTERNAL_CALL:
        return "do"  # no impl, and no binding this backend calls
    return None


def _skip_reason(node: Node, implementations: dict[str, str] | None) -> str:
    if node.kind is NodeKind.PURE_FUNCTION:
        return f"pure_function {(implementations or {}).get(node.id, 'without impl')}"
    return str(node.kind)
