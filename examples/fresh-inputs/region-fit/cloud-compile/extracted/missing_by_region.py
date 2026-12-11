import json
from typing import Any

AVAILABLE = "isAvailableIn"


def _load(v):
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            return v
    return v


def _find(obj):
    obj = _load(obj)
    if isinstance(obj, dict):
        if "errorMessage" in obj and "content" not in obj:
            raise ValueError("availability check failed: " + str(obj["errorMessage"]))
        if "cfn_resources" in obj:
            return _load(obj["cfn_resources"])
        for v in obj.values():
            r = _find(v)
            if r is not None:
                return r
    elif isinstance(obj, list):
        for v in obj:
            r = _find(v)
            if r is not None:
                return r
    return None


def _status(v):
    if isinstance(v, dict):
        if "status" not in v:
            raise ValueError("status field missing in availability record")
        v = v["status"]
    return v if isinstance(v, str) else str(v)


def _item_regions(item):
    item = _load(item)
    if not isinstance(item, dict):
        return None
    regs = item.get("regions")
    if regs is None and isinstance(item.get("arguments"), dict):
        regs = item["arguments"].get("regions")
    return regs


def missing_by_region(request: dict, check_availability: Any) -> dict:
    resources = request.get("resources")
    if not isinstance(resources, list):
        raise ValueError("resources is required")
    items = _load(check_availability)
    if not isinstance(items, list):
        items = [items]
    records = {}
    for item in items:
        cfn = _find(item)
        if cfn is None:
            raise ValueError("cfn_resources missing from availability answer")
        if not isinstance(cfn, dict):
            raise ValueError("cfn_resources is not a mapping")
        for rtype, val in cfn.items():
            if isinstance(val, dict) and not ("status" in val and len(val) == 1):
                for region, st in val.items():
                    records.setdefault(region, {})[rtype] = st
            else:
                regs = _item_regions(item)
                if not regs or len(regs) != 1:
                    raise ValueError("single-region answer needs its region id (regions)")
                records.setdefault(regs[0], {})[rtype] = val
    out = []
    for region, rec in records.items():
        missing = []
        for rt in resources:
            st = _status(rec[rt]) if rt in rec else "Not Found"
            # skill: "A resource type is available in a region only when its status there is"
            if st != AVAILABLE:
                missing.append(rt)
        out.append({"region_id": region, "missing": missing, "missing_count": len(missing), "row": dict(rec)})
    return {"missing_by_region": out}
