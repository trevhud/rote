"""1. Search Microsoft Learn: direct-API backend stub.

rote wrote this from the IR (no model). The pipeline's default backend
does not import it; `rote emit --backend api` does.
"""

from __future__ import annotations

from typing import Any


def search_docs(request: dict, arg_query: str) -> dict:
    """Returns a value matching this JSON Schema:

    {
     "properties": {
      "results": {
       "description": "Search results, up to 10, in ranked order",
       "items": {
        "properties": {
         "content": {
          "description": "Content excerpt of the result",
          "type": [
           "string",
           "null"
          ]
         },
         "contentUrl": {
          "description": "Link to the article",
          "type": "string"
         },
         "content_omitted": {
          "description": "Whether the content was omitted",
          "type": "boolean"
         },
         "extensionData": {
          "description": "Extra data attached to the result",
          "properties": {},
          "type": [
           "object",
           "null"
          ]
         },
         "id": {
          "description": "Result identifier, if any",
          "type": [
           "string",
           "null"
          ]
         },
         "title": {
          "description": "Article title",
          "type": "string"
         }
        },
        "required": [
         "title",
         "contentUrl"
        ],
        "type": "object"
       },
       "type": "array"
      }
     },
     "required": [
      "results"
     ],
     "type": "object"
    }
    """
    raise NotImplementedError("direct API for mslearn.microsoft_docs_search is not written: no recorded traffic shows its request and response, and rote does not write vendor calls from memory. The default MCP backend makes this call")
