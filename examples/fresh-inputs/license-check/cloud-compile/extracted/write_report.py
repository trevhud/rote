VERDICTS = (
    # skill: "approved: 3, legal-review: 2, blocked: 1, not-found: 0"
    "approved",
    "legal-review",
    "blocked",
    "not-found",
)


def write_report(request: dict, decide_verdicts: dict) -> dict:
    """Build the markdown report: table in input order, then totals line."""
    if not isinstance(request, dict) or not isinstance(request.get("models"), list):
        raise ValueError("request must contain a 'models' list")
    if not isinstance(decide_verdicts, dict) or not isinstance(decide_verdicts.get("verdict_rows"), list):
        raise ValueError("decide_verdicts must contain a 'verdict_rows' list")
    by_id = {}
    for r in decide_verdicts["verdict_rows"]:
        by_id[r["model_id"]] = r
    lines = [
        "| Model | License | Gated | Verdict |",
        "| --- | --- | --- | --- |",
    ]
    counts = {v: 0 for v in VERDICTS}
    for mid in request["models"]:
        if mid not in by_id:
            raise ValueError("no verdict row for model " + str(mid))
        r = by_id[mid]
        lines.append("| %s | %s | %s | %s |" % (mid, r["license"], r["gated"], r["verdict"]))
        if r["verdict"] not in counts:
            raise ValueError("unknown verdict " + str(r["verdict"]))
        counts[r["verdict"]] += 1
    totals = ", ".join("%s: %d" % (v, counts[v]) for v in VERDICTS)
    return {"report": "\n".join(lines) + "\n\n" + totals + "\n"}
