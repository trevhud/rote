import json
from typing import Any


def _find_list(value: Any) -> list:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("list_regions: text is not JSON; cannot find region_id")
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if "region_id" in value:
            return [value]
        for v in value.values():
            try:
                found = _find_list(v)
            except ValueError:
                continue
            if found and all(isinstance(x, dict) for x in found):
                return found
    raise ValueError("list_regions: no list of regions with region_id found")


def _text(value: Any) -> str:
    if isinstance(value, dict):
        for v in value.values():
            if isinstance(v, (str, int, float)) and not isinstance(v, bool):
                return str(v)
        return ""
    if value is None:
        return ""
    return str(value)


def write_report(request: dict, missing_by_region: dict, list_regions: Any) -> dict:
    names = {}
    for rec in _find_list(list_regions):
        if not isinstance(rec, dict) or "region_id" not in rec:
            raise ValueError("list_regions: record lacks field region_id")
        names[_text(rec["region_id"])] = _text(rec.get("region_long_name"))
    if isinstance(missing_by_region, dict):
        entries = missing_by_region.get("missing_by_region")
    else:
        entries = missing_by_region
    if not isinstance(entries, list):
        raise ValueError("missing_by_region: expected a list")
    # skill: "one bullet per region that is missing nothing, as
    # `region id (long name)`, sorted by region id."
    ready = sorted(
        [e for e in entries if e["missing_count"] == 0 and not e["missing"]],
        key=lambda e: e["region_id"],
    )
    # skill: "Sort the rows by the number
    # missing, fewest first, then by region id."
    blocked = sorted(
        [e for e in entries if e["missing"] or e["missing_count"]],
        key=lambda e: (e["missing_count"], e["region_id"]),
    )
    # skill: "Return a markdown document with two sections:"
    lines = ["## Ready regions", ""]
    for e in ready:
        lines.append("- %s (%s)" % (e["region_id"], names.get(e["region_id"], "")))
    lines += ["", "## Blocked regions", "", "| Region | Missing count | Missing resource types |", "| --- | --- | --- |"]
    for e in blocked:
        lines.append("| %s | %d | %s |" % (e["region_id"], e["missing_count"], ", ".join(e["missing"])))
    return {"report": "\n".join(lines) + "\n"}
