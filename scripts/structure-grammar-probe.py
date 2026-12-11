"""Does the Messages API accept the structure pass's answer schemas, and with how much room?

An eval, run by hand: it calls the API (a refused request costs nothing, an
accepted one a few tokens). Needs ANTHROPIC_API_KEY. Run it whenever a field
is added to `rote.compiler.system1.structure.SCHEMA`:

    python scripts/structure-grammar-probe.py

The API compiles an answer schema into a grammar and refuses one that is too
large. For each schema this prints whether it is accepted and how many more
plain string fields a node could gain before it is refused. Keep the room
above zero for both, and update the figures in structure.py's comment.
"""

from __future__ import annotations

import copy
from typing import Any

import anthropic

from rote.compiler.system1 import structure
from rote.inference._runtime_helper import structured_output_schema

MODEL = structure.MODELS["haiku"]


def accepted(client: anthropic.Anthropic, schema: dict[str, Any]) -> bool:
    try:
        client.messages.create(
            model=MODEL,
            max_tokens=8,
            messages=[{"role": "user", "content": "Reply with an empty plan."}],
            output_config={
                "format": {
                    "type": "json_schema",
                    "schema": structured_output_schema(schema, node_id="probe"),
                }
            },
        )
    except anthropic.BadRequestError as e:
        if "grammar" not in str(e):
            raise
        return False
    return True


def room(client: anthropic.Anthropic, schema: dict[str, Any]) -> int:
    """How many plain string fields a node can gain: -1 when refused as it is."""
    if not accepted(client, schema):
        return -1
    low, high = 0, 64
    while low < high:
        middle = (low + high + 1) // 2
        trial = copy.deepcopy(schema)
        node = trial["properties"]["nodes"]["items"]
        for index in range(middle):
            node["properties"][f"probe_{index}"] = {"type": "string"}
            node["required"].append(f"probe_{index}")
        if accepted(client, trial):
            low = middle
        else:
            high = middle - 1
    return low


def main() -> None:
    client = anthropic.Anthropic()
    for name in ("SCHEMA", "WIRE_SCHEMA", "SECOND_OPINION_WIRE_SCHEMA"):
        print(f"{name}: room for {room(client, getattr(structure, name))} more string field(s)")


if __name__ == "__main__":
    main()
