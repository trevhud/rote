"""Helpers shared by every TypeScript-emitting runtime adapter.

Extracted from ``rote.adapters.cloudflare`` once the DBOS TypeScript
adapter became the second TS consumer — same rule as ``_common``: a
helper moves here only after two adapters prove it's genuinely shared.

What lives here:

* the JSON-Schema-to-Zod converter (``json_schema_to_zod`` and its
  internals ``_resolve_refs`` / ``_convert_zod``),
* the typed LLM signature module emitters (``emit_ts_signature_module``
  dispatching to ``emit_signature_anthropic`` / ``emit_signature_openai``)
  plus the runtime prompt-interpolation helper they embed
  (``_INTERPOLATE_HELPER``),
* data-flow rendering (``ref_to_ts_expr`` / ``payload_ts_literal`` /
  ``exit_return_ts_lines``) and the workflow-file import block
  (``module_imports``),
* the Node-process helpers shared by the non-Workers TS runtimes
  (``judge_env_arg``, ``REQUIRE_ENV_HELPER``, ``emit_node_tsconfig``).

What deliberately does *not* live here: anything encoding a runtime's
execution semantics (Cloudflare ``step.do`` configs, DBOS step retry
options, …) — that stays in the adapter that owns it. Case conversion
(``_to_camel_case`` etc.) already lives in ``rote.adapters._common``
because the Python adapters use it too.

The emitted signature modules are runtime-agnostic TypeScript: they
import only Zod and the vendor SDK, and take API keys via an explicit
``env`` parameter so they work identically inside a Workers isolate
(bindings) and a Node process (``process.env``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

from rote.adapters._common import (
    DEFAULT_AGENT_MAX_ITERATIONS,
    PROMPT_PLACEHOLDER,
    _to_camel_case,
    _to_pascal_case,
    agent_loop_named_types,
    agent_loop_output,
    effort_env_vars,
    gate_message_names,
    mcp_tool_arguments,
    override_env_vars,
    safe_block_comment_line,
    temperature_env_var,
)
from rote.inference import (
    DEFAULT_JUDGE_EFFORT,
    passthrough_answer_schema,
    structured_output_schema,
)
from rote.ir import (
    CONSTANT_ARGUMENT_KINDS,
    GATE_MESSAGE_PLACEHOLDER,
    LLMSignature,
    Node,
    NodeKind,
    Pipeline,
    fan_out_element_param,
    parse_input_ref,
)

# ───────── JSON Schema → Zod ─────────


def _resolve_refs(schema: Any, defs: dict[str, Any]) -> Any:
    """Recursively inline ``$ref`` references using a pre-extracted ``$defs`` map.

    Pydantic emits nested types as ``$ref: "#/$defs/Name"``. Zod schemas
    are constructed inline so we resolve refs eagerly.
    """
    if isinstance(schema, dict):
        if "$ref" in schema:
            ref = schema["$ref"]
            if not ref.startswith("#/$defs/"):
                raise ValueError(f"Unsupported $ref form: {ref!r}")
            name = ref[len("#/$defs/") :]
            if name not in defs:
                raise ValueError(f"Unknown $ref target: {name!r}")
            return _resolve_refs(defs[name], defs)
        return {k: _resolve_refs(v, defs) for k, v in schema.items() if k != "$defs"}
    if isinstance(schema, list):
        return [_resolve_refs(x, defs) for x in schema]
    return schema


def _convert_zod(schema: Any, indent: int = 0) -> str:
    """Convert a (resolved, ref-free) JSON Schema fragment to a Zod expression."""
    if not isinstance(schema, dict):
        raise ValueError(f"Expected schema dict, got {type(schema).__name__}: {schema!r}")

    # Nullable / unions via anyOf or oneOf
    for union_key in ("anyOf", "oneOf"):
        if union_key in schema:
            variants = schema[union_key]
            non_null = [
                v for v in variants if not (isinstance(v, dict) and v.get("type") == "null")
            ]
            has_null = len(non_null) < len(variants)
            if len(non_null) == 1:
                inner = _convert_zod(non_null[0], indent)
                return f"{inner}.nullable()" if has_null else inner
            parts = [_convert_zod(v, indent) for v in non_null]
            union = "z.union([" + ", ".join(parts) + "])"
            return f"{union}.nullable()" if has_null else union

    if "enum" in schema:
        values = schema["enum"]
        if all(isinstance(v, str) for v in values):
            return "z.enum([" + ", ".join(json.dumps(v) for v in values) + "])"
        # Mixed-type enum
        literals = [f"z.literal({json.dumps(v)})" for v in values]
        return "z.union([" + ", ".join(literals) + "])"

    schema_type = schema.get("type")

    if schema_type == "object":
        # Unknown-key handling mirrors the Pydantic emitter exactly, so one
        # payload validates the same way on every runtime: an object with no
        # declared properties is a free-form dict (``dict[str, Any]``), one
        # with properties rejects extra keys only under
        # ``additionalProperties: false`` (``extra="forbid"``) and otherwise
        # drops them (Pydantic's default ``extra="ignore"`` is Zod's default
        # strip). Unconditional ``.strict()`` made an upstream object with one
        # undeclared field fail only on the TypeScript runtimes.
        props = schema.get("properties", {})
        required = set(schema.get("required", []))
        if not props:
            # A free-form object holds JSON values, not `unknown`: Cloudflare's
            # step.do requires its result to be Rpc.Serializable, which
            # `Record<string, unknown>` is not (TS2769).
            return "z.record(z.string(), JSON_VALUE)"
        closing = ").strict()" if schema.get("additionalProperties") is False else ")"
        pad = "  " * (indent + 1)
        outer = "  " * indent
        lines = []
        for name, prop_schema in props.items():
            inner = _convert_zod(prop_schema, indent + 1)
            if name not in required:
                inner = f"{inner}.optional()"
            lines.append(f"{pad}{json.dumps(name)}: {inner},")
        body = "\n".join(lines)
        return f"z.object({{\n{body}\n{outer}}}{closing}"

    if schema_type == "array":
        items = schema.get("items", {})
        return f"z.array({_convert_zod(items, indent)})"

    if schema_type == "string":
        return "z.string()"
    if schema_type == "integer":
        return "z.number().int()"
    if schema_type == "number":
        return "z.number()"
    if schema_type == "boolean":
        return "z.boolean()"
    if schema_type == "null":
        return "z.null()"

    # Permissive fallback for under-specified schemas: any JSON value, typed
    # so a step can carry it (see JSON_VALUE_ZOD_TS).
    return "JSON_VALUE"


#: The Zod schema and type for "any JSON value", declared in a signature
#: module that uses one (a free-form object, or an untyped schema).
#: Spelled out five levels deep, not recursively: Cloudflare's step.do
#: checks results against Rpc.Serializable, which rejects `unknown` and
#: cannot instantiate a recursive type (TS2589). The check accepts any
#: value, since the model's output was already decoded from JSON.
JSON_VALUE_ZOD_TS = """\
type JsonScalar = string | number | boolean | null;
type Json1 = JsonScalar | JsonScalar[] | { [key: string]: JsonScalar };
type Json2 = JsonScalar | Json1[] | { [key: string]: Json1 };
type Json3 = JsonScalar | Json2[] | { [key: string]: Json2 };
type Json4 = JsonScalar | Json3[] | { [key: string]: Json3 };
type JsonValue = JsonScalar | Json4[] | { [key: string]: Json4 };
const JSON_VALUE = z.custom<JsonValue>(() => true);
"""


def json_value_zod_lines(*zod_sources: str) -> list[str]:
    """:data:`JSON_VALUE_ZOD_TS` as module lines, when any source uses it."""
    if not any("JSON_VALUE" in source for source in zod_sources):
        return []
    return ["", *JSON_VALUE_ZOD_TS.rstrip("\n").split("\n")]


def json_schema_to_zod(schema: dict[str, Any], indent: int = 0) -> str:
    """Public entry point: convert a (possibly ref-laden) JSON Schema to Zod source."""
    defs = schema.get("$defs", {})
    resolved = _resolve_refs(schema, defs)
    return _convert_zod(resolved, indent)


# ───────── signatures/<id>.ts emission ─────────


def _temperature_block(node_id: str, temperature: float | None) -> tuple[str, str, str]:
    """``(env_type_line, const_line, spread_line)`` for the temperature knob.

    All three are empty when the IR sets no temperature — the judge then
    sends no sampling parameter at all, which is the right default given
    the output shape is already pinned by schema-locked decoding.
    """
    if temperature is None:
        return "", "", ""
    var = temperature_env_var(node_id)
    return (
        f"        {var}?: string;",
        f"    const TEMPERATURE = env.{var} ?? {json.dumps(str(temperature))};",
        "        ...(TEMPERATURE.trim() ? { temperature: Number(TEMPERATURE) } : {}),",
    )


def _effort_block(node_id: str) -> tuple[list[str], str]:
    """``(env_type_lines, const_line)`` for an Anthropic judge's effort knob.

    The same resolution as the Python helper's ``node_effort``: the
    per-node variable, then the pipeline-wide one, then
    :data:`rote.inference.DEFAULT_JUDGE_EFFORT`. Set but empty omits
    ``output_config.effort``.
    """
    node_var, all_var = effort_env_vars(node_id)
    default = json.dumps(DEFAULT_JUDGE_EFFORT or "")
    return (
        [f"        {node_var}?: string;", f"        {all_var}?: string;"],
        f"    const EFFORT = (env.{node_var} ?? env.{all_var} ?? {default}).trim() as\n"
        '        | Anthropic.OutputConfig["effort"]\n'
        '        | "";',
    )


_INTERPOLATE_HELPER = """\
function interpolate(template: string, vars: Record<string, unknown>): string {
    return template.replace(/__PROMPT_PLACEHOLDER__/g, (_match, key: string) => {
        const value = key.split(".").reduce<unknown>(
            (acc, part) =>
                acc != null && typeof acc === "object"
                    ? (acc as Record<string, unknown>)[part]
                    : undefined,
            vars,
        );
        if (value === undefined) {
            // A hole in a judge prompt produces confident garbage that is
            // far harder to debug than an error naming the missing field.
            throw new Error(
                `prompt template references {{ ${key} }} but the input has no ` +
                    `such field; available top-level keys: ${Object.keys(vars).sort().join(", ")}`,
            );
        }
        if (value === null) return "";
        return typeof value === "string" ? value : JSON.stringify(value);
    });
}
""".replace("__PROMPT_PLACEHOLDER__", PROMPT_PLACEHOLDER)


def _schema_import_line(passthrough: dict[str, str] | None) -> str:
    """The judge module's import from ``_roteSchema.ts``."""
    names = "schemaErrors, withPassthrough" if passthrough else "schemaErrors"
    return f'import {{ {names} }} from "./_roteSchema";'


def _passthrough_const_lines(passthrough: dict[str, str] | None) -> list[str]:
    """``PASSTHROUGH``: output fields copied from the input, never asked of the model."""
    if not passthrough:
        return []
    return [
        "",
        "// Output fields copied from the validated input, never asked of the model:",
        "// {output field: input path}. OUTPUT_JSON_SCHEMA leaves them out.",
        f"const PASSTHROUGH: Record<string, string> = {json.dumps(passthrough, indent=4)};",
    ]


def _merge_lines(var: str, passthrough: dict[str, str] | None) -> list[str]:
    """Copy the passthrough fields into the answer, before it is checked."""
    if not passthrough:
        return []
    return [f"    {var} = withPassthrough({var}, input, PASSTHROUGH);"]


def _answer_check_lines(node_id: str, var: str) -> list[str]:
    """Hold a judge's raw answer to its whole output schema, before Zod types it."""
    return [
        f'    const broken = schemaErrors(ANSWER_SCHEMA, {var}, "output");',
        "    if (broken.length > 0) {",
        "        throw new Error(",
        f"            `judge {node_id} answered outside its output schema: ` +",
        '                broken.join("; "),',
        "        );",
        "    }",
    ]


def emit_signature_anthropic(
    *,
    node_id: str,
    fn_name: str,
    pascal: str,
    description: str,
    input_zod: str,
    output_zod: str,
    output_schema_json: str,
    answer_schema_json: str,
    passthrough: dict[str, str] | None,
    prompt_template: str,
    model: str,
    base_url: str | None,
    temperature: float | None,
    generated_by: str,
) -> str:
    """Emit a signatures/<id>.ts module calling Anthropic with structured output.

    ``output_schema_json`` is the request schema, already rewritten by
    :func:`rote.inference.structured_output_schema`; the Zod model built
    from the original schema validates the answer. ``generated_by`` names
    the emitting adapter module in the header JSDoc (e.g.
    ``rote.adapters.cloudflare``) so regeneration instructions point at
    the right runtime.
    """
    desc_first = safe_block_comment_line(description, fallback=node_id)
    temp_env_line, temp_const_line, temp_line = _temperature_block(node_id, temperature)
    effort_env_lines, effort_const_line = _effort_block(node_id)
    quoted_model = json.dumps(model)
    quoted_prompt = json.dumps(prompt_template)
    model_var, base_var = override_env_vars(node_id)
    base_default = f" ?? {json.dumps(base_url)}" if base_url else ""
    parts = [
        "/**",
        f" * Typed LLM signature: {node_id}",
        " *",
        f" * {desc_first}",
        " *",
        f" * Auto-generated by {generated_by} from the IR's",
        " * `signature_spec`. The non-determinism lives inside this module;",
        " * the workflow that calls it stays deterministic.",
        " */",
        "",
        'import Anthropic from "@anthropic-ai/sdk";',
        'import { z } from "zod";',
        "",
        _schema_import_line(passthrough),
        *json_value_zod_lines(input_zod, output_zod),
        "",
        f"export const {pascal}Input = {input_zod};",
        f"export type {pascal}Input = z.infer<typeof {pascal}Input>;",
        "",
        f"export const {pascal}Output = {output_zod};",
        f"export type {pascal}Output = z.infer<typeof {pascal}Output>;",
        "",
        f"const PROMPT = {quoted_prompt};",
        "",
        f"const OUTPUT_JSON_SCHEMA = {output_schema_json};",
        "",
        "// The whole output schema, which the answer is held to (bounds, pattern",
        "// and lengths included: structured outputs and Zod drop them).",
        f"const ANSWER_SCHEMA = {answer_schema_json};",
        *_passthrough_const_lines(passthrough),
        "",
        _INTERPOLATE_HELPER.rstrip("\n"),
        "",
        f"export async function {fn_name}(",
        "    rawInput: unknown,",
        "    env: {",
        "        ANTHROPIC_API_KEY: string;",
        "        // Operator overrides — swap the model or endpoint without re-emitting.",
        f"        {model_var}?: string;",
        f"        {base_var}?: string;",
        *([temp_env_line] if temp_env_line else []),
        *effort_env_lines,
        "    },",
        f"): Promise<{pascal}Output> {{",
        f"    const input = {pascal}Input.parse(rawInput);",
        *([temp_const_line] if temp_const_line else []),
        effort_const_line,
        "    const client = new Anthropic({",
        "        apiKey: env.ANTHROPIC_API_KEY,",
        f"        baseURL: env.{base_var}{base_default},",
        "    });",
        "",
        "    const response = await client.messages.create({",
        f"        model: env.{model_var} ?? {quoted_model},",
        "        max_tokens: 4096,",
    ]
    if temp_line:
        parts.append(temp_line)
    msg_line = (
        '            { role: "user", '
        "content: interpolate(PROMPT, input as Record<string, unknown>) },"
    )
    stop_error = (
        f"structured output for {node_id} ended with stop_reason "
        "${response.stop_reason}, not end_turn, so it is not a complete answer"
    )
    parts.extend(
        [
            "        output_config: {",
            '            format: { type: "json_schema", schema: OUTPUT_JSON_SCHEMA },',
            "            ...(EFFORT ? { effort: EFFORT } : {}),",
            "        },",
            "        messages: [",
            msg_line,
            "        ],",
            "    });",
            "",
            "    // max_tokens truncates the answer and refusal replaces it: neither",
            "    // may reach a downstream step as data.",
            '    if (response.stop_reason !== "end_turn") {',
            f"        throw new Error(`{stop_error}`);",
            "    }",
            "    const text = response.content",
            '        .map((block) => (block.type === "text" ? block.text : ""))',
            '        .join("");',
            "    let answer: unknown;",
            "    try {",
            "        answer = JSON.parse(text);",
            "    } catch {",
            "        throw new Error(",
            f"            `structured output for {node_id} is not JSON: ${{text.slice(0, 200)}}`,",
            "        );",
            "    }",
            *_merge_lines("answer", passthrough),
            *_answer_check_lines(node_id, "answer"),
            f"    return {pascal}Output.parse(answer);",
            "}",
            "",
        ]
    )
    return "\n".join(parts)


def emit_signature_openai(
    *,
    node_id: str,
    fn_name: str,
    pascal: str,
    description: str,
    input_zod: str,
    output_zod: str,
    output_schema_json: str,
    answer_schema_json: str,
    passthrough: dict[str, str] | None,
    prompt_template: str,
    model: str,
    base_url: str | None,
    temperature: float | None,
    generated_by: str,
) -> str:
    """Emit a signatures/<id>.ts module using OpenAI structured outputs."""
    desc_first = safe_block_comment_line(description, fallback=node_id)
    temp_env_line, temp_const_line, temp_line = _temperature_block(node_id, temperature)
    quoted_id = json.dumps(node_id)
    quoted_model = json.dumps(model)
    quoted_prompt = json.dumps(prompt_template)
    model_var, base_var = override_env_vars(node_id)
    base_default = f" ?? {json.dumps(base_url)}" if base_url else ""
    parts = [
        "/**",
        f" * Typed LLM signature: {node_id}",
        " *",
        f" * {desc_first}",
        " *",
        f" * Auto-generated by {generated_by} from the IR's",
        " * `signature_spec`. Uses OpenAI structured outputs with JSON Schema.",
        " */",
        "",
        'import OpenAI from "openai";',
        'import { z } from "zod";',
        "",
        _schema_import_line(passthrough),
        *json_value_zod_lines(input_zod, output_zod),
        "",
        f"export const {pascal}Input = {input_zod};",
        f"export type {pascal}Input = z.infer<typeof {pascal}Input>;",
        "",
        f"export const {pascal}Output = {output_zod};",
        f"export type {pascal}Output = z.infer<typeof {pascal}Output>;",
        "",
        f"const PROMPT = {quoted_prompt};",
        f"const OUTPUT_JSON_SCHEMA = {output_schema_json};",
        "",
        "// The whole output schema, which the answer is held to (bounds, pattern",
        "// and lengths included: structured outputs and Zod drop them).",
        f"const ANSWER_SCHEMA = {answer_schema_json};",
        *_passthrough_const_lines(passthrough),
        "",
        _INTERPOLATE_HELPER.rstrip("\n"),
        "",
        f"export async function {fn_name}(",
        "    rawInput: unknown,",
        "    env: {",
        "        OPENAI_API_KEY: string;",
        "        // Operator overrides — swap the model or endpoint without re-emitting.",
        f"        {model_var}?: string;",
        f"        {base_var}?: string;",
        *([temp_env_line] if temp_env_line else []),
        "    },",
        f"): Promise<{pascal}Output> {{",
        f"    const input = {pascal}Input.parse(rawInput);",
        *([temp_const_line] if temp_const_line else []),
        "    const client = new OpenAI({",
        "        apiKey: env.OPENAI_API_KEY,",
        f"        baseURL: env.{base_var}{base_default},",
        "    });",
        "",
        "    const response = await client.chat.completions.create({",
        f"        model: env.{model_var} ?? {quoted_model},",
    ]
    if temp_line:
        parts.append(temp_line)
    schema_inline = (
        f"            json_schema: {{ name: {quoted_id}, "
        "schema: OUTPUT_JSON_SCHEMA, strict: true },"
    )
    msg_line = (
        '            { role: "user", '
        "content: interpolate(PROMPT, input as Record<string, unknown>) },"
    )
    parts.extend(
        [
            "        response_format: {",
            '            type: "json_schema",',
            schema_inline,
            "        },",
            "        messages: [",
            msg_line,
            "        ],",
            "    });",
            "    const content = response.choices[0]?.message?.content;",
            "    if (!content) {",
            f'        throw new Error("OpenAI returned no content for {node_id}");',
            "    }",
            f"    {'let' if passthrough else 'const'} answer: unknown = JSON.parse(content);",
            *_merge_lines("answer", passthrough),
            *_answer_check_lines(node_id, "answer"),
            f"    return {pascal}Output.parse(answer);",
            "}",
            "",
        ]
    )
    return "\n".join(parts)


def emit_signature_workers_ai(
    *,
    node_id: str,
    fn_name: str,
    pascal: str,
    description: str,
    input_zod: str,
    output_zod: str,
    output_schema_json: str,
    answer_schema_json: str,
    passthrough: dict[str, str] | None,
    prompt_template: str,
    model: str,
    base_url: str | None,  # unused: Workers AI routes via the AI binding, not a base URL
    temperature: float | None,
    generated_by: str,
) -> str:
    """Emit a signatures/<id>.ts module backed by the Cloudflare Workers AI
    binding (``env.AI.run``) with constrained JSON-Schema decoding.

    Unlike the anthropic/openai emitters there is no vendor SDK and no API
    key: inference runs on Cloudflare and is authenticated by the ``AI``
    binding. The call is routed through an AI Gateway (id from
    ``ROTE_GATEWAY_ID``, else ``"default"``) and tagged with run-attribution
    metadata (tenant / pipeline / run / node) so the platform can read cost
    and tokens back from the gateway logs. Output is schema-locked via
    ``response_format: json_schema``; ``temperature`` (when given) and a fixed
    ``seed`` maximise reproducibility — the determinism the pipeline promises.
    """
    del base_url
    desc_first = safe_block_comment_line(description, fallback=node_id)
    quoted_prompt = json.dumps(prompt_template)
    quoted_model = json.dumps(model)
    quoted_node = json.dumps(node_id)
    model_var, _base_var = override_env_vars(node_id)
    temp_env_line, temp_const_line, temp_line = _temperature_block(node_id, temperature)
    parts = [
        "/**",
        f" * Typed LLM signature: {node_id}",
        " *",
        f" * {desc_first}",
        " *",
        f" * Auto-generated by {generated_by} from the IR's",
        " * `signature_spec`. Runs on Cloudflare Workers AI via the `env.AI`",
        " * binding, routed through an AI Gateway with schema-locked output.",
        " */",
        "",
        'import { z } from "zod";',
        "",
        _schema_import_line(passthrough),
        *json_value_zod_lines(input_zod, output_zod),
        "",
        f"export const {pascal}Input = {input_zod};",
        f"export type {pascal}Input = z.infer<typeof {pascal}Input>;",
        "",
        f"export const {pascal}Output = {output_zod};",
        f"export type {pascal}Output = z.infer<typeof {pascal}Output>;",
        "",
        f"const PROMPT = {quoted_prompt};",
        f"const OUTPUT_JSON_SCHEMA = {output_schema_json};",
        "",
        "// The whole output schema, which the answer is held to (bounds, pattern",
        "// and lengths included: structured outputs and Zod drop them).",
        f"const ANSWER_SCHEMA = {answer_schema_json};",
        *_passthrough_const_lines(passthrough),
        "",
        _INTERPOLATE_HELPER.rstrip("\n"),
        "",
        f"export async function {fn_name}(",
        "    rawInput: unknown,",
        "    env: {",
        "        AI: Ai;",
        "        // Operator override — swap the Workers AI model without re-emitting.",
        f"        {model_var}?: string;",
        *([temp_env_line] if temp_env_line else []),
        "        // Injected by the host at load time; harmless when unset.",
        "        ROTE_GATEWAY_ID?: string;",
        "        ROTE_TENANT_ID?: string;",
        "        ROTE_PIPELINE?: string;",
        "        ROTE_RUN_ID?: string;",
        "    },",
        f"): Promise<{pascal}Output> {{",
        f"    const input = {pascal}Input.parse(rawInput);",
        *([temp_const_line] if temp_const_line else []),
        "",
        "    // Attribution tags (max 5, primitive values) for gateway cost logs.",
        "    const metadata: Record<string, string> = { node: " + quoted_node + " };",
        '    if (env.ROTE_TENANT_ID) metadata["tenant_id"] = env.ROTE_TENANT_ID;',
        '    if (env.ROTE_PIPELINE) metadata["pipeline"] = env.ROTE_PIPELINE;',
        '    if (env.ROTE_RUN_ID) metadata["run_id"] = env.ROTE_RUN_ID;',
        "",
        "    const run = env.AI.run as unknown as (",
        "        model: string,",
        "        input: Record<string, unknown>,",
        "        options?: Record<string, unknown>,",
        "    ) => Promise<{ response?: unknown }>;",
        "",
        f"    const resp = await run(env.{model_var} ?? {quoted_model}, {{",
        "        messages: [",
        (
            '            { role: "user", '
            "content: interpolate(PROMPT, input as Record<string, unknown>) },"
        ),
        "        ],",
        '        response_format: { type: "json_schema", json_schema: OUTPUT_JSON_SCHEMA },',
        temp_line if temp_line else "        // temperature: vendor default",
        "        seed: 1,",
        "        max_tokens: 2048,",
        "    }, {",
        '        gateway: { id: env.ROTE_GATEWAY_ID ?? "default", skipCache: true, metadata },',
        "    });",
        "",
        "    // JSON-schema mode returns `response` already parsed (object); the",
        "    // json_object / string path returns a string. Handle both.",
        "    const raw = resp.response;",
        "    if (raw === undefined || raw === null) {",
        f'        throw new Error("Workers AI returned no response for {node_id}");',
        "    }",
        (
            '    let parsed: unknown = typeof raw === "string" ? JSON.parse(raw) : raw;'
            if passthrough
            else '    const parsed = typeof raw === "string" ? JSON.parse(raw) : raw;'
        ),
        *_merge_lines("parsed", passthrough),
        *_answer_check_lines(node_id, "parsed"),
        f"    return {pascal}Output.parse(parsed);",
        "}",
        "",
    ]
    return "\n".join(parts)


# ───────── Data-flow references → TypeScript source ─────────

# Conservative ASCII identifier shape for emitted object keys. Anything
# that doesn't match is JSON-quoted, which is always-valid TS — so being
# conservative here (no `$`, no Unicode) costs nothing but quoting.
_TS_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def ref_to_ts_expr(ref: str) -> str:
    """Render an ``inputs:`` source reference as a TypeScript expression.

    Every TS-emitting adapter binds the pipeline input to
    ``pipelineInput`` and each node's result to ``<node_id>_result``:

    | Reference                  | Expression                                          |
    |----------------------------|-----------------------------------------------------|
    | ``pipeline.input``         | ``pipelineInput``                                   |
    | ``pipeline.input.f``       | ``pipelineInput["f"]``                              |
    | ``foo.output``             | ``foo_result``                                      |
    | ``foo.output.f``           | ``foo_result["f"]``                                 |

    Node-output field access indexes the result directly, with no cast.
    Indexing ``never`` (the stub) is legal, so the scaffold compiles; once
    a user types the implementation, tsc checks the IR's field name
    against their type. That check is the point: a cast (through
    ``unknown`` or not) would let ``summarize.output.total`` compile
    against an interface that names the field ``sum`` and hand the next
    node ``undefined`` at run time. A single ``as Record<string,
    unknown>`` was worse still: it fails TS2352 on any ``interface``
    result (no implicit index signature).
    """
    parsed = parse_input_ref(ref)
    if parsed.node_id is None:
        if parsed.field is None:
            return "pipelineInput"
        return f"pipelineInput[{json.dumps(parsed.field)}]"
    base = f"{parsed.node_id}_result"
    if parsed.field is None:
        return base
    return f"{base}[{json.dumps(parsed.field)}]"


def exit_return_ts_lines(pipeline: Pipeline) -> list[str]:
    """Render the workflow's closing ``return { <exit>: <exit>_result }``.

    Exit results are returned as-is, never cast. Every TS runtime's
    workflow return accepts them without one (Cloudflare's ``run`` is
    ``Promise<unknown>``, DBOS-TS declares ``Promise<Record<string,
    unknown>>``, Inngest infers), and a cast is exactly what breaks: an
    ``as Record<string, unknown>`` on a node whose implementation
    returns ``Promise<string>`` fails TS2352. It compiled against the
    ``Promise<never>`` stubs, which is why nothing caught it before a
    user filled one in.
    """
    lines = ["        return {"]
    for exit_id in pipeline.exit_nodes:
        lines.append(f"            {json.dumps(exit_id)}: {exit_id}_result,")
    lines.append("        };")
    return lines


def impl_constant_entries_ts(node: Node) -> list[str]:
    """``key: value`` object entries for the constants a node's impl receives.

    The TS twin of the Python ``impl_kwargs_expr``: a ``pure_function`` /
    ``external_call`` impl gets its node's IR constants in its input
    object, so several nodes can share one function and an edit to a
    constant in pipeline.yaml changes the rule. Judges and agent loops get
    none. A caller that reaches an MCP tool instead of an impl must not add
    them: a constant reaches a tool only when ``mcp.args`` names it
    (``mcp_tool_arguments``). Keys are IR-validated identifiers; values are
    JSON, which is valid TypeScript.
    """
    if node.kind not in CONSTANT_ARGUMENT_KINDS or not node.constants:
        return []
    return [f"{key}: {json.dumps(value)}" for key, value in node.constants.items()]


def constants_doc_ts(node: Node) -> list[str]:
    """The stub doc-comment lines that list what constants the impl receives."""
    entries = impl_constant_entries_ts(node)
    if not entries:
        return []
    assert node.constants is not None
    return [
        " *",
        " * Constants from the source skill (lifted into the IR). The workflow",
        " * passes them in `input` next to the node's inputs on every call, so",
        " * use these keys rather than hard-coding the values:",
        *(
            f" *   {k} = {safe_block_comment_line(json.dumps(v))}"
            for k, v in node.constants.items()
        ),
    ]


IMPL_INPUT_TYPE_TS = """\
/** The input type an impl declares, so a call can be checked against it.
 *
 * The implement skill says to replace a stub's `unknown` input with a real
 * interface. Upstream values are `unknown` here (the pipeline input, a
 * fanned element), so each one is asserted to the field type the impl
 * declares: a key the impl does not declare, or a declared key the IR does
 * not send, still fails tsc. A stub's `unknown` input reads as an open
 * record, so the scaffold compiles too. */
type ImplInput<F> = F extends (input: infer I, ...rest: never[]) => unknown
    ? unknown extends I
        ? Record<string, unknown>
        : I
    : never;
"""


def impl_input_type_block(source: str) -> str:
    """:data:`IMPL_INPUT_TYPE_TS` when ``source`` uses it, else "".

    Keyed on the rendered workflow rather than re-deriving which calls
    reach an impl: the payload builders below are the one place that
    decides, and an unused type alias would only be noise.
    """
    return IMPL_INPUT_TYPE_TS if "ImplInput<" in source else ""


def _impl_typed(node: Node, value: str, param: str, *, calls_impl: bool) -> str:
    """``value`` asserted to the impl's declared type for ``param``."""
    if not calls_impl or node.kind not in CONSTANT_ARGUMENT_KINDS:
        return value
    return f"{value} as ImplInput<typeof {_to_camel_case(node.id)}>[{json.dumps(param)}]"


def payload_ts_literal(node: Node, indent: str, *, with_constants: bool) -> str:
    """Render the step payload object for a node's data-flow bindings.

    ``with_constants`` means the call reaches the node's impl: it adds the
    impl constants after the inputs (:func:`impl_constant_entries_ts`) and
    asserts each input to the type the impl declares for it
    (:data:`IMPL_INPUT_TYPE_TS`). Pass False where the call reaches an MCP
    tool rather than an impl. A node with neither inputs nor constants gets
    the empty payload. ``indent`` is the indentation of the line the
    literal starts on; entries are indented one level deeper.
    """
    entries = [
        f"{param if _TS_IDENT_RE.fullmatch(param) else json.dumps(param)}: "
        + _impl_typed(node, ref_to_ts_expr(ref), param, calls_impl=with_constants)
        for param, ref in (node.inputs or {}).items()
    ]
    if with_constants:
        entries += impl_constant_entries_ts(node)
    if not entries:
        return "{}"
    inner = indent + "    "
    lines = ["{"]
    lines.extend(f"{inner}{entry}," for entry in entries)
    lines.append(indent + "}")
    return "\n".join(lines)


FAN_OUT_LIST_HELPER_TS = """\
/** The list a fan_out node dispatches over.
 *
 * A bare `.map()` on a missing key fails with "Cannot read properties
 * of undefined (reading 'map')", which names neither the node nor the
 * reference — in generated code that is close to undebuggable, and the
 * cause is almost always an upstream node that didn't return the key
 * the IR says it does. One call turns that into an actionable message.
 * Found by running it: the first live fan_out run hit exactly this. */
function fanOutList(value: unknown, nodeId: string, ref: string): unknown[] {
    if (!Array.isArray(value)) {
        const got = value === null ? "null" : typeof value;
        throw new Error(
            `fan_out node '${nodeId}' expected an array from '${ref}', got ${got}. ` +
                `The upstream node must return that key as a list.`,
        );
    }
    return value;
}
"""


CONDITION_HELPER_TS = """\
/** Why a node with a `when` cannot tell whether to run, or null.
 *
 * The condition must be exactly true or false: a count or a list would be
 * truthy here and an error on another runtime, so anything else stops the
 * run naming the node (`subject`) and the reference. The Python runtimes
 * emit the same check (`_condition_error`). */
function conditionError(
    result: unknown,
    field: string,
    subject: string,
    ref: string,
): string | null {
    if (
        result === null ||
        typeof result !== "object" ||
        Array.isArray(result) ||
        !Object.prototype.hasOwnProperty.call(result, field)
    ) {
        return `${subject} only when ${ref} is true, but that result has no '${field}'`;
    }
    const value = (result as Record<string, unknown>)[field];
    if (typeof value === "boolean") {
        return null;
    }
    const kind = value === null ? "null" : Array.isArray(value) ? "array" : typeof value;
    return `${subject} only when ${ref} is true, and it is ${kind}, not true or false`;
}
"""


def condition_helper_ts(pipeline: Pipeline) -> str:
    """:data:`CONDITION_HELPER_TS` when a node has a ``when``, else ""."""
    return CONDITION_HELPER_TS if pipeline.conditional_nodes else ""


def _condition_check_ts(node: Node, error_class: str, indent: str) -> tuple[str, str]:
    """The lines that refuse a condition that is not true or false, and the
    expression that is true when ``node`` runs."""
    assert node.when is not None
    ref = parse_input_ref(node.when)
    assert ref.node_id is not None and ref.field is not None
    result, field = f"{ref.node_id}_result", json.dumps(ref.field)
    does = "asks the person" if node.kind is NodeKind.HITL_GATE else "runs"
    check = (
        f"{indent}// {node.id} {does} only when {node.when} is true;\n"
        f"{indent}// otherwise it is skipped and its result is null.\n"
        f"{indent}const {node.id}_whenError = conditionError(\n"
        f"{indent}    {result}, {field}, {json.dumps(node.condition_subject)}, "
        f"{json.dumps(node.when)},\n"
        f"{indent});\n"
        f"{indent}if ({node.id}_whenError !== null) {{\n"
        f"{indent}    throw new {error_class}({node.id}_whenError);\n"
        f"{indent}}}\n"
    )
    # Indexed plainly, as ref_to_ts_expr does: `as Record<...>` fails tsc
    # (TS2352) when the step returns an interface.
    return check, f"{result}[{field}] === true"


def _nested_ts(block: str) -> str:
    return "".join(
        f"    {line}" if line.strip() else line for line in block.splitlines(keepends=True)
    )


def conditional_gate_ts(node: Node, wait_block: str, error_class: str, indent: str) -> str:
    """``wait_block`` run only when ``node.when`` is true, with the gate's
    result null otherwise. The block binds ``const <id>_result = ...`` once;
    the result is declared before the branch instead, so later waves see it.
    A gate with no ``when`` gets its block unchanged. ``error_class`` fails
    the run without a retry (Inngest's retries are function-level)."""
    if node.when is None:
        return wait_block
    binding = f"{indent}const {node.id}_result = "
    assert wait_block.count(binding) == 1, node.id
    body = wait_block.replace(binding, f"{indent}{node.id}_result = ")
    check, runs = _condition_check_ts(node, error_class, indent)
    return (
        f"{check}"
        f"{indent}let {node.id}_result: Record<string, unknown> | null = null;\n"
        f"{indent}if ({runs}) {{\n"
        f"{_nested_ts(body)}"
        f"{indent}}}\n"
    )


def conditional_step_ts(node: Node, block: str, error_class: str, indent: str) -> str:
    """``block`` (a step's single-node call) run only when ``node.when`` is
    true, with its result null otherwise.

    The block runs inside an async function that returns its own
    ``<id>_result``, so the outer result's type is inferred as the step's
    type or null. Declaring it up front would need the step's type by name,
    and a ``Record<string, unknown>`` annotation refuses an interface-typed
    result (the ``step.do`` cast trap). The block declares the result with
    ``const``, or with ``let`` where a step may park (Cloudflare's MCP-bound
    steps and agent loops)."""
    # A parkable step declares `let <id>_result!: T` and assigns it later; the
    # function returns that binding all the same.
    assert re.search(rf"\b(const|let) {node.id}_result\b", block), node.id
    check, runs = _condition_check_ts(node, error_class, indent)
    return (
        f"{check}"
        f"{indent}const {node.id}_result = {runs}\n"
        f"{indent}    ? await (async () => {{\n"
        f"{_nested_ts(_nested_ts(block))}"
        f"{indent}        return {node.id}_result;\n"
        f"{indent}    }})()\n"
        f"{indent}    : null;\n"
    )


MISSING_INPUTS_HELPER_TS = """\
/** Why `pipelineInput` cannot start a run, or null when it can.
 *
 * An omitted optional field reads as undefined, which is what the input
 * schema allows. A missing required field would read as undefined too and
 * surface much later as some unrelated error, so the run checks those
 * first and fails naming them. A run started with no payload at all is
 * reported the same way. The Python runtimes emit the same check
 * (`_missing_inputs_error`), so a bad input reports identically on every
 * target. */
function missingInputsError(pipelineInput: unknown, required: string[]): string | null {
    if (pipelineInput === null || Array.isArray(pipelineInput)) {
        const got = pipelineInput === null ? "null" : "array";
        return `pipeline input must be a JSON object, got ${got}`;
    }
    if (typeof pipelineInput !== "object") {
        return `pipeline input must be a JSON object, got ${typeof pipelineInput}`;
    }
    const missing = required.filter(
        (name) => !Object.prototype.hasOwnProperty.call(pipelineInput, name),
    );
    return missing.length > 0
        ? `pipeline input is missing required field(s): ${missing.join(", ")}`
        : null;
}
"""


#: The emitted ``renderGateMessage``: the TS twin of the Python
#: ``_render_gate_message`` (``rote.adapters._py_common.GATE_MESSAGE_HELPER_PY``),
#: whose docstrings state the rule. Change it in both and run
#: tests/test_gate_message.py with ``-m "slow or not slow"``.
GATE_MESSAGE_HELPER_TS = (
    r"""/** A gate's message: each `{name}` filled from `values`, its bound inputs.
 *
 * A string is used as is; any other value is written as JSON.stringify
 * writes it, which the Python runtimes reproduce (`_render_gate_message`),
 * so one run reads the same on every runtime. A placeholder whose value the
 * run does not have (`roteGateField`) is kept as written. Then every
 * invisible character (controls, format characters such as bidi overrides,
 * line and paragraph separators, lone surrogates) is spelled `\uXXXX`, so a
 * value cannot drive the terminal the message is shown on. The newline and
 * the tab stay. */
const ROTE_GATE_PLACEHOLDER = new RegExp(__PLACEHOLDER__, "g");
const ROTE_GATE_INVISIBLE = /^[\p{Cc}\p{Cf}\p{Zl}\p{Zp}\p{Cs}]$/u;

/** `source[field]`, or undefined when the run does not have that value (an
 * omitted optional input, a key an upstream result lacks), so its
 * placeholder is kept as written. The Python twin is `_gate_input`. */
function roteGateField(source: unknown, field: string): unknown {
    return source !== null &&
        typeof source === "object" &&
        !Array.isArray(source) &&
        Object.prototype.hasOwnProperty.call(source, field)
        ? (source as Record<string, unknown>)[field]
        : undefined;
}

function renderGateMessage(template: string, values: Record<string, unknown>): string {
    const filled = template.replace(ROTE_GATE_PLACEHOLDER, (whole: string, name: string) => {
        const value = Object.prototype.hasOwnProperty.call(values, name) ? values[name] : undefined;
        if (value === undefined) return whole;
        return typeof value === "string" ? value : String(JSON.stringify(value));
    });
    let out = "";
    for (const ch of filled) {
        if (ch !== "\n" && ch !== "\t" && ROTE_GATE_INVISIBLE.test(ch)) {
            const code = ch.codePointAt(0) as number;
            out +=
                code <= 0xffff
                    ? `\\u${code.toString(16).padStart(4, "0")}`
                    : `\\U${code.toString(16).padStart(8, "0")}`;
        } else {
            out += ch;
        }
    }
    return out;
}
"""
).replace("__PLACEHOLDER__", json.dumps(GATE_MESSAGE_PLACEHOLDER))


def gate_report_ts(node: Node, wait: str | None = None) -> str:
    """The object a TS runtime reports when its run reaches ``node``.

    The twin of ``_py_common.gate_report_py``: ``{gate, signal, message,
    shows}``, the message rendered from the gate's actual inputs (null when the
    gate has no ``message_template``) and every other bound input by name (#325),
    plus the wait's step id when ``wait``
    is given (the log marker's de-duplication key). Every IR string is a
    JSON literal (invariant #7).
    """
    template = node.notify.message_template if node.notify else None
    if template:
        entries = []
        for name in gate_message_names(node):
            ref = (node.inputs or {})[name]
            parsed = parse_input_ref(ref)
            base = "pipelineInput" if parsed.node_id is None else f"{parsed.node_id}_result"
            entries.append(
                f"{json.dumps(name)}: "
                + (
                    ref_to_ts_expr(ref)
                    if parsed.field is None
                    else f"roteGateField({base}, {json.dumps(parsed.field)})"
                )
            )
        values = ", ".join(entries)
        message = f"renderGateMessage({json.dumps(template)}, {{ {values} }})"
    else:
        message = "null"
    named = set(gate_message_names(node))
    pairs = []
    for name, ref in (node.inputs or {}).items():
        if name in named:
            continue
        parsed = parse_input_ref(ref)
        base = "pipelineInput" if parsed.node_id is None else f"{parsed.node_id}_result"
        value = (
            ref_to_ts_expr(ref)
            if parsed.field is None
            else f"roteGateField({base}, {json.dumps(parsed.field)})"
        )
        pairs.append(f"[{json.dumps(name)}, {value}]")
    # A value the run does not have is left out, as a message keeps its
    # placeholder (the Python twin spreads _gate_input).
    shows = (
        "Object.fromEntries([" + ", ".join(pairs) + "].filter(([, value]) => value !== undefined))"
        if pairs
        else "{}"
    )
    entries = [
        f"gate: {json.dumps(node.id)}",
        f"signal: {json.dumps(node.signal)}",
        f"message: {message}",
        f"shows: {shows}",
        *([f"wait: {json.dumps(wait)}"] if wait is not None else []),
    ]
    return "{ " + ", ".join(entries) + " }"


def gate_message_helper_ts(pipeline: Pipeline) -> str:
    """:data:`GATE_MESSAGE_HELPER_TS` when a gate has a message or shows data, else ""."""
    needed = any(
        (n.notify and n.notify.message_template) or n.inputs
        for n in pipeline.nodes_by_kind(NodeKind.HITL_GATE)
    )
    return GATE_MESSAGE_HELPER_TS if needed else ""


def required_inputs_ts_guard(pipeline: Pipeline, error_class: str, indent: str) -> list[str]:
    """Entry-check lines that fail a run missing a required input field.

    ``error_class`` is the runtime's way to fail the whole run (Inngest
    needs ``NonRetriableError``, or its function-level retries re-run the
    same bad input). Empty when no node reads the pipeline input; the caller
    must have bound ``pipelineInput`` otherwise.
    """
    if not pipeline.needs_input_check:
        return []
    names = ", ".join(json.dumps(name) for name in pipeline.required_input_fields)
    return [
        f"{indent}const inputError = missingInputsError(pipelineInput, [{names}]);",
        f"{indent}if (inputError !== null) {{",
        f"{indent}    throw new {error_class}(inputError);",
        f"{indent}}}",
    ]


def fan_out_ts_binding(
    node: Node, pipeline: Pipeline, indent: str = "", *, with_constants: bool
) -> tuple[str, str]:
    """``(payload_literal, list_expr)`` for a ``fan_out`` node in TypeScript.

    The payload is a one-line object binding the element param to the
    loop variable ``_item`` and every other input to its shared
    expression — the TS rendering of
    :func:`rote.ir.fan_out_element_param`, which decides
    *which* input is the list.

    The list expression goes through ``fanOutList``
    (:data:`FAN_OUT_LIST_HELPER_TS`), which both narrows the type — node
    results are ``Record<string, unknown>`` or ``never``, so neither
    ``.map`` nor ``for…of`` compiles against them — and reports a
    missing upstream key by node id instead of as a bare TypeError.

    ``indent`` is the column the ``fanOutList(`` token sits at. The call
    wraps against it instead of running to ~180 characters on one line —
    emitted code is meant to be read and reviewed.
    """
    element_param = fan_out_element_param(node, pipeline)
    entries = []
    for param, input_ref in node.inputs.items() if node.inputs else []:
        key = param if _TS_IDENT_RE.fullmatch(param) else json.dumps(param)
        value = "_item" if param == element_param else ref_to_ts_expr(input_ref)
        entries.append(f"{key}: {_impl_typed(node, value, param, calls_impl=with_constants)}")
    if with_constants:
        entries += impl_constant_entries_ts(node)
    payload = "{ " + ", ".join(entries) + " }"
    assert node.inputs is not None
    ref = node.inputs[element_param]
    inner = indent + "    "
    list_expr = (
        "fanOutList(\n"
        f"{inner}{ref_to_ts_expr(ref)},\n"
        f"{inner}{json.dumps(node.id)},\n"
        f"{inner}{json.dumps(ref)},\n"
        f"{indent})"
    )
    return payload, list_expr


# ───────── Pipeline queries ─────────


def llm_clients(pipeline: Pipeline) -> set[str]:
    """Vendor clients used by the pipeline's llm_judge signature specs."""
    return {
        node.signature_spec.client
        for node in pipeline.nodes
        if node.kind is NodeKind.LLM_JUDGE and node.signature_spec is not None
    }


def module_imports(pipeline: Pipeline, prefix: str = "./") -> str:
    """Build the static-import block for the emitted workflow file.

    One import per non-HITL node (including loop_body sub-nodes): the
    function name is camelCase of the node id; the path is
    ``<prefix>signatures/<id>`` for llm_judge and
    ``<prefix>extracted/<id>`` otherwise. ``prefix`` accommodates
    workflow files that don't sit next to those directories (Inngest's
    ``src/inngest/pipeline.ts`` passes ``"../"``).
    """
    lines: list[str] = []
    for node in pipeline.nodes:
        if node.kind is NodeKind.HITL_GATE:
            continue
        fn = _to_camel_case(node.id)
        if node.kind is NodeKind.LLM_JUDGE:
            lines.append(f'import {{ {fn} }} from "{prefix}signatures/{node.id}";')
        else:
            lines.append(f'import {{ {fn} }} from "{prefix}extracted/{node.id}";')
    return "\n".join(lines)


# ───────── Typed signature module (client dispatch) ─────────


def require_signature_spec(node: Node) -> LLMSignature:
    """Return the node's ``signature_spec`` or fail with the shared message.

    Every TS adapter has the same requirement: the legacy
    ``signature: path.py:Class`` form points at a Python module and
    cannot be emitted to TypeScript.
    """
    if node.signature_spec is None:
        raise ValueError(
            f"TypeScript emission: llm_judge {node.id!r} requires signature_spec "
            f"(structured form). The legacy path form signature: {node.signature!r} "
            f"points at a Python module and cannot be emitted to TypeScript."
        )
    return node.signature_spec


def emit_ts_signature_module(
    node: Node,
    *,
    anthropic_default_model: str,
    openai_default_model: str,
    generated_by: str,
    workers_ai_default_model: str = "@cf/meta/llama-3.3-70b-instruct-fp8-fast",
) -> str:
    """Emit signatures/<node_id>.ts for an llm_judge node.

    The shared front door for every TS adapter: requires
    ``signature_spec``, converts the JSON Schemas to Zod, resolves the
    model default for the spec's client, and dispatches to the
    per-vendor emitter. ``generated_by`` is the calling adapter's module
    name for the header JSDoc.
    """
    spec = require_signature_spec(node)
    # The model answers the output less its passthrough fields; code copies
    # those in from the input (withPassthrough) before the whole output
    # schema, ANSWER_SCHEMA, is checked.
    request_schema = passthrough_answer_schema(spec.output_schema, spec.passthrough)
    if spec.client == "anthropic":
        emitter = emit_signature_anthropic
        model = spec.model or anthropic_default_model
        # Raises at emit time for a schema structured outputs cannot express.
        request_schema = structured_output_schema(request_schema, node_id=node.id)
    elif spec.client == "openai":
        emitter = emit_signature_openai
        model = spec.model or openai_default_model
    elif spec.client == "workers-ai":
        emitter = emit_signature_workers_ai
        model = spec.model or workers_ai_default_model
    else:  # pragma: no cover — LLMSignature validates the client field
        raise ValueError(f"Unsupported LLM client: {spec.client!r}")
    return emitter(
        node_id=node.id,
        fn_name=_to_camel_case(node.id),
        pascal=_to_pascal_case(node.id),
        description=node.description,
        input_zod=json_schema_to_zod(spec.input_schema, indent=0),
        output_zod=json_schema_to_zod(spec.output_schema, indent=0),
        output_schema_json=json.dumps(request_schema, indent=2),
        answer_schema_json=json.dumps(spec.output_schema, indent=2),
        passthrough=spec.passthrough,
        prompt_template=spec.prompt,
        model=model,
        base_url=spec.base_url,
        temperature=spec.temperature,
        generated_by=generated_by,
    )


# ───────── Node-process runtime helpers ─────────
#
# Shared by the TS adapters whose emitted code runs in a plain Node
# process (DBOS-TS, Inngest). Cloudflare Workers pass `this.env` instead,
# so these don't apply there.

REQUIRE_ENV_HELPER = """\
function requireEnv(name: string): string {
    const value = process.env[name];
    if (!value) {
        throw new Error(`missing required environment variable ${name}`);
    }
    return value;
}
"""


def judge_env_arg(node: Node) -> str:
    """The env object a judge step passes to its signature function.

    Besides the required API key, the per-node operator overrides
    (``ROTE_MODEL_<ID>`` / ``ROTE_BASE_URL_<ID>``) are threaded through
    from ``process.env`` so the signature honors them at runtime.
    """
    spec = require_signature_spec(node)
    key = "OPENAI_API_KEY" if spec.client == "openai" else "ANTHROPIC_API_KEY"
    knobs = list(override_env_vars(node.id))
    if spec.temperature is not None:
        knobs.append(temperature_env_var(node.id))
    if spec.client == "anthropic":
        knobs.extend(effort_env_vars(node.id))
    lines = [f'        {key}: requireEnv("{key}"),']
    lines += [f"        {var}: process.env.{var}," for var in knobs]
    return "{\n" + "\n".join(lines) + "\n    }"


def emit_node_tsconfig() -> str:
    """tsconfig.json for the Node-process TS runtimes (DBOS-TS, Inngest)."""
    obj = {
        "compilerOptions": {
            "target": "ES2022",
            "module": "NodeNext",
            "moduleResolution": "NodeNext",
            "strict": True,
            "esModuleInterop": True,
            "skipLibCheck": True,
            "outDir": "dist",
            "rootDir": "src",
            "types": ["node"],
        },
        "include": ["src/**/*.ts"],
    }
    return json.dumps(obj, indent=2) + "\n"


# ───────── MCP-backed external_call emission (Node runtimes) ─────────

#: The npm package that provides the emitted helpers' MCP client: the TS
#: SDK v2 client package, the first line that speaks MCP 2026-07-28. The
#: v1 line (``@modelcontextprotocol/sdk`` 1.x) cannot talk to a
#: modern-only server at all: it gets ``-32022 Unsupported protocol
#: version`` (docs/design/mcp-2026-07-28.md, A5). Verified against npm
#: 2026-10-18 (2.3.1 is latest).
MCP_CLIENT_NPM_PACKAGE = "@modelcontextprotocol/client"
MCP_CLIENT_NPM_VERSION = "^2.3.1"

#: How every emitted direct-MCP helper builds its client. ``auto`` is not
#: the SDK default: v2's default is ``legacy``, which behaves exactly like
#: v1 against a modern-only server (A5, "v2 default (legacy)"). With
#: ``auto`` the client probes ``server/discover`` and falls back to the 2025
#: ``initialize`` handshake when the server does not speak 2026-07-28.
#: No capabilities are declared: an unattended step cannot answer
#: elicitation, sampling or roots requests, so it must not offer to.
_TS_MCP_CLIENT_CONSTRUCTION = """new Client(
            { name: "rote-pipeline", version: "1.0.0" },
            { versionNegotiation: { mode: "auto" } },
        )"""

#: The input-required error and its detection, shared by every TS helper.
#: The binding helper never raises it (the platform proxy owns the client)
#: but exports it, because the emitted workflows import it from whichever
#: helper the build carries.
_TS_INPUT_REQUIRED = """
/**
 * The MCP server asked for human input in the middle of a call.
 *
 * A 2026-07-28 server can answer a tool call with `input_required`
 * (elicitation, sampling, or roots), or refuse it because the client did
 * not declare the capability the tool needs (-32021). A workflow step has
 * nobody to answer, so the call fails with this error. It is deliberately
 * not RoteMcpAuthNeeded: a login cannot answer it, so the workflow fails
 * instead of parking, and retries skip it too.
 *
 * Detect with isRoteMcpInputRequired(), never `instanceof` (same reason as
 * RoteMcpAuthNeeded).
 */
export class RoteMcpInputRequired extends Error {
    readonly server: string;
    readonly tool: string;
    readonly requests: Record<string, string>;

    constructor(server: string, tool: string, requests: Record<string, string>) {
        const asked = Object.keys(requests)
            .sort()
            .map((key) => `${key} (${requests[key]})`)
            .join(", ");
        super(
            `tool '${tool}' on MCP server '${server}' asked for input mid-call (${asked}). ` +
                "An unattended workflow step has nobody to answer, so the call fails " +
                "instead of waiting; pass the input as tool arguments if the server accepts them",
        );
        this.name = "RoteMcpInputRequired";
        this.server = server;
        this.tool = tool;
        this.requests = requests;
    }
}

/** True if a RoteMcpInputRequired hides anywhere in the error tree. */
export function isRoteMcpInputRequired(err: unknown): boolean {
    let node: unknown = err;
    for (let depth = 0; node != null && depth < 16; depth++) {
        const e = node as { name?: unknown; errors?: unknown; cause?: unknown };
        if (e.name === "RoteMcpInputRequired") return true;
        if (Array.isArray(e.errors) && e.errors.some((sub) => isRoteMcpInputRequired(sub))) {
            return true;
        }
        node = e.cause;
    }
    return false;
}
"""

#: Maps the SDK's two "this call needs a human" failures onto
#: RoteMcpInputRequired. Direct helpers only (they own an SDK client).
_TS_INPUT_REQUIRED_MAPPING = """
/** The input the server asked for, if `err` is the SDK reporting that a
 * call needs a human: either the client could not fulfil an embedded
 * `input_required` request (no handler, by design), or the server refused
 * because no capability was declared (-32021). */
function requestedInput(err: unknown): Record<string, string> | null {
    const e = err as { code?: unknown; data?: Record<string, unknown> } | null;
    const data = e?.data ?? {};
    if (
        e?.code === "CAPABILITY_NOT_SUPPORTED" &&
        typeof data.key === "string" &&
        typeof data.method === "string"
    ) {
        return { [data.key]: data.method };
    }
    if (e?.code === -32021) {
        const required = (data.requiredCapabilities ?? {}) as Record<string, unknown>;
        const names = Object.keys(required);
        return Object.fromEntries(
            (names.length > 0 ? names : ["unknown"]).map((name) => [name, "client capability"]),
        );
    }
    return null;
}

async function callToolUnattended(
    client: Client,
    server: string,
    tool: string,
    args: Record<string, unknown>,
) {
    try {
        return await client.callTool({ name: tool, arguments: args });
    } catch (err) {
        const requests = requestedInput(err);
        if (requests) throw new RoteMcpInputRequired(server, tool, requests);
        throw err;
    }
}
"""


#: How every direct-client TS helper reads a structured tool result.
#: Spliced into both :data:`ROTE_MCP_HELPER_TS` and
#: :data:`ROTE_MCP_WORKERS_HELPER_TS` so the two cannot drift; the
#: Python twin is ``rote.mcp._runtime_helper._result_payload``.
_FASTMCP_UNWRAP_TS = """/**
 * The tool's value from structured content. fastmcp servers wrap a
 * non-object return as {"result": ...} and mark it: newer releases in
 * _meta.fastmcp.wrap_result, older ones (2.x, 3.0) only with the
 * x-fastmcp-wrap-result flag on the tool's output schema. The wrapper is
 * removed only when marked, so a real object that happens to have a
 * single "result" key passes through. Same rule as the Python helper's
 * _result_payload (rote.mcp._runtime_helper); the schema is fetched only
 * for the one ambiguous shape, so other results cost no extra request.
 */
async function unwrapFastmcpResult(
    client: Client,
    tool: string,
    meta: Record<string, unknown> | undefined,
    structured: Record<string, unknown>,
): Promise<unknown> {
    const keys = Object.keys(structured);
    if (keys.length !== 1 || keys[0] !== "result") return structured;
    const fastmcpMeta = meta?.fastmcp as { wrap_result?: unknown } | undefined;
    if (fastmcpMeta?.wrap_result) return structured.result;
    let cursor: string | undefined;
    do {
        const page = await client.listTools(cursor ? { cursor } : undefined);
        const spec = page.tools.find((t) => t.name === tool);
        if (spec) {
            return spec.outputSchema?.["x-fastmcp-wrap-result"] ? structured.result : structured;
        }
        cursor = page.nextCursor;
    } while (cursor);
    return structured;
}
"""

#: How every TS MCP helper reads a tool result that has no structured
#: content: text blocks, by exactly the rules of the Python twin
#: ``rote.mcp._runtime_helper._result_payload``. Spliced into the Node,
#: Workers and binding helpers so none of them can drift from it.
_MCP_TEXT_PAYLOAD_TS = """/**
 * A tool's value from its text content, for servers that declare no
 * output schema (the TS SDK's usual shape) and return JSON as text.
 * Same rules as the Python helper's _result_payload: only blocks that
 * carry text count (image and audio blocks are skipped), each text is
 * JSON-parsed and kept verbatim when it is not JSON, one text block
 * yields its value, several yield a list in order, and none yields null.
 */
function textContentPayload(content: unknown): unknown {
    const blocks = Array.isArray(content) ? content : [];
    const texts = blocks
        .map((block) => (block as { text?: unknown } | null)?.text)
        .filter((text): text is string => typeof text === "string");
    const parse = (text: string): unknown => {
        try {
            return JSON.parse(text);
        } catch {
            return text;
        }
    };
    if (texts.length === 0) return null;
    return texts.length === 1 ? parse(texts[0]) : texts.map(parse);
}
"""

#: How a TS helper fills a registry header's ``${NAME}`` references: the
#: twin of ``rote.mcp._runtime_helper.expand_headers``, same rule and same
#: messages (tests/test_mcp_header_template_parity_e2e.py runs both on one
#: table). Only the Node helper reads registry headers; the Workers helper
#: authenticates from provisioned OAuth secrets and the binding helper
#: through the platform, so neither has a static header to fill.
_HEADER_TEMPLATE_TS = r"""/**
 * `headers` with every ${NAME} replaced by that variable's value from
 * `env`. Same rule as the Python helper's expand_headers: only ${NAME} is
 * a reference, each is replaced once and never expanded again, and the
 * text around it is kept. An unset or empty variable, or a value holding
 * a line break or NUL, throws RoteMcpConfigError naming it: a header is
 * never sent with an empty value.
 */
export function expandHeaders(
    server: string,
    headers: Record<string, string>,
    env: Record<string, string | undefined>,
): Record<string, string> {
    const out: Record<string, string> = {};
    for (const [name, template] of Object.entries(headers)) {
        out[name] = template.replace(/\$\{([A-Za-z_][A-Za-z0-9_]*)\}/g, (_ref, v: string) => {
            const value = env[v] ?? "";
            if (!value) {
                throw new RoteMcpConfigError(
                    `MCP server '${server}': header '${name}' needs ${v}, which is not set. ` +
                        `Set ${v} in the environment the run starts in (rote never sends a ` +
                        "header with an empty value). This is configuration, so the step is not " +
                        "retried.",
                );
            }
            if (/[\r\n\0]/.test(value)) {
                throw new RoteMcpConfigError(
                    `MCP server '${server}': header '${name}': ${v} holds a line break or NUL, ` +
                        "which no header value may carry. This is configuration, so the step is " +
                        "not retried.",
                );
            }
            return value;
        });
    }
    return out;
}
"""

#: The read-only-run gate for a direct-client TS helper: the TS twin of
#: ``rote.mcp._runtime_helper.write_refusal`` (and its predicate
#: ``tool_is_read_only``), spliced into the Node and Workers helpers.
_WRITE_REFUSAL_TS = """/** `raw` in the form two spellings of one endpoint share: lowercase
 * scheme and host, default port dropped, no trailing slash, no fragment.
 * Same rule as the Python helper's normalize_server_url. */
function normalizeServerUrl(raw: string): string {
    const u = new URL(raw.trim());
    const user = u.username ? `${u.username}${u.password ? `:${u.password}` : ""}@` : "";
    return `${u.protocol}//${user}${u.host}${u.pathname.replace(/\\/+$/, "")}${u.search}`;
}

/** Whether a stored login URL names `url`. False when the stored one
 * does not parse (`new URL` throws on a bad port or host). */
function sameServerUrl(stored: string, url: string): boolean {
    let normalized: string;
    try {
        normalized = normalizeServerUrl(stored);
    } catch {
        return false;
    }
    return normalized === normalizeServerUrl(url);
}

/**
 * Why a read-only run must not call `server.tool` at `url`, or null.
 * `rote run` sets ROTE_MCP_READ_ONLY=1 unless --allow-writes, and passes
 * the servers the user registered read-only as a JSON object in
 * ROTE_MCP_READ_ONLY_SERVERS, {name: registered url}. A tool may be
 * called when the server marks it readOnlyHint, or when its server was
 * registered read-only at the endpoint being called: ROTE_MCP_<SERVER>_URL
 * can point the name elsewhere, and the declaration does not cover that.
 * The same rule as the Python helper's write_refusal.
 */
async function writeRefusal(
    client: Client,
    server: string,
    url: string,
    tool: string,
    readOnly: unknown,
    declaredServers: unknown,
): Promise<string | null> {
    if (readOnly !== "1") return null;
    const declared = JSON.parse(String(declaredServers || "{}")) as Record<string, string>;
    const registered = declared[server];
    if (registered !== undefined && sameServerUrl(registered, url)) return null;
    let cursor: string | undefined;
    do {
        const page = await client.listTools(cursor ? { cursor } : undefined);
        const spec = page.tools.find((t) => t.name === tool);
        if (spec) {
            if (spec.annotations?.readOnlyHint === true) return null;
            break;
        }
        cursor = page.nextCursor;
    } while (cursor);
    return mayWrite(server, url, tool, registered);
}

function mayWrite(server: string, url: string, tool: string, registered: string | undefined) {
    const why =
        registered !== undefined
            ? `${server} is registered read-only at ${registered}, but this run calls it at ` +
              `${url}, which the declaration does not cover`
            : `${server} does not mark it readOnlyHint and is not registered read-only`;
    return (
        `this run is read-only, and ${server}.${tool} may write: ${why}. Pass ` +
        `--allow-writes to let the run write, or register the server with "rote mcp ` +
        `add ${server} <url> --read-only" if none of its tools write.`
    );
}

/**
 * Why a read-only run withholds a listed tool from an agent loop, or null.
 * The loop calls its tools through the agent's own runner, so the run
 * holds it to read-only calls by what it hands over, by writeRefusal's
 * rule: the server marks the tool readOnlyHint, or was registered
 * read-only at the endpoint being called. The same rule as the Python
 * helper's agent_tool_refusals.
 */
function agentToolRefusal(
    server: string,
    url: string,
    spec: { name: string; readOnlyHint?: boolean },
    readOnly: unknown,
    declaredServers: unknown,
): string | null {
    if (readOnly !== "1") return null;
    const declared = JSON.parse(String(declaredServers || "{}")) as Record<string, string>;
    const registered = declared[server];
    if (registered !== undefined && sameServerUrl(registered, url)) return null;
    if (spec.readOnlyHint === true) return null;
    return mayWrite(server, url, spec.name, registered);
}

/** A read-only loop left with none of its MCP tools does not start. */
function refuseWhenEveryToolWithheld(bound: number, withheld: Map<string, string>): void {
    if (bound === 0 && withheld.size > 0) {
        throw new RoteMcpConfigError(
            "this agent loop has no MCP tool left to call, so it does not start. " +
                [...withheld.values()].join(" "),
        );
    }
}
"""

#: Source of ``src/extracted/_roteMcp.ts`` — the Node-side twin of
#: ``rote.mcp._runtime_helper``. It reads the SAME registry and token
#: files the rote CLI writes (the documented cross-language contract in
#: docs/mcp-client.md), refreshes stale access tokens with a plain
#: refresh-token grant against the stored token_endpoint (no discovery,
#: no browser — deliberately NOT the SDK's authProvider, which insists
#: on running discovery and can silently fall through to a new
#: authorization flow), and persists rotated refresh tokens atomically
#: so the CLI and other processes see them. Node-only (fs); the
#: Cloudflare adapter must NOT emit this file.
ROTE_MCP_HELPER_TS = (
    """/**
 * MCP connection helper (generated by rote — do not edit; the source
 * of truth is rote.adapters._ts_common.ROTE_MCP_HELPER_TS).
 *
 * Mirrors the rote CLI's behavior exactly:
 * - Endpoint: ROTE_MCP_<SERVER>_URL env var > the rote registry
 *   (~/.config/rote/mcp.json) > the endpoint recorded in the pipeline.
 * - Auth: the rote token store (~/.local/share/rote/mcp-tokens/<server>.json,
 *   written by `rote mcp login`), refreshing stale access tokens via the
 *   OAuth refresh grant and writing rotated tokens back atomically; else
 *   static headers from the registry entry, each ${NAME} in them filled
 *   from the environment; else unauthenticated.
 * - Never interactive: anything that needs a human (no refresh path, a
 *   401 the refresh cannot fix) throws RoteMcpAuthNeeded — the emitted
 *   workflow parks durably on it until `rote mcp login <server>` (or a
 *   re-provisioned credential) releases it. A server asking for input
 *   mid-call throws RoteMcpInputRequired, which fails the step instead.
 * - Protocol: MCP 2026-07-28 when the server speaks it, else the 2025
 *   handshake (TS SDK v2, versionNegotiation "auto").
 */

import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
    Client,
    SdkHttpError,
    StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";

/**
 * The MCP server needs a human to (re)authenticate.
 *
 * Detect with isRoteMcpAuthNeeded(), never `instanceof`: durable runtimes
 * (DBOS, Inngest) serialize step errors across replay/process boundaries
 * and reconstruct plain Errors — class identity is lost, but `name` and
 * own enumerable properties survive.
 */
export class RoteMcpAuthNeeded extends Error {
    readonly server: string;
    readonly reason: string;

    constructor(server: string, reason: string) {
        super(
            `MCP server '${server}' needs (re)authentication — ${reason}. ` +
                `Run: rote mcp login ${server}`,
        );
        this.name = "RoteMcpAuthNeeded";
        this.server = server;
        this.reason = reason;
    }
}

/** True if a RoteMcpAuthNeeded hides anywhere in the error tree
 * (cause chains from step wrappers, `errors` arrays from retry
 * exhaustion / AggregateError). */
export function isRoteMcpAuthNeeded(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpAuthNeeded");
}

/**
 * The app is not configured to reach an MCP server (no endpoint).
 *
 * The configuration does not change between retry attempts, so emitted
 * steps fail at once on this instead of spending their retry budget. It
 * does not park either: the fix is setting the variable the message
 * names and starting again. Detect with isRoteMcpConfigError(), never
 * `instanceof`, for the same reason as RoteMcpAuthNeeded.
 */
export class RoteMcpConfigError extends Error {
    constructor(message: string) {
        super(message);
        this.name = "RoteMcpConfigError";
    }
}

/** True if a RoteMcpConfigError hides anywhere in the error tree. */
export function isRoteMcpConfigError(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpConfigError");
}

function errorTreeHas(err: unknown, name: string): boolean {
    let node: unknown = err;
    for (let depth = 0; node != null && depth < 16; depth++) {
        const e = node as { name?: unknown; errors?: unknown; cause?: unknown };
        if (e.name === name) return true;
        if (Array.isArray(e.errors) && e.errors.some((sub) => errorTreeHas(sub, name))) {
            return true;
        }
        node = e.cause;
    }
    return false;
}
__ROTE_TS_INPUT_REQUIRED__
interface TokenDoc {
    version?: number;
    server_url?: string;
    tokens: {
        access_token?: string;
        token_type?: string;
        expires_in?: number;
        refresh_token?: string;
        scope?: string;
    } | null;
    expires_at: number | null;
    client_info: { client_id?: string; client_secret?: string } | null;
    token_endpoint: string | null;
    /** Contract v2; absent in v1 files. Not needed to refresh. */
    issuer?: string | null;
}

interface RegistryEntry {
    url?: string;
    client_id?: string;
    client_secret?: string;
    headers?: Record<string, string>;
}

function registryServers(): Record<string, RegistryEntry> {
    const override = process.env.ROTE_MCP_CONFIG;
    // `||`, not `??`: an empty variable is unset, as in the Python helper.
    const base = process.env.XDG_CONFIG_HOME || path.join(os.homedir(), ".config");
    const file = override || path.join(base, "rote", "mcp.json");
    if (!fs.existsSync(file)) return {};
    const data = JSON.parse(fs.readFileSync(file, "utf-8")) as {
        servers?: Record<string, RegistryEntry>;
    };
    return data.servers ?? {};
}

function tokenDir(): string {
    const override = process.env.ROTE_MCP_TOKEN_DIR;
    if (override) return override;
    const base = process.env.XDG_DATA_HOME || path.join(os.homedir(), ".local", "share");
    return path.join(base, "rote", "mcp-tokens");
}

export function resolveUrl(server: string, pipelineUrl: string | null): string {
    const envUrl = process.env[`ROTE_MCP_${server.toUpperCase()}_URL`];
    if (envUrl) return envUrl;
    const entry = registryServers()[server];
    if (entry?.url) return entry.url;
    if (pipelineUrl) return pipelineUrl;
    throw new RoteMcpConfigError(
        `no endpoint for MCP server '${server}': set ROTE_MCP_${server.toUpperCase()}_URL, ` +
            `or register it with "rote mcp add ${server} <url>". ` +
            "This is configuration, so the step is not retried.",
    );
}

function readTokenDoc(server: string): TokenDoc | null {
    const file = path.join(tokenDir(), `${server}.json`);
    if (!fs.existsSync(file)) return null;
    return JSON.parse(fs.readFileSync(file, "utf-8")) as TokenDoc;
}

function writeTokenDoc(server: string, doc: TokenDoc): void {
    // Same discipline as the Python side: atomic replace, 0600. The CLI
    // and other workflows read this file concurrently.
    const dir = tokenDir();
    fs.mkdirSync(dir, { recursive: true });
    doc.version = doc.version ?? 1;
    const tmp = path.join(dir, `.${server}-${process.pid}-${Date.now()}.tmp`);
    fs.writeFileSync(tmp, JSON.stringify(doc, null, 2) + "\\n", { mode: 0o600 });
    fs.renameSync(tmp, path.join(dir, `${server}.json`));
}

async function refreshAccessToken(server: string, doc: TokenDoc): Promise<string> {
    const refreshToken = doc.tokens?.refresh_token;
    if (!refreshToken) {
        throw new RoteMcpAuthNeeded(
            server,
            "the access token is expired and no refresh token is stored",
        );
    }
    if (!doc.token_endpoint) {
        throw new RoteMcpAuthNeeded(
            server,
            "the token store has no token_endpoint (written by rote mcp login)",
        );
    }
    // id and secret from ONE source: the client the login stored, else the
    // registry's pre-registered one. Mixing them would send the registry's
    // secret with a dynamically registered client's id, to whichever server
    // issued that id.
    const entry = registryServers()[server];
    const client = doc.client_info?.client_id ? doc.client_info : entry;
    const clientId = client?.client_id;
    const clientSecret = client?.client_secret;
    if (!clientId) {
        throw new RoteMcpAuthNeeded(server, "no client_id is stored for the refresh grant");
    }
    const body = new URLSearchParams({
        grant_type: "refresh_token",
        refresh_token: refreshToken,
        client_id: clientId,
    });
    if (clientSecret) body.set("client_secret", clientSecret);
    const response = await fetch(doc.token_endpoint, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString(),
    });
    if (!response.ok) {
        throw new RoteMcpAuthNeeded(server, `the refresh grant failed (${response.status})`);
    }
    const granted = (await response.json()) as {
        access_token: string;
        expires_in?: number;
        refresh_token?: string;
        token_type?: string;
        scope?: string;
    };
    // Persist the rotated credentials: some servers rotate the refresh
    // token on every use — losing the new one strands every consumer.
    doc.tokens = {
        ...doc.tokens,
        access_token: granted.access_token,
        token_type: granted.token_type ?? doc.tokens?.token_type ?? "Bearer",
        expires_in: granted.expires_in,
        refresh_token: granted.refresh_token ?? refreshToken,
        scope: granted.scope ?? doc.tokens?.scope,
    };
    doc.expires_at =
        granted.expires_in != null ? Date.now() / 1000 + granted.expires_in : null;
    writeTokenDoc(server, doc);
    return granted.access_token;
}

__HEADER_TEMPLATE_TS__
/** Currently-valid auth headers for `server`, or null (unauthenticated). */
export async function freshHeaders(
    server: string,
    url: string,
    forceRefresh = false,
): Promise<Record<string, string> | null> {
    const entry = registryServers()[server];
    if (entry?.headers && Object.keys(entry.headers).length > 0) {
        return expandHeaders(server, entry.headers, process.env);
    }
    const doc = readTokenDoc(server);
    const access = doc?.tokens?.access_token;
    if (!doc || !access) return null;
    // The file is keyed by server name, and the name may now point at a
    // new endpoint: the old endpoint's bearer token must not go there. A
    // stored URL that does not parse belongs to no endpoint either.
    if (doc.server_url && !sameServerUrl(doc.server_url, url)) {
        throw new RoteMcpAuthNeeded(
            server,
            `the stored login is for ${doc.server_url}, not ${url}`,
        );
    }
    const staleAt = doc.expires_at != null ? doc.expires_at - 60 : null;
    const isStale = forceRefresh || (staleAt != null && Date.now() / 1000 >= staleAt);
    const token = isStale ? await refreshAccessToken(server, doc) : access;
    return { Authorization: `Bearer ${token}` };
}

/**
 * Run `fn` against a connected, authenticated MCP session.
 *
 * Every operation shares one auth story: try with current credentials,
 * and on a 401 (revoked or expired-early token) refresh once and retry
 * on a fresh transport. Anything a refresh cannot fix becomes
 * RoteMcpAuthNeeded so the workflow parks instead of failing.
 */
async function withMcpSession<T>(
    server: string,
    pipelineUrl: string | null,
    fn: (client: Client) => Promise<T>,
): Promise<T> {
    const url = resolveUrl(server, pipelineUrl);

    const attempt = async (headers: Record<string, string> | null) => {
        const client = __ROTE_TS_MCP_CLIENT__;
        const transport = new StreamableHTTPClientTransport(new URL(url), {
            requestInit: headers ? { headers } : undefined,
        });
        try {
            await client.connect(transport);
            return await fn(client);
        } finally {
            await client.close().catch(() => undefined);
        }
    };

    try {
        return await attempt(await freshHeaders(server, url));
    } catch (err) {
        if (!isUnauthorized(err)) throw err;
        if (!readTokenDoc(server)?.tokens?.refresh_token) {
            throw new RoteMcpAuthNeeded(server, "the server returned 401 Unauthorized");
        }
        try {
            return await attempt(await freshHeaders(server, url, true));
        } catch (retryErr) {
            if (isUnauthorized(retryErr)) {
                throw new RoteMcpAuthNeeded(
                    server,
                    "the server returned 401 even after a token refresh",
                );
            }
            throw retryErr;
        }
    }
}

__FASTMCP_UNWRAP_TS__

__WRITE_REFUSAL_TS__
__ROTE_TS_INPUT_REQUIRED_MAPPING__
__MCP_TEXT_PAYLOAD_TS__
/**
 * Call one tool on an MCP server, authenticated from the rote credential
 * store. On a 401 (revoked/expired-early token) the call refreshes once
 * and retries with a fresh transport. Returns the tool's JSON value: an
 * object usually, but a wrapped fastmcp list or scalar comes back as
 * itself.
 */
export async function callMcpTool(
    server: string,
    pipelineUrl: string | null,
    tool: string,
    args: Record<string, unknown>,
): Promise<unknown> {
    return withMcpSession(server, pipelineUrl, async (client) => {
        const refusal = await writeRefusal(
            client,
            server,
            resolveUrl(server, pipelineUrl),
            tool,
            process.env.ROTE_MCP_READ_ONLY,
            process.env.ROTE_MCP_READ_ONLY_SERVERS,
        );
        if (refusal) throw new RoteMcpConfigError(refusal);
        const result = await callToolUnattended(client, server, tool, args);
        if (result.isError) {
            throw new Error(
                `MCP tool '${tool}' on '${server}' returned an error: ` +
                    JSON.stringify(result.content),
            );
        }
        if (result.structuredContent) {
            return unwrapFastmcpResult(
                client,
                tool,
                result._meta,
                result.structuredContent as Record<string, unknown>,
            );
        }
        return textContentPayload(result.content);
    });
}

/** One tool as the server advertises it. */
export interface McpToolSpec {
    name: string;
    description: string;
    inputSchema: Record<string, unknown>;
    /** The server's annotation: true only when it marks the tool read-only. */
    readOnlyHint?: boolean;
}

/**
 * Every tool `server` advertises, with the JSON Schema it declares.
 *
 * An agent_loop names bare tools; the schema the model needs to call one
 * correctly lives on the server, not in the IR. Fetching it here means
 * the agent's tool contract is always the server's current contract —
 * it cannot go stale the way a schema copied into the pipeline would.
 */
export async function listMcpTools(
    server: string,
    pipelineUrl: string | null,
): Promise<McpToolSpec[]> {
    return withMcpSession(server, pipelineUrl, async (client) => {
        const { tools } = await client.listTools();
        return tools.map((tool) => ({
            name: tool.name,
            description: tool.description ?? "",
            inputSchema: (tool.inputSchema ?? {
                type: "object",
                properties: {},
            }) as Record<string, unknown>,
            readOnlyHint: tool.annotations?.readOnlyHint === true,
        }));
    });
}

/**
 * What an agent loop is handed: its bound tools, and the declared tools a
 * read-only run withheld because they may write ({name: why}), which the
 * loop's instructions name so it reports them as not done.
 */
export interface AgentToolBinding {
    tools: BoundMcpTool[];
    withheld: Record<string, string>;
}

/** A tool bound to a callable — structurally a BoundTool for the agent loop. */
export interface BoundMcpTool {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
    run: (args: Record<string, unknown>) => Promise<unknown>;
}

/**
 * Candidate servers for tool discovery: every server the pipeline knows
 * about, plus every server registered locally.
 *
 * Over-wiring is safe *because* the declared tool list is the real
 * constraint — the agent can only call what the IR named. ROTE_MCP_SERVERS
 * replaces the whole list when an operator needs to point a loop somewhere
 * the pipeline never mentioned.
 */
function agentServerNames(declared: string[]): string[] {
    const override = process.env.ROTE_MCP_SERVERS;
    if (override) {
        return override
            .split(",")
            .map((name) => name.trim())
            .filter(Boolean);
    }
    const names = new Set(declared);
    for (const name of Object.keys(registryServers())) names.add(name);
    return [...names].sort();
}

/**
 * Bind the tools an agent_loop declared to callables the loop can invoke.
 *
 * The IR names tools without servers (one loop may reach several, and an
 * MCPBinding is a single server/tool pair), so discovery walks every
 * candidate server and keeps what matches the declared names.
 *
 * Discovery is best-effort per server: a server that is down or
 * unauthenticated is not necessarily one this loop needed, so it is
 * recorded rather than thrown. A declared tool that no reachable server
 * provides IS fatal — and when an auth failure is the plausible reason,
 * that failure is rethrown so the workflow parks durably and
 * `rote mcp login` can release it, rather than dying with a misleading
 * "no server provides this tool".
 */
export async function bindAgentTools(
    allowed: string[],
    declaredServers: string[],
    serverUrls: Record<string, string | null> = {},
    toolServers: Record<string, string> = {},
): Promise<AgentToolBinding> {
    const wanted = new Set(allowed);
    const bound = new Map<string, BoundMcpTool>();
    const withheld = new Map<string, string>();
    const failures: unknown[] = [];

    for (const server of agentServerNames(declaredServers)) {
        const url = serverUrls[server] ?? null;
        let specs: McpToolSpec[];
        try {
            specs = await listMcpTools(server, url);
        } catch (err) {
            failures.push(err);
            continue;
        }
        for (const spec of specs) {
            if (!wanted.has(spec.name) || bound.has(spec.name)) continue;
            // A tool the IR resolved to a server binds ONLY from that
            // server: two servers exporting the same tool name is exactly
            // the case an allowlist cannot disambiguate, and silently
            // taking whichever answered first is how a loop ends up
            // talking to the wrong endpoint. Unresolved tools keep the
            // first-wins fallback — there is nothing better to go on.
            const pinned = toolServers[spec.name];
            if (pinned !== undefined && pinned !== server) continue;
            const refusal = agentToolRefusal(
                server,
                resolveUrl(server, url),
                spec,
                process.env.ROTE_MCP_READ_ONLY,
                process.env.ROTE_MCP_READ_ONLY_SERVERS,
            );
            if (refusal !== null) {
                withheld.set(spec.name, refusal);
                continue;
            }
            bound.set(spec.name, {
                name: spec.name,
                description: spec.description,
                parameters: spec.inputSchema,
                run: (args) => callMcpTool(server, url, spec.name, args),
            });
        }
    }

    refuseWhenEveryToolWithheld(bound.size, withheld);
    const missing = allowed.filter((name) => !bound.has(name) && !withheld.has(name));
    if (missing.length > 0) {
        const authFailure = failures.find((err) => isRoteMcpAuthNeeded(err));
        if (authFailure) throw authFailure;
        const detail = failures
            .map((err) => (err instanceof Error ? err.message : String(err)))
            .join("; ");
        const message =
            `agent tools not provided by any reachable MCP server: ${missing.join(", ")}` +
            (detail ? ` (unreachable: ${detail})` : "");
        // A server with no endpoint stays unreachable on every attempt, so
        // when that explains the gap the step must not spend its retries.
        if (failures.some((err) => isRoteMcpConfigError(err))) {
            throw new RoteMcpConfigError(message);
        }
        throw new Error(message);
    }
    return { tools: [...bound.values()], withheld: Object.fromEntries(withheld) };
}

function isUnauthorized(err: unknown): boolean {
    // SDK v2 reports every non-2xx answer, the version probe's included,
    // as SdkHttpError with the HTTP status. (v1's StreamableHTTPError
    // carried it as `code`; v2's `code` is an SdkErrorCode string.)
    return err instanceof SdkHttpError
        ? err.status === 401
        : /\\b401\\b|[Uu]nauthorized/.test(String(err));
}
""".replace("__ROTE_TS_INPUT_REQUIRED__", _TS_INPUT_REQUIRED)
    .replace("__ROTE_TS_INPUT_REQUIRED_MAPPING__", _TS_INPUT_REQUIRED_MAPPING)
    .replace("__ROTE_TS_MCP_CLIENT__", _TS_MCP_CLIENT_CONSTRUCTION)
    .replace("__FASTMCP_UNWRAP_TS__", _FASTMCP_UNWRAP_TS)
    .replace("__WRITE_REFUSAL_TS__", _WRITE_REFUSAL_TS)
    .replace("__MCP_TEXT_PAYLOAD_TS__", _MCP_TEXT_PAYLOAD_TS)
    .replace("__HEADER_TEMPLATE_TS__", _HEADER_TEMPLATE_TS)
)


def mcp_args_ts_line(node: Node) -> str:
    """``const args = ...`` for an MCP-bound step (see ``mcp_tool_arguments``)."""
    sources = mcp_tool_arguments(node)
    if sources is None:
        return "    const args = payload; // tool arg names match the threaded payload keys"
    items = ", ".join(
        f"{json.dumps(tool_arg)}: "
        # A constant and a literal are both fixed values: JSON, which is a
        # valid, fully escaped TS literal, never spliced (invariant #7).
        + (
            json.dumps(value)
            if origin in ("constant", "literal")
            else f"payload[{json.dumps(value)}]"
        )
        for tool_arg, origin, value in sources
    )
    return f"    const args = {{ {items} }};"


def emit_mcp_call_module(node: Node, *, generated_by: str) -> str:
    """Emit ``src/extracted/<id>.ts`` as a WORKING MCP-backed call.

    Same module path and exported function name as the stub it replaces,
    so the workflow's imports and step registrations are unchanged — only
    the body differs. Auth and endpoint resolution live in the emitted
    ``_roteMcp`` helper (see :data:`ROTE_MCP_HELPER_TS`).
    """
    binding = node.mcp
    assert binding is not None
    fn_name = _to_camel_case(node.id)
    desc_first = safe_block_comment_line(node.description, fallback=node.id)
    url_literal = json.dumps(binding.url) if binding.url is not None else "null"
    args_line = mcp_args_ts_line(node)
    mandatory_lines = (
        [
            " *",
            " * MANDATORY: this node was marked mandatory in the source skill.",
            " * The workflow always calls it; do not make it conditional.",
        ]
        if node.mandatory
        else []
    )
    lines = [
        "/**",
        f" * MCP-backed {node.kind.value}: {node.id}",
        " *",
        f" * {desc_first}",
        " *",
        f" * Auto-generated by {generated_by}: invokes tool {binding.tool!r} on MCP",
        f" * server {binding.server!r} over Streamable HTTP, authenticated from the",
        f" * rote credential store (`rote mcp login {binding.server}`). Swap to a",
        " * direct vendor-SDK call with `rote emit --backend api`.",
        *mandatory_lines,
        " */",
        "",
        'import { callMcpTool } from "./_roteMcp";',
        "",
        f"export async function {fn_name}(input: unknown): Promise<Record<string, unknown>> {{",
        "    const payload = (input ?? {}) as Record<string, unknown>;",
        args_line,
        "    // The tool's JSON value; the workflow indexes it by the IR's",
        "    // declared output keys, so the step keeps its object type.",
        f"    return (await callMcpTool({json.dumps(binding.server)}, {url_literal}, "
        f"{json.dumps(binding.tool)}, args)) as Record<string, unknown>;",
        "}",
        "",
    ]
    return "\n".join(lines)


#: Source of the Cloudflare Workers MCP helper. Workers have no
#: filesystem and no subprocess, so the rote token store cannot be
#: read at runtime — credentials are PROVISIONED instead:
#: ``rote mcp export <server>`` turns a completed ``rote mcp login``
#: into Worker secrets (refresh token, client id/secret, token
#: endpoint), the emitted code refreshes access tokens at runtime, and
#: rotated refresh tokens persist to the ``ROTE_MCP_TOKENS`` KV binding
#: (in-memory fallback per isolate when KV is absent — fine for
#: servers that don't rotate refresh tokens; the README says which).
ROTE_MCP_WORKERS_HELPER_TS = (
    """/**
 * MCP connection helper for Cloudflare Workers (generated by rote — do
 * not edit; the source of truth is
 * rote.adapters._ts_common.ROTE_MCP_WORKERS_HELPER_TS).
 *
 * Credentials come from Worker secrets provisioned by
 * `rote mcp export <server>` (see README):
 *   ROTE_MCP_<SERVER>_REFRESH_TOKEN / _CLIENT_ID / _CLIENT_SECRET? /
 *   _TOKEN_ENDPOINT / _URL?
 * Access tokens are minted at runtime via the OAuth refresh grant and
 * cached — with rotated refresh tokens — in the ROTE_MCP_TOKENS KV
 * namespace, so every isolate sees the latest credentials.
 *
 * Protocol: MCP 2026-07-28 when the server speaks it, else the 2025
 * handshake (TS SDK v2, versionNegotiation "auto"). A server asking for
 * input mid-call throws RoteMcpInputRequired, which fails the step.
 */

import {
    Client,
    SdkHttpError,
    StreamableHTTPClientTransport,
} from "@modelcontextprotocol/client";

export interface RoteMcpEnv {
    ROTE_MCP_TOKENS?: KVNamespace;
    [key: string]: unknown;
}

/**
 * The MCP server needs re-provisioned credentials (Workers cannot run an
 * interactive login — the fix is `rote mcp login` + `rote mcp export` +
 * re-uploading the secrets). Detect with isRoteMcpAuthNeeded(), never
 * `instanceof`: Workflows serialize errors across hibernation and replay
 * boundaries — class identity is lost, `name` survives.
 */
export class RoteMcpAuthNeeded extends Error {
    readonly server: string;
    readonly reason: string;

    constructor(server: string, reason: string) {
        super(
            `MCP server '${server}' needs (re)authentication — ${reason}. ` +
                `Re-provision with: rote mcp login ${server} && rote mcp export ${server}`,
        );
        this.name = "RoteMcpAuthNeeded";
        this.server = server;
        this.reason = reason;
    }
}

/** True if a RoteMcpAuthNeeded hides anywhere in the error tree. */
export function isRoteMcpAuthNeeded(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpAuthNeeded");
}

/**
 * The app is not configured to reach an MCP server (no endpoint).
 *
 * The configuration does not change between retry attempts, so emitted
 * steps fail at once on this instead of spending their retry budget. It
 * does not park either: the fix is setting the variable the message
 * names and starting again. Detect with isRoteMcpConfigError(), never
 * `instanceof`, for the same reason as RoteMcpAuthNeeded.
 */
export class RoteMcpConfigError extends Error {
    constructor(message: string) {
        super(message);
        this.name = "RoteMcpConfigError";
    }
}

/** True if a RoteMcpConfigError hides anywhere in the error tree. */
export function isRoteMcpConfigError(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpConfigError");
}

function errorTreeHas(err: unknown, name: string): boolean {
    let node: unknown = err;
    for (let depth = 0; node != null && depth < 16; depth++) {
        const e = node as { name?: unknown; errors?: unknown; cause?: unknown };
        if (e.name === name) return true;
        if (Array.isArray(e.errors) && e.errors.some((sub) => errorTreeHas(sub, name))) {
            return true;
        }
        node = e.cause;
    }
    return false;
}
__ROTE_TS_INPUT_REQUIRED__
// Concrete JSON types: Cloudflare's step.do constrains callback returns to
// Rpc.Serializable, which `unknown` members do not satisfy — a recursive
// concrete JSON shape does (same reason emitted stubs are Promise<never>).
export type JsonValue = string | number | boolean | null | JsonValue[] | JsonObject;
export type JsonObject = { [key: string]: JsonValue };

interface TokenState {
    access_token: string;
    expires_at: number | null;
    refresh_token?: string;
}

/** Per-isolate fallback cache when no KV binding is configured. */
const memoryCache = new Map<string, TokenState>();

function secret(env: RoteMcpEnv, server: string, suffix: string): string | undefined {
    const value = env[`ROTE_MCP_${server.toUpperCase()}_${suffix}`];
    return typeof value === "string" && value.length > 0 ? value : undefined;
}

export function resolveUrl(
    env: RoteMcpEnv,
    server: string,
    pipelineUrl: string | null,
): string {
    const bound = secret(env, server, "URL") ?? pipelineUrl;
    if (bound) return bound;
    throw new RoteMcpConfigError(
        `no endpoint for MCP server '${server}': set the ` +
            `ROTE_MCP_${server.toUpperCase()}_URL variable (wrangler.jsonc vars, .dev.vars, ` +
            "or a secret). This is configuration, so the step is not retried.",
    );
}

async function readState(env: RoteMcpEnv, server: string): Promise<TokenState | null> {
    if (env.ROTE_MCP_TOKENS) {
        return (await env.ROTE_MCP_TOKENS.get(`mcp-token:${server}`, "json")) as
            | TokenState
            | null;
    }
    return memoryCache.get(server) ?? null;
}

async function writeState(env: RoteMcpEnv, server: string, state: TokenState): Promise<void> {
    if (env.ROTE_MCP_TOKENS) {
        await env.ROTE_MCP_TOKENS.put(`mcp-token:${server}`, JSON.stringify(state));
    } else {
        memoryCache.set(server, state);
    }
}

async function refreshAccessToken(env: RoteMcpEnv, server: string): Promise<string> {
    const state = await readState(env, server);
    // A rotated refresh token in KV supersedes the provisioned secret.
    const refreshToken = state?.refresh_token ?? secret(env, server, "REFRESH_TOKEN");
    const tokenEndpoint = secret(env, server, "TOKEN_ENDPOINT");
    const clientId = secret(env, server, "CLIENT_ID");
    const upper = server.toUpperCase();
    if (!refreshToken || !tokenEndpoint || !clientId) {
        throw new RoteMcpAuthNeeded(
            server,
            `the ROTE_MCP_${upper}_* secrets are not provisioned (wrangler secret bulk)`,
        );
    }
    const body = new URLSearchParams({
        grant_type: "refresh_token",
        refresh_token: refreshToken,
        client_id: clientId,
    });
    const clientSecret = secret(env, server, "CLIENT_SECRET");
    if (clientSecret) body.set("client_secret", clientSecret);
    const response = await fetch(tokenEndpoint, {
        method: "POST",
        headers: { "Content-Type": "application/x-www-form-urlencoded" },
        body: body.toString(),
    });
    if (!response.ok) {
        throw new RoteMcpAuthNeeded(
            server,
            `the refresh grant failed (${response.status}) — the provisioned ` +
                `refresh token may be revoked`,
        );
    }
    const granted = (await response.json()) as {
        access_token: string;
        expires_in?: number;
        refresh_token?: string;
    };
    await writeState(env, server, {
        access_token: granted.access_token,
        expires_at:
            granted.expires_in != null ? Date.now() / 1000 + granted.expires_in : null,
        // Persist rotation — losing a rotated refresh token strands the Worker.
        refresh_token: granted.refresh_token ?? refreshToken,
    });
    return granted.access_token;
}

async function accessToken(
    env: RoteMcpEnv,
    server: string,
    forceRefresh: boolean,
): Promise<string> {
    if (!forceRefresh) {
        const state = await readState(env, server);
        if (
            state?.access_token &&
            (state.expires_at == null || Date.now() / 1000 < state.expires_at - 60)
        ) {
            return state.access_token;
        }
    }
    return refreshAccessToken(env, server);
}

/**
 * Run `fn` against a connected, authenticated MCP session.
 *
 * Every operation shares one auth story: try with the cached token, and
 * on a 401 refresh once and retry on a fresh transport. Anything a
 * refresh cannot fix becomes RoteMcpAuthNeeded so the instance parks.
 */
async function withMcpSession<T>(
    env: RoteMcpEnv,
    server: string,
    pipelineUrl: string | null,
    fn: (client: Client) => Promise<T>,
): Promise<T> {
    const url = resolveUrl(env, server, pipelineUrl);

    const attempt = async (token: string) => {
        const client = __ROTE_TS_MCP_CLIENT__;
        const transport = new StreamableHTTPClientTransport(new URL(url), {
            requestInit: { headers: { Authorization: `Bearer ${token}` } },
        });
        try {
            await client.connect(transport);
            return await fn(client);
        } finally {
            await client.close().catch(() => undefined);
        }
    };

    try {
        return await attempt(await accessToken(env, server, false));
    } catch (err) {
        if (!isUnauthorizedWorkers(err)) throw err;
        try {
            return await attempt(await accessToken(env, server, true));
        } catch (retryErr) {
            if (isUnauthorizedWorkers(retryErr)) {
                throw new RoteMcpAuthNeeded(
                    server,
                    "the server returned 401 even after a token refresh",
                );
            }
            throw retryErr;
        }
    }
}

__FASTMCP_UNWRAP_TS__

__WRITE_REFUSAL_TS__
__ROTE_TS_INPUT_REQUIRED_MAPPING__
__MCP_TEXT_PAYLOAD_TS__
/**
 * Call one tool on an MCP server, authenticated from provisioned Worker
 * secrets + KV-cached tokens. Retries once with a forced refresh on 401.
 * Returns the tool's JSON value (a wrapped fastmcp list or scalar comes
 * back as itself).
 */
export async function callMcpTool(
    env: RoteMcpEnv,
    server: string,
    pipelineUrl: string | null,
    tool: string,
    args: Record<string, unknown>,
): Promise<JsonValue> {
    return withMcpSession(env, server, pipelineUrl, async (client) => {
        const refusal = await writeRefusal(
            client,
            server,
            resolveUrl(env, server, pipelineUrl),
            tool,
            env.ROTE_MCP_READ_ONLY,
            env.ROTE_MCP_READ_ONLY_SERVERS,
        );
        if (refusal) throw new RoteMcpConfigError(refusal);
        const result = await callToolUnattended(client, server, tool, args);
        if (result.isError) {
            throw new Error(
                `MCP tool '${tool}' on '${server}' returned an error: ` +
                    JSON.stringify(result.content),
            );
        }
        if (result.structuredContent) {
            return (await unwrapFastmcpResult(
                client,
                tool,
                result._meta,
                result.structuredContent as Record<string, unknown>,
            )) as JsonValue;
        }
        return textContentPayload(result.content) as JsonValue;
    });
}

/** One tool as the server advertises it. */
export interface McpToolSpec {
    name: string;
    description: string;
    inputSchema: Record<string, unknown>;
    /** The server's annotation: true only when it marks the tool read-only. */
    readOnlyHint?: boolean;
}

/**
 * Every tool `server` advertises, with the JSON Schema it declares.
 *
 * An agent_loop names bare tools; the schema the model needs to call one
 * correctly lives on the server, not in the IR. Fetching it here means
 * the agent's tool contract is always the server's current contract —
 * it cannot go stale the way a schema copied into the pipeline would.
 */
export async function listMcpTools(
    env: RoteMcpEnv,
    server: string,
    pipelineUrl: string | null,
): Promise<McpToolSpec[]> {
    return withMcpSession(env, server, pipelineUrl, async (client) => {
        const { tools } = await client.listTools();
        return tools.map((tool) => ({
            name: tool.name,
            description: tool.description ?? "",
            inputSchema: (tool.inputSchema ?? {
                type: "object",
                properties: {},
            }) as Record<string, unknown>,
            readOnlyHint: tool.annotations?.readOnlyHint === true,
        }));
    });
}

/**
 * What an agent loop is handed: its bound tools, and the declared tools a
 * read-only run withheld because they may write ({name: why}), which the
 * loop's instructions name so it reports them as not done.
 */
export interface AgentToolBinding {
    tools: BoundMcpTool[];
    withheld: Record<string, string>;
}

/** A tool bound to a callable — structurally a BoundTool for the agent loop. */
export interface BoundMcpTool {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
    run: (args: Record<string, unknown>) => Promise<JsonValue>;
}

/**
 * Candidate servers for tool discovery.
 *
 * Unlike the Node runtimes there is no registry file to enumerate here —
 * a Worker's servers are whatever the pipeline declared at emit time,
 * with their credentials provisioned as secrets under those names. The
 * ROTE_MCP_SERVERS variable replaces the list wholesale when an operator
 * needs to point a loop somewhere the pipeline never mentioned.
 */
function agentServerNames(env: RoteMcpEnv, declared: string[]): string[] {
    const override = env.ROTE_MCP_SERVERS;
    if (typeof override === "string" && override.length > 0) {
        return override
            .split(",")
            .map((name) => name.trim())
            .filter(Boolean);
    }
    return [...new Set(declared)].sort();
}

/**
 * Bind the tools an agent_loop declared to callables the loop can invoke.
 *
 * Same contract as the Node helper's: discovery is best-effort per server
 * (a server that is down may not be one this loop needed), a declared tool
 * no reachable server provides is fatal, and an auth failure that plausibly
 * explains the gap is rethrown so the Workflow parks on it instead of
 * failing with a misleading "no server provides this tool".
 */
export async function bindAgentTools(
    env: RoteMcpEnv,
    allowed: string[],
    declaredServers: string[],
    serverUrls: Record<string, string | null> = {},
    toolServers: Record<string, string> = {},
): Promise<AgentToolBinding> {
    const wanted = new Set(allowed);
    const bound = new Map<string, BoundMcpTool>();
    const withheld = new Map<string, string>();
    const failures: unknown[] = [];

    for (const server of agentServerNames(env, declaredServers)) {
        const url = serverUrls[server] ?? null;
        let specs: McpToolSpec[];
        try {
            specs = await listMcpTools(env, server, url);
        } catch (err) {
            failures.push(err);
            continue;
        }
        for (const spec of specs) {
            if (!wanted.has(spec.name) || bound.has(spec.name)) continue;
            // Resolved tools bind only from their own server — see the
            // Node helper's twin for why first-wins is not good enough.
            const pinned = toolServers[spec.name];
            if (pinned !== undefined && pinned !== server) continue;
            const refusal = agentToolRefusal(
                server,
                resolveUrl(env, server, url),
                spec,
                env.ROTE_MCP_READ_ONLY,
                env.ROTE_MCP_READ_ONLY_SERVERS,
            );
            if (refusal !== null) {
                withheld.set(spec.name, refusal);
                continue;
            }
            bound.set(spec.name, {
                name: spec.name,
                description: spec.description,
                parameters: spec.inputSchema,
                run: (args) => callMcpTool(env, server, url, spec.name, args),
            });
        }
    }

    refuseWhenEveryToolWithheld(bound.size, withheld);
    const missing = allowed.filter((name) => !bound.has(name) && !withheld.has(name));
    if (missing.length > 0) {
        const authFailure = failures.find((err) => isRoteMcpAuthNeeded(err));
        if (authFailure) throw authFailure;
        const detail = failures
            .map((err) => (err instanceof Error ? err.message : String(err)))
            .join("; ");
        const message =
            `agent tools not provided by any reachable MCP server: ${missing.join(", ")}` +
            (detail ? ` (unreachable: ${detail})` : "");
        // A server with no endpoint stays unreachable on every attempt, so
        // when that explains the gap the step must not spend its retries.
        if (failures.some((err) => isRoteMcpConfigError(err))) {
            throw new RoteMcpConfigError(message);
        }
        throw new Error(message);
    }
    return { tools: [...bound.values()], withheld: Object.fromEntries(withheld) };
}

function isUnauthorizedWorkers(err: unknown): boolean {
    // See the Node helper: SDK v2 carries the HTTP status on SdkHttpError.
    return err instanceof SdkHttpError
        ? err.status === 401
        : /\\b401\\b|[Uu]nauthorized/.test(String(err));
}
""".replace("__ROTE_TS_INPUT_REQUIRED__", _TS_INPUT_REQUIRED)
    .replace("__ROTE_TS_INPUT_REQUIRED_MAPPING__", _TS_INPUT_REQUIRED_MAPPING)
    .replace("__ROTE_TS_MCP_CLIENT__", _TS_MCP_CLIENT_CONSTRUCTION)
    .replace("__FASTMCP_UNWRAP_TS__", _FASTMCP_UNWRAP_TS)
    .replace("__WRITE_REFUSAL_TS__", _WRITE_REFUSAL_TS)
    .replace("__MCP_TEXT_PAYLOAD_TS__", _MCP_TEXT_PAYLOAD_TS)
)


def emit_workers_mcp_call_module(
    node: Node, *, generated_by: str, mcp_client: str = "direct"
) -> str:
    """Emit ``src/extracted/<id>.ts`` as a working Workers MCP call.

    Same module path and function name as the stub, but the function
    takes ``env`` (the workflow passes ``this.env``) — Workers
    credentials live on the environment, not a filesystem.
    """
    binding = node.mcp
    assert binding is not None
    fn_name = _to_camel_case(node.id)
    desc_first = safe_block_comment_line(node.description, fallback=node.id)
    url_literal = json.dumps(binding.url) if binding.url is not None else "null"
    args_line = mcp_args_ts_line(node)
    mandatory_lines = (
        [
            " *",
            " * MANDATORY: this node was marked mandatory in the source skill.",
            " * The workflow always calls it; do not make it conditional.",
        ]
        if node.mandatory
        else []
    )
    lines = [
        "/**",
        f" * MCP-backed {node.kind.value}: {node.id}",
        " *",
        f" * {desc_first}",
        " *",
        f" * Auto-generated by {generated_by}: invokes tool {binding.tool!r} on MCP",
        # The provisioning sentence has to match the helper this build
        # actually emitted. Binding mode reads no per-server secrets at
        # all, and this header is the file an operator opens when a call
        # fails, so naming the wrong mechanism sends them to configure
        # secrets nothing will ever read.
        *(
            [
                f" * server {binding.server!r} through the platform's ROTE_MCP service",
                " * binding. The platform provisions the connection; this build reads",
                " * no per-server secrets.",
            ]
            if mcp_client == "binding"
            else [
                f" * server {binding.server!r} over Streamable HTTP, authenticated from",
                f" * Worker secrets provisioned by `rote mcp export {binding.server}`.",
            ]
        ),
        " * Swap to a direct vendor-SDK call with `rote emit --backend api`.",
        *mandatory_lines,
        " */",
        "",
        'import { callMcpTool, type RoteMcpEnv } from "./_roteMcp";',
        "",
        "// Declared Promise<never> for the same reason emitted stubs are:",
        "// step.do constrains callback returns to Rpc.Serializable, which",
        "// arbitrary JSON cannot express without blowing up type",
        "// instantiation. The runtime value is the tool's JSON result; the",
        "// workflow reads fields through its usual `as Record<...>` casts.",
        f"export async function {fn_name}(",
        "    input: unknown,",
        "    env: unknown, // the workflow's Env; cast below (RoteMcpEnv needs an index signature)",
        "): Promise<never> {",
        "    const payload = (input ?? {}) as Record<string, unknown>;",
        args_line,
        f"    return (await callMcpTool(env as RoteMcpEnv, {json.dumps(binding.server)}, "
        f"{url_literal}, {json.dumps(binding.tool)}, args)) as never;",
        "}",
        "",
    ]
    return "\n".join(lines)


#: Source of the BINDING variant of ``src/extracted/_roteMcp.ts`` —
#: emitted when the Cloudflare adapter runs with ``mcp_client="binding"``.
#: Same exported surface as :data:`ROTE_MCP_WORKERS_HELPER_TS` (the node
#: modules and agent loops import both identically), but every operation
#: is delegated to a platform-provisioned ``ROTE_MCP`` service binding:
#: no token store, no OAuth refresh, no per-server secrets, and no MCP
#: SDK dependency. Every proxy call carries a signed caller-auth object
#: built from dispatcher-injected env vars (``ROTE_TENANT_ID`` /
#: ``ROTE_PIPELINE`` / ``ROTE_RUN_ID`` / ``ROTE_MCP_SIG``) so tenant
#: isolates cannot impersonate each other. The platform proxy signals a
#: credential problem with a plain Error whose message starts with
#: ``ROTE_MCP_AUTH_NEEDED:`` (RPC boundaries strip class identity, so
#: the signal rides in the message); the helper rethrows that as
#: RoteMcpAuthNeeded so the emitted park-on-auth loop works unchanged.
ROTE_MCP_BINDING_HELPER_TS = """/**
 * MCP helper for platform-managed connections (generated by rote — do
 * not edit; the source of truth is
 * rote.adapters._ts_common.ROTE_MCP_BINDING_HELPER_TS).
 *
 * Every MCP operation is delegated to the `ROTE_MCP` service binding —
 * an RPC stub the hosting platform provisions on this Worker. The
 * platform owns endpoint resolution, credentials, and token refresh, so
 * this variant carries no token store, no OAuth, and no per-server
 * secrets. Every call carries a signed caller-auth object built from
 * the dispatcher-injected ROTE_TENANT_ID / ROTE_PIPELINE / ROTE_RUN_ID /
 * ROTE_MCP_SIG variables, so tenant isolates cannot impersonate each
 * other. When the platform proxy reports a missing or dead credential
 * (a plain Error whose message starts with "ROTE_MCP_AUTH_NEEDED:"),
 * the helper rethrows RoteMcpAuthNeeded so the workflow's park-on-auth
 * loop suspends the instance until the connection is re-authorized.
 */

/** One tool as the server advertises it. */
export interface McpToolSpec {
    name: string;
    description: string;
    inputSchema: Record<string, unknown>;
    /** The server's annotation: true only when it marks the tool read-only. */
    readOnlyHint?: boolean;
}

/** ROTE_MCP_SIG authenticates tenant + pipeline; run_id is attribution. */
export interface RoteMcpAuth {
    tenant_id: string;
    pipeline: string;
    run_id?: string;
    sig: string;
}

/** One call's outcome, as the proxy reports it. */
export interface RoteMcpCallResult {
    /** Text string, or the tool's structured object. */
    content: unknown;
    is_error: boolean;
}

/** One tool as the proxy advertises it (snake_case wire shape). */
export interface RoteMcpToolInfo {
    name: string;
    description: string | null;
    input_schema: unknown;
}

/** The platform's MCP proxy, provisioned as an RPC service binding. */
export interface RoteMcpBinding {
    call(
        auth: RoteMcpAuth,
        server: string,
        tool: string,
        args: Record<string, unknown>,
    ): Promise<RoteMcpCallResult>;
    listTools(auth: RoteMcpAuth, server: string): Promise<RoteMcpToolInfo[]>;
}

export interface RoteMcpEnv {
    ROTE_MCP: RoteMcpBinding;
    [key: string]: unknown;
}

/**
 * The MCP server's platform connection needs to be re-authorized.
 * Detect with isRoteMcpAuthNeeded(), never `instanceof`: Workflows
 * serialize errors across hibernation and replay boundaries — class
 * identity is lost, `name` survives.
 */
export class RoteMcpAuthNeeded extends Error {
    readonly server: string;
    readonly reason: string;

    constructor(server: string, reason: string) {
        super(
            `MCP server '${server}' needs (re)authentication — ${reason}. ` +
                `Re-authorize the connection on the platform hosting this worker.`,
        );
        this.name = "RoteMcpAuthNeeded";
        this.server = server;
        this.reason = reason;
    }
}

/** True if a RoteMcpAuthNeeded hides anywhere in the error tree. */
export function isRoteMcpAuthNeeded(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpAuthNeeded");
}

/**
 * The app is not configured to reach an MCP server (no endpoint).
 *
 * The configuration does not change between retry attempts, so emitted
 * steps fail at once on this instead of spending their retry budget. It
 * does not park either: the fix is setting the variable the message
 * names and starting again. Detect with isRoteMcpConfigError(), never
 * `instanceof`, for the same reason as RoteMcpAuthNeeded.
 */
export class RoteMcpConfigError extends Error {
    constructor(message: string) {
        super(message);
        this.name = "RoteMcpConfigError";
    }
}

/** True if a RoteMcpConfigError hides anywhere in the error tree. */
export function isRoteMcpConfigError(err: unknown): boolean {
    return errorTreeHas(err, "RoteMcpConfigError");
}

function errorTreeHas(err: unknown, name: string): boolean {
    let node: unknown = err;
    for (let depth = 0; node != null && depth < 16; depth++) {
        const e = node as { name?: unknown; errors?: unknown; cause?: unknown };
        if (e.name === name) return true;
        if (Array.isArray(e.errors) && e.errors.some((sub) => errorTreeHas(sub, name))) {
            return true;
        }
        node = e.cause;
    }
    return false;
}
__ROTE_TS_INPUT_REQUIRED__
// Concrete JSON types — same rationale as the direct helper: step.do
// constrains callback returns to Rpc.Serializable, which `unknown`
// members do not satisfy.
export type JsonValue = string | number | boolean | null | JsonValue[] | JsonObject;
export type JsonObject = { [key: string]: JsonValue };

/** The platform proxy's auth-failure contract: errors arrive as plain
 * Error (the RPC boundary strips class identity), so the signal rides
 * in the message prefix. */
const AUTH_PREFIX = "ROTE_MCP_AUTH_NEEDED:";

function translate(err: unknown, server: string): unknown {
    const msg = err instanceof Error ? err.message : String(err);
    if (msg.startsWith(AUTH_PREFIX)) {
        let reason = msg.slice(AUTH_PREFIX.length).trim();
        // The proxy's detail leads with the server name (its parse token);
        // RoteMcpAuthNeeded's own message already names the server, so drop
        // the leading token rather than saying it twice.
        if (reason === server) {
            reason = "";
        } else if (reason.startsWith(`${server} `)) {
            reason = reason.slice(server.length + 1).trim();
        }
        return new RoteMcpAuthNeeded(
            server,
            reason || "the platform reports the connection needs re-authorization",
        );
    }
    return err;
}

function requireBinding(env: RoteMcpEnv): void {
    if (!env.ROTE_MCP) {
        throw new Error(
            "the ROTE_MCP service binding is not configured — this build " +
                "delegates MCP calls to the hosting platform, which must " +
                "provision the binding",
        );
    }
}

function requireVar(env: RoteMcpEnv, name: string): string {
    const value = env[name];
    if (typeof value !== "string" || value.length === 0) {
        throw new Error(
            `the ${name} variable is not set — binding-mode MCP runs only on ` +
                "the platform, whose dispatcher injects it into the isolate",
        );
    }
    return value;
}

/** The signed caller identity sent on every proxy call. */
function buildAuth(env: RoteMcpEnv): RoteMcpAuth {
    // ROTE_MCP_SIG first: its absence is the clearest sign this build is
    // running off-platform, and the config error should say so.
    const sig = requireVar(env, "ROTE_MCP_SIG");
    const auth: RoteMcpAuth = {
        tenant_id: requireVar(env, "ROTE_TENANT_ID"),
        pipeline: requireVar(env, "ROTE_PIPELINE"),
        sig,
    };
    const runId = env.ROTE_RUN_ID;
    if (typeof runId === "string" && runId.length > 0) {
        auth.run_id = runId;
    }
    return auth;
}

/**
 * Call one tool on an MCP server through the platform proxy.
 *
 * `is_error` results throw exactly the way the direct helper treats
 * `result.isError`, and string content is JSON-parsed the way the
 * direct helper parses text blocks — so a workflow step behaves the
 * same under either client mode.
 */
export async function callMcpTool(
    env: RoteMcpEnv,
    server: string,
    _pipelineUrl: string | null,
    tool: string,
    args: Record<string, unknown>,
): Promise<JsonObject> {
    requireBinding(env);
    const auth = buildAuth(env);
    let result: RoteMcpCallResult;
    try {
        result = await env.ROTE_MCP.call(auth, server, tool, args);
    } catch (err) {
        throw translate(err, server);
    }
    if (result.is_error) {
        throw new Error(
            `MCP tool '${tool}' on '${server}' returned an error: ` +
                JSON.stringify(result.content),
        );
    }
    const content = result.content;
    if (typeof content === "string") {
        // One text block, read by the same rules as the direct helpers.
        return textContentPayload([{ text: content }]) as JsonObject;
    }
    return (content ?? null) as JsonObject;
}

__MCP_TEXT_PAYLOAD_TS__

/**
 * Every tool `server` advertises, fetched through the platform proxy.
 *
 * The proxy's snake_case wire shape (`input_schema`, nullable
 * description) is normalized into McpToolSpec so bindAgentTools and the
 * agent loops see the same shape under either client mode.
 */
export async function listMcpTools(
    env: RoteMcpEnv,
    server: string,
    _pipelineUrl: string | null,
): Promise<McpToolSpec[]> {
    requireBinding(env);
    const auth = buildAuth(env);
    let tools: RoteMcpToolInfo[];
    try {
        tools = await env.ROTE_MCP.listTools(auth, server);
    } catch (err) {
        throw translate(err, server);
    }
    return tools.map((tool) => ({
        name: tool.name,
        description: tool.description ?? "",
        inputSchema: (tool.input_schema ?? {
            type: "object",
            properties: {},
        }) as Record<string, unknown>,
    }));
}

/**
 * What an agent loop is handed: its bound tools, and the declared tools a
 * read-only run withheld because they may write ({name: why}), which the
 * loop's instructions name so it reports them as not done.
 */
export interface AgentToolBinding {
    tools: BoundMcpTool[];
    withheld: Record<string, string>;
}

/** A tool bound to a callable — structurally a BoundTool for the agent loop. */
export interface BoundMcpTool {
    name: string;
    description: string;
    parameters: Record<string, unknown>;
    run: (args: Record<string, unknown>) => Promise<JsonObject>;
}

/**
 * Candidate servers for tool discovery — same contract as the direct
 * helper: the pipeline's declared servers, with ROTE_MCP_SERVERS
 * replacing the list wholesale when an operator overrides it.
 */
function agentServerNames(env: RoteMcpEnv, declared: string[]): string[] {
    const override = env.ROTE_MCP_SERVERS;
    if (typeof override === "string" && override.length > 0) {
        return override
            .split(",")
            .map((name) => name.trim())
            .filter(Boolean);
    }
    return [...new Set(declared)].sort();
}

/**
 * Bind the tools an agent_loop declared to callables the loop can invoke.
 *
 * Same contract as the direct helper: discovery is best-effort per server
 * (a server that is down may not be one this loop needed), a declared
 * tool no reachable server provides is fatal, and an auth failure that
 * plausibly explains the gap is rethrown so the Workflow parks on it.
 */
export async function bindAgentTools(
    env: RoteMcpEnv,
    allowed: string[],
    declaredServers: string[],
    serverUrls: Record<string, string | null> = {},
    toolServers: Record<string, string> = {},
): Promise<AgentToolBinding> {
    const wanted = new Set(allowed);
    const bound = new Map<string, BoundMcpTool>();
    const failures: unknown[] = [];

    for (const server of agentServerNames(env, declaredServers)) {
        const url = serverUrls[server] ?? null;
        let specs: McpToolSpec[];
        try {
            specs = await listMcpTools(env, server, url);
        } catch (err) {
            failures.push(err);
            continue;
        }
        for (const spec of specs) {
            if (!wanted.has(spec.name) || bound.has(spec.name)) continue;
            // Resolved tools bind only from their own server — see the
            // direct helper's twin for why first-wins is not good enough.
            const pinned = toolServers[spec.name];
            if (pinned !== undefined && pinned !== server) continue;
            bound.set(spec.name, {
                name: spec.name,
                description: spec.description,
                parameters: spec.inputSchema,
                run: (args) => callMcpTool(env, server, url, spec.name, args),
            });
        }
    }

    const missing = allowed.filter((name) => !bound.has(name));
    if (missing.length > 0) {
        const authFailure = failures.find((err) => isRoteMcpAuthNeeded(err));
        if (authFailure) throw authFailure;
        const detail = failures
            .map((err) => (err instanceof Error ? err.message : String(err)))
            .join("; ");
        const message =
            `agent tools not provided by any reachable MCP server: ${missing.join(", ")}` +
            (detail ? ` (unreachable: ${detail})` : "");
        // A server with no endpoint stays unreachable on every attempt, so
        // when that explains the gap the step must not spend its retries.
        if (failures.some((err) => isRoteMcpConfigError(err))) {
            throw new RoteMcpConfigError(message);
        }
        throw new Error(message);
    }
    return { tools: [...bound.values()], withheld: {} };
}
""".replace("__ROTE_TS_INPUT_REQUIRED__", _TS_INPUT_REQUIRED).replace(
    "__MCP_TEXT_PAYLOAD_TS__", _MCP_TEXT_PAYLOAD_TS
)


# ───────── signatures/_roteInference.ts (agent loops) ─────────

#: The default Workers AI model for an agent loop. Tool-capable and the
#: same family the workers-ai *judge* lane already defaults to, so an
#: operator who picks the Cloudflare lane gets one model story.
WORKERS_AI_AGENT_MODEL = "@cf/meta/llama-3.3-70b-instruct-fp8-fast"

#: The Anthropic TypeScript SDK every emitted TS app installs: the
#: current release when last bumped. The agent loop needs at least 0.115
#: (``beta.messages.toolRunner`` plus the ``BetaRunnableTool`` shape used
#: below; 0.91 and 0.110 predate it). A caret on a 0.x version pins the
#: minor, so this does not drift forward on its own.
ANTHROPIC_SDK_NPM_VERSION = "^0.136.0"

#: Cloudflare's embedded function-calling toolkit — the workers-ai lane.
AI_UTILS_NPM_VERSION = "^1.0.1"

#: Source of ``src/signatures/_roteSchema.ts``: the TS twin of the Python
#: helper's ``schema_errors`` (``rote.inference._runtime_helper``), with the
#: same rules, the same order and the same error paths. Emitted verbatim
#: beside any judge or agent loop (:func:`needs_schema_helper`); every
#: judge module and ``_roteInference.ts`` import it, so a TS app has one
#: copy. ``tests/test_schema_validator_parity.py`` runs this source in node
#: and the Python one on one corpus and requires the same verdicts.
SCHEMA_ERRORS_TS = r"""/**
 * JSON Schema validator (generated by rote — do not edit; the source of
 * truth is rote.adapters._ts_common.SCHEMA_ERRORS_TS).
 *
 * Where `value` breaks `schema`, as `path: what` lines; empty when valid.
 * The rules of the Python helper's schema_errors (rote.inference.
 * _runtime_helper), which states them in full: the emitted judge's
 * Pydantic rules read strictly (types, required, a nullable optional key,
 * additionalProperties, enum, anyOf / oneOf, items, local $ref into
 * $defs) plus const, bounds, multipleOf, lengths in code points, pattern,
 * item counts, uniqueItems, allOf and a map's typed values. A
 * description-only schema (a named type the IR never defines) accepts
 * anything.
 */
type JsonSchema = Record<string, unknown>;

function jsonType(value: unknown): string {
    if (value === null) return "null";
    if (Array.isArray(value)) return "array";
    if (typeof value === "number") return Number.isInteger(value) ? "integer" : "number";
    return typeof value;
}

function isJsonObject(value: unknown): value is Record<string, unknown> {
    return value !== null && typeof value === "object" && !Array.isArray(value);
}

function isType(kind: string, value: unknown): boolean {
    switch (kind) {
        case "string":
            return typeof value === "string";
        case "integer":
            return typeof value === "number" && Number.isInteger(value);
        case "number":
            return typeof value === "number" && Number.isFinite(value);
        case "boolean":
            return typeof value === "boolean";
        case "null":
            return value === null;
        case "object":
            return isJsonObject(value);
        case "array":
            return Array.isArray(value);
        default:
            throw new Error(`unknown JSON Schema type '${kind}'`);
    }
}

function resolveRef(schema: JsonSchema, root: JsonSchema): JsonSchema {
    const seen = new Set<string>();
    while ("$ref" in schema) {
        const ref = schema.$ref;
        if (typeof ref !== "string" || !ref.startsWith("#/$defs/")) {
            throw new Error(
                `unsupported $ref ${JSON.stringify(ref)}: only #/$defs/<name> is followed`,
            );
        }
        if (seen.has(ref)) throw new Error(`cyclic $ref '${ref}'`);
        seen.add(ref);
        const defs = (root.$defs ?? {}) as Record<string, JsonSchema>;
        const name = ref.slice("#/$defs/".length);
        if (!Object.prototype.hasOwnProperty.call(defs, name)) {
            throw new Error(`unknown $ref target '${ref}'`);
        }
        schema = defs[name];
    }
    return schema;
}

function short(value: unknown): string {
    const text = JSON.stringify(value) ?? String(value);
    return text.length <= 60 ? text : text.slice(0, 57) + "...";
}

/** JSON equality at every depth: true is not 1, and key order does not matter. */
function jsonEqual(a: unknown, b: unknown): boolean {
    if (Array.isArray(a) || Array.isArray(b)) {
        return (
            Array.isArray(a) &&
            Array.isArray(b) &&
            a.length === b.length &&
            a.every((item, i) => jsonEqual(item, b[i]))
        );
    }
    if (isJsonObject(a) || isJsonObject(b)) {
        if (!isJsonObject(a) || !isJsonObject(b)) return false;
        const keys = Object.keys(a);
        return (
            keys.length === Object.keys(b).length &&
            keys.every((k) => Object.prototype.hasOwnProperty.call(b, k) && jsonEqual(a[k], b[k]))
        );
    }
    return a === b;
}

function hasKey(record: Record<string, unknown>, key: string): boolean {
    return Object.prototype.hasOwnProperty.call(record, key);
}

/** Properties the Pydantic model makes optional (not required, or defaulted) and,
 *  of those, the ones it types `X | None = None` (no default). */
function optionalProps(schema: JsonSchema): { optional: Set<string>; nullable: Set<string> } {
    const required = new Set((schema.required as string[] | undefined) ?? []);
    const properties = (schema.properties ?? {}) as Record<string, unknown>;
    const optional = new Set<string>();
    const nullable = new Set<string>();
    for (const [key, prop] of Object.entries(properties)) {
        const defaulted = isJsonObject(prop) && hasKey(prop, "default");
        if (!required.has(key) || defaulted) optional.add(key);
        if (!required.has(key) && !defaulted) nullable.add(key);
    }
    return { optional, nullable };
}

export function schemaErrors(
    schema: unknown,
    value: unknown,
    path = "answer",
    root?: JsonSchema,
): string[] {
    if (schema === true || (isJsonObject(schema) && Object.keys(schema).length === 0)) return [];
    if (schema === false) return [`${path}: no value is allowed here`];
    if (!isJsonObject(schema)) throw new Error(`${path}: a schema must be an object or a boolean`);
    const top: JsonSchema = root ?? schema;
    const s = resolveRef(schema, top);
    const errors: string[] = [];
    for (const sub of (s.allOf as unknown[] | undefined) ?? []) {
        errors.push(...schemaErrors(sub, value, path, top));
    }
    for (const key of ["anyOf", "oneOf"]) {
        const options = s[key] as unknown[] | undefined;
        if (options === undefined) continue;
        const found = options.map((option) => schemaErrors(option, value, path, top));
        if (!found.some((f) => f.length === 0)) {
            // A branch of the value's own type is the closer miss.
            const wrongType = (f: string[]) =>
                f.some((e) => e.startsWith(`${path}: expected `)) ? 1 : 0;
            let closest = found[0] ?? [];
            for (const f of found.slice(1)) {
                const [a, b] = [wrongType(f), wrongType(closest)];
                if (a < b || (a === b && f.length < closest.length)) closest = f;
            }
            const closer = closest.slice(0, 3).join("; ");
            errors.push(`${path}: matches none of the allowed shapes (closest: ${closer})`);
            return errors;
        }
    }
    if ("const" in s && !jsonEqual(value, s.const)) {
        errors.push(`${path}: must be ${short(s.const)}, got ${short(value)}`);
        return errors;
    }
    const allowedValues = s.enum as unknown[] | undefined;
    if (allowedValues !== undefined && !allowedValues.some((option) => jsonEqual(value, option))) {
        errors.push(`${path}: ${short(value)} is not one of ${short(allowedValues)}`);
        return errors;
    }
    if (s.type !== undefined) {
        const kinds = typeof s.type === "string" ? [s.type] : (s.type as string[]);
        if (!kinds.some((kind) => isType(kind, value))) {
            return [...errors, `${path}: expected ${kinds.join(" or ")}, got ${jsonType(value)}`];
        }
    }
    // Each keyword applies to the values of its own type, declared or not.
    if (isJsonObject(value)) errors.push(...objectErrors(s, value, path, top));
    else if (Array.isArray(value)) errors.push(...arrayErrors(s, value, path, top));
    else if (typeof value === "string") errors.push(...stringErrors(s, value, path));
    else if (typeof value === "number") errors.push(...numberErrors(s, value, path));
    return errors;
}

function objectErrors(
    s: JsonSchema,
    value: Record<string, unknown>,
    path: string,
    root: JsonSchema,
): string[] {
    const errors: string[] = [];
    const properties = (s.properties ?? {}) as Record<string, unknown>;
    const { optional, nullable } = optionalProps(s);
    for (const key of (s.required as string[] | undefined) ?? []) {
        if (!hasKey(value, key) && !optional.has(key)) errors.push(`${path}: missing key '${key}'`);
    }
    const extra = s.additionalProperties;
    const declaresProperties = Object.keys(properties).length > 0;
    for (const [key, item] of Object.entries(value)) {
        const where = `${path}.${key}`;
        if (hasKey(properties, key)) {
            if (item === null && nullable.has(key)) continue; // the model's `X | None = None`
            errors.push(...schemaErrors(properties[key], item, where, root));
        } else if (extra === false) {
            errors.push(`${path}: unexpected key '${key}'`);
        } else if (isJsonObject(extra) && !declaresProperties) {
            errors.push(...schemaErrors(extra, item, where, root));
        }
    }
    return errors;
}

function arrayErrors(s: JsonSchema, value: unknown[], path: string, root: JsonSchema): string[] {
    const errors: string[] = [];
    const minItems = s.minItems as number | undefined;
    const maxItems = s.maxItems as number | undefined;
    if (minItems !== undefined && value.length < minItems) {
        errors.push(`${path}: needs at least ${minItems} items, got ${value.length}`);
    }
    if (maxItems !== undefined && value.length > maxItems) {
        errors.push(`${path}: allows at most ${maxItems} items, got ${value.length}`);
    }
    if (s.uniqueItems) {
        const repeat = value.findIndex((item, i) =>
            value.slice(0, i).some((other) => jsonEqual(item, other)),
        );
        if (repeat >= 0) errors.push(`${path}[${repeat}]: repeats an earlier item`);
    }
    const items = s.items;
    if (isJsonObject(items) || typeof items === "boolean") {
        value.forEach((item, i) => {
            errors.push(...schemaErrors(items, item, `${path}[${i}]`, root));
        });
    }
    return errors;
}

function stringErrors(s: JsonSchema, value: string, path: string): string[] {
    const errors: string[] = [];
    const length = [...value].length; // code points, as Python's len()
    const minLength = s.minLength as number | undefined;
    const maxLength = s.maxLength as number | undefined;
    if (minLength !== undefined && length < minLength) {
        errors.push(`${path}: needs at least ${minLength} characters`);
    }
    if (maxLength !== undefined && length > maxLength) {
        errors.push(`${path}: allows at most ${maxLength} characters`);
    }
    const pattern = s.pattern as string | undefined;
    if (pattern !== undefined && !compilePattern(pattern, path).test(value)) {
        errors.push(`${path}: ${short(value)} does not match ${JSON.stringify(pattern)}`);
    }
    return errors;
}

/** `pattern` compiled, or a refusal naming it: a schema rote cannot read. */
function compilePattern(pattern: string, path: string): RegExp {
    try {
        return new RegExp(pattern, "u");
    } catch (err) {
        throw new Error(
            `${path}: the schema's pattern ${JSON.stringify(pattern)} is not a regular ` +
                `expression JavaScript can compile (${(err as Error).message})`,
        );
    }
}

function numberErrors(s: JsonSchema, value: number, path: string): string[] {
    const errors: string[] = [];
    const min = s.minimum as number | undefined;
    const max = s.maximum as number | undefined;
    const exMin = s.exclusiveMinimum as number | undefined;
    const exMax = s.exclusiveMaximum as number | undefined;
    const step = s.multipleOf as number | undefined;
    if (min !== undefined && value < min) {
        errors.push(`${path}: ${value} is below the minimum ${min}`);
    }
    if (max !== undefined && value > max) {
        errors.push(`${path}: ${value} is above the maximum ${max}`);
    }
    if (exMin !== undefined && value <= exMin) {
        errors.push(`${path}: ${value} must be above ${exMin}`);
    }
    if (exMax !== undefined && value >= exMax) {
        errors.push(`${path}: ${value} must be below ${exMax}`);
    }
    if (step) {
        // Python's math.isclose(q, round(q), abs_tol=1e-9), with its default rel_tol.
        const q = value / step;
        const r = Math.round(q);
        if (Math.abs(q - r) > Math.max(1e-9 * Math.max(Math.abs(q), Math.abs(r)), 1e-9)) {
            errors.push(`${path}: ${value} is not a multiple of ${step}`);
        }
    }
    return errors;
}

/**
 * `{output field: a copy of the input value its source path names}` for a
 * judge's `signature_spec.passthrough`. A path that reaches no value
 * contributes nothing, so the field is absent. The twin of the Python
 * helper's passthrough_values.
 */
export function passthroughValues(
    input: unknown,
    passthrough: Record<string, string>,
): Record<string, unknown> {
    const values: Record<string, unknown> = {};
    for (const [target, source] of Object.entries(passthrough)) {
        if (itemPassthrough(target, source) !== null) continue;
        let value: unknown = input;
        let found = true;
        for (const part of source.split(".")) {
            if (!isJsonObject(value) || !Object.prototype.hasOwnProperty.call(value, part)) {
                found = false;
                break;
            }
            value = value[part];
        }
        if (found && value !== undefined) values[target] = JSON.parse(JSON.stringify(value));
    }
    return values;
}

/**
 * The model's answer with each passthrough field copied in from the judge's
 * validated input; the copy wins over anything the model wrote under that
 * name, even when the input has no value there. An answer that is not an
 * object is returned as it is, for the schema check to name. The twin of
 * the Python helper's with_passthrough.
 */
export function withPassthrough(
    answer: unknown,
    input: unknown,
    passthrough: Record<string, string>,
): unknown {
    if (!isJsonObject(answer)) return answer;
    const kept: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(answer)) {
        if (!Object.prototype.hasOwnProperty.call(passthrough, key)) kept[key] = value;
    }
    const merged: Record<string, unknown> = { ...kept, ...passthroughValues(input, passthrough) };
    const byArray = new Map<string, ItemPassthrough[]>();
    for (const [target, source] of Object.entries(passthrough)) {
        const entry = itemPassthrough(target, source);
        if (entry !== null) byArray.set(entry.array, [...(byArray.get(entry.array) ?? []), entry]);
    }
    for (const [array, entries] of byArray) {
        const answered = merged[array];
        if (Array.isArray(answered)) merged[array] = hydrateItems(answered, input, array, entries);
    }
    return merged;
}

interface ItemPassthrough {
    array: string;
    field: string;
    path: string;
    key: string;
    recordField: string;
}

const ITEM_TARGET = /^([A-Za-z_][A-Za-z0-9_]*)\[\]\.([A-Za-z_][A-Za-z0-9_]*)$/;
const ITEM_SOURCE =
    /^([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\[([A-Za-z_][A-Za-z0-9_]*)\]\.([A-Za-z_][A-Za-z0-9_]*)$/;

/** A per-item passthrough entry (`items[].body` <- `prs[number].body`), or null. */
function itemPassthrough(target: string, source: string): ItemPassthrough | null {
    const t = ITEM_TARGET.exec(target);
    const s = ITEM_SOURCE.exec(source);
    if (t === null || s === null) return null;
    return { array: t[1], field: t[2], path: s[1], key: s[2], recordField: s[3] };
}

/**
 * Each answered item with its copied fields filled from the input record
 * whose key equals the item's (#320); an item whose key matches no record,
 * or several, or another item's, throws in the same words as the Python
 * helper's _hydrate_items.
 */
function hydrateItems(
    answered: unknown[],
    input: unknown,
    array: string,
    entries: ItemPassthrough[],
): unknown[] {
    const { path, key } = entries[0];
    let records: unknown = input;
    for (const part of path.split(".")) {
        records = isJsonObject(records) ? records[part] : undefined;
    }
    if (!Array.isArray(records)) {
        throw new Error(`passthrough into ${array}[]: the input's ${path} is not a list`);
    }
    const copied = new Set(entries.map((e) => e.field));
    const seen: unknown[] = [];
    return answered.map((item, i) => {
        if (!isJsonObject(item) || !Object.prototype.hasOwnProperty.call(item, key)) {
            throw new Error(`passthrough into ${array}[${i}]: the item names no ${key}`);
        }
        const wanted = item[key];
        if (seen.some((s) => s === wanted)) {
            throw new Error(
                `passthrough into ${array}[${i}]: ${key} ${JSON.stringify(wanted)} names a ` +
                    "record another item already names",
            );
        }
        seen.push(wanted);
        const matches = records.filter(
            (r): r is Record<string, unknown> =>
                isJsonObject(r) &&
                Object.prototype.hasOwnProperty.call(r, key) &&
                r[key] === wanted,
        );
        if (matches.length !== 1) {
            const which = matches.length === 0 ? "no" : String(matches.length);
            throw new Error(
                `passthrough into ${array}[${i}]: ${key} ${JSON.stringify(wanted)} matches ` +
                    `${which} record(s) of the input's ${path}, so its fields cannot be copied`,
            );
        }
        const filled: Record<string, unknown> = {};
        for (const [k, v] of Object.entries(item)) if (!copied.has(k)) filled[k] = v;
        for (const e of entries) {
            if (Object.prototype.hasOwnProperty.call(matches[0], e.recordField)) {
                filled[e.field] = JSON.parse(JSON.stringify(matches[0][e.recordField]));
            }
        }
        return filled;
    });
}
"""


def needs_schema_helper(pipeline: Pipeline) -> bool:
    """Whether a TS app ships ``signatures/_roteSchema.ts``: any judge or agent loop."""
    return any(n.kind in (NodeKind.LLM_JUDGE, NodeKind.AGENT_LOOP) for n in pipeline.nodes)


#: Source of ``src/signatures/_roteInference.ts`` — the TypeScript twin
#: of :mod:`rote.inference._runtime_helper`. Emitted verbatim, same
#: contract as ``_roteMcp.ts``: never hand-edit the emitted copy, fix
#: this constant and re-emit.
ROTE_INFERENCE_HELPER_TS = """/**
 * Agent-loop runtime (generated by rote — do not edit; the source of
 * truth is rote.adapters._ts_common.ROTE_INFERENCE_HELPER_TS).
 *
 * The TypeScript twin of rote.inference._runtime_helper: it decides who
 * pays for an agent_loop's inference, then runs the bounded loop.
 * Three lanes, in the order they are preferred:
 *
 *   api         the operator's own ANTHROPIC_API_KEY. ROTE_BASE_URL_<ID>
 *               points it at an AI Gateway or any compatible endpoint.
 *   workers-ai  the operator's own Cloudflare account, through the AI
 *               binding — no external key and no external bill. Only
 *               the Cloudflare runtime supplies this lane.
 *   rote-cloud  a rote tenant token, billed to the rote account.
 *
 * ROTE_INFERENCE pins one lane explicitly and fails loudly if that lane
 * is unavailable, so "use my own infrastructure" is a decision the
 * operator can actually enforce rather than a preference the resolver
 * may quietly override.
 *
 * There is deliberately no claude-cli lane. workerd cannot spawn a
 * subprocess, and a lane that worked on two of the three TypeScript
 * runtimes would be a portability trap — the subscription lane lives on
 * the Python runtimes, where it always works.
 *
 * This module never imports MCP. Tools arrive already bound: the call
 * site resolves them through whichever MCP helper its own runtime
 * emits, so an auth failure inside a tool is an ordinary throw that
 * propagates out of the loop and parks the workflow exactly as it does
 * for a plain MCP-backed step.
 */

import Anthropic from "@anthropic-ai/sdk";

import { schemaErrors } from "./_roteSchema";

/** A tool the agent may call, in the one currency all lanes accept. */
export interface BoundTool {
    name: string;
    description: string;
    /** JSON Schema for the arguments — from the MCP server or the IR. */
    parameters: Record<string, unknown>;
    run: (args: Record<string, unknown>) => Promise<unknown>;
    /** Grammar-constrained arguments (Anthropic strict tool use). */
    strict?: boolean;
}

/**
 * The Cloudflare lane, injected by the call site.
 *
 * Passing the binding AND the runner keeps this module free of any
 * Cloudflare import, so the Node runtimes can typecheck and bundle it
 * without @cloudflare/ai-utils on their dependency list.
 */
export interface WorkersAiLane {
    binding: unknown;
    model: string;
    runWithTools: (
        ai: unknown,
        model: string,
        input: { messages: Array<{ role: string; content: string }>; tools: unknown[] },
        config?: { maxRecursiveToolRuns?: number; strictValidation?: boolean },
    ) => Promise<unknown>;
}

export type AgentEnv = Record<string, string | undefined>;

/**
 * A JSON value: what an agent loop's declared output fields hold.
 *
 * Spelled out to five levels instead of recursively, because Cloudflare's
 * step.do checks its result against Rpc.Serializable, which cannot
 * instantiate a recursive type (TS2589, "excessively deep"). Deeper values
 * still travel at run time; only the static type stops there.
 */
type JsonScalar = string | number | boolean | null;
type Json1 = JsonScalar | JsonScalar[] | { [key: string]: JsonScalar };
type Json2 = JsonScalar | Json1[] | { [key: string]: Json1 };
type Json3 = JsonScalar | Json2[] | { [key: string]: Json2 };
type Json4 = JsonScalar | Json3[] | { [key: string]: Json3 };
export type JsonValue = JsonScalar | Json4[] | { [key: string]: Json4 };

/**
 * The tool a loop calls once, at the end, with its declared output (the
 * Python twin uses the same name). Its arguments are the output the next
 * steps read, so they cannot be prose that happens to parse.
 */
const SUBMIT_TOOL = "submit_result";

export type Provider = "api" | "workers-ai" | "rote-cloud";

const PROVIDERS: Provider[] = ["api", "workers-ai", "rote-cloud"];

interface LaneAnswer {
    /** The submitted output (with a schema), else the final text. */
    answer: unknown;
    provider: Provider;
    /**
     * Turns actually run, or null when the lane does not report it.
     * Workers AI's runWithTools returns only the final text, so null
     * there is the honest answer — better than echoing back the cap and
     * making every loop look like it saturated.
     */
    iterations: number | null;
}

/** The submit tool for a declared output, recording what the agent sends
 *  (and, in `refused`, the errors of each submission it turned down). */
function submitTool(
    outputSchema: Record<string, unknown>,
    submitted: Record<string, unknown>[],
    refused: string[][],
    strict: boolean,
): BoundTool {
    return {
        ...(strict ? { strict: true } : {}),
        name: SUBMIT_TOOL,
        description:
            "Hand back this step's final output. Call exactly once, when the " +
            "task is done; the next pipeline steps read these fields.",
        parameters: outputSchema,
        run: async (args: Record<string, unknown>) => {
            // Checked here, so the model can fix a bad answer in this loop
            // instead of failing the node and rerunning the whole loop (its
            // writes included) on a durable retry. Same text as the Python
            // helper's _rejected_submission.
            const errors = schemaErrors(outputSchema, args, "output");
            if (errors.length > 0) {
                refused.push(errors);
                return (
                    "Not recorded: this output breaks the step's schema: " +
                    errors.join("; ") +
                    `. Fix those fields and call ${SUBMIT_TOOL} again.`
                );
            }
            submitted.push(args);
            return "Recorded. The step is complete; end your turn.";
        },
    };
}

/** The final answer, validated against the declared output on every lane. */
function declaredOutput(
    nodeId: string,
    provider: Provider,
    outputSchema: Record<string, unknown>,
    answer: unknown,
    refused: string[][],
): Record<string, unknown> {
    const prefix = `agent loop ${nodeId} (${provider}) did not hand back its declared output: `;
    const missing = answer === null || answer === undefined;
    const errors = missing ? [] : schemaErrors(outputSchema, answer, "output");
    const answers = errors.length > 0 ? [...refused, errors] : refused;
    const last = answers.at(-1);
    if (refused.length > 0 && (missing || errors.length > 0) && last !== undefined) {
        // Every answer broke the schema (same text as the Python helper).
        throw new Error(
            prefix +
                `every answer it gave (${answers.length}) broke the step's schema; ` +
                `the last: ${last.join("; ")}`,
        );
    }
    if (missing) {
        throw new Error(
            prefix +
                (provider === "workers-ai"
                    ? `it never called ${SUBMIT_TOOL}, and this lane cannot force a final call`
                    : `it never called ${SUBMIT_TOOL}, even when asked once more`),
        );
    }
    if (errors.length > 0) throw new Error(prefix + errors.join("; "));
    return answer as Record<string, unknown>;
}

const SYSTEM_PROMPT =
    "You are a step inside a compiled pipeline. Use the tools you have been " +
    "given to complete the task, then state the final answer plainly. Be " +
    "concise and do not ask questions — nobody is available to answer them.";

/** Why a lane is unusable, or null when it is ready. */
function laneBlocker(
    provider: Provider,
    env: AgentEnv,
    workersAi: WorkersAiLane | null,
): string | null {
    if (provider === "api") {
        return env.ANTHROPIC_API_KEY ? null : "ANTHROPIC_API_KEY is not set";
    }
    if (provider === "workers-ai") {
        return workersAi
            ? null
            : "this runtime has no Workers AI binding (Cloudflare only)";
    }
    return env.ROTE_CLOUD_TOKEN
        ? null
        : "ROTE_CLOUD_TOKEN is not set — run `rote login`";
}

function selectProvider(
    nodeId: string,
    env: AgentEnv,
    workersAi: WorkersAiLane | null,
): Provider {
    const pinned = env.ROTE_INFERENCE as Provider | undefined;
    if (pinned) {
        if (!PROVIDERS.includes(pinned)) {
            throw new Error(
                `ROTE_INFERENCE=${pinned} is not a lane this runtime has; ` +
                    `expected one of: ${PROVIDERS.join(", ")}`,
            );
        }
        const blocker = laneBlocker(pinned, env, workersAi);
        if (blocker) {
            throw new Error(
                `ROTE_INFERENCE pins the '${pinned}' lane for ${nodeId}, but ${blocker}`,
            );
        }
        return pinned;
    }
    for (const provider of PROVIDERS) {
        if (!laneBlocker(provider, env, workersAi)) return provider;
    }
    throw new Error(
        `no inference lane is available for agent_loop ${nodeId}: set ` +
            `ANTHROPIC_API_KEY, bind Workers AI, or run \\`rote login\\` for ` +
            `the rote cloud lane`,
    );
}

/** The task the agent is being asked to do, as one prompt. */
function taskPrompt(
    description: string,
    task: unknown,
    termination: string | null,
    submit: boolean,
    withheld: Record<string, string> = {},
): string {
    const parts = [description.trim(), "", JSON.stringify(task, null, 2)];
    if (termination) parts.push("", `Stop when: ${termination}`);
    const names = Object.keys(withheld).sort();
    if (names.length > 0) parts.push("", withheldNote(names));
    if (submit) {
        parts.push(
            "",
            `When you are done, call the ${SUBMIT_TOOL} tool exactly once with the ` +
                "final answer: its arguments are this step's output, and the next " +
                "steps read them.",
        );
    }
    return parts.join("\\n");
}

/** What a read-only run tells a loop about the declared tools it withheld.
 *  The same text as the Python helper's _withheld_note. */
function withheldNote(names: string[]): string {
    return (
        `This run is read-only, so these tools are not available to you because ` +
        `they may write: ${names.join(", ")}. Do not say you used them or that ` +
        "their part of the task is done: say plainly which part you could not do."
    );
}

/** Endpoint + credential for the SDK lanes. */
function sdkTarget(
    provider: Provider,
    env: AgentEnv,
    baseUrl: string | null,
): { baseURL: string | undefined; apiKey: string; authToken: string | null } {
    if (provider === "rote-cloud") {
        const root = (env.ROTE_CLOUD_URL ?? "https://app.roteskills.com").replace(
            /\\/+$/,
            "",
        );
        return {
            baseURL: `${root}/v1/inference/anthropic`,
            // The tenant token is the credential; an ambient ANTHROPIC_API_KEY
            // must not ride along to a third-party endpoint.
            apiKey: "",
            authToken: env.ROTE_CLOUD_TOKEN ?? "",
        };
    }
    return {
        baseURL: baseUrl ?? undefined,
        apiKey: env.ANTHROPIC_API_KEY ?? "",
        authToken: null,
    };
}

/** Mirrors rote.inference.DEFAULT_JUDGE_EFFORT (empty: send no effort). */
const DEFAULT_EFFORT = "";

/**
 * The effort this loop runs at, or null to send none: ROTE_EFFORT_<NODE_ID>,
 * then ROTE_JUDGE_EFFORT, then the default, and a set-but-empty value
 * omits it. The same resolution as the Python helper's node_effort.
 */
function nodeEffort(nodeId: string, env: AgentEnv): Anthropic.Beta.BetaOutputConfig["effort"] {
    const value = (
        env[`ROTE_EFFORT_${nodeId.toUpperCase()}`] ??
        env.ROTE_JUDGE_EFFORT ??
        DEFAULT_EFFORT
    ).trim();
    return value ? (value as Anthropic.Beta.BetaOutputConfig["effort"]) : null;
}

async function runViaAnthropic(
    nodeId: string,
    provider: Provider,
    model: string,
    prompt: string,
    tools: BoundTool[],
    maxIterations: number,
    env: AgentEnv,
    baseUrl: string | null,
    submitted: Record<string, unknown>[] | null,
    outputFormat: Record<string, unknown> | null,
): Promise<LaneAnswer> {
    const target = sdkTarget(provider, env, baseUrl);
    const client = new Anthropic({
        baseURL: target.baseURL,
        apiKey: target.apiKey,
        ...(target.authToken ? { authToken: target.authToken } : {}),
    });

    // A runnable tool is just the wire tool plus run/parse — raw JSON
    // Schema, no Zod conversion, so an MCP server's advertised schema
    // reaches the model exactly as the server wrote it.
    const runnable = tools.map((tool) => ({
        ...(tool.strict ? { strict: true } : {}),
        name: tool.name,
        description: tool.description,
        input_schema: tool.parameters as { type: "object"; [k: string]: unknown },
        run: async (args: Record<string, unknown>) => {
            const result = await tool.run(args);
            return typeof result === "string" ? result : JSON.stringify(result);
        },
        parse: (content: unknown) => content as Record<string, unknown>,
    }));

    const effort = nodeEffort(nodeId, env);
    const runner = client.beta.messages.toolRunner({
        model,
        max_tokens: 4096,
        system: SYSTEM_PROMPT,
        tools: runnable,
        max_iterations: maxIterations,
        ...(effort ? { output_config: { effort } } : {}),
        messages: [{ role: "user", content: prompt }],
    });
    // runUntilDone(), never done(): done() waits for the async iterator to
    // finish but does not start it, so a caller that never iterates hangs
    // forever. runUntilDone() consumes the iterator itself.
    const final = await runner.runUntilDone();

    // Iterations ACTUALLY run, not the cap. The runner accumulates the
    // conversation in its params, so one assistant message is one turn —
    // reporting the ceiling here would make every loop look saturated.
    let iterations = runner.params.messages.filter((m) => m.role === "assistant").length;
    if (submitted && submitted.length === 0) {
        // The loop ended (or hit its cap) without handing anything back.
        // One more turn, schema-locked the way a judge is whenever the
        // schema allows it, before failing. Never tool_choice forced to the
        // submit tool: claude-sonnet-5-5 rejects forced tool choice outright.
        // With outputFormat, tool_choice "none" keeps the tools defined (the
        // history holds tool_use blocks) while output_config.format makes
        // the text answer the output. Without it (an output naming a type
        // the IR never defines has no JSON type) the turn only asks for the
        // submit call, and declaredOutput reports it if none comes.
        // The runner's conversation already holds the turn it ended on, and
        // at the cap that turn's tool results too, so the nudge joins a
        // trailing user message: nothing runs twice.
        const nudge = {
            type: "text" as const,
            text:
                outputFormat !== null
                    ? "Reply now with the step's final answer."
                    : `Call ${SUBMIT_TOOL} now with the final answer.`,
        };
        const history = [...runner.params.messages];
        const last = history.at(-1);
        const messages =
            last?.role === "user"
                ? [
                      ...history.slice(0, -1),
                      {
                          ...last,
                          content: [
                              ...(Array.isArray(last.content)
                                  ? last.content
                                  : [{ type: "text" as const, text: last.content }]),
                              nudge,
                          ],
                      },
                  ]
                : [...history, { role: "user" as const, content: [nudge] }];
        const forced = await client.beta.messages.create({
            model,
            max_tokens: 4096,
            system: SYSTEM_PROMPT,
            tools: runnable.map(({ run: _run, parse: _parse, ...wire }) => wire),
            ...(outputFormat !== null
                ? {
                      tool_choice: { type: "none" as const },
                      output_config: {
                          ...(effort ? { effort } : {}),
                          format: { type: "json_schema" as const, schema: outputFormat },
                      },
                  }
                : effort
                  ? { output_config: { effort } }
                  : {}),
            messages,
        });
        iterations += 1;
        if (outputFormat === null) {
            for (const block of forced.content) {
                if (block.type === "tool_use" && block.name === SUBMIT_TOOL) {
                    submitted.push(block.input as Record<string, unknown>);
                }
            }
        } else {
            if (forced.stop_reason !== "end_turn") {
                throw new Error(
                    `structured output for ${nodeId} ended with stop_reason ` +
                        `${forced.stop_reason}, not end_turn, so it is not a complete answer`,
                );
            }
            const text = forced.content
                .map((block) => (block.type === "text" ? block.text : ""))
                .join("");
            try {
                submitted.push(JSON.parse(text) as Record<string, unknown>);
            } catch {
                throw new Error(
                    `structured output for ${nodeId} is not JSON: ${text.slice(0, 200)}`,
                );
            }
        }
    }
    if (submitted) {
        // The last submission wins: a model that corrects itself means it.
        return { answer: submitted.at(-1) ?? null, provider, iterations };
    }
    const text = final.content
        .filter((block) => block.type === "text")
        .map((block) => (block as { text: string }).text)
        .join("\\n");
    if (!text) {
        throw new Error(
            `agent_loop ${nodeId} finished without a text answer (stop reason: ` +
                `${final.stop_reason ?? "unknown"})`,
        );
    }
    return { answer: text, provider, iterations };
}

async function runViaWorkersAi(
    nodeId: string,
    lane: WorkersAiLane,
    prompt: string,
    tools: BoundTool[],
    maxIterations: number,
    submitted: Record<string, unknown>[] | null,
): Promise<LaneAnswer> {
    const output = (await lane.runWithTools(
        lane.binding,
        lane.model,
        {
            messages: [
                { role: "system", content: SYSTEM_PROMPT },
                { role: "user", content: prompt },
            ],
            tools: tools.map((tool) => ({
                name: tool.name,
                description: tool.description,
                parameters: tool.parameters,
                function: async (args: Record<string, unknown>) => {
                    const result = await tool.run(args);
                    return typeof result === "string" ? result : JSON.stringify(result);
                },
            })),
        },
        { maxRecursiveToolRuns: maxIterations, strictValidation: true },
    )) as { response?: string };

    if (submitted) {
        return { answer: submitted.at(-1) ?? null, provider: "workers-ai", iterations: null };
    }
    const text = output?.response;
    if (!text) {
        throw new Error(`agent_loop ${nodeId} returned no response from Workers AI`);
    }
    return { answer: text, provider: "workers-ai", iterations: null };
}

/**
 * Run one bounded, tool-restricted agent loop and return its output.
 *
 * This is what an agent_loop node executes. It is a real loop on every
 * lane, never a stub — a pipeline that hands its one genuinely agentic
 * step back to the user has not compiled that step.
 *
 * The output is the node's declared output, as every other node kind
 * returns: `outputSchema` is the object the loop hands back through the
 * submit tool, and downstream steps read its keys. `unwrapKey` marks a
 * single-type output, returned as the bare value. A node that declares no
 * output gets `{ result: <final text> }`. The lane and the turns that ran
 * go to stderr, since the result no longer carries them.
 */
export async function runAgentLoop(opts: {
    nodeId: string;
    description: string;
    task: unknown;
    model: string;
    tools: BoundTool[];
    maxIterations: number;
    termination?: string | null;
    baseUrl?: string | null;
    env: AgentEnv;
    workersAi?: WorkersAiLane | null;
    outputSchema?: Record<string, unknown> | null;
    /** `outputSchema` rewritten for Anthropic structured outputs at emit
     *  time; null when that subset cannot express it. */
    outputFormat?: Record<string, unknown> | null;
    unwrapKey?: string | null;
    outputStrict?: boolean;
    /** Declared tools a read-only run withheld ({name: why}), from bindAgentTools. */
    withheld?: Record<string, string>;
}): Promise<unknown> {
    const workersAi = opts.workersAi ?? null;
    const outputSchema = opts.outputSchema ?? null;
    const provider = selectProvider(opts.nodeId, opts.env, workersAi);
    const prompt = taskPrompt(
        opts.description,
        opts.task,
        opts.termination ?? null,
        outputSchema !== null,
        opts.withheld ?? {},
    );
    const submitted: Record<string, unknown>[] | null = outputSchema ? [] : null;
    const refused: string[][] = [];
    const tools = submitted
        ? [
              ...opts.tools,
              submitTool(
                  outputSchema as Record<string, unknown>,
                  submitted,
                  refused,
                  opts.outputStrict ?? false,
              ),
          ]
        : opts.tools;

    // Non-null by construction: selectProvider only returns workers-ai
    // when laneBlocker found the binding present.
    const ran =
        provider === "workers-ai"
            ? await runViaWorkersAi(
                  opts.nodeId,
                  workersAi as WorkersAiLane,
                  prompt,
                  tools,
                  opts.maxIterations,
                  submitted,
              )
            : await runViaAnthropic(
                  opts.nodeId,
                  provider,
                  opts.model,
                  prompt,
                  tools,
                  opts.maxIterations,
                  opts.env,
                  opts.baseUrl ?? null,
                  submitted,
                  opts.outputFormat ?? null,
              );
    console.error(
        `rote: agent loop ${opts.nodeId} ran ${ran.iterations ?? "an unreported number of"} ` +
            `turn(s) on the ${ran.provider} lane`,
    );
    if (outputSchema === null) return { result: ran.answer as string };
    const declared = declaredOutput(opts.nodeId, ran.provider, outputSchema, ran.answer, refused);
    return opts.unwrapKey ? declared[opts.unwrapKey] : declared;
}
"""


# ───────── extracted/<id>.ts emission for agent_loop nodes ─────────


def emit_types_module(pipeline: Pipeline) -> str | None:
    """``src/types.ts``: one alias per named type the IR never defines.

    An agent loop's declared output can name a type the IR has no fields
    for (``list[InvoiceResult]``). Each becomes ``export type InvoiceResult
    = JsonValue`` here, used by the loop's return type and so by every
    downstream read. The user narrows it once (to an interface, or an
    import of their own), and EmitWriter keeps that edit on re-emit. None
    when there are no such types.
    """
    names = agent_loop_named_types(pipeline)
    if not names:
        return None
    lines = [
        "/**",
        " * Types the pipeline IR names but never defines (generated by rote;",
        " * yours to edit).",
        " *",
        " * Each starts as any JSON value. Narrow it to the real shape once, an",
        " * interface or an import of your own, and every agent loop that",
        " * declares it, and every node reading that output, is typed by it.",
        " * rote keeps your edits on re-emit (a fresh copy lands beside it as",
        " * types.ts.new). JsonValue is spelled out five levels deep, so a",
        " * literal nested deeper than that needs a narrowed type.",
        " */",
        "",
        'import type { JsonValue } from "./signatures/_roteInference";',
        "",
    ]
    lines.extend(f"export type {name} = JsonValue;" for name in names)
    return "\n".join(lines) + "\n"


def agent_tool_servers(pipeline: Pipeline) -> dict[str, str | None]:
    """Candidate MCP servers for agent_loop tool discovery: name → recorded URL.

    ``Node.tools`` names tools without a server (one loop may reach
    several, and an :class:`MCPBinding` is a single server/tool pair), so
    the emitted loop is handed the servers this pipeline is already known
    to talk to and searches them for the declared names.

    Three sources, in descending order of authority:

    1. A loop's own ``tool_servers`` — the IR resolved this tool to this
       server (written by the compiler, or by ``rote compile`` from what
       the baseline actually called). No URL travels with it, so the
       endpoint still resolves from env/registry at run time.
    2. Any node's ``mcp:`` binding, which carries a URL. A loop's bare
       tools are searched here on the theory that a pipeline's loop
       usually reaches the servers the rest of the pipeline already does.
    3. At run time only: the local registry (Node runtimes) and
       ``ROTE_MCP_SERVERS`` (everywhere), which overrides the lot.

    (2) is a guess and (3) is an escape hatch; only (1) is knowledge, which
    is why it also feeds :attr:`Pipeline.required_mcp_servers` and the
    ``rote mcp login`` advisories.
    """
    servers: dict[str, str | None] = {}
    for node in pipeline.nodes:
        if node.mcp is not None and node.mcp.server not in servers:
            servers[node.mcp.server] = node.mcp.url
    for node in pipeline.nodes:
        for server in (node.tool_servers or {}).values():
            servers.setdefault(server, None)
    return dict(sorted(servers.items()))


#: Permissive argument schema for a loop_body sub-node with no declared
#: ``input_schema``. TypeScript cannot derive a schema from a function
#: signature the way Python's ``@beta_tool`` does, so the honest fallback
#: is "an object" — the sub-node still validates its own payload.
_OPEN_TOOL_SCHEMA: dict[str, Any] = {"type": "object", "additionalProperties": True}


def _local_tool_literal(
    sub: Node, call_expr: str, indent: str, *, ts_type: str = "BoundTool"
) -> list[str]:
    schema = sub.input_schema or _OPEN_TOOL_SCHEMA
    desc = sub.description.strip() or f"Run the {sub.id} step."
    return [
        f"{indent}{{",
        f"{indent}    name: {json.dumps(sub.id)},",
        f"{indent}    description: {json.dumps(desc)},",
        f"{indent}    parameters: {json.dumps(schema)},",
        f"{indent}    run: async (args) => {call_expr},",
        f"{indent}}},",
    ]


def emit_agent_loop_module(
    node: Node,
    pipeline: Pipeline,
    *,
    default_model: str,
    generated_by: str,
    workers: bool,
    mcp_backed_ids: frozenset[str],
    sub_node_env_arg: Callable[[Node], str | None] | None = None,
    helpers: Sequence[str] = (),
    workers_ai_model: str | None = None,
) -> str:
    """Emit ``src/extracted/<id>.ts`` as a REAL bounded agent loop.

    This is what replaced the ``throw new Error("… implement me")`` stub.
    A pipeline that hands its one genuinely agentic step back to the user
    has not graduated that step, so the emitted module runs the loop: MCP
    tools bound through the runtime's own MCP helper, ``loop_body``
    sub-nodes bound as callables (already-emitted, already-working steps,
    so the agent drives them per iteration exactly as the IR describes),
    and the inference lane resolved at runtime by ``_roteInference.ts``.

    ``sub_node_env_arg`` lets each adapter supply its own calling
    convention for those sub-nodes — a judge takes an env object on the
    Node runtimes and ``env`` on Workers — because the adapter owns that
    convention and the module shape is all that is shared. ``helpers``
    carries any function those call expressions depend on (the Node
    runtimes' ``requireEnv``), since this module cannot import from the
    workflow file that normally defines them.

    ``workers_ai_model`` opts the module into the Cloudflare lane: the
    binding and its runner are passed IN, so the inference helper itself
    stays free of any Cloudflare import and the Node runtimes can compile
    it without ``@cloudflare/ai-utils`` on their dependency list.
    """
    assert node.kind is NodeKind.AGENT_LOOP
    fn_name = _to_camel_case(node.id)
    model_var, base_var = override_env_vars(node.id)
    max_iterations = (
        node.termination.max_iterations
        if node.termination is not None
        else DEFAULT_AGENT_MAX_ITERATIONS
    )
    tools = list(node.tools or [])
    servers = agent_tool_servers(pipeline) if tools else {}
    pins = dict(sorted((node.tool_servers or {}).items()))
    unresolved = [tool for tool in tools if tool not in pins]
    sub_nodes = [pipeline.node_by_id(sub) for sub in (node.loop_body or [])]

    doc = [
        "/**",
        f" * Agent loop: {node.id}",
        " *",
        f" * {safe_block_comment_line(node.description, fallback=node.id)}",
        " *",
        f" * Auto-generated by {generated_by}. Bounded at {max_iterations} iteration(s)",
        " * and restricted to the tools below — the agent sees nothing else. Which",
        " * lane pays for the inference (your Anthropic key, your Cloudflare account,",
        " * or rote cloud) is resolved at runtime by signatures/_roteInference.ts;",
        f" * {model_var} / {base_var} override the model and endpoint.",
    ]
    if node.mandatory:
        doc.extend(
            [
                " *",
                " * MANDATORY: this node was marked mandatory in the source skill.",
                " * The workflow always calls it; do not make it conditional.",
            ]
        )
    doc.append(" */")

    contract = agent_loop_output(node)
    inference_names = ["runAgentLoop", "type BoundTool"]
    if "JsonValue" in contract.ts_type:
        inference_names.append("type JsonValue")
    if workers and workers_ai_model is not None:
        inference_names.append("type WorkersAiLane")
    imports = [f'import {{ {", ".join(inference_names)} }} from "../signatures/_roteInference";']
    named = sorted({name for found in contract.named_types.values() for name in found})
    named_in_type = [name for name in named if re.search(rf"\b{name}\b", contract.ts_type)]
    if named_in_type:
        imports.append(f'import type {{ {", ".join(named_in_type)} }} from "../types";')
    if tools:
        mcp_types = ", type RoteMcpEnv" if workers else ""
        imports.append(f'import {{ bindAgentTools{mcp_types} }} from "./_roteMcp";')
    for sub in sub_nodes:
        sub_fn = _to_camel_case(sub.id)
        where = "../signatures" if sub.kind is NodeKind.LLM_JUDGE else "."
        imports.append(f'import {{ {sub_fn} }} from "{where}/{sub.id}";')

    consts: list[str] = []
    if tools:
        consts.extend(
            [
                "",
                "/** Tools the IR declared for this loop — the allowlist IS the boundary. */",
                f"const TOOLS: string[] = {json.dumps(tools)};",
                "",
                "/** Servers searched for those tools, with the endpoints the IR recorded. */",
                f"const SERVERS: string[] = {json.dumps(list(servers))};",
                f"const SERVER_URLS: Record<string, string | null> = {json.dumps(servers)};",
                "",
                "/** Tools the IR resolved to a specific server — these bind from that",
                " * server and no other, so two servers exporting one tool name cannot",
                " * silently swap endpoints. Tools absent here fall back to first-wins",
                " * across SERVERS. */",
                f"const TOOL_SERVERS: Record<string, string> = {json.dumps(pins)};",
            ]
        )
        if pins and unresolved:
            consts.extend(
                [
                    "",
                    "// Resolved from the IR: "
                    + ", ".join(f"{tool} -> {server}" for tool, server in pins.items()),
                    "// Still unresolved (searched across SERVERS): " + ", ".join(unresolved),
                ]
            )
        if not servers:
            # Say so in the emitted source rather than letting the loop
            # fail at runtime with "no server provides this tool" and no
            # hint about why nothing was searched.
            consts[-3:-3] = [
                "// NOTE: no MCP server could be resolved at emit time — this loop's",
                "// tools are bare names and no node in the pipeline carries an `mcp:`",
                "// binding to search. The Node runtimes fall back to every server in",
                "// the local rote registry; set ROTE_MCP_SERVERS to name them",
                "// explicitly (required on Cloudflare, which has no registry).",
            ]

    if workers:
        # `unknown` + casts, the same convention the Workers MCP modules
        # use: the workflow's Env is an interface, and an interface has no
        # implicit index signature to satisfy RoteMcpEnv or a string map.
        params = "    input: unknown,\n    env: unknown, // the workflow's Env; cast below"
        bind_call = (
            "await bindAgentTools(\n"
            "        env as RoteMcpEnv,\n"
            "        TOOLS,\n"
            "        SERVERS,\n"
            "        SERVER_URLS,\n"
            "        TOOL_SERVERS,\n"
            "    )"
        )
        env_source = "env as Record<string, string | undefined>"
        if workers_ai_model is not None:
            imports.append('import { runWithTools } from "@cloudflare/ai-utils";')
    else:
        params = "    input: unknown,"
        bind_call = "await bindAgentTools(TOOLS, SERVERS, SERVER_URLS, TOOL_SERVERS)"
        env_source = "process.env"

    local_tools: list[str] = []
    for sub in sub_nodes:
        sub_fn = _to_camel_case(sub.id)
        extra = sub_node_env_arg(sub) if sub_node_env_arg is not None else None
        # A loop_body impl gets its constants on the model's call too, and
        # the model never sees them in the tool's schema (Python merges the
        # same way in the step body). An MCP-backed sub-node does not.
        constants = [] if sub.id in mcp_backed_ids else impl_constant_entries_ts(sub)
        call_args = (
            "{ ...(args as Record<string, unknown>), " + ", ".join(constants) + " }"
            if constants
            else "args"
        )
        call = f"{sub_fn}({call_args})" if extra is None else f"{sub_fn}({call_args}, {extra})"
        local_tools.extend(_local_tool_literal(sub, call, "        "))

    body = [
        "",
        f"export async function {fn_name}(",
        params,
        f"): Promise<{contract.ts_type}> {{",
        f"    const vars = {env_source};",
    ]
    if tools:
        body.append(f"    const bound = {bind_call};")
        body.append("    const tools: BoundTool[] = [...bound.tools];")
    else:
        body.append("    const tools: BoundTool[] = [];")
    if workers_ai_model is not None:
        # Offered, never forced: the lane is only *selected* when the
        # operator pins ROTE_INFERENCE=workers-ai or has no other lane, so
        # binding `ai` in wrangler.jsonc costs nothing until it is used.
        body.extend(
            [
                "    const ai = (env as { AI?: unknown }).AI;",
                "    const workersAi: WorkersAiLane | null = ai",
                "        ? {",
                "              binding: ai,",
                "              model: vars.ROTE_WORKERS_AI_MODEL ?? "
                f"{json.dumps(workers_ai_model)},",
                '              runWithTools: runWithTools as WorkersAiLane["runWithTools"],',
                "          }",
                "        : null;",
            ]
        )
    if local_tools:
        body.append("    // loop_body sub-nodes: real pipeline steps, driven per iteration.")
        body.append("    tools.push(")
        body.extend(local_tools)
        body.append("    );")
    body.extend(
        [
            # Checked inside runAgentLoop: every declared key is present.
            "    return (await runAgentLoop({",
            f"        nodeId: {json.dumps(node.id)},",
            f"        description: {json.dumps(node.description)},",
            "        task: input,",
            f"        model: vars.{model_var} ?? {json.dumps(default_model)},",
            "        tools,",
            f"        maxIterations: {max_iterations},",
            *(["        withheld: bound.withheld,"] if tools else []),
        ]
    )
    if node.termination is not None:
        body.append(f"        termination: {json.dumps(node.termination.condition)},")
    body.extend(
        [
            f"        baseUrl: vars.{base_var} ?? null,",
            "        env: vars,",
            *(["        workersAi,"] if workers_ai_model is not None else []),
            *(
                [f"        outputSchema: {json.dumps(contract.schema)},"]
                if contract.schema is not None
                else []
            ),
            *(
                [f"        outputFormat: {json.dumps(contract.format_schema)},"]
                if contract.format_schema is not None
                else []
            ),
            *(
                [f"        unwrapKey: {json.dumps(contract.unwrap_key)},"]
                if contract.unwrap_key is not None
                else []
            ),
            *(["        outputStrict: true,"] if contract.strict else []),
            f"    }})) as {contract.ts_type};",
            "}",
            "",
        ]
    )
    helper_block = ["", *(h.rstrip("\n") for h in helpers)] if helpers else []
    return "\n".join(doc + [""] + imports + consts + helper_block + body)


def emit_node_agent_loop_module(
    node: Node,
    pipeline: Pipeline,
    *,
    default_model: str,
    generated_by: str,
    mcp_backed_ids: frozenset[str],
) -> str:
    """An agent_loop module for the Node-process runtimes (DBOS-TS, Inngest).

    Both call their steps identically — a judge sub-node takes the same
    explicit env object the workflow's own judge steps build, so
    ``requireEnv`` rides along (the agent module cannot import it from the
    workflow file). Shared rather than copied: two runtimes that emitted
    *different* agent loops would be two implementations of the loop.
    """
    sub_kinds = {pipeline.node_by_id(sub).kind for sub in (node.loop_body or [])}
    return emit_agent_loop_module(
        node,
        pipeline,
        default_model=default_model,
        generated_by=generated_by,
        workers=False,
        mcp_backed_ids=mcp_backed_ids,
        sub_node_env_arg=lambda sub: judge_env_arg(sub) if sub.kind is NodeKind.LLM_JUDGE else None,
        helpers=[REQUIRE_ENV_HELPER] if NodeKind.LLM_JUDGE in sub_kinds else [],
    )


# ───────── a TypeScript implementation beside the pipeline ─────────

#: The first line of a port the compile wrote (:mod:`rote.compiler.ts_port`):
#: the Python module it was ported from, and that module's hash.
PORT_HEADER = "// rote: ported from {impl} sha256:{digest}"
_PORT_HEADER_RE = re.compile(r"^// rote: ported from (\S+) sha256:([0-9a-f]{64})\s*$")


def source_digest(source: str) -> str:
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def ported_from(text: str) -> tuple[str, str] | None:
    """``(impl path, sha256)`` a port's first line names, or None for a file
    rote did not port (a person's own implementation)."""
    match = _PORT_HEADER_RE.match(text.split("\n", 1)[0])
    return (match.group(1), match.group(2)) if match else None


def ts_impl_source(source_dir: Path | None, node: Node) -> str | None:
    """The TypeScript for ``node`` found beside the pipeline.yaml, or None.

    ``<source_dir>/extracted/<node id>.ts`` is emitted verbatim in place of a
    stub, as the Python runtimes emit ``extracted/<module>.py``. A port the
    compile wrote names the Python module it came from by hash and is used
    only while the node still points at that module and it still has that
    hash: a port of code that has since changed would run the old rule under
    the new pipeline. A file with no
    such line is a person's own and is used as it is.
    """
    if source_dir is None:
        return None
    file = source_dir / "extracted" / f"{node.id}.ts"
    if not file.is_file():
        return None
    try:
        text = file.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    origin = ported_from(text)
    if origin is None:
        return text
    # The module is the node's own, never a path the file's first line names.
    impl = (node.impl or "").partition(":")[0]
    python = source_dir / impl
    if not impl or origin[0] != impl or not python.is_file():
        return None
    try:
        current = python.read_text(encoding="utf-8")
    except UnicodeDecodeError:
        return None
    return text if source_digest(current) == origin[1] else None
