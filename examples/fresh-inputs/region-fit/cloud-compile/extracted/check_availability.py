"""2. Check availability, ten regions at a time: direct-API backend stub.

rote wrote this from the IR (no model). The pipeline's default backend
does not import it; `rote emit --backend api` does.
"""

from __future__ import annotations

from typing import Any


def check_availability(request: dict, group_regions: list, arg_filters: list) -> dict:
    """Returns a value matching this JSON Schema:

    {
     "properties": {
      "content": {
       "description": "Decoded tool answer, parsed from the JSON text",
       "properties": {
        "result": {
         "description": "Result of the availability lookup",
         "properties": {
          "cfn_resources": {
           "description": "Maps each resource type to an object of region id to status; a single-region group gives the status string itself in place of that object",
           "properties": {},
           "type": "object"
          }
         },
         "required": [
          "cfn_resources"
         ],
         "type": "object"
        }
       },
       "required": [
        "result"
       ],
       "type": "object"
      }
     },
     "required": [
      "content"
     ],
     "type": "object"
    }
    """
    raise NotImplementedError("direct API for aws.aws___get_regional_availability is not written: no recorded traffic shows its request and response, and rote does not write vendor calls from memory. The default MCP backend makes this call")
