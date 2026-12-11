"""The acceptance check for one region-fit run.

The skill's own text is the specification:

  "A resource type is available in a region only when its status there is
   exactly `isAvailableIn`. Any other status counts as missing."
  "Ready regions: one bullet per region that is missing nothing"
  "Blocked regions: a table with one row per other region and three columns:
   the region id, how many resource types are missing, and the missing
   resource types"

A report passes when all of these hold against a reference the checker
builds itself from the same public server, for the same resource types:

  1. ready: every region that is missing nothing is named on a line that
     names no blocked region and no resource type, and the report says of
     none of them that a resource type is missing.
  2. blocked: for every other region, the report names exactly the missing
     resource types, no more and no fewer, and it names no region the
     server does not list.
  3. counts: the number the report gives for a blocked region is the number
     of resource types it is missing.

The check is about those facts, not layout. A line that names a region and
one or more resource types is read as "these are missing there", whatever
the line is (a table row, a bullet, a sentence), so a report grouped by
resource type is read the same way. `order` records whether the rows are
sorted as the skill asks. It is reported and is not part of passing.

The same function scores the original skill's answer and the compiled
pipeline's. It reads the report text only: nothing about who produced it.
"""

from __future__ import annotations

import json
import re

AWS = "https://knowledge-mcp.global.api.aws"

SKILL = "region-fit"
SERVERS = {"aws": AWS}
TOOLS = ["mcp__aws__aws___list_regions", "mcp__aws__aws___get_regional_availability"]

RESOURCE = re.compile(r"AWS::[A-Za-z0-9]+::[A-Za-z0-9]+")
REGION_SHAPED = re.compile(r"(?<![A-Za-z0-9-])[a-z]{2,5}(?:-[a-z]+){1,3}-\d+(?![A-Za-z0-9-])")
GROUP = 10


def pipeline_input(item: dict) -> dict:
    return {"resources": item["resources"]}


def _value(text: str) -> object:
    data = json.loads(text)
    if "content" not in data:
        raise RuntimeError(f"the server answered {text[:300]}")
    return data["content"]["result"]


def _missing(
    regions: list[str], resources: list[str], answers: list[tuple[list[str], dict]]
) -> dict:
    """``{region: [missing resource types, in input order]}`` for every region."""
    status: dict[str, dict[str, str]] = {region: {} for region in regions}
    for group, per_resource in answers:
        for resource, by_region in per_resource.items():
            if isinstance(by_region, str):  # a single-region call
                by_region = {group[0]: by_region}
            for region, state in by_region.items():
                status[region][resource] = state
    return {
        region: [r for r in resources if status[region].get(r) != "isAvailableIn"]
        for region in regions
    }


async def reference(item: dict) -> dict:
    from fastmcp import Client

    async with Client(AWS) as c:
        listed = _value((await c.call_tool("aws___list_regions", {})).content[0].text)
        names = {r["region_id"]: r["region_long_name"] for r in listed}
        regions = list(names)
        answers = []
        for start in range(0, len(regions), GROUP):
            group = regions[start : start + GROUP]
            result = await c.call_tool(
                "aws___get_regional_availability",
                {"resource_type": "cfn", "regions": group, "filters": item["resources"]},
            )
            answers.append((group, _value(result.content[0].text)["cfn_resources"]))
    return {"regions": names, "missing": _missing(regions, item["resources"], answers)}


def own(calls: list[dict], item: dict) -> dict | None:
    """The reference as the agent's own tool results give it, or None."""
    names: dict[str, str] = {}
    answers = []
    try:
        for call in calls:
            if call["tool"].endswith("list_regions"):
                names = {r["region_id"]: r["region_long_name"] for r in _value(call["result"])}
            elif call["tool"].endswith("get_regional_availability"):
                group = list((call.get("arguments") or {}).get("regions") or [])
                answers.append((group, _value(call["result"])["cfn_resources"]))
    except (ValueError, KeyError, TypeError, RuntimeError):
        return None
    if not names or not answers:
        return None
    covered = {region for group, _ in answers for region in group}
    if covered != set(names):
        return None
    return {"regions": names, "missing": _missing(list(names), item["resources"], answers)}


def same(a: dict, b: dict) -> bool:
    return a == b


def _region_pattern(regions: list[str]) -> re.Pattern[str]:
    longest_first = sorted(regions, key=len, reverse=True)
    return re.compile(
        r"(?<![A-Za-z0-9-])(" + "|".join(map(re.escape, longest_first)) + r")(?![A-Za-z0-9-])"
    )


def check(report: str, ref: dict) -> dict:
    missing = {region: set(types) for region, types in ref["missing"].items()}
    region_re = _region_pattern(list(ref["regions"]))
    said_missing: dict[str, set[str]] = {}
    said_count: dict[str, list[int]] = {}
    said_ready: set[str] = set()
    row_order: list[str] = []
    # A region id the server does not list: the report made it up.
    invented = sorted(set(REGION_SHAPED.findall(report)) - set(ref["regions"]))
    for line in report.splitlines():
        regions = region_re.findall(line)
        if not regions:
            continue
        types = RESOURCE.findall(line)
        if not types:
            # A line of ready regions names no blocked one. A line that lists
            # every region ("Regions checked: ...") says nothing about any.
            if all(not missing[region] for region in regions):
                said_ready.update(regions)
            continue
        for region in regions:
            said_missing.setdefault(region, set()).update(types)
        if len(regions) == 1:
            row_order.append(regions[0])
            rest = RESOURCE.sub(" ", region_re.sub(" ", line))
            said_count.setdefault(regions[0], []).extend(
                int(n) for n in re.findall(r"(?<![\w.])\d+(?![\w.])", rest)
            )
    ready = {region for region, types in missing.items() if not types}
    blocked = {region: types for region, types in missing.items() if types}
    ready_ok = ready <= said_ready and not (ready & said_missing.keys())
    blocked_ok = said_missing == blocked and not invented
    counts_ok = all(said_count.get(region) == [len(types)] for region, types in blocked.items())
    wanted_order = sorted(blocked, key=lambda region: (len(blocked[region]), region))
    return {
        "ready": ready_ok,
        "blocked": blocked_ok,
        "counts": counts_ok,
        "pass": ready_ok and blocked_ok and counts_ok,
        "order": row_order == wanted_order,
        "wrong_regions": sorted(
            [region for region in missing if said_missing.get(region, set()) != missing[region]]
            + invented
        ),
    }
