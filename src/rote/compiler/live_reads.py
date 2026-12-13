"""The read-only tool calls a compile makes itself.

The prefix run (:mod:`rote.compiler.prefix`) runs a pipeline's code steps on
the skill's sample input, with a baseline's recorded tool results standing in
for the calls. A compile with no baseline had nothing to stand in, so every
step after a tool call was "not reached", and the code that reads a tool's
answer was checked only by tests the same model wrote. A skill whose text was
wrong about its tool compiled clean and failed 4 of 12 fresh inputs once
deployed (``examples/fresh-inputs``, license-check's first version).

So when the prefix reaches a tool call no recording answers, rote makes the
call itself, with the arguments the pipeline built from the sample, and the
prefix runs again with the answer. Three limits, all the ones
:func:`rote.compiler.replay.runtime_shapes` already keeps:

- Only a tool the compile is grounded in from a live ``tools/list`` is
  called (:func:`grounded_live`), so the user's ``--tool-discovery`` choice
  decides which servers a skill can reach. A logged-in server whose tools
  were only offered to the structure pass is not called unless the plan
  adopted one of them.
- Only a tool its server marks ``readOnlyHint`` (or a server the user
  registered read-only) is called: :func:`rote.eval.baseline.read_only_allowlist`,
  the one gate a baseline run uses.
- A call that fails is not retried and not guessed: its step stays without a
  result, and the failure is an open question.

A compile makes at most :data:`MAX_CALLS` of them. The answers are kept for
the whole compile, so a repair round's verification sends nothing twice.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any

from rote.compiler.grounding import ContractQuestion

#: The most tool calls one compile makes for itself.
MAX_CALLS = 100
#: How long one call may take.
CALL_TIMEOUT_SECONDS = 30.0
#: The most calls in flight at once: a burst reads as abuse to a server, and a
#: rate-limited call is a failed one here.
MAX_CONCURRENT = 4

#: One call the pipeline would make: ``(node id, server, tool, arguments)``.
Wanted = tuple[str, str, str, dict[str, Any]]


def grounded_live(tools: dict[tuple[str, str], Any] | None, server: str, tool: str) -> bool:
    """Whether the compile's grounding holds this tool from a live ``tools/list``.

    The read-only gate is opened over every server the compile listed, which
    includes logged-in servers whose tools were only offered. This is the
    second half: the tool must be one the compile is grounded in now.
    """
    schema = (tools or {}).get((server, tool))
    return schema is not None and getattr(schema, "origin", None) == "live"


def _key(server: str, tool: str, arguments: dict[str, Any]) -> str:
    return json.dumps([server, tool, arguments], sort_keys=True, default=str)


@dataclass
class LiveReads:
    """The calls made so far, and which tools may be called at all."""

    #: ``mcp__<server>__<tool>`` ids the read-only gate lets through.
    read_only: frozenset[str]
    log: Callable[[str], None] = lambda _line: None
    #: Injected by tests: ``async (server, tool, arguments) -> value``.
    call: Callable[[str, str, dict[str, Any]], Any] | None = None
    _answers: dict[str, Any] = field(default_factory=dict)
    #: ``{call key: (node id, server.tool, why)}`` for each call that failed.
    _failed: dict[str, tuple[str, str, str]] = field(default_factory=dict)
    _over: bool = False

    def allows(self, server: str, tool: str) -> bool:
        from rote.mcp.live_tools import mcp_tool_id

        return mcp_tool_id(server, tool) in self.read_only

    def observations(self) -> tuple[Any, ...]:
        """Every answer so far, as the records a baseline's calls are."""
        return tuple(self._answers.values())

    def fetch(self, wanted: Iterable[Wanted]) -> int:
        """Make each wanted call not made before; how many answered.

        Synchronous on purpose: verification is, and it runs inside the
        compile's event loop, so the calls go out on a thread of their own.
        """
        todo: dict[str, Wanted] = {}
        for node_id, server, tool, arguments in wanted:
            key = _key(server, tool, arguments)
            if key in self._answers or key in self._failed or key in todo:
                continue
            if not self.allows(server, tool):
                continue
            if len(self._answers) + len(self._failed) + len(todo) >= MAX_CALLS:
                if not self._over:
                    self._over = True
                    self.log(
                        f"live reads: stopped at {MAX_CALLS} calls; the steps after the "
                        "remaining tool calls are not checked on the sample inputs"
                    )
                break
            todo[key] = (node_id, server, tool, arguments)
        if not todo:
            return 0
        with ThreadPoolExecutor(max_workers=1) as pool:
            results = pool.submit(asyncio.run, self._call_all(list(todo.values()))).result()
        answered = 0
        for (key, (node_id, server, tool, arguments)), result in zip(
            todo.items(), results, strict=True
        ):
            if isinstance(result, BaseException) or result is None:
                # An answer of nothing cannot stand in for a call (a recording
                # of None means "no sample"), so it is said, not counted.
                why = "it returned nothing" if result is None else type(result).__name__
                self._failed[key] = (node_id, f"{server}.{tool}", why)
                self.log(f"live reads: {server}.{tool} for {node_id} failed ({why})")
                continue
            from rote.eval.baseline import ObservedToolCall

            self._answers[key] = ObservedToolCall(
                server=server,
                tool=tool,
                input=arguments,
                result=json.dumps(result, default=str),
            )
            answered += 1
        if answered:
            self.log(
                f"live reads: {answered} read-only call(s) made with the arguments the "
                "pipeline built from a sample input"
            )
        return answered

    async def _call_all(self, calls: list[Wanted]) -> list[Any]:
        call = self.call
        if call is None:
            from rote.mcp._runtime_helper import call_mcp_tool

            async def call(server: str, tool: str, arguments: dict[str, Any]) -> Any:
                return await call_mcp_tool(server, None, tool, dict(arguments))

        slots = asyncio.Semaphore(MAX_CONCURRENT)

        async def _one(server: str, tool: str, arguments: dict[str, Any]) -> Any:
            async with slots, asyncio.timeout(CALL_TIMEOUT_SECONDS):
                return await call(server, tool, arguments)

        return await asyncio.gather(
            *(_one(server, tool, arguments) for _node, server, tool, arguments in calls),
            return_exceptions=True,
        )

    def questions(self) -> list[ContractQuestion]:
        """One open question per call that failed, and one for calls never made."""
        questions = [
            ContractQuestion(
                node_id=node_id,
                text=(
                    f"rote called {name} itself, with the arguments this step builds from a "
                    f"sample input, and the call failed ({why}). The steps that read its "
                    "answer were not run on that input"
                ),
            )
            for node_id, name, why in sorted(set(self._failed.values()))
        ]
        if self._over:
            questions.append(
                ContractQuestion(
                    node_id="(live reads)",
                    text=(
                        f"rote stopped calling tools at {MAX_CALLS} calls, so on some sample "
                        "inputs the steps after a tool call were not run"
                    ),
                )
            )
        return questions

    def summary(self) -> str | None:
        """What the compile output says about the calls, or ``None`` for none."""
        if not self._answers and not self._failed:
            return None
        tools = sorted({f"{o.server}.{o.tool}" for o in self._answers.values()})
        text = f"{len(self._answers)} read-only tool call(s) made for real"
        if tools:
            text += f" ({', '.join(tools)})"
        if self._failed:
            text += f", {len(self._failed)} failed"
        return text


async def open_reads(
    servers: Iterable[str], log: Callable[[str], None] = lambda _line: None
) -> LiveReads | None:
    """A :class:`LiveReads` over ``servers``' read-only tools, or ``None`` for none.

    ``servers`` are the ones the compile listed live. Each is asked once more
    for its tools, through the gate a baseline run uses.
    """
    from rote.eval.baseline import read_only_allowlist

    names = sorted(set(servers))
    if not names:
        return None
    try:
        allowed, _denied, skipped = await read_only_allowlist(names)
    except Exception as e:  # noqa: BLE001 (best-effort: no live reads, never a dead compile)
        log(f"live reads: none ({type(e).__name__})")
        return None
    for server, why in sorted(skipped.items()):
        log(f"live reads: none on {server!r} ({why})")
    if not allowed:
        return None
    return LiveReads(read_only=frozenset(allowed), log=log)
