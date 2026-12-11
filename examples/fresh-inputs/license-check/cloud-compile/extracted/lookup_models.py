"""1. Look the models up: direct-API backend stub.

rote wrote this from the IR (no model). The pipeline's default backend
does not import it; `rote emit --backend api` does.
"""

from __future__ import annotations

from typing import Any


def lookup_models(request: dict, arg_repo_ids: list) -> str:
    """Returns a value matching this JSON Schema:

    {
     "description": "Markdown text (inferred from the skill: the tool returns one markdown text, not JSON) with a '# owner/name' section per model, in the order of repo_ids",
     "type": "string"
    }
    """
    raise NotImplementedError("direct API for huggingface.hub_repo_details is not written: no recorded traffic shows its request and response, and rote does not write vendor calls from memory. The default MCP backend makes this call")
