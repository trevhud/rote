"""Run the compiled docs-digest pipeline on rote cloud for each fresh input.

One run per input through the hosted API. The digest is the run's output.
Each is scored by check.py against a reference fetched right before and
right after the run; a run whose two references differ is run again.
Wall time and cost are the platform's own record of the run.
"""
from __future__ import annotations

import asyncio, json, sys, time
from pathlib import Path

import check
from cloud_api import call

HERE = Path(__file__).resolve().parent


def run(pipeline: str, item: dict) -> dict:
    started = time.time()
    status, out = call("POST", f"/v1/pipelines/{pipeline}/runs", {"input": {"topic": item["topic"], "repo": item["repo"]}})
    if status != 200:
        raise SystemExit(f"start failed: {status} {out}")
    run_id = out["run_ids"][0]
    while True:
        time.sleep(2)
        status, body = call("GET", f"/v1/runs/{run_id}")
        row = body["run"]
        if row["status"] not in ("queued", "running"):
            break
        if time.time() - started > 300:
            raise SystemExit(f"run {run_id} did not finish")
    output = json.loads(row["output"]) if row.get("output") else None
    digest = ""
    if isinstance(output, dict):
        exit_value = next(iter(output.values()))
        digest = exit_value.get("digest", "") if isinstance(exit_value, dict) else str(exit_value)
    return {
        "run_id": run_id,
        "status": row["status"],
        "error": row.get("error"),
        "digest": digest,
        "wall_seconds": round((row.get("wall_ms") or 0) / 1000, 1),
        "client_wall_seconds": round(time.time() - started, 1),
        "cost_usd": row.get("cost_usd"),
        "model_tokens": {"input": row.get("input_tokens"), "output": row.get("output_tokens")},
        "steps": [
            {"name": s["name"], "attempts": len(s.get("attempts") or []), "success": s.get("success")}
            for s in (body.get("steps") or [])
        ],
    }


def main() -> None:
    pipeline, out = sys.argv[1], Path(sys.argv[2])
    inputs = json.loads((HERE / "inputs.json").read_text())
    done = json.loads(out.read_text()) if out.exists() else {}
    for item in inputs:
        if item["id"] in done:
            continue
        for attempt in range(3):
            before = asyncio.run(check.reference(item["topic"], item["repo"]))
            record = run(pipeline, item)
            after = asyncio.run(check.reference(item["topic"], item["repo"]))
            record["reference_changed"] = before != after
            record["attempt"] = attempt + 1
            if not record["reference_changed"]:
                break
        record["check"] = check.check(record["digest"], after)
        record["reference"] = after
        record["input"] = item
        record["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        done[item["id"]] = record
        out.write_text(json.dumps(done, indent=1))
        print(item["id"], record["status"], record["check"], "attempt", record["attempt"], record["wall_seconds"], record["cost_usd"], flush=True)


main()
