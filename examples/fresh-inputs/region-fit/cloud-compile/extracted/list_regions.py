"""1. List the regions: direct-API backend stub.

rote wrote this from the IR (no model). The pipeline's default backend
does not import it; `rote emit --backend api` does.
"""

from __future__ import annotations

from typing import Any


def list_regions(request: dict) -> list:
    """Returns a value matching this JSON Schema:

    {
     "description": "Decoded tool result: list of regions, inferred from the skill's content.result list",
     "items": {
      "properties": {
       "region_id": {
        "description": "Region id such as us-east-1",
        "type": "string"
       },
       "region_long_name": {
        "description": "Human-readable region name",
        "type": "string"
       }
      },
      "required": [
       "region_id",
       "region_long_name"
      ],
      "type": "object"
     },
     "type": "array"
    }
    """
    raise NotImplementedError("direct API for aws.aws___list_regions is not written: no recorded traffic shows its request and response, and rote does not write vendor calls from memory. The default MCP backend makes this call")
