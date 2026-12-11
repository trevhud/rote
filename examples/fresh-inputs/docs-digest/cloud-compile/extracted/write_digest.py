from typing import Any
import json


def _outline_text(value: Any) -> str:
    if value is None:
        raise ValueError("read_repo_outline is missing: no wiki outline arrived")
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if "result" in value:
            return _outline_text(value["result"])
        for key in ("outline", "text", "content", "structure"):
            if key in value:
                return _outline_text(value[key])
        if len(value) == 1:
            return _outline_text(next(iter(value.values())))
        return json.dumps(value, indent=2)
    if isinstance(value, list):
        if all(isinstance(v, str) for v in value):
            return "\n".join(value)
        return json.dumps(value, indent=2)
    return json.dumps(value)


def write_digest(request: dict, pick_reading_list: dict, read_repo_outline: Any) -> dict:
    """Build the markdown digest."""
    if not isinstance(pick_reading_list, dict) or "reading_list" not in pick_reading_list:
        raise ValueError("pick_reading_list.reading_list is missing")
    lines = ["## Reading list", ""]
    # skill: "one bullet per kept result, the title linked to its URL."
    for item in pick_reading_list["reading_list"]:
        lines.append("- [%s](%s)" % (item["title"], item["url"]))
    outline = _outline_text(read_repo_outline)
    lines += ["", "## Repo outline", "", outline]
    return {"digest": "\n".join(lines)}
