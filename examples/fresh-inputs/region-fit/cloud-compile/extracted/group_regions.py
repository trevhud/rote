import json
from typing import Any


def _parse(value):
    if isinstance(value, (str, bytes)):
        text = value.decode() if isinstance(value, bytes) else value
        try:
            return _parse(json.loads(text))
        except ValueError:
            raise ValueError("list_regions is text that is not JSON")
    return value


def _find_list(value):
    value = _parse(value)
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        if "result" in value and isinstance(_parse(value["result"]), list):
            return _parse(value["result"])
        for key in ("content",):
            if key in value:
                try:
                    return _find_list(value[key])
                except ValueError:
                    pass
        for v in value.values():
            try:
                return _find_list(v)
            except ValueError:
                continue
    raise ValueError("list_regions holds no list of regions")


def _region_id(rec):
    if isinstance(rec, str):
        return rec
    if isinstance(rec, dict) and "region_id" in rec:
        v = rec["region_id"]
        if isinstance(v, dict):
            for inner in v.values():
                if isinstance(inner, (str, int)):
                    return str(inner)
            raise ValueError("region_id has no value")
        if v is None:
            raise ValueError("region_id is missing")
        return str(v)
    raise ValueError("region record lacks region_id")


def group_regions(request: dict, list_regions: Any, group_size: int = 10) -> dict:
    """Split region ids into groups of at most group_size, in order."""
    records = _find_list(list_regions)
    ids = [_region_id(r) for r in records]
    # skill: "Split the region ids into groups of 10, in the order step 1 returned them"
    items = [ids[i:i + group_size] for i in range(0, len(ids), group_size)]
    return {"items": items}
