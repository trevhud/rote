import json
from typing import Any


def _unwrap_list(value: Any) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("search_docs is text that is not JSON; no results can be read")
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("results"), list):
            return value["results"]
        for v in value.values():
            if isinstance(v, list):
                return v
        for v in value.values():
            if isinstance(v, (dict, str)):
                try:
                    return _unwrap_list(v)
                except ValueError:
                    continue
    raise ValueError("search_docs has no list of results")


def _text(value: Any, keys: tuple) -> Any:
    if isinstance(value, dict):
        for k in keys:
            if k in value:
                return _text(value[k], keys)
        for v in value.values():
            r = _text(v, keys)
            if r is not None:
                return r
        return None
    if value is None:
        return None
    if isinstance(value, bool):
        return str(value).lower()
    if isinstance(value, (str, int, float)):
        return str(value)
    return None


def pick_reading_list(request: dict, search_docs: Any, kept_results: int = 5) -> dict:
    results = _unwrap_list(search_docs)
    out = []
    # skill: "Keep the first 5 results. For each, keep its title and its link."
    for row in results[:kept_results]:
        if not isinstance(row, dict):
            raise ValueError("result record is not an object")
        title = _text(row.get("title"), ("value", "text", "title"))
        if title is None:
            raise ValueError("field 'title' is missing from a search result")
        url = None
        for key in ("contentUrl", "url", "link"):
            if key in row:
                url = _text(row[key], ("value", "url", key))
                if url is not None:
                    break
        if url is None:
                raise ValueError("field 'contentUrl' is missing from a search result")
        out.append({"title": title, "url": url, "row": row})
    return {"reading_list": out}
