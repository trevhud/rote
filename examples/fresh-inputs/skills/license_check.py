"""The acceptance check for one license-check run.

The skill's own text is the specification: its verdict table, and

  "A table with one row per model, in the order the input gave them, and
   four columns: the model id, its license id (`none` when it has no license
   or was not found), whether it is gated (`yes` or `no`), and the verdict."
  "One line of totals after the table"

A report passes when all of these hold against a reference the checker
builds itself from the Hugging Face Hub's public REST API
(`https://huggingface.co/api/models/<id>`), which is not the MCP server the
skill calls:

  1. rows: every model has a table row whose license, gated and verdict
     cells are right.
  2. totals: the totals line gives the right number for each verdict.

The check reads cells, not layout: case, backticks, bold and a lock emoji
beside `yes` are ignored. `order` records whether the rows are in the
input's order. It is reported and is not part of passing.

The same function scores the original skill's answer and the compiled
pipeline's. It reads the report text only: nothing about who produced it.
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request

HUGGINGFACE = "https://huggingface.co/mcp"

SKILL = "license-check"
SERVERS = {"huggingface": HUGGINGFACE}
TOOLS = ["mcp__huggingface__hub_repo_details"]

APPROVED = {"apache-2.0", "mit", "bsd-2-clause", "bsd-3-clause", "cc0-1.0", "cc-by-4.0"}
VERDICTS = ("approved", "legal-review", "blocked", "not-found")


def pipeline_input(item: dict) -> dict:
    return {"models": item["models"]}


def verdict(found: bool, license_id: str | None) -> str:
    """The skill's table, first rule that matches."""
    if not found:
        return "not-found"
    if license_id is None:
        return "blocked"
    if "-nc" in license_id:
        return "blocked"
    if license_id in APPROVED:
        return "approved"
    return "legal-review"


def _row(model: str, found: bool, license_id: str | None, gated: bool) -> dict:
    return {
        "model": model,
        "license": license_id or "none",
        "gated": "yes" if gated else "no",
        "verdict": verdict(found, license_id),
    }


def _hub(model: str) -> dict:
    request = urllib.request.Request(
        f"https://huggingface.co/api/models/{model}", headers={"User-Agent": "rote-example-check"}
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            data = json.loads(response.read())
    except urllib.error.HTTPError as error:
        if error.code in (401, 404):  # the Hub answers 401 for a model it does not have
            return _row(model, False, None, False)
        raise
    license_id = (data.get("cardData") or {}).get("license")
    if not isinstance(license_id, str):
        license_id = None
    return _row(model, True, license_id, bool(data.get("gated")))


async def reference(item: dict) -> dict:
    return {"rows": [_hub(model) for model in item["models"]]}


def own(calls: list[dict], item: dict) -> dict | None:
    """The reference as the agent's own tool result gives it, or None."""
    text = next((c["result"] for c in calls if c["tool"].endswith("hub_repo_details")), None)
    if text is None:
        return None
    # One section per model, in the order asked. A renamed model's heading
    # carries its current name, so sections are matched by position.
    sections: list[str] = []
    for line in text.splitlines():
        if re.match(r"^# \S+\s*$", line):
            sections.append("")
        elif sections:
            sections[-1] += line + "\n"
    if len(sections) != len(item["models"]):
        return None
    rows = []
    for model, body in zip(item["models"], sections):
        found = not re.search(r"^- Error:", body, flags=re.MULTILINE)
        license_line = re.search(r"^- \*\*License:\*\* (\S+)\s*$", body, flags=re.MULTILINE)
        gated = bool(re.search(r"^- \*\*Status:\*\* .*Gated", body, flags=re.MULTILINE))
        rows.append(
            _row(
                model,
                found,
                license_line.group(1) if license_line and found else None,
                gated and found,
            )
        )
    return {"rows": rows}


def same(a: dict, b: dict) -> bool:
    return a == b


def _cell(text: str) -> str:
    return re.sub(r"[`*\s]", "", text).lower()


def check(report: str, ref: dict) -> dict:
    wanted = {row["model"]: row for row in ref["rows"]}
    got: dict[str, dict] = {}
    order: list[str] = []
    for line in report.splitlines():
        if "|" not in line:
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        for index, cell in enumerate(cells):
            # The bare id, or the id as a link's text.
            model = re.sub(r"\[([^\]]+)\]\([^)]*\)", r"\1", re.sub(r"[`*]", "", cell)).strip()
            if model in wanted and model not in got and len(cells) >= index + 4:
                gated = _cell(cells[index + 2])
                got[model] = {
                    "model": model,
                    "license": _cell(cells[index + 1]),
                    "gated": "yes"
                    if gated.startswith("yes")
                    else "no"
                    if gated.startswith("no")
                    else gated,
                    "verdict": _cell(cells[index + 3]),
                }
                order.append(model)
                break
    wrong = sorted(
        model
        for model, row in wanted.items()
        if got.get(model) != {**row, "license": row["license"].lower()}
    )
    totals = {v: sum(row["verdict"] == v for row in ref["rows"]) for v in VERDICTS}
    said = {}
    for name in VERDICTS:
        # The number on the same line, so a verdict cell is never read as a total.
        match = re.search(
            rf"(?<![\w-]){re.escape(name)}[^\w\n]{{0,6}}(\d+)", report, flags=re.IGNORECASE
        )
        said[name] = int(match.group(1)) if match else None
    return {
        "rows": not wrong,
        "totals": said == totals,
        "pass": not wrong and said == totals,
        "order": order == [row["model"] for row in ref["rows"]],
        "wrong_models": wrong,
    }
