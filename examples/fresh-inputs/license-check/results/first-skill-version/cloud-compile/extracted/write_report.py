"""Build the markdown license report."""

# skill: "One line of totals after the table, in this form:
# `approved: 3, legal-review: 2, blocked: 1, not-found: 0`"
VERDICT_ORDER = ("approved", "legal-review", "blocked", "not-found")


def write_report(request: dict, decide_verdicts: dict) -> dict:
    if not isinstance(request, dict) or not isinstance(request.get("models"), list):
        raise ValueError("request must contain a 'models' list")
    if not isinstance(decide_verdicts, dict) or not isinstance(decide_verdicts.get("verdicts"), list):
        raise ValueError("decide_verdicts must contain a 'verdicts' list")
    by_id = {}
    for v in decide_verdicts["verdicts"]:
        by_id[v["model_id"]] = v
    ordered = []
    for mid in request["models"]:
        if mid not in by_id:
            raise ValueError("no verdict for model " + str(mid))
        ordered.append(by_id[mid])
    # skill: "A table with one row per model, in the order the input gave them, and
    # four columns: the model id, its license id"
    lines = [
        "| Model | License | Gated | Verdict |",
        "| --- | --- | --- | --- |",
    ]
    counts = {k: 0 for k in VERDICT_ORDER}
    for v in ordered:
        lines.append("| %s | %s | %s | %s |" % (v["model_id"], v["license"], v["gated"], v["verdict"]))
        counts[v["verdict"]] = counts.get(v["verdict"], 0) + 1
    # skill: "One line of totals after the table, in this form:
    # `approved: 3, legal-review: 2, blocked: 1, not-found: 0`"
    totals = ", ".join("%s: %d" % (k, counts[k]) for k in VERDICT_ORDER)
    return {"report": "\n".join(lines) + "\n\n" + totals + "\n"}
