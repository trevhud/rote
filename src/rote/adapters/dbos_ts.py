"""DBOS TypeScript adapter — emits a durable Node.js app from a Pipeline IR.

Layer 3 of rote: takes a validated :class:`rote.ir.Pipeline` and emits a
runnable DBOS Transact application in TypeScript — the TS/Node analog of
:mod:`rote.adapters.dbos`. DBOS is the "no workflow runner" target:
durable execution as a library checkpointing to Postgres. There is no
orchestrator process to deploy; ``node dist/main.js`` *is* the runtime.

Output layout::

    out/
        src/main.ts                 # DBOS.registerWorkflow + one registerStep per node
        src/signatures/<judge>.ts   # typed Zod + vendor-SDK signatures
        src/extracted/<node>.ts     # stubs for pure_function / external_call / agent_loop
        package.json                # dbos sdk + zod + vendor SDKs
        tsconfig.json
        dbos-config.yaml            # CLI/Cloud tooling config (`npx dbos start`)
        README.md                   # how to run, signal HITL gates, deploy

Key design choices, verified against ``@dbos-inc/dbos-sdk`` v5.3.0 (the
installed package's ``.d.ts`` is the source of truth; docs.dbos.dev
corroborates):

* **Function-wrapper registration, not decorators.** The v5 TS SDK's
  primary API is ``DBOS.registerWorkflow(fn, config)`` /
  ``DBOS.registerStep(fn, config)`` — plain function wrappers. The
  legacy class-static decorator form still exists but the emitted code
  uses the wrapper form the current docs lead with.

* **Postgres only.** Unlike the Python SDK (SQLite since 1.13.0), the
  TS SDK's sole database driver is ``pg`` — there is no SQLite system
  database. Local dev uses ``npx dbos postgres start`` (a Docker
  Postgres matching the SDK's default URL,
  ``postgresql://postgres:dbos@localhost:5432/<name>_dbos_sys``);
  production points ``DBOS_SYSTEM_DATABASE_URL`` at real Postgres.

* **Parallel waves via ``Promise.allSettled``.** The DBOS TS docs'
  documented in-workflow concurrency primitive is settling concurrent
  step calls (an unguarded ``Promise.all`` can crash the Node process
  on unhandled rejections, per the docs' explicit warning). Multi-node
  waves settle every step then unwrap; single-node waves await the
  step directly. Queues exist in the TS SDK but are a workflow-level
  fan-out primitive, not the step-level one.

* **HITL gates via durable messages.** ``DBOS.recv<T>(topic,
  timeoutSeconds)`` parks the workflow in the system database until
  ``DBOS.send(workflowID, payload, topic)`` delivers the resume
  message. The IR ``signal`` name maps to the topic. ``recv`` defaults
  to a 60-second timeout when none is given, so the emitted code
  *always* passes the IR timeout explicitly. Timeout returns ``null``
  → the workflow throws: silence is not approval.

* **Per-step timeouts are real config here.** TS ``StepConfig`` has
  ``timeoutMS`` (the Python SDK has no per-step timeout primitive), so
  the IR ``timeout`` maps to config instead of surviving only as a
  comment. ``retry_on`` still can't be expressed declaratively — the
  TS knob is a ``shouldRetry`` predicate — so it surfaces as a comment
  naming that knob, mirroring the Python adapter.

* **Data-flow threading matches the other adapters.** The workflow
  takes the pipeline input as ``pipelineInput``, binds every node's
  result (including HITL gate resume payloads) as ``<id>_result``, and
  builds each step's payload from the node's ``inputs:`` bindings via
  the shared reference grammar (:func:`rote.ir.parse_input_ref`).
  Forward references never reach the adapter: IR validation rejects
  them (:meth:`rote.ir.Pipeline._validate_input_reachability`).

* **Typed LLM signatures as Zod + vendor SDK modules.** Emitted via
  :mod:`rote.adapters._ts_common` — the same shared machinery as the
  Cloudflare adapter, so the two TS runtimes share prompt semantics
  (including the interpolate helper that throws on unresolvable
  placeholders). ``signature_spec`` is required; the legacy Python-path
  ``signature`` form cannot be transpiled to TypeScript.

The emitted code never imports MCP runtime — same architectural
invariant as the other adapters, enforced by a comment-and-string
stripping scan in the tests.
"""

from __future__ import annotations

import json
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rote.adapters._common import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_MODEL,
    STUB_SENTINEL,
    EmitWriter,
    _duration_to_seconds,
    _pipeline_hash,
    _seconds_literal,
    _to_camel_case,
    _to_pascal_case,
    emission_waves,
    fan_out_nodes,
    is_conditional_step,
    judge_override_readme,
    mcp_backed_nodes,
    safe_block_comment_line,
)
from rote.adapters._ts_common import (
    ANTHROPIC_SDK_NPM_VERSION,
    FAN_OUT_LIST_HELPER_TS,
    MCP_CLIENT_NPM_PACKAGE,
    MCP_CLIENT_NPM_VERSION,
    MISSING_INPUTS_HELPER_TS,
    REQUIRE_ENV_HELPER,
    ROTE_INFERENCE_HELPER_TS,
    ROTE_MCP_HELPER_TS,
    SCHEMA_ERRORS_TS,
    condition_helper_ts,
    conditional_gate_ts,
    conditional_step_ts,
    constants_doc_ts,
    emit_mcp_call_module,
    emit_node_agent_loop_module,
    emit_node_tsconfig,
    emit_ts_signature_module,
    emit_types_module,
    exit_return_ts_lines,
    fan_out_ts_binding,
    gate_message_helper_ts,
    gate_report_ts,
    impl_input_type_block,
    judge_env_arg,
    llm_clients,
    module_imports,
    needs_schema_helper,
    payload_ts_literal,
    required_inputs_ts_guard,
    ts_impl_source,
)
from rote.ir import CONSTANT_ARGUMENT_KINDS, Node, NodeKind, Pipeline
from rote.mcp.parked import GATE_STATUS_EVENT

_GENERATED_BY = "rote.adapters.dbos_ts"

# ───────── Adapter configuration ─────────


@dataclass(frozen=True)
class DbosTsAdapterConfig:
    """Per-emission knobs for the DBOS TypeScript adapter.

    Defaults work out-of-the-box for the BDR example: the SDK's default
    local Postgres URL for dev (overridable via
    ``DBOS_SYSTEM_DATABASE_URL``).
    """

    anthropic_default_model: str = DEFAULT_ANTHROPIC_MODEL
    openai_default_model: str = DEFAULT_OPENAI_MODEL
    external_backend: Literal["mcp", "api"] = "mcp"
    """"mcp" (default): external_call nodes with an ``mcp:`` binding emit a
    working, authenticated MCP call through the emitted ``_roteMcp``
    helper. "api": every external_call emits the direct-vendor-SDK stub."""
    extracted_source_dir: Path | None = None
    """Directory of the pipeline.yaml being emitted. A TypeScript
    implementation found there (``extracted/<node id>.ts``, a compile's
    port or a person's own) is emitted in place of the stub."""


# ───────── Duration / retry / timeout mapping ─────────


def _duration_to_ms(s: str) -> int:
    """Convert an IR duration string ('5m', '30s') to integer milliseconds.

    ``StepConfig.timeoutMS`` takes milliseconds; every IR shorthand unit
    converts to a whole number of them.
    """
    return int(_duration_to_seconds(s) * 1000)


def _loop_reaches_mcp(node: Node) -> bool:
    """An agent loop that declares tools reaches MCP servers at run time."""
    return node.kind is NodeKind.AGENT_LOOP and bool(node.tools)


def _step_config_literal(node: Node, *, mcp: bool = False) -> str:
    """Render the config object for a ``DBOS.registerStep`` call.

    Maps the IR's ``RetryPolicy`` onto DBOS TS step options:

    | IR field      | DBOS StepConfig field                          |
    |---------------|------------------------------------------------|
    | ``max``       | ``maxAttempts`` (= max + 1; DBOS counts the    |
    |               | initial attempt, like Temporal and DBOS-Python)|
    | ``backoff``   | ``backoffRate`` (exponential → 2; constant →   |
    |               | 1; linear → 1, the closest approximation —     |
    |               | DBOS delay is ``intervalSeconds *              |
    |               | backoffRate**attempt``)                        |
    | ``timeout``   | ``timeoutMS`` (per-attempt; the TS SDK has a   |
    |               | real step timeout, unlike the Python SDK)      |
    | ``retry_on``  | not mapped (the TS knob is a ``shouldRetry``   |
    |               | predicate, not categories — surfaced as a      |
    |               | comment)                                       |

    MCP-backed steps with retries additionally opt auth and configuration
    failures out of the retry budget (``shouldRetry: mcpShouldRetry``): a
    missing or dead credential is not transient, and burning attempts on
    it only delays the park that actually fixes it; a missing endpoint is
    not transient either, and no attempt can fix it. An agent loop that
    declares tools opts out the configuration failure only: its tool
    servers resolve at run time, and it does not park on auth here.
    """
    parts = [f"name: {json.dumps(node.id)}"]
    if node.retry and node.retry.max > 0:
        backoff_rate = 2 if node.retry.backoff == "exponential" else 1
        parts.append("retriesAllowed: true")
        parts.append(f"maxAttempts: {node.retry.max + 1}")
        parts.append(f"backoffRate: {backoff_rate}")
        if mcp:
            parts.append("shouldRetry: mcpShouldRetry")
        elif _loop_reaches_mcp(node):
            parts.append(
                "shouldRetry: (error: unknown) => "
                '(error as { name?: unknown } | null)?.name !== "RoteMcpConfigError"'
            )
    if node.timeout:
        parts.append(f"timeoutMS: {_duration_to_ms(node.timeout)}")
    return "{ " + ", ".join(parts) + " }"


def _retry_on_comment(node: Node) -> str:
    """Emit a comment documenting retry_on categories DBOS can't express."""
    if node.retry and node.retry.retry_on:
        cats = ", ".join(node.retry.retry_on)
        return (
            f"// retry_on categories from the IR: {cats}. DBOS retries any\n"
            f"// exception; narrow with the StepConfig `shouldRetry` predicate if needed.\n"
        )
    return ""


# ───────── signatures/<id>.ts emission ─────────


def emit_signature_module(node: Node, cfg: DbosTsAdapterConfig) -> str:
    """Emit src/signatures/<node_id>.ts for an llm_judge node.

    Delegates to the shared TS signature emitter
    (:func:`rote.adapters._ts_common.emit_ts_signature_module`) with this
    adapter's identity string and model defaults.
    """
    return emit_ts_signature_module(
        node,
        anthropic_default_model=cfg.anthropic_default_model,
        openai_default_model=cfg.openai_default_model,
        generated_by=_GENERATED_BY,
    )


# ───────── extracted/<id>.ts emission ─────────


def emit_extracted_module(node: Node) -> str:
    """Emit src/extracted/<node_id>.ts — a stub for a deterministic node.

    Same scaffolding convention as the Cloudflare adapter: one module
    per node, throwing until the user fills it in with direct vendor
    API calls. The compilation history (MCP origin) is documented in
    JSDoc only — never in executable code.
    """
    fn_name = _to_camel_case(node.id)
    desc_first = safe_block_comment_line(node.description, fallback=node.id)

    doc: list[str] = ["/**"]
    doc.append(f" * Stub for {node.kind.value} node: {node.id}")
    doc.extend([" *", f" * {desc_first}"])

    if node.kind is NodeKind.AGENT_LOOP:
        doc.extend(
            [
                " *",
                " * Agent loops require an LLM agent runtime (e.g. the Anthropic Agent SDK",
                " * with bounded iterations). Implement this against the agent harness your",
                " * project already uses — the workflow only cares that the function",
                " * resolves with the loop's terminal output.",
            ]
        )
        if node.tools:
            doc.extend([" *", " * Tools the agent should be allowed to call:"])
            doc.extend(f" *   - {t}" for t in node.tools)
        if node.loop_body:
            doc.extend([" *", " * Loop body sub-nodes (call once per iteration):"])
            doc.extend(f" *   - {sn}" for sn in node.loop_body)
    else:
        doc.extend(
            [
                " *",
                " * Replace this stub with the deterministic API call. Direct vendor SDKs",
                " * are preferred over MCP wrappers — the rote compiler removes the MCP",
                " * layer at emit time, so production code calls the vendor APIs directly.",
            ]
        )

    if node.mandatory:
        doc.extend(
            [
                " *",
                " * MANDATORY: this node was marked mandatory in the source skill.",
                " * The workflow always calls it; do not make it conditional.",
            ]
        )
    doc.extend(constants_doc_ts(node))

    doc.append(" */")

    # Stubs declare Promise<never>, honest for a function that always
    # throws. The workflow's reference sites index results directly
    # (`<id>_result["field"]`), which is legal on `never` and checks the
    # field name once you replace the annotation with your concrete
    # output type (see `ref_to_ts_expr`).
    if node.kind is NodeKind.AGENT_LOOP:
        msg = f'"{STUB_SENTINEL} agent_loop {node.id}: requires an agent runtime — implement me"'
    else:
        msg = f'"{STUB_SENTINEL} {node.kind.value} {node.id}: stub not implemented"'
    body = [
        "",
        f"export async function {fn_name}(_input: unknown): Promise<never> {{",
        f"    throw new Error({msg});",
        "}",
        "",
    ]
    return "\n".join(doc + body)


# ───────── src/main.ts emission ─────────


def _is_mcp_backed(node: Node, cfg: DbosTsAdapterConfig) -> bool:
    """True when this node's step calls an MCP tool at run time."""
    return (
        node.kind is NodeKind.EXTERNAL_CALL
        and node.mcp is not None
        and cfg.external_backend == "mcp"
    )


def _emit_step_registration(node: Node, cfg: DbosTsAdapterConfig) -> str:
    """Emit the ``export const <camel>Step = DBOS.registerStep(...)`` block."""
    fn_name = _to_camel_case(node.id)
    desc_first = safe_block_comment_line(node.description, fallback=node.id)
    config = _step_config_literal(node, mcp=_is_mcp_backed(node, cfg))

    doc: list[str] = ["/**", f" * {desc_first}", " *"]
    if node.kind is NodeKind.LLM_JUDGE:
        doc.append(" * LLM judge — typed input/output, bounded decision space. The")
        doc.append(" * non-determinism lives inside this step, not the workflow.")
    elif node.kind is NodeKind.AGENT_LOOP:
        doc.append(" * Agent loop — bounded, tool-restricted, and real: which lane")
        doc.append(" * pays for the inference is resolved at run time by")
        doc.append(" * `signatures/_roteInference`.")
    else:
        doc.append(" * Compiled from MCP tool call → deterministic API call. See")
        doc.append(f" * `extracted/{node.id}` for the implementation.")
    if node.mandatory:
        doc.append(" *")
        doc.append(" * MANDATORY: this node was marked mandatory in the source skill.")
        doc.append(" * The workflow always calls it; do not make it conditional.")
    doc.append(" */")

    if node.kind is NodeKind.LLM_JUDGE:
        call = f"{fn_name}(payload, {judge_env_arg(node)})"
    else:
        call = f"{fn_name}(payload)"
    # A step that calls an impl takes the impl's own input type, so an impl
    # written against a closed interface (what the implement skill asks
    # for) compiles. A judge, a loop or an MCP call keeps the open record.
    calls_impl = node.kind in CONSTANT_ARGUMENT_KINDS and not _is_mcp_backed(node, cfg)
    payload_type = f"ImplInput<typeof {fn_name}>" if calls_impl else "Record<string, unknown>"

    lines = doc
    retry_comment = _retry_on_comment(node)
    if retry_comment:
        lines.extend(retry_comment.rstrip("\n").splitlines())
    lines.extend(
        [
            f"export const {fn_name}Step = DBOS.registerStep(",
            f"    async (payload: {payload_type}) => {call},",
            f"    {config},",
            ");",
        ]
    )
    return "\n".join(lines)


def _emit_hitl_wait(node: Node, pipeline: Pipeline) -> str:
    # A thrown workflow function fails the run on DBOS; nothing retries it.
    return conditional_gate_ts(node, _hitl_wait_block(node, pipeline), "Error", " " * 8)


def _hitl_wait_block(node: Node, pipeline: Pipeline) -> str:
    assert node.signal is not None
    timeout_str = node.timeout or pipeline.config.hitl.default_timeout
    timeout_seconds = _seconds_literal(_duration_to_seconds(timeout_str))
    quoted_signal = json.dumps(node.signal)
    return (
        f"        // ─── HITL gate: {node.id} ───\n"
        f"        // Durable receive: the workflow parks in the system database until\n"
        f"        // DBOS.send(workflowID, payload, {quoted_signal})\n"
        f"        // delivers the resume message. Survives process restarts. The\n"
        f"        // timeout is explicit — DBOS.recv defaults to 60s when omitted.\n"
        f"        // First it says which gate the run waits at, and the gate's\n"
        f"        // message, in the workflow event `rote run` watches (portable, so\n"
        f"        // the Python DBOSClient can read it). Display only: nothing is\n"
        f"        // sent to a person or a channel.\n"
        f"        roteGates.push({gate_report_ts(node)});\n"
        f"        await DBOS.setEvent(\n"
        f"            {json.dumps(GATE_STATUS_EVENT)},\n"
        f"            {{ reached: [...roteGates] }},\n"
        f'            {{ serializationType: "portable" }},\n'
        f"        );\n"
        f"        const {node.id}_result = await DBOS.recv<Record<string, unknown>>(\n"
        f"            {quoted_signal},\n"
        f"            {timeout_seconds}, // {timeout_str}\n"
        f"        );\n"
        f"        if ({node.id}_result === null) {{\n"
        f"            throw new Error(\n"
        f"                \"HITL gate '{node.id}' timed out after {timeout_str} waiting \" +\n"
        f"                    \"for signal '{node.signal}'\",\n"
        f"            );\n"
        f"        }}\n"
    )


def _emit_fan_out(node: Node, pipeline: Pipeline, cfg: DbosTsAdapterConfig) -> list[str]:
    """Emit a ``fan_out`` node as one durable step per element.

    Unlike Cloudflare and Inngest, DBOS identifies a step by its
    execution order within the workflow rather than by a caller-supplied
    name, so calling the same registered step function once per element
    needs no index-suffixed id — the elements simply become consecutive
    durable steps.

    ``Promise.allSettled`` for the same reason the parallel-wave branch
    uses it: a bare ``Promise.all`` can crash the Node process on
    unhandled rejections. ``allSettled`` and ``map`` both preserve
    order, so ``<id>_result[i]`` is element ``i``.
    """
    fn_name = _to_camel_case(node.id)
    payload, list_expr = fan_out_ts_binding(
        node, pipeline, indent=" " * 12, with_constants=not _is_mcp_backed(node, cfg)
    )
    call = f"{fn_name}Step({payload})"
    if _is_mcp_backed(node, cfg):
        assert node.mcp is not None
        # Each element parks independently; one release signal wakes the
        # workflow and runWithAuthPark retries the element that parked.
        call = (
            f"runWithAuthPark(() => {call}, {json.dumps(node.mcp.server)}, {json.dumps(node.id)})"
        )
    return [
        f"        // fan_out: {node.id} runs once per element of the bound list,",
        "        // each as its own durable step.",
        f"        const {node.id}_settled = await Promise.allSettled(",
        f"            {list_expr}.map((_item) => {call}),",
        "        );",
        f"        const {node.id}_result = {node.id}_settled.map(unwrap);",
    ]


def _emit_workflow_body(pipeline: Pipeline, cfg: DbosTsAdapterConfig) -> tuple[str, bool]:
    """Render the workflow function body; returns (body, uses_unwrap)."""
    waves = emission_waves(pipeline)
    lines: list[str] = []
    uses_unwrap = False
    if pipeline.nodes_by_kind(NodeKind.HITL_GATE):
        lines.append("        // Every gate this run has reached, for the rote_gate_status event.")
        lines.append("        const roteGates: Record<string, unknown>[] = [];")

    for wave_idx, wave in enumerate(waves, start=1):
        non_hitl = [n for n in wave if n.kind is not NodeKind.HITL_GATE]
        hitl = [n for n in wave if n.kind is NodeKind.HITL_GATE]

        lines.append("")
        lines.append(f"        // ─── Wave {wave_idx} ───")
        block_start = len(lines)

        # fan_out nodes dispatch once per element of their bound list —
        # they never share the single/parallel payload shapes below.
        fanned, non_hitl = fan_out_nodes(non_hitl)
        if fanned:
            uses_unwrap = True

        if len(non_hitl) == 1:
            node = non_hitl[0]
            fn_name = _to_camel_case(node.id)
            if _is_mcp_backed(node, cfg):
                # MCP-backed: run through the auth-park wrapper so a dead
                # credential suspends the workflow instead of failing it.
                assert node.mcp is not None
                payload = payload_ts_literal(node, indent=" " * 12, with_constants=False)
                lines.append(f"        const {node.id}_result = await runWithAuthPark(")
                if payload == "{}":
                    lines.append(f"            () => {fn_name}Step({{}}),")
                else:
                    lines.append(f"            () => {fn_name}Step({payload}),")
                lines.append(f"            {json.dumps(node.mcp.server)},")
                lines.append(f"            {json.dumps(node.id)},")
                lines.append("        );")
            else:
                payload = payload_ts_literal(node, indent=" " * 8, with_constants=True)
                if payload == "{}":
                    lines.append(f"        const {node.id}_result = await {fn_name}Step({{}});")
                else:
                    lines.append(f"        const {node.id}_result = await {fn_name}Step(")
                    nested = payload_ts_literal(node, indent=" " * 12, with_constants=True)
                    lines.append(f"            {nested},")
                    lines.append("        );")
        elif len(non_hitl) > 1:
            uses_unwrap = True
            lines.append("        // Parallel fan-out: run every step in the wave concurrently")
            lines.append("        // and settle them all — Promise.allSettled per the DBOS docs")
            lines.append("        // (a bare Promise.all can crash the Node process on unhandled")
            lines.append("        // rejections).")
            for node in non_hitl:
                if _is_mcp_backed(node, cfg):
                    # Bind the payload so the auth-park re-run below can
                    # repeat the same call after the release signal.
                    payload = payload_ts_literal(node, indent=" " * 8, with_constants=False)
                    lines.append(f"        const {node.id}_payload = {payload};")
            settled_names = ", ".join(f"{n.id}_settled" for n in non_hitl)
            lines.append(f"        const [{settled_names}] = await Promise.allSettled([")
            for node in non_hitl:
                fn_name = _to_camel_case(node.id)
                if _is_mcp_backed(node, cfg):
                    lines.append(f"            {fn_name}Step({node.id}_payload),")
                    continue
                payload = payload_ts_literal(node, indent=" " * 12, with_constants=True)
                if payload == "{}":
                    lines.append(f"            {fn_name}Step({{}}),")
                else:
                    lines.append(f"            {fn_name}Step({payload}),")
            lines.append("        ]);")
            for node in non_hitl:
                if _is_mcp_backed(node, cfg):
                    # A sibling park may already have consumed the release
                    # signal by the time this settled rejection surfaces —
                    # runWithAuthPark retries once (fresh credentials)
                    # before parking again.
                    assert node.mcp is not None
                    fn_name = _to_camel_case(node.id)
                    lines.append(f"        let {node.id}_result: Record<string, unknown>;")
                    lines.append("        try {")
                    lines.append(f"            {node.id}_result = unwrap({node.id}_settled);")
                    lines.append("        } catch (err) {")
                    lines.append("            if (!isRoteMcpAuthNeeded(err)) throw err;")
                    lines.append(f"            {node.id}_result = await runWithAuthPark(")
                    lines.append(f"                () => {fn_name}Step({node.id}_payload),")
                    lines.append(f"                {json.dumps(node.mcp.server)},")
                    lines.append(f"                {json.dumps(node.id)},")
                    lines.append("            );")
                    lines.append("        }")
                else:
                    lines.append(f"        const {node.id}_result = unwrap({node.id}_settled);")

        for node in fanned:
            lines.extend(_emit_fan_out(node, pipeline, cfg))

        if is_conditional_step(wave):
            block = "\n".join(lines[block_start:]) + "\n"
            lines[block_start:] = [
                conditional_step_ts(wave[0], block, "Error", " " * 8).rstrip("\n")
            ]

        for gate in hitl:
            lines.append(_emit_hitl_wait(gate, pipeline).rstrip("\n"))

    lines.append("")
    lines.extend(exit_return_ts_lines(pipeline))
    return "\n".join(lines), uses_unwrap


_UNWRAP_HELPER = """\
function unwrap<T>(settled: PromiseSettledResult<T>): T {
    if (settled.status === "rejected") {
        // Rethrow the step's original error — DBOS already logged which
        // step failed, and downstream debugging wants the real cause.
        throw settled.reason;
    }
    return settled.value;
}
"""

_AUTH_PARK_HELPER = """\
// ───────── MCP auth parking ─────────
//
// MCP-backed steps can fail because a credential is missing or dead.
// That is not transient — no retry produces a credential — so the
// workflow parks durably instead of failing: it advertises what it is
// waiting for via a workflow event (written PORTABLY so the rote CLI's
// Python DBOSClient can read it — the TS-native superjson format is
// unreadable from Python), then blocks on a DBOS message that
// `rote mcp login <server>` sends after a successful (re)authentication.
// The `rote:auth:` topic prefix cannot collide with IR HITL signals
// (their charset excludes ':').

const AUTH_PARK_TIMEOUT_SECONDS = 30 * 24 * 3600; // 30 days

// Parks so far per workflow, so each park advertises a distinct number.
// A release can be followed by a re-park faster than an observer polls;
// without the number the second park looks like the first one, which
// the observer already released.
const parkCounts = new Map<string, number>();

/** Auth failures skip the retry budget and park instead. A server asking
 * for input mid-call, and a missing endpoint (configuration), fail at
 * once: no retry answers or fixes them. */
function mcpShouldRetry(error: unknown): boolean {
    return (
        !isRoteMcpAuthNeeded(error) &&
        !isRoteMcpInputRequired(error) &&
        !isRoteMcpConfigError(error)
    );
}

/** Suspend the workflow until `rote mcp login <server>` succeeds.
 * The event names the node too, so `rote run` and `rote mcp parked`
 * can say which step is waiting, and numbers the park. */
async function parkForAuth(server: string, node: string): Promise<void> {
    const workflowId = DBOS.workflowID ?? "";
    const park = (parkCounts.get(workflowId) ?? 0) + 1;
    parkCounts.set(workflowId, park);
    await DBOS.setEvent(
        "rote_auth_status",
        { awaiting: server, node, park },
        { serializationType: "portable" },
    );
    const released = await DBOS.recv<Record<string, unknown>>(
        `rote:auth:${server}`,
        AUTH_PARK_TIMEOUT_SECONDS,
    );
    await DBOS.setEvent("rote_auth_status", null, { serializationType: "portable" });
    if (released === null) {
        throw new Error(
            `workflow parked ${AUTH_PARK_TIMEOUT_SECONDS / 86400} days waiting for ` +
                `\\`rote mcp login ${server}\\` and no authentication arrived`,
        );
    }
}

/**
 * Run an MCP-backed step, parking durably on auth failures.
 *
 * On RoteMcpAuthNeeded the step is retried once immediately (the token
 * store may have been fixed since the failing attempt — e.g. a login
 * that released an earlier park in this same run); if the fresh attempt
 * still needs auth, the workflow parks until the release signal, then
 * tries again.
 */
async function runWithAuthPark(
    stepCall: () => Promise<Record<string, unknown>>,
    server: string,
    node: string,
): Promise<Record<string, unknown>> {
    let attemptsSincePark = 0;
    for (;;) {
        try {
            return await stepCall();
        } catch (err) {
            if (!isRoteMcpAuthNeeded(err)) throw err;
            attemptsSincePark += 1;
            if (attemptsSincePark >= 2) {
                await parkForAuth(server, node);
                attemptsSincePark = 0;
            }
        }
    }
}
"""


def emit_main(pipeline: Pipeline, cfg: DbosTsAdapterConfig | None = None) -> str:
    """Render the src/main.ts source for a pipeline."""
    cfg = cfg or DbosTsAdapterConfig()

    pascal = _to_pascal_case(pipeline.name)
    pipeline_h = _pipeline_hash(pipeline)
    workflow_name = f"{pascal}_{pipeline_h}"
    desc_first = safe_block_comment_line(pipeline.description, fallback=pipeline.name)
    mcp_backed = any(_is_mcp_backed(n, cfg) for n in pipeline.nodes)

    if mcp_backed:
        arch_note = (
            " * Architecture note: deterministic steps wrap functions from\n"
            " * `extracted/`; typed LLM judges live in `signatures/`; and\n"
            " * MCP-backed steps call the tool the source skill used, over\n"
            " * Streamable HTTP, as checkpointed durable steps. When an MCP\n"
            " * credential is missing or dead the workflow parks durably and\n"
            " * `rote mcp login <server>` releases it (see parkForAuth)."
        )
    else:
        arch_note = (
            " * Architecture note: every step in this file wraps a deterministic\n"
            " * function from `extracted/` or a typed LLM signature from\n"
            " * `signatures/`. None of them call MCP tools at runtime — the MCP\n"
            " * tool calls from the source skill were compiled into direct API\n"
            " * calls during the rote emission step."
        )
    # The header f-string below is dedent()ed AFTER interpolation; a
    # column-0 multi-line value would make dedent a no-op. Match the
    # template's 8-space indentation.
    arch_note = textwrap.indent(arch_note, " " * 8)

    header = textwrap.dedent(
        f"""\
        /**
         * Auto-generated by rote.adapters.dbos_ts.
         *
         * Pipeline: {pipeline.name} v{pipeline.version}
         * Source skill: {pipeline.source_skill or "unknown"}
         * Pipeline hash: {pipeline_h}
         *
         * DO NOT EDIT BY HAND. Re-run `rote emit --runtime dbos-ts` to regenerate.
         *
         * Workflow versioning: the registered workflow name includes a hash of
         * the pipeline so regenerated pipelines become a new workflow type.
         * In-flight workflows recover onto the code they started with; new
         * starts use the new code.
         *
{arch_note}
         */

        import {{ DBOS }} from "@dbos-inc/dbos-sdk";

        """
    )

    imports = module_imports(pipeline)
    # An agent loop's tools are MCP tools, so it can hit a missing endpoint too.
    reaches_mcp = mcp_backed or any(n.tools for n in pipeline.nodes_by_kind(NodeKind.AGENT_LOOP))
    if mcp_backed:
        imports += (
            "\nimport { isRoteMcpAuthNeeded, isRoteMcpConfigError, isRoteMcpInputRequired }"
            ' from "./extracted/_roteMcp";'
        )
    elif reaches_mcp:
        imports += '\nimport { isRoteMcpConfigError } from "./extracted/_roteMcp";'

    helper_blocks: list[str] = []
    if pipeline.nodes_by_kind(NodeKind.LLM_JUDGE):
        helper_blocks.append(REQUIRE_ENV_HELPER.rstrip("\n"))
    if mcp_backed:
        helper_blocks.append(_AUTH_PARK_HELPER.rstrip("\n"))

    steps_header = (
        "// ───────── Steps ─────────\n"
        "//\n"
        "// One durable step per node (loop-body sub-nodes included, so they\n"
        "// stay testable in isolation). DBOS checkpoints every step result to\n"
        "// the system database; a crashed process resumes after the last\n"
        "// completed step."
    )
    step_blocks = [
        _emit_step_registration(node, cfg)
        for node in pipeline.nodes
        if node.kind is not NodeKind.HITL_GATE
    ]

    body, uses_unwrap = _emit_workflow_body(pipeline, cfg)
    unwrap_block = f"\n{_UNWRAP_HELPER.rstrip(chr(10))}\n" if uses_unwrap else ""
    if any(n.fan_out for n in pipeline.nodes):
        unwrap_block += f"\n{FAN_OUT_LIST_HELPER_TS.rstrip(chr(10))}\n"
    if pipeline.needs_input_check:
        unwrap_block += f"\n{MISSING_INPUTS_HELPER_TS.rstrip(chr(10))}\n"
    if gate_helper := gate_message_helper_ts(pipeline):
        unwrap_block += f"\n{gate_helper.rstrip(chr(10))}\n"
    if condition_helper := condition_helper_ts(pipeline):
        unwrap_block += f"\n{condition_helper.rstrip(chr(10))}\n"
    impl_input = impl_input_type_block("\n".join([*step_blocks, body]))
    if impl_input:
        unwrap_block += f"\n{impl_input.rstrip(chr(10))}\n"
    guard = "".join(
        "\n" + line for line in required_inputs_ts_guard(pipeline, "Error", indent=" " * 8)
    )

    workflow_block = (
        "// ───────── Workflow ─────────\n"
        f"{unwrap_block}"
        "\n"
        "/**\n"
        f" * {desc_first}\n"
        " */\n"
        "export const runPipeline = DBOS.registerWorkflow(\n"
        "    async (pipelineInput: Record<string, unknown>): "
        "Promise<Record<string, unknown>> => {"
        f"{guard}"
        f"{body}\n"
        "    },\n"
        f"    {{ name: {json.dumps(workflow_name)} }},\n"
        ");"
    )

    main_block = textwrap.dedent(
        f"""\
        // ───────── Entrypoint ─────────

        export async function main(): Promise<void> {{
            DBOS.setConfig({{
                name: {json.dumps(pipeline.name)},
                // undefined → the SDK default
                // (postgresql://postgres:dbos@localhost:5432/<name>_dbos_sys),
                // which matches `npx dbos postgres start`. The TS SDK is
                // Postgres-only — unlike DBOS Python there is no SQLite mode.
                systemDatabaseUrl: process.env.DBOS_SYSTEM_DATABASE_URL,
            }});
            // launch() inside the try: a launch that fails part way (a
            // Postgres still restarting after its init phase) leaves pools
            // and timers alive, so without the shutdown below the process
            // never exits and the error is never seen.
            try {{
                await DBOS.launch();
                const pipelineInput = JSON.parse(
                    process.argv[2] ?? "{{}}",
                ) as Record<string, unknown>;
                const handle = await DBOS.startWorkflow(runPipeline)(pipelineInput);
                console.error(`workflow started: ${{handle.workflowID}}`);
                console.log(JSON.stringify(await handle.getResult(), null, 2));
            }} finally {{
                await DBOS.shutdown();
            }}
        }}

        if (require.main === module) {{
            main().catch((err) => {{
        __CONFIG_ERROR__
                console.error(err);
                process.exitCode = 1;
            }});
        }}
        """
    )
    # A missing MCP endpoint is the user's to fix and its message says how,
    # so it prints like a bad input: one `error:` line and exit status 2,
    # which `rote run` relays as the whole failure. Every other error keeps
    # its stack.
    config_error = (
        "        if (isRoteMcpConfigError(err)) {\n"
        "            console.error(`error: ${err instanceof Error ? err.message : String(err)}`);\n"
        "            process.exitCode = 2;\n"
        "            return;\n"
        "        }\n"
        if reaches_mcp
        else ""
    )
    main_block = main_block.replace("__CONFIG_ERROR__\n", config_error)

    sections = [header + imports]
    sections.extend(helper_blocks)
    sections.append(steps_header)
    sections.extend(step_blocks)
    sections.append(workflow_block)
    sections.append(main_block.rstrip("\n") + "\n")
    return "\n\n".join(sections)


# ───────── package / tsconfig / dbos-config / README emission ─────────


def emit_package_json(
    pipeline: Pipeline, *, with_mcp: bool = False, with_agent_loops: bool = False
) -> str:
    """Emit package.json with the current SDK majors (verified on npm).

    CommonJS (no ``"type": "module"``): the DBOS SDK ships CJS and the
    docs' templates compile to it; ``require.main === module`` in the
    emitted entrypoint depends on it too.
    """
    dependencies = {
        "@dbos-inc/dbos-sdk": "^5.3.0",
        "zod": "^4.4.3",
    }
    clients = llm_clients(pipeline)
    # An agent loop runs on the Anthropic SDK's own tool runner whether or
    # not the pipeline has an anthropic judge.
    if "anthropic" in clients or with_agent_loops:
        dependencies["@anthropic-ai/sdk"] = ANTHROPIC_SDK_NPM_VERSION
    if "openai" in clients:
        dependencies["openai"] = "^6.45.0"
    if with_mcp:
        dependencies[MCP_CLIENT_NPM_PACKAGE] = MCP_CLIENT_NPM_VERSION
    obj = {
        "name": pipeline.name,
        "version": pipeline.version,
        "private": True,
        "scripts": {
            "build": "tsc",
            "start": "node dist/main.js",
            "typecheck": "tsc --noEmit",
        },
        "dependencies": dict(sorted(dependencies.items())),
        "devDependencies": {
            "@types/node": "^26.1.0",
            "typescript": "^6.0.3",
        },
    }
    return json.dumps(obj, indent=2) + "\n"


def emit_dbos_config(pipeline: Pipeline) -> str:
    """Emit dbos-config.yaml so ``npx dbos start`` (and DBOS Cloud) work.

    Runtime configuration is programmatic (``DBOS.setConfig`` in
    src/main.ts); this file only feeds the CLI/Cloud tooling.
    """
    return (
        "# Auto-generated by rote.adapters.dbos_ts. Used by the `dbos` CLI and\n"
        "# DBOS Cloud; runtime config lives in src/main.ts's DBOS.setConfig.\n"
        f"name: {pipeline.name}\n"
        "language: node\n"
        "runtimeConfig:\n"
        "  start:\n"
        "    - node dist/main.js\n"
    )


def emit_readme(pipeline: Pipeline, cfg: DbosTsAdapterConfig) -> str:
    gates = [n for n in pipeline.nodes if n.kind is NodeKind.HITL_GATE]
    gate_lines = "\n".join(
        f"| `{g.id}` | `{g.signal}` | {g.timeout or pipeline.config.hitl.default_timeout} |"
        for g in gates
    )
    first_signal = gates[0].signal if gates and gates[0].signal else "example_signal"

    mcp_servers = sorted(
        {
            n.mcp.server
            for n in mcp_backed_nodes(pipeline, "dbos-ts", cfg.external_backend)
            if n.mcp is not None
        }
    )
    if mcp_servers:
        login_lines = "\n".join(f"rote mcp login {s}" for s in mcp_servers)
        mcp_note = f"""
## MCP-backed steps

Some `external_call` steps call MCP tools over Streamable HTTP (the
`mcp` backend), authenticated from the rote credential store
(`rote mcp login <server>`), refreshing tokens in place.

### Authentication and parking

If a server's stored credential is missing or dead at run time, the
workflow does **not** fail — it parks durably (a `DBOS.recv` on the
`rote:auth:<server>` topic, with the wait advertised via the
`rote_auth_status` workflow event) and resumes automatically when you
authenticate:

```sh
{login_lines}
```

A successful login discovers parked workflows across your emitted apps
and releases them (`rote mcp release <server>` does the same without a
login, for credentials fixed another way). A workflow parked longer
than 30 days times out and fails the run.

Prefer direct vendor-SDK calls? Re-emit with
`rote emit --runtime dbos-ts --backend api` and fill in the
`src/extracted/` stubs.
"""
    else:
        mcp_note = ""
    judge_note = judge_override_readme(pipeline)

    # Built flush-left (not textwrap.dedent) because interpolated
    # multi-line values — the gate table rows — contain unindented lines
    # that would defeat dedent's common-prefix detection. Same fix the
    # Python DBOS adapter's emit_readme shipped after that exact bug.
    return f"""\
# {pipeline.name} — DBOS (TypeScript) runtime

Auto-generated by `rote emit --runtime dbos-ts`. Do not edit generated
files by hand; re-run the emitter to regenerate.

DBOS is durable execution as a library: there is no orchestrator to
deploy. The compiled `dist/main.js` checkpoints every step to a
Postgres system database and resumes from the last completed step
after a crash.

## Layout

- `src/main.ts` — the `DBOS.registerWorkflow` DAG plus one
  `DBOS.registerStep` per node
- `src/extracted/` — stubs for deterministic nodes; fill these in with
  direct vendor API calls (they throw until you do)
- `src/signatures/` — typed LLM judges generated from the pipeline IR
  (Zod schemas + direct vendor SDK calls)
- `dbos-config.yaml` — CLI/Cloud tooling config for `npx dbos start`

## Run locally

The TypeScript SDK's system database is Postgres (unlike DBOS Python
there is no SQLite mode). `npx dbos postgres start` launches a local
Docker Postgres matching the SDK's default connection URL:

```sh
npm install
npx dbos postgres start
npm run build
node dist/main.js '{{"your": "input"}}'
```

For production, point the app at your own Postgres:

```sh
export DBOS_SYSTEM_DATABASE_URL="postgresql://user:pass@host:5432/db"
node dist/main.js '{{...}}'   # or: npx dbos start
```

{judge_note}{mcp_note}
## HITL gates

The workflow parks durably at each gate until a message arrives on
the gate's topic:

| Gate | Signal (topic) | Timeout |
| --- | --- | --- |
{gate_lines}

Resume a parked workflow from any process that can reach the system
database:

```ts
import {{ DBOSClient }} from "@dbos-inc/dbos-sdk";

const client = await DBOSClient.create({{ systemDatabaseUrl: "..." }});
await client.send(workflowId, {{ approved: true }}, "{first_signal}");
await client.destroy();
```

(In-process, `DBOS.send(workflowId, payload, "{first_signal}")` does
the same.) A gate that times out throws and fails the run — silence
is not approval.
"""


# ───────── Adapter facade ─────────


class DbosTsAdapter:
    """Facade that emits a DBOS TypeScript application from a Pipeline IR.

    Output layout::

        out/
            README.md
            package.json
            tsconfig.json
            dbos-config.yaml
            src/
                main.ts
                signatures/<llm_judge_id>.ts
                extracted/<other_id>.ts

    The directory runs with ``npm install && npm run build && node
    dist/main.js`` once the user fills in the extracted/ stubs (local
    Postgres via ``npx dbos postgres start``; production via
    ``DBOS_SYSTEM_DATABASE_URL``).
    """

    def __init__(self, config: DbosTsAdapterConfig | None = None) -> None:
        self.config = config or DbosTsAdapterConfig()

    def _emit_agent_loop(self, node: Node, pipeline: Pipeline) -> str:
        return emit_node_agent_loop_module(
            node,
            pipeline,
            default_model=self.config.anthropic_default_model,
            generated_by=_GENERATED_BY,
            mcp_backed_ids=frozenset(
                n.id for n in mcp_backed_nodes(pipeline, "dbos-ts", self.config.external_backend)
            ),
        )

    def emit_main(self, pipeline: Pipeline) -> str:
        return emit_main(pipeline, self.config)

    def emit(self, pipeline: Pipeline, output_dir: str | Path) -> dict[str, Path]:
        writer = EmitWriter(output_dir)

        written: dict[str, Path] = {}

        written["main"] = writer.write("src", "main.ts", content=self.emit_main(pipeline))

        mcp_ids = {
            n.id for n in mcp_backed_nodes(pipeline, "dbos-ts", self.config.external_backend)
        }
        agent_loops = pipeline.nodes_by_kind(NodeKind.AGENT_LOOP)
        for node in pipeline.nodes:
            if node.kind is NodeKind.HITL_GATE:
                continue
            if node.kind is NodeKind.AGENT_LOOP:
                written[f"extracted/{node.id}"] = writer.write(
                    "src",
                    "extracted",
                    f"{node.id}.ts",
                    content=self._emit_agent_loop(node, pipeline),
                )
            elif node.kind is NodeKind.LLM_JUDGE:
                written[f"signatures/{node.id}"] = writer.write(
                    "src",
                    "signatures",
                    f"{node.id}.ts",
                    content=emit_signature_module(node, self.config),
                )
            elif node.id in mcp_ids:
                written[f"extracted/{node.id}"] = writer.write(
                    "src",
                    "extracted",
                    f"{node.id}.ts",
                    content=emit_mcp_call_module(node, generated_by=_GENERATED_BY),
                )
            else:
                written[f"extracted/{node.id}"] = writer.write(
                    "src",
                    "extracted",
                    f"{node.id}.ts",
                    content=ts_impl_source(self.config.extracted_source_dir, node)
                    or emit_extracted_module(node),
                )
        # An agent_loop that declares tools needs the MCP helper beside it
        # even when no node carries an `mcp:` binding — Node.tools are MCP
        # tool names, and missing this is a runtime failure inside the
        # agent rather than an emit-time one.
        needs_mcp = bool(mcp_ids) or any(n.tools for n in agent_loops)
        if needs_mcp:
            written["extracted/_roteMcp"] = writer.write(
                "src", "extracted", "_roteMcp.ts", content=ROTE_MCP_HELPER_TS
            )
        if agent_loops:
            written["signatures/_roteInference"] = writer.write(
                "src", "signatures", "_roteInference.ts", content=ROTE_INFERENCE_HELPER_TS
            )
        if needs_schema_helper(pipeline):
            written["signatures/_roteSchema"] = writer.write(
                "src", "signatures", "_roteSchema.ts", content=SCHEMA_ERRORS_TS
            )
        # The IR's undefined named types, as aliases the user narrows once.
        types_module = emit_types_module(pipeline)
        if types_module is not None:
            written["types"] = writer.write("src", "types.ts", content=types_module)

        written["package.json"] = writer.write(
            "package.json",
            content=emit_package_json(
                pipeline, with_mcp=needs_mcp, with_agent_loops=bool(agent_loops)
            ),
        )
        written["tsconfig.json"] = writer.write("tsconfig.json", content=emit_node_tsconfig())
        written["dbos-config"] = writer.write(
            "dbos-config.yaml", content=emit_dbos_config(pipeline)
        )
        written["README"] = writer.write("README.md", content=emit_readme(pipeline, self.config))

        writer.finalize()
        return written
