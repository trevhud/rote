"""Record every call the generated tests make to a compiled function.

Copied into the sandbox scratch dir and run as the test launcher
(:mod:`rote.compiler.ts_port`). Standard library and pytest only: it runs in
the generated tests' environment, not rote's.

``rote-trace.json`` beside this file names the functions (``[[module,
symbol], ...]``). Each is wrapped before the tests import it, and every call
whose arguments and result are plain JSON is written to ``rote-calls.json``
as ``{"target": "module:symbol", "input": {...}, "output": ...}``, or
``"error": <exception type>`` when the call raised. The input is the keyword
form of the call as it was made, copied before the call, so a function that
changes its argument is still recorded as called. A default is not filled in:
a pipeline leaves an optional input out, and a port must apply the default
itself to match.
"""

from __future__ import annotations

import functools
import importlib
import inspect
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
#: Enough to hold a module to its tests without the record growing unbounded
#: under a parametrized sweep.
MAX_CALLS_PER_TARGET = 200
MAX_CASE_BYTES = 100_000

CALLS: list[dict[str, Any]] = []
COUNTS: dict[str, int] = {}


def _json(value: Any) -> Any:
    """``value`` as a JSON round trip, or raise (NaN, or a value JSON cannot hold)."""
    text = json.dumps(value, allow_nan=False)
    if len(text) > MAX_CASE_BYTES:
        raise ValueError("too large to record")
    return json.loads(text)


def _keywords(signature: inspect.Signature, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
    bound = signature.bind(*args, **kwargs)
    payload: dict[str, Any] = {}
    for name, value in bound.arguments.items():
        kind = signature.parameters[name].kind
        if kind is inspect.Parameter.VAR_POSITIONAL:
            if value:
                raise ValueError("positional extras have no keyword form")
        elif kind is inspect.Parameter.VAR_KEYWORD:
            payload.update(value)
        else:
            payload[name] = value
    return _json(payload)


def _traced(target: str, function: Any) -> Any:
    signature = inspect.signature(function)

    @functools.wraps(function)
    def call(*args: Any, **kwargs: Any) -> Any:
        try:
            payload = _keywords(signature, args, kwargs)
        except (TypeError, ValueError):
            return function(*args, **kwargs)  # not a call the pipeline could make
        record: dict[str, Any] = {"target": target, "input": payload}
        try:
            result = function(*args, **kwargs)
        except Exception as exc:
            record["error"] = type(exc).__name__
            _keep(record)
            raise
        try:
            record["output"] = _json(result)
        except (TypeError, ValueError):
            return result
        _keep(record)
        return result

    return call


def _keep(record: dict[str, Any]) -> None:
    seen = COUNTS.get(record["target"], 0)
    if seen < MAX_CALLS_PER_TARGET:
        COUNTS[record["target"]] = seen + 1
        CALLS.append(record)


def pytest_configure(config: Any) -> None:
    for module_name, symbol in json.loads((HERE / "rote-trace.json").read_text("utf-8")):
        try:
            module = importlib.import_module(module_name)
        except Exception:  # noqa: BLE001 (the tests report a module that does not import)
            continue
        function = getattr(module, symbol, None)
        if inspect.isfunction(function) and not inspect.iscoroutinefunction(function):
            setattr(module, symbol, _traced(f"{module_name}:{symbol}", function))


def pytest_sessionfinish(session: Any, exitstatus: Any) -> None:
    (HERE / "rote-calls.json").write_text(json.dumps(CALLS), encoding="utf-8")


if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main(sys.argv[1:], plugins=[sys.modules[__name__]]))
