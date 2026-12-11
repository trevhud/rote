"""Inngest adapter — emits TypeScript Inngest functions from a Pipeline IR.

Layer 3 of rote: takes a validated :class:`rote.ir.Pipeline` and emits a
runnable Inngest app in TypeScript. Inngest is the "lives inside your
existing app" target: the emitted functions mount into any Next.js /
Express / plain-Node service via the SDK's serve adapters, and the
Inngest platform (or the open-source dev server) drives execution,
retries, and event delivery from outside the process.

Output layout::

    out/
        src/inngest/client.ts       # the Inngest client (app id)
        src/inngest/pipeline.ts     # one createFunction running the DAG waves
        src/index.ts                # minimal Node serve entrypoint (inngest/node)
        src/signatures/<judge>.ts   # typed Zod + vendor-SDK signatures
        src/extracted/<node>.ts     # stubs for pure_function / external_call / agent_loop
        package.json                # inngest sdk + zod + vendor SDKs
        tsconfig.json
        README.md                   # run, mount in Next.js, resume HITL gates

Key design choices, verified against ``inngest`` v4.11.0 (the installed
package's ``.d.ts`` plus a live probe app against ``inngest-cli`` v1.34.0
are the source of truth; inngest.com/docs corroborates):

* **v4 single-options ``createFunction``.** The v4 SDK takes
  ``createFunction({ id, retries, triggers: [{ event }] }, handler)`` —
  two arguments. The older three-argument form
  ``createFunction(opts, { event }, handler)`` throws at runtime in
  v4.11.0 ("Triggers belong in the first argument").

* **Retries are function-level only.** ``StepOptions`` is
  ``{ id, name?, parallelMode? }`` — there is no per-step retry or
  timeout configuration anywhere in the v4 SDK. The IR's per-node
  :class:`rote.ir.RetryPolicy` therefore maps to a single function-level
  ``retries`` value (the max across nodes, clamped to Inngest's 0–20
  range, default 3), and every per-node delta is documented as an
  emitted comment on that node's step — same convention as the other
  adapters' ``retry_on`` gaps. Backoff is managed by Inngest
  (exponential + jitter, not configurable), so ``backoff`` also
  surfaces as a comment.

* **Parallel waves via ``Promise.all``.** Inngest's documented
  parallelism pattern is ``Promise.all`` over ``step.run`` tool calls —
  the executor discovers and schedules the steps concurrently
  (verified in the live probe: parallel steps are ``StepScheduled``
  together). ``Promise.allSettled`` is not the documented pattern here,
  unlike DBOS TS.

* **HITL gates via ``step.waitForEvent``.** The IR ``signal`` becomes
  an event name namespaced by the pipeline (``<pipeline>/<signal>``).
  ``waitForEvent`` returns ``null`` on timeout → the emitted code
  throws ``NonRetriableError``: silence is not approval, and retrying
  the function cannot conjure the missing human approval (the timed-out
  wait is memoized). Inngest does not enforce an event-name charset
  (the docs recommend lowercase dot/slash notation); the adapter pins
  emitted names to ``[A-Za-z0-9_.-]`` with a single ``/`` separator so
  they stay safe in URLs, CEL expressions, and shell commands.

* **``inngest/node`` serve entrypoint.** The most framework-neutral
  mount: ``http.createServer(serve({ client, functions }))``. The
  stable export is ``serve`` (an ``http.RequestListener``);
  ``createServer`` from the same module is marked EXPERIMENTAL in
  v4.11.0, so the emitted entrypoint composes ``serve`` with
  ``node:http`` directly. The README documents the Next.js mount
  (``inngest/next``) as the drop-in alternative — that integration is
  this adapter's whole pitch.

* **IR durations pass through.** ``waitForEvent``'s ``timeout`` takes
  ``ms``-compatible strings ("30s", "5m", "7d"), which is exactly the
  IR's duration shorthand — no conversion layer.

* **Data-flow threading matches the other adapters.** The handler
  binds the trigger event's ``data`` as ``pipelineInput``, every node's
  result (including gate resume payloads) as ``<id>_result``, and each
  step's payload comes from the node's ``inputs:`` bindings via the
  shared reference grammar (:func:`rote.ir.parse_input_ref`). Forward
  references never reach the adapter: IR validation rejects them
  (:meth:`rote.ir.Pipeline._validate_input_reachability`).

* **Typed LLM signatures as Zod + vendor SDK modules.** Emitted via
  :mod:`rote.adapters._ts_common` — identical machinery to the
  Cloudflare and DBOS TS adapters, so all TS runtimes share prompt
  semantics. ``signature_spec`` is required; the legacy Python-path
  ``signature`` form cannot be transpiled to TypeScript.

The emitted code never imports MCP runtime — same architectural
invariant as the other adapters, enforced by a comment-and-string
stripping scan in the tests.
"""

from __future__ import annotations

import json
import re
import textwrap
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from rote.adapters._common import (
    DEFAULT_ANTHROPIC_MODEL,
    DEFAULT_OPENAI_MODEL,
    STUB_SENTINEL,
    EmitWriter,
    _pipeline_hash,
    _to_camel_case,
    emission_waves,
    fan_out_nodes,
    is_conditional_step,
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
from rote.ir import Node, NodeKind, Pipeline, parse_input_ref
from rote.mcp.parked import AUTH_PARK_MARKER, GATE_PARK_MARKER

_GENERATED_BY = "rote.adapters.inngest"

# ───────── Adapter configuration ─────────


@dataclass(frozen=True)
class InngestAdapterConfig:
    """Per-emission knobs for the Inngest adapter.

    Defaults work out-of-the-box for the BDR example against the local
    dev server (``npx inngest-cli dev``); production users set the
    event/signing keys via environment variables at deploy time.
    """

    anthropic_default_model: str = DEFAULT_ANTHROPIC_MODEL
    openai_default_model: str = DEFAULT_OPENAI_MODEL
    external_backend: Literal["mcp", "api"] = "mcp"
    extracted_source_dir: Path | None = None
    """Directory of the pipeline.yaml being emitted. A TypeScript
    implementation found there (``extracted/<node id>.ts``, a compile's
    port or a person's own) is emitted in place of the stub."""
    """"mcp" (default): external_call nodes with an ``mcp:`` binding emit a
    working, authenticated MCP call through the emitted ``_roteMcp``
    helper. "api": every external_call emits the direct-vendor-SDK stub."""
    #: Default port for the emitted Node serve entrypoint (overridable
    #: at runtime via the PORT environment variable).
    serve_port: int = 3000


# ───────── Event-name mapping / validation ─────────
#
# Inngest does not enforce an event-name charset (the SDK types accept
# any string; the docs recommend lowercase dot notation with a `prefix/`
# namespace). The adapter still pins emitted names to a conservative
# pattern so they stay safe in URLs (`POST /e/<key>` bodies), CEL `if`
# expressions, and the shell commands printed in the README. Same
# defense-in-depth stance as the Cloudflare adapter's signal validation.

_EVENT_SEGMENT_RE = re.compile(r"^[A-Za-z0-9_.-]+$")
_SIGNAL_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def _validate_signal_name(name: str, node_id: str) -> None:
    """The IR pins ``signal`` to an identifier (a strict subset of this
    pattern), so a validated pipeline never trips this check. Retained
    as defense-in-depth tied to this adapter's event-name contract: if
    the IR constraint were ever loosened, emit still fails loudly here
    instead of producing an event name that breaks the README's curl
    commands or a CEL expression."""
    if not _SIGNAL_NAME_RE.fullmatch(name):
        raise ValueError(
            f"Inngest adapter: hitl_gate {node_id!r} signal {name!r} contains "
            f"invalid characters. Emitted Inngest event names must match "
            f"{_SIGNAL_NAME_RE.pattern!r} (no dots, spaces, slashes, etc.)."
        )


def _event_prefix(pipeline: Pipeline) -> str:
    """The pipeline-name namespace all emitted event names live under.

    The IR pins ``Pipeline.name`` to a strict subset of this pattern, so a
    validated pipeline never trips this check. Retained as defense-in-depth
    tied to this adapter's event-name contract, exactly like
    ``_validate_signal_name`` above.
    """
    if not _EVENT_SEGMENT_RE.fullmatch(pipeline.name):
        raise ValueError(
            f"Inngest adapter: pipeline name {pipeline.name!r} contains "
            f"characters unsafe for an Inngest event-name prefix; must match "
            f"{_EVENT_SEGMENT_RE.pattern!r}."
        )
    return pipeline.name


def trigger_event_name(pipeline: Pipeline) -> str:
    """The event that starts a pipeline run.

    Deliberately *not* versioned with the pipeline hash: a regenerated
    pipeline keeps responding to the same trigger event, so senders
    never need updating. (The function id carries the hash instead.)
    """
    return f"{_event_prefix(pipeline)}/run.requested"


def gate_event_name(pipeline: Pipeline, node: Node) -> str:
    """The event a HITL gate waits for: ``<pipeline>/<signal>``."""
    assert node.signal is not None
    _validate_signal_name(node.signal, node.id)
    return f"{_event_prefix(pipeline)}/{node.signal}"


def auth_event_name(pipeline: Pipeline, server: str) -> str:
    """The event that releases workflows parked on ``server``'s auth.

    ``<pipeline>/rote.auth.<server>`` — dots and slashes are Inngest's
    first-class separators; the DBOS runtimes' ``rote:auth:`` prefix is
    unusable here (``:`` has no documented status in event names). The
    ``rote.auth.`` segment cannot collide with HITL gate events: gate
    signals are IR-validated to ``[A-Za-z0-9_-]+``, so a signal can
    never contain a dot. One send of this event wakes EVERY run parked
    on it — Inngest events fan out to all matching waiters.
    """
    return f"{_event_prefix(pipeline)}/rote.auth.{server}"


# ───────── Retry mapping ─────────
#
# | IR field       | Inngest mapping                                       |
# |----------------|-------------------------------------------------------|
# | ``max``        | function-level ``retries`` = max across nodes,        |
# |                | clamped to 0–20 (per-step budgets don't exist in v4)  |
# | ``backoff``    | not mapped (Inngest backoff is managed: exponential   |
# |                | + jitter, not configurable) — surfaced as a comment   |
# | ``retry_on``   | not mapped (narrow by throwing NonRetriableError      |
# |                | inside the step) — surfaced as a comment              |
# | ``timeout``    | not mapped (no per-step timeout in v4; the function-  |
# |                | level ``timeouts.finish`` bounds the whole run) —     |
# |                | surfaced as a comment                                 |

_INNGEST_MAX_RETRIES = 20


def _function_retries(pipeline: Pipeline) -> int:
    """Function-level ``retries`` for the emitted createFunction.

    Inngest v4 has no per-step retry configuration (``StepOptions`` is
    ``{ id, name?, parallelMode? }``), so the single function-level
    budget must cover the most retry-hungry node. Nodes that declared a
    smaller budget get the surplus documented as a comment. When no node
    declares a retry policy the budget is 0: a node with no ``retry:`` is
    attempted once on every runtime, and the SDK's default of 3 would run
    a paid judge or a non-idempotent call four times.
    """
    declared = [n.retry.max for n in pipeline.nodes if n.retry is not None]
    if not declared:
        return 0
    return min(max(declared), _INNGEST_MAX_RETRIES)


def _node_policy_comment(node: Node, fn_retries: int, indent: str) -> str:
    """Comment block documenting IR policy this runtime can't express per-step."""
    lines: list[str] = []
    if node.retry is not None and node.retry.max != fn_retries:
        lines.append(f"// IR retry policy: max {node.retry.max} ({node.retry.backoff}). Inngest v4")
        lines.append("// retries are function-level only — this step gets the function's")
        lines.append(f"// budget of {fn_retries} with managed exponential backoff + jitter.")
        lines.append("// Throw NonRetriableError inside the step to stop retries early.")
    elif node.retry is not None and node.retry.backoff != "exponential":
        lines.append(f"// IR backoff {node.retry.backoff!r} is not configurable on Inngest —")
        lines.append("// the platform applies managed exponential backoff + jitter.")
    if node.retry is not None and node.retry.retry_on:
        cats = ", ".join(node.retry.retry_on)
        lines.append(f"// retry_on categories from the IR: {cats}. Inngest retries any")
        lines.append("// thrown error; narrow by throwing NonRetriableError for the rest.")
    if node.timeout:
        lines.append(f"// IR timeout {node.timeout}: Inngest v4 has no per-step timeout —")
        lines.append("// enforce inside the implementation (AbortSignal.timeout) if needed.")
    if not lines:
        return ""
    return "\n".join(indent + line for line in lines) + "\n"


# ───────── signatures/<id>.ts emission ─────────


def emit_signature_module(node: Node, cfg: InngestAdapterConfig) -> str:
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

    Same scaffolding convention as the other TS adapters: one module per
    node, throwing until the user fills it in with direct vendor API
    calls. The compilation history (MCP origin) is documented in JSDoc
    only — never in executable code.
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


# ───────── src/inngest/client.ts emission ─────────


def emit_client(pipeline: Pipeline) -> str:
    return textwrap.dedent(
        f"""\
        /**
         * Auto-generated by rote.adapters.inngest.
         *
         * The Inngest client for the {pipeline.name} pipeline. In dev the SDK
         * auto-detects the local dev server via INNGEST_DEV=1; in production
         * set INNGEST_EVENT_KEY (for sends) and INNGEST_SIGNING_KEY (for the
         * serve handler) in the environment.
         */

        import {{ Inngest }} from "inngest";

        export const inngest = new Inngest({{ id: {json.dumps(pipeline.name)} }});
        """
    )


# ───────── src/inngest/pipeline.ts emission ─────────


def _is_mcp_backed(node: Node, cfg: InngestAdapterConfig) -> bool:
    """True when this node's step calls an MCP tool at run time."""
    return (
        node.kind is NodeKind.EXTERNAL_CALL
        and node.mcp is not None
        and cfg.external_backend == "mcp"
    )


def _step_call_expr(
    node: Node,
    payload_indent: str,
    *,
    payload: str | None = None,
    step_id_expr: str | None = None,
) -> str:
    """The ``step.run("<id>", async () => fn(payload))`` expression, unterminated.

    ``payload`` and ``step_id_expr`` are overridden by the fan_out path,
    which binds one element per call and needs a per-element step id.
    """
    fn_name = _to_camel_case(node.id)
    if payload is None:
        payload = payload_ts_literal(node, indent=payload_indent, with_constants=True)
    if node.kind is NodeKind.LLM_JUDGE:
        call = f"{fn_name}({payload}, {judge_env_arg(node)})"
    elif _loop_reaches_mcp(node):
        call = f"failFastOnConfigError(() => {fn_name}({payload}))"
    else:
        call = f"{fn_name}({payload})"
    return f"step.run({step_id_expr or json.dumps(node.id)}, async () => {call})"


def _loop_reaches_mcp(node: Node) -> bool:
    """An agent loop that declares tools reaches MCP servers at run time."""
    return node.kind is NodeKind.AGENT_LOOP and bool(node.tools)


_FAIL_FAST_ON_MCP_CONFIG_HELPER = """\
/** A missing MCP endpoint is configuration, not a transient failure: an
 * agent loop that cannot reach its tool servers fails the run at once
 * instead of spending the function-level retries. Matched by the error's
 * name, the same way every runtime detects the MCP helper's errors. */
async function failFastOnConfigError<T>(fn: () => Promise<T>): Promise<T> {
    try {
        return await fn();
    } catch (err) {
        if ((err as { name?: unknown } | null)?.name === "RoteMcpConfigError") {
            throw new NonRetriableError(err instanceof Error ? err.message : String(err), {
                cause: err instanceof Error ? err : undefined,
            });
        }
        throw err;
    }
}
"""


def _parkable_call_expr(
    node: Node,
    pipeline: Pipeline,
    payload_indent: str,
    *,
    payload: str | None = None,
    step_id_expr: str | None = None,
) -> str:
    """The ``runParkable(step, ...)`` expression for an MCP-backed node.

    Auth failures suspend the run on the pipeline's ``rote.auth.<server>``
    event instead of failing it — see :data:`_RUN_PARKABLE_HELPER`.
    """
    assert node.mcp is not None
    fn_name = _to_camel_case(node.id)
    if payload is None:
        payload = payload_ts_literal(node, indent=payload_indent, with_constants=False)
    release_event = auth_event_name(pipeline, node.mcp.server)
    return (
        f"runParkable(step, {step_id_expr or json.dumps(node.id)}, "
        f"{json.dumps(release_event)}, "
        f"{json.dumps(node.mcp.server)}, async () => {fn_name}({payload}))"
    )


def _fan_out_lines(node: Node, pipeline: Pipeline, cfg: InngestAdapterConfig) -> list[str]:
    """Emit a ``fan_out`` node as one durable step per element.

    Step ids are index-suffixed because Inngest requires them unique
    within a run — reusing one id for every element would collapse the
    whole fan into a single memoized step.

    ``.map`` preserves order, so ``<id>_result[i]`` corresponds to
    element ``i`` of the bound list.
    """
    payload, list_expr = fan_out_ts_binding(
        node, pipeline, indent=" " * 12, with_constants=not _is_mcp_backed(node, cfg)
    )
    step_id_expr = f"`{node.id}[${{_index}}]`"
    if _is_mcp_backed(node, cfg):
        expr = _parkable_call_expr(
            node, pipeline, " " * 16, payload=payload, step_id_expr=step_id_expr
        )
    else:
        expr = _step_call_expr(node, " " * 16, payload=payload, step_id_expr=step_id_expr)
    return [
        f"        // fan_out: {node.id} runs once per element of the bound list,",
        "        // each as its own durable step (ids are index-suffixed to stay",
        "        // unique within the run).",
        f"        const {node.id}_result = await Promise.all(",
        f"            {list_expr}.map((_item, _index) =>",
        f"                {expr},",
        "            ),",
        "        );",
    ]


_RUN_PARKABLE_HELPER = """\
// ───────── MCP auth parking ─────────
//
// MCP-backed steps can fail because a credential is missing or dead.
// That is not transient — no retry produces a credential — so the run
// parks durably on this pipeline's `<pipeline>/rote.auth.<server>`
// event instead of failing. `rote mcp login <server>` (or `rote mcp
// release <server>`) broadcasts that event; one send wakes every run
// parked on it. Inngest does NOT buffer events for waits that haven't
// started yet — the retry-once-before-parking below covers a release
// that fires in that gap (the fresh attempt re-reads the credential
// store, which the login already fixed).

/** The step tools runParkable needs — structural, so the handler's
 * `step` object satisfies it without importing Inngest's own types. */
interface ParkableStep {
    run(id: string, fn: () => Promise<unknown>): Promise<unknown>;
    waitForEvent(id: string, opts: { event: string; timeout: string }): Promise<unknown>;
}

/** A failed step's error tree carries the auth signal. StepError.cause
 * holds the deserialized original error; serialization can prune deep
 * cause chains, so the message text is the fallback signal. */
function stepNeedsAuth(err: unknown): boolean {
    if (isRoteMcpAuthNeeded(err)) return true;
    const msg = err instanceof Error ? err.message : String(err);
    return msg.includes("needs (re)authentication");
}

/**
 * Run an MCP-backed step, parking durably on auth failures.
 *
 * Each attempt uses a fresh step id (`<id>`, `<id>-retry-1`, ...) so the
 * executor memoizes every attempt separately; auth failures are wrapped
 * in NonRetriableError inside the step so they skip the retry budget
 * (retrying cannot conjure a credential — the park can). A missing
 * endpoint is wrapped the same way, but fails the run instead of
 * parking: the fix is a variable and a restart, not a login.
 */
async function runParkable(
    step: ParkableStep,
    stepId: string,
    releaseEvent: string,
    server: string,
    fn: () => Promise<Record<string, unknown>>,
): Promise<Record<string, unknown>> {
    for (let attempt = 0; ; attempt++) {
        try {
            return (await step.run(
                attempt === 0 ? stepId : `${stepId}-retry-${attempt}`,
                async () => {
                    try {
                        return await fn();
                    } catch (err) {
                        // No retry mints a credential, answers an input
                        // request or supplies an endpoint: all skip the budget.
                        if (
                            isRoteMcpAuthNeeded(err) ||
                            isRoteMcpInputRequired(err) ||
                            isRoteMcpConfigError(err)
                        ) {
                            throw new NonRetriableError(
                                err instanceof Error ? err.message : String(err),
                                { cause: err instanceof Error ? err : undefined },
                            );
                        }
                        throw err;
                    }
                },
            )) as Record<string, unknown>;
        } catch (err) {
            if (!stepNeedsAuth(err)) throw err;
            // Retry once immediately; park on the second consecutive
            // failure. (Attempts 0,2,4,... follow a park or start the
            // loop; attempts 1,3,5,... are the immediate retries.)
            if (attempt % 2 === 1) {
                const waitId = `${stepId}-auth-wait-${attempt}`;
                // Tells `rote run` the run is parked and on what. It can
                // print again on replay; the wait id de-duplicates it.
                console.error(
                    "__ROTE_AUTH_PARK_MARKER__ " +
                        JSON.stringify({ server, node: stepId, wait: waitId }),
                );
                const released = await step.waitForEvent(
                    waitId,
                    // 30 days; note the free plan caps pauses at 7 days.
                    { event: releaseEvent, timeout: "30d" },
                );
                if (released === null) {
                    throw new NonRetriableError(
                        `parked 30 days waiting for auth for MCP server '${server}' ` +
                            `(release event '${releaseEvent}') and none arrived`,
                    );
                }
            }
        }
    }
}
""".replace("__ROTE_AUTH_PARK_MARKER__", AUTH_PARK_MARKER)


def _emit_hitl_wait(node: Node, pipeline: Pipeline) -> str:
    # NonRetriableError: Inngest's retries are function-level.
    return conditional_gate_ts(node, _hitl_wait_block(node, pipeline), "NonRetriableError", " " * 8)


def _hitl_wait_block(node: Node, pipeline: Pipeline) -> str:
    assert node.signal is not None
    event_name = gate_event_name(pipeline, node)
    timeout = node.timeout or pipeline.config.hitl.default_timeout
    quoted_event = json.dumps(event_name)
    return (
        f"        // ─── HITL gate: {node.id} ───\n"
        f"        // The run parks durably until an event named {event_name!r}\n"
        f"        // arrives (inngest.send / POST to the event API). waitForEvent\n"
        f"        // returns null on timeout — and a timed-out wait is memoized, so\n"
        f"        // retrying could never conjure the missing approval. Throw\n"
        f"        // NonRetriableError: silence is not approval. First it tells\n"
        f"        // `rote run` which gate it waits at, and the gate's message (it\n"
        f"        // prints again on replay; the wait id de-duplicates it). Display\n"
        f"        // only: nothing is sent anywhere.\n"
        f"        console.error(\n"
        f'            "{GATE_PARK_MARKER} " +\n'
        f"                JSON.stringify({gate_report_ts(node, wait=node.id)}),\n"
        f"        );\n"
        f"        const {node.id}_event = await step.waitForEvent(\n"
        f"            {json.dumps(node.id)},\n"
        f"            {{ event: {quoted_event}, timeout: {json.dumps(timeout)} }},\n"
        f"        );\n"
        f"        if ({node.id}_event === null) {{\n"
        f"            throw new NonRetriableError(\n"
        f"                \"HITL gate '{node.id}' timed out after {timeout} waiting \" +\n"
        f"                    \"for event '{event_name}'\",\n"
        f"            );\n"
        f"        }}\n"
        f"        const {node.id}_result = {node.id}_event.data as Record<string, unknown>;\n"
    )


def _emit_workflow_body(pipeline: Pipeline, fn_retries: int, cfg: InngestAdapterConfig) -> str:
    """Render the createFunction handler body (waves + return)."""
    waves = emission_waves(pipeline)
    lines: list[str] = []

    # Bind the trigger event's data once when any top-level node's
    # inputs reference the pipeline input.
    wave_nodes = [n for wave in waves for n in wave]
    needs_pipeline_input = any(
        parse_input_ref(ref).node_id is None
        for n in wave_nodes
        if n.inputs
        for ref in n.inputs.values()
    )
    if needs_pipeline_input or pipeline.needs_input_check:
        lines.append("        const pipelineInput = event.data as Record<string, unknown>;")
        # NonRetriableError: Inngest retries are function-level, so a plain
        # throw here would re-run the same bad input `retries` times.
        lines.extend(required_inputs_ts_guard(pipeline, "NonRetriableError", indent=" " * 8))

    for wave_idx, wave in enumerate(waves, start=1):
        non_hitl = [n for n in wave if n.kind is not NodeKind.HITL_GATE]
        hitl = [n for n in wave if n.kind is NodeKind.HITL_GATE]

        lines.append("")
        lines.append(f"        // ─── Wave {wave_idx} ───")
        block_start = len(lines)

        # fan_out nodes dispatch once per element of their bound list —
        # they never share the single/parallel payload shapes below.
        fanned, non_hitl = fan_out_nodes(non_hitl)

        if len(non_hitl) == 1:
            node = non_hitl[0]
            comment = _node_policy_comment(node, fn_retries, indent=" " * 8)
            if comment:
                lines.append(comment.rstrip("\n"))
            if _is_mcp_backed(node, cfg):
                # MCP-backed: auth failures park the run on the release
                # event instead of failing it.
                expr = _parkable_call_expr(node, pipeline, payload_indent=" " * 12)
            else:
                expr = _step_call_expr(node, payload_indent=" " * 12)
            lines.append(f"        const {node.id}_result = await {expr};")
        elif len(non_hitl) > 1:
            lines.append("        // Parallel fan-out: Promise.all over step.run calls is")
            lines.append("        // Inngest's documented in-function parallelism pattern —")
            lines.append("        // the executor schedules the steps concurrently.")
            lines.append("        // MCP-backed branches park independently; one broadcast")
            lines.append("        // of the release event wakes all of them.")
            for node in non_hitl:
                comment = _node_policy_comment(node, fn_retries, indent=" " * 8)
                if comment:
                    lines.append(comment.rstrip("\n"))
            result_names = ", ".join(f"{n.id}_result" for n in non_hitl)
            lines.append(f"        const [{result_names}] = await Promise.all([")
            for node in non_hitl:
                if _is_mcp_backed(node, cfg):
                    expr = _parkable_call_expr(node, pipeline, payload_indent=" " * 16)
                else:
                    expr = _step_call_expr(node, payload_indent=" " * 16)
                lines.append(f"            {expr},")
            lines.append("        ]);")

        for node in fanned:
            comment = _node_policy_comment(node, fn_retries, indent=" " * 8)
            if comment:
                lines.append(comment.rstrip("\n"))
            lines.extend(_fan_out_lines(node, pipeline, cfg))

        if is_conditional_step(wave):
            block = "\n".join(lines[block_start:]) + "\n"
            lines[block_start:] = [
                conditional_step_ts(wave[0], block, "NonRetriableError", " " * 8).rstrip("\n")
            ]

        for gate in hitl:
            lines.append(_emit_hitl_wait(gate, pipeline).rstrip("\n"))

    lines.append("")
    lines.extend(exit_return_ts_lines(pipeline))
    return "\n".join(lines)


def emit_pipeline_ts(pipeline: Pipeline, cfg: InngestAdapterConfig | None = None) -> str:
    """Render the src/inngest/pipeline.ts source for a pipeline."""
    cfg = cfg or InngestAdapterConfig()

    pipeline_h = _pipeline_hash(pipeline)
    function_id = f"{pipeline.name}-{pipeline_h}"
    fn_retries = _function_retries(pipeline)
    trigger = trigger_event_name(pipeline)
    desc_first = safe_block_comment_line(pipeline.description, fallback=pipeline.name)
    has_gates = any(n.kind is NodeKind.HITL_GATE for n in pipeline.nodes)
    mcp_backed = any(_is_mcp_backed(n, cfg) for n in pipeline.nodes)

    if mcp_backed:
        arch_note = (
            " * Architecture note: deterministic steps wrap functions from\n"
            " * `extracted/`; typed LLM judges live in `signatures/`; and\n"
            " * MCP-backed steps call the tool the source skill used, over\n"
            " * Streamable HTTP, as memoized durable steps. When an MCP\n"
            " * credential is missing or dead the run parks durably on the\n"
            " * pipeline's `rote.auth.<server>` event — `rote mcp login` (or\n"
            " * `rote mcp release`) broadcasts it (see runParkable)."
        )
    else:
        arch_note = (
            " * Architecture note: every step in this function wraps a deterministic\n"
            " * function from `extracted/` or a typed LLM signature from\n"
            " * `signatures/`. None of them call MCP tools at runtime — the MCP\n"
            " * tool calls from the source skill were compiled into direct API\n"
            " * calls during the rote emission step."
        )
    # The header f-string below is dedent()ed AFTER interpolation; match
    # the template's 8-space indentation or dedent becomes a no-op.
    arch_note = textwrap.indent(arch_note, " " * 8)

    header = textwrap.dedent(
        f"""\
        /**
         * Auto-generated by rote.adapters.inngest.
         *
         * Pipeline: {pipeline.name} v{pipeline.version}
         * Source skill: {pipeline.source_skill or "unknown"}
         * Pipeline hash: {pipeline_h}
         *
         * DO NOT EDIT BY HAND. Re-run `rote emit --runtime inngest` to regenerate.
         *
         * Function versioning: the function id includes a hash of the pipeline
         * so a regenerated pipeline becomes a new Inngest function. The trigger
         * event name stays stable across versions — senders never change.
         *
{arch_note}
         */

        """
    )

    loops_reach_mcp = any(_loop_reaches_mcp(n) for n in pipeline.nodes)
    inngest_imports = (
        'import { NonRetriableError } from "inngest";\n'
        if (has_gates or mcp_backed or loops_reach_mcp or pipeline.needs_input_check)
        else ""
    ) + 'import { inngest } from "./client";\n'
    if mcp_backed:
        inngest_imports += (
            "import { isRoteMcpAuthNeeded, isRoteMcpConfigError, isRoteMcpInputRequired }"
            ' from "../extracted/_roteMcp";\n'
        )

    imports_block = module_imports(pipeline, prefix="../")

    has_judges = bool(pipeline.nodes_by_kind(NodeKind.LLM_JUDGE))
    helper_block = f"\n{REQUIRE_ENV_HELPER.rstrip(chr(10))}\n" if has_judges else ""

    body = _emit_workflow_body(pipeline, fn_retries, cfg)

    retries_comment = (
        "        // Inngest v4 retries are function-level: every step gets this\n"
        "        // budget (managed exponential backoff + jitter). Set to the max\n"
        "        // across the IR's per-node retry policies; per-node deltas are\n"
        "        // documented on the affected steps below.\n"
    )

    function_block = (
        "/**\n"
        f" * {desc_first}\n"
        " */\n"
        "export const runPipeline = inngest.createFunction(\n"
        "    {\n"
        f"        id: {json.dumps(function_id)},\n"
        f"{retries_comment}"
        f"        retries: {fn_retries},\n"
        f"        triggers: [{{ event: {json.dumps(trigger)} }}],\n"
        "    },\n"
        "    async ({ event, step }) => {\n"
        f"{body}\n"
        "    },\n"
        ");\n"
    )

    sections = [header + inngest_imports + imports_block]
    if helper_block:
        sections.append(helper_block.strip("\n"))
    if mcp_backed:
        sections.append(_RUN_PARKABLE_HELPER.rstrip("\n"))
    if loops_reach_mcp:
        sections.append(_FAIL_FAST_ON_MCP_CONFIG_HELPER.rstrip("\n"))
    if any(n.fan_out for n in pipeline.nodes):
        sections.append(FAN_OUT_LIST_HELPER_TS.rstrip("\n"))
    if pipeline.needs_input_check:
        sections.append(MISSING_INPUTS_HELPER_TS.rstrip("\n"))
    if gate_helper := gate_message_helper_ts(pipeline):
        sections.append(gate_helper.rstrip("\n"))
    if condition_helper := condition_helper_ts(pipeline):
        sections.append(condition_helper.rstrip("\n"))
    impl_input = impl_input_type_block(function_block)
    if impl_input:
        sections.append(impl_input.rstrip("\n"))
    sections.append(function_block)
    return "\n\n".join(sections)


# ───────── src/index.ts emission ─────────


def emit_index(pipeline: Pipeline, cfg: InngestAdapterConfig) -> str:
    return textwrap.dedent(
        f"""\
        /**
         * Auto-generated by rote.adapters.inngest.
         *
         * Minimal framework-neutral serve entrypoint: a plain Node HTTP server
         * wrapping the Inngest serve handler (which answers on every path).
         * This is what the local dev server
         * (`npx inngest-cli dev -u http://localhost:{cfg.serve_port}`) and
         * Inngest Cloud sync against.
         *
         * Mounting the same functions inside an existing Next.js / Express app
         * instead: see README.md — import {{ runPipeline }} and use the
         * framework's serve adapter (`inngest/next`, `inngest/express`).
         */

        import http from "node:http";
        import {{ serve }} from "inngest/node";
        import {{ inngest }} from "./inngest/client";
        import {{ runPipeline }} from "./inngest/pipeline";

        const handler = serve({{ client: inngest, functions: [runPipeline] }});

        const server = http.createServer(handler);

        const port = Number(process.env.PORT ?? {cfg.serve_port});
        server.listen(port, () => {{
            console.log(`inngest functions served on :${{port}} (app: {pipeline.name})`);
        }});
        """
    )


# ───────── package / tsconfig / README emission ─────────


def emit_package_json(
    pipeline: Pipeline, *, with_mcp: bool = False, with_agent_loops: bool = False
) -> str:
    """Emit package.json with the current SDK majors (verified on npm).

    CommonJS (no ``"type": "module"``): the inngest package ships dual
    CJS/ESM builds, and CJS keeps the emitted output consistent with the
    other TS adapters' output and trivially importable from either
    module system.
    """
    dependencies = {
        "inngest": "^4.11.0",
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
            "start": "node dist/index.js",
            "typecheck": "tsc --noEmit",
        },
        "dependencies": dict(sorted(dependencies.items())),
        "devDependencies": {
            "@types/node": "^26.1.0",
            "typescript": "^6.0.3",
        },
    }
    return json.dumps(obj, indent=2) + "\n"


def emit_readme(pipeline: Pipeline, cfg: InngestAdapterConfig) -> str:
    trigger = trigger_event_name(pipeline)
    gates = [n for n in pipeline.nodes if n.kind is NodeKind.HITL_GATE]
    gate_lines = "\n".join(
        f"| `{g.id}` | `{gate_event_name(pipeline, g)}` "
        f"| {g.timeout or pipeline.config.hitl.default_timeout} |"
        for g in gates
    )
    first_gate_event = gate_event_name(pipeline, gates[0]) if gates else "app/example.approved"

    mcp_servers = sorted(
        {
            n.mcp.server
            for n in mcp_backed_nodes(pipeline, "inngest", cfg.external_backend)
            if n.mcp is not None
        }
    )
    if mcp_servers:
        example_server = mcp_servers[0]
        example_event = auth_event_name(pipeline, example_server)
        login_lines = "\n".join(f"rote mcp login {s}" for s in mcp_servers)
        mcp_note = f"""
## MCP-backed steps

Some `external_call` steps call MCP tools over Streamable HTTP (the
`mcp` backend), authenticated from the rote credential store
(`rote mcp login <server>`), refreshing tokens in place. Note: the
credential store is read by the process *serving this app* — for a
deployed service, log in (or sync the token files) on that host.

### Authentication and parking

If a server's stored credential is missing or dead at run time, the
run does **not** fail — it parks durably on a `step.waitForEvent` for
`{example_event}` and resumes when the credential is fixed:

```sh
{login_lines}
```

A successful login broadcasts the release event through the Inngest
event API (dev server by default; set `INNGEST_EVENT_KEY` — or
`ROTE_INNGEST_EVENT_URL` for a non-default dev server — to reach
Inngest Cloud). One event wakes **every** parked run. `rote mcp
release <server>` sends the same broadcast without a login, or do it
by hand:

```sh
curl -X POST http://localhost:8288/e/dev \\
    -H 'content-type: application/json' \\
    -d '{{"name": "{example_event}", "data": {{"server": "{example_server}"}}}}'
```

A run parked longer than 30 days times out and fails (Inngest's free
plan caps pauses at 7 days). Prefer direct vendor-SDK calls? Re-emit
with `rote emit --runtime inngest --backend api`.
"""
    else:
        mcp_note = ""

    # Built flush-left (not textwrap.dedent) because interpolated
    # multi-line values — the gate table rows — contain unindented lines
    # that would defeat dedent's common-prefix detection. Same fix the
    # DBOS adapters' emit_readme shipped after that exact bug.
    return f"""\
# {pipeline.name} — Inngest runtime

Auto-generated by `rote emit --runtime inngest`. Do not edit generated
files by hand; re-run the emitter to regenerate.

Inngest is the "inside your existing app" target: the pipeline is a
durable Inngest function that mounts into the Node/Next.js/Express
service you already deploy. The Inngest platform (or the open-source
dev server) delivers events, schedules steps, and drives retries from
outside your process — your app only exposes an HTTP handler.

## Layout

- `src/inngest/client.ts` — the Inngest client (app id `{pipeline.name}`)
- `src/inngest/pipeline.ts` — the pipeline as one durable Inngest
  function: `step.run` per node, `step.waitForEvent` per HITL gate
- `src/index.ts` — minimal framework-neutral serve entrypoint
  (`inngest/node` on a plain `node:http` server)
- `src/extracted/` — stubs for deterministic nodes; fill these in with
  direct vendor API calls (they throw until you do)
- `src/signatures/` — typed LLM judges generated from the pipeline IR
  (Zod schemas + direct vendor SDK calls)

## Run locally

Two processes: your app, and the Inngest dev server (single binary, no
account needed).

```sh
npm install
npm run build
INNGEST_DEV=1 node dist/index.js
```

```sh
npx inngest-cli@latest dev -u http://localhost:{cfg.serve_port}
```

(The emitted `src/index.ts` serves the Inngest handler on every path,
so no `/api/inngest` suffix is needed; when you mount inside a
framework instead, point `-u` at the route you mounted.)

The dev UI at http://localhost:8288 shows registered functions, runs,
and step timelines.

LLM judge steps call the vendor SDK directly and read the standard
`ANTHROPIC_API_KEY` / `OPENAI_API_KEY` environment variables.

## Trigger a run

Send the trigger event with the pipeline input as `data` — from code:

```ts
import {{ inngest }} from "./src/inngest/client";

await inngest.send({{ name: "{trigger}", data: {{ your: "input" }} }});
```

or over HTTP against the dev server (any event key works in dev):

```sh
curl -X POST http://localhost:8288/e/dev \\
    -H 'content-type: application/json' \\
    -d '{{"name": "{trigger}", "data": {{"your": "input"}}}}'
```

In production, send to Inngest Cloud (`https://inn.gs/e/<EVENT_KEY>`)
or call `inngest.send()` with `INNGEST_EVENT_KEY` set.
{mcp_note}
## Mount in an existing Next.js app

This is the point of the Inngest target: the same functions live in
the app you already ship. Copy `src/inngest/`, `src/extracted/`, and
`src/signatures/` into your project, then expose the serve handler as
a route — Inngest reaches your functions through it:

```ts
// app/api/inngest/route.ts
import {{ serve }} from "inngest/next";
import {{ inngest }} from "@/inngest/client";
import {{ runPipeline }} from "@/inngest/pipeline";

export const {{ GET, POST, PUT }} = serve({{
    client: inngest,
    functions: [runPipeline],
}});
```

Express works the same via `inngest/express` (mount at `/api/inngest`
with `express.json()`). Set `INNGEST_SIGNING_KEY` (and
`INNGEST_EVENT_KEY` for sends) in the deployed environment, then sync
the app once from the Inngest dashboard.

## HITL gates

The run parks durably at each gate until its event arrives:

| Gate | Event | Timeout |
| --- | --- | --- |
{gate_lines}

Resume a parked run by sending the gate's event — the payload becomes
the gate's result downstream:

```sh
curl -X POST http://localhost:8288/e/dev \\
    -H 'content-type: application/json' \\
    -d '{{"name": "{first_gate_event}", "data": {{"approved": true}}}}'
```

(From code: `inngest.send({{ name: "{first_gate_event}", data: {{...}} }})`.)
A gate that times out throws `NonRetriableError` and fails the run —
silence is not approval.

## Retry semantics (read before tuning)

Inngest v4 retries are **function-level**: every step shares the
`retries` budget configured in `src/inngest/pipeline.ts` (set to the
max across the IR's per-node policies), with managed exponential
backoff + jitter. Per-node deltas from the IR are documented as
comments on the affected steps. Throw `NonRetriableError` inside a
step to stop retrying early.
"""


# ───────── Adapter facade ─────────


class InngestAdapter:
    """Facade that emits an Inngest TypeScript app from a Pipeline IR.

    Output layout::

        out/
            README.md
            package.json
            tsconfig.json
            src/
                index.ts
                inngest/
                    client.ts
                    pipeline.ts
                signatures/<llm_judge_id>.ts
                extracted/<other_id>.ts

    The directory runs with ``npm install && npm run build &&
    INNGEST_DEV=1 node dist/index.js`` next to ``npx inngest-cli dev``
    once the user fills in the extracted/ stubs; in production the same
    functions mount into an existing Next.js/Express/Node app.
    """

    def __init__(self, config: InngestAdapterConfig | None = None) -> None:
        self.config = config or InngestAdapterConfig()

    def _emit_agent_loop(self, node: Node, pipeline: Pipeline) -> str:
        return emit_node_agent_loop_module(
            node,
            pipeline,
            default_model=self.config.anthropic_default_model,
            generated_by=_GENERATED_BY,
            mcp_backed_ids=frozenset(
                n.id for n in mcp_backed_nodes(pipeline, "inngest", self.config.external_backend)
            ),
        )

    def emit_pipeline_ts(self, pipeline: Pipeline) -> str:
        return emit_pipeline_ts(pipeline, self.config)

    def emit(self, pipeline: Pipeline, output_dir: str | Path) -> dict[str, Path]:
        writer = EmitWriter(output_dir)

        written: dict[str, Path] = {}

        written["client"] = writer.write(
            "src", "inngest", "client.ts", content=emit_client(pipeline)
        )
        written["pipeline"] = writer.write(
            "src", "inngest", "pipeline.ts", content=self.emit_pipeline_ts(pipeline)
        )
        written["index"] = writer.write(
            "src", "index.ts", content=emit_index(pipeline, self.config)
        )

        mcp_ids = {
            n.id for n in mcp_backed_nodes(pipeline, "inngest", self.config.external_backend)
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
        # tool names.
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
        written["README"] = writer.write("README.md", content=emit_readme(pipeline, self.config))

        writer.finalize()
        return written
