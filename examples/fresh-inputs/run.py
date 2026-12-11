"""Run one skill as an agent and as its compiled pipeline, on the same inputs,
and score both with the same check.

    python run.py local <skill>                      # the compiled pipeline on this machine: no model, no account
    python run.py original <skill> claude-haiku-5-5  # the skill as an agent (`claude -p`, your Claude subscription)
    python run.py cloud <skill> <pipeline name>      # the compiled pipeline on rote cloud (needs `rote login`)
    python run.py table [<skill>]                    # the results table, from the stored runs
    python run.py rescore <skill>                    # score the stored answers again with the check (writes nothing)

<skill> is docs-digest, region-fit or license-check. Each skill's inputs are
in `<skill>/inputs.json`, its check in `skills/`, its runs in
`<skill>/results/`. Every run is scored against a reference fetched right
before and right after it; a run whose two references differ is run again.
`--only <input id>` runs one input, and `--out <file>` writes somewhere else
(the default replaces nothing: an input already in the file is skipped).
"""

from __future__ import annotations

import argparse
import asyncio
import importlib
import json
import os
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
EXAMPLES = HERE.parent
SKILLS = {
    "docs-digest": "docs_digest",
    "region-fit": "region_fit",
    "license-check": "license_check",
}
SIDES = [
    ("Original skill, Claude Haiku 5.5", "original-haiku.json"),
    ("Original skill, Claude Sonnet 5.5", "original-sonnet.json"),
    ("Compiled pipeline on rote cloud", "compiled-rote-cloud.json"),
    ("Compiled pipeline, run locally", "compiled-local.json"),
]


def module(skill: str):
    sys.path.insert(0, str(HERE))
    return importlib.import_module(f"skills.{SKILLS[skill]}")


def answer_of(record: dict) -> str:
    return record.get("answer", record.get("digest", ""))


def exit_text(output: object) -> str:
    """The text a pipeline run returned: its exit node's one string."""
    if not isinstance(output, dict) or not output:
        return "" if output is None else str(output)
    value = next(iter(output.values()))
    if isinstance(value, dict):
        strings = [v for v in value.values() if isinstance(v, str)]
        return strings[0] if len(strings) == 1 else json.dumps(value)
    return value if isinstance(value, str) else json.dumps(value)


# ── the original skill, as an agent ─────────────────────────────────────────


def run_original(skill: str, mod, model: str, item: dict, cwd: Path) -> dict:
    text = (EXAMPLES / skill / "skill" / "SKILL.md").read_text(encoding="utf-8")
    prompt = (
        "Follow this skill exactly and reply with its result only, no preamble.\n\n"
        f"<skill>\n{text}\n</skill>\n\n"
        f"Input: {json.dumps(mod.pipeline_input(item))}\n"
    )
    servers = {
        "mcpServers": {name: {"type": "http", "url": url} for name, url in mod.SERVERS.items()}
    }
    # A key in the environment would bill the API account, not the subscription.
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")
    }
    started = time.time()
    proc = subprocess.run(
        ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose",
         "--setting-sources", "", "--settings", '{"autoMemoryEnabled": false}',
         "--strict-mcp-config", "--mcp-config", json.dumps(servers),
         "--permission-mode", "dontAsk", "--allowedTools", ",".join(mod.TOOLS), "--tools", ""],
        input=prompt, capture_output=True, text=True, timeout=900, env=env, cwd=cwd,
    )  # fmt: skip
    wall = time.time() - started
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    envelope = next((e for e in reversed(events) if e.get("type") == "result"), None)
    if envelope is None:
        raise SystemExit(
            f"claude -p returned no result (exit {proc.returncode}): {proc.stderr[-800:]}"
        )
    # What the agent's own tool calls sent and got back, in order.
    names: dict[str, dict] = {}
    calls: list[dict] = []
    for event in events:
        for block in (event.get("message") or {}).get("content") or []:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                names[block["id"]] = {"tool": block["name"], "arguments": block.get("input")}
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in names:
                content = block.get("content")
                result = content if isinstance(content, str) else "".join(
                    part.get("text", "") for part in content or [] if isinstance(part, dict))  # fmt: skip
                calls.append({**names[block["tool_use_id"]], "result": result})
    usage = envelope.get("usage") or {}
    return {
        "answer": envelope.get("result") or "",
        "is_error": bool(envelope.get("is_error")),
        "wall_seconds": round(wall, 1),
        "turns": envelope.get("num_turns"),
        "cost_usd": envelope.get("total_cost_usd"),
        "tokens": {
            "input": usage.get("input_tokens"),
            "output": usage.get("output_tokens"),
            "cache_read": usage.get("cache_read_input_tokens"),
            "cache_write": usage.get("cache_creation_input_tokens"),
        },
        "models": sorted((envelope.get("modelUsage") or {}).keys()),
        "denied": len(envelope.get("permission_denials") or []),
        "tool_calls": calls,
        "model": model,
    }


# ── the compiled pipeline on rote cloud ─────────────────────────────────────


def cloud_call(method: str, path: str, body: dict | None = None) -> tuple[int, object]:
    """Call the rote cloud API as the logged-in CLI user. Never prints the token."""
    stored = os.environ.get("ROTE_CLOUD_CRED_PATH") or str(
        Path.home() / ".local/share/rote/cloud.json"
    )
    cred = json.loads(Path(stored).read_text())
    token = next(v for v in cred.values() if isinstance(v, str) and v.startswith("rote_"))
    base = next(v for v in cred.values() if isinstance(v, str) and v.startswith("http"))
    request = urllib.request.Request(
        base + path,
        method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "rote-cli",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as error:
        return error.code, error.read().decode()[:2000]


def run_cloud(mod, pipeline: str, item: dict) -> dict:
    started = time.time()
    status, out = cloud_call(
        "POST", f"/v1/pipelines/{pipeline}/runs", {"input": mod.pipeline_input(item)}
    )
    if status != 200:
        raise SystemExit(f"start failed: {status} {out}")
    run_id = out["run_ids"][0]
    while True:
        time.sleep(2)
        status, body = cloud_call("GET", f"/v1/runs/{run_id}")
        row = body["run"]
        if row["status"] not in ("queued", "running"):
            break
        if time.time() - started > 600:
            raise SystemExit(f"run {run_id} did not finish")
    return {
        "run_id": run_id,
        "status": row["status"],
        "error": row.get("error"),
        "answer": exit_text(json.loads(row["output"]) if row.get("output") else None),
        # The platform's own record of the run, start to finish.
        "wall_seconds": round((row.get("wall_ms") or 0) / 1000, 1),
        "client_wall_seconds": round(time.time() - started, 1),
        "cost_usd": row.get("cost_usd"),
        "model_tokens": {"input": row.get("input_tokens"), "output": row.get("output_tokens")},
        "steps": [
            {
                "name": s["name"],
                "attempts": len(s.get("attempts") or []),
                "success": s.get("success"),
            }
            for s in (body.get("steps") or [])
        ],
    }


# ── the compiled pipeline on this machine ───────────────────────────────────


class Local:
    """The committed pipeline, emitted for DBOS on SQLite and run with `rote run`.

    rote's per-user state (its MCP registry, its app list) is kept in a temp
    dir, so this neither reads nor changes your own rote setup.
    """

    def __init__(self, skill: str, mod) -> None:
        import yaml

        self.dir = Path(tempfile.mkdtemp(prefix="rote-fresh-inputs-"))
        self.env = {**os.environ, "ROTE_ISOLATED_STATE": str(self.dir / "state")}
        # No key reaches the run: a pipeline with a model step would fail, not bill.
        for key in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "OPENAI_API_KEY"):
            self.env.pop(key, None)
        compiled = self.dir / "compiled"
        shutil.copytree(HERE / skill / "cloud-compile", compiled)
        nodes = yaml.safe_load((compiled / "pipeline.yaml").read_text())["nodes"]
        self.model_steps = sum(node["kind"] in ("llm_judge", "agent_loop") for node in nodes)
        self.app = compiled / "runtime" / "dbos"
        for name, url in mod.SERVERS.items():
            self.rote("mcp", "add", name, url, "--auth", "none", "--read-only")
        self.rote(
            "emit", str(compiled / "pipeline.yaml"), "--runtime", "dbos", "--out", str(self.app)
        )

    def rote(self, *args: str) -> subprocess.CompletedProcess[str]:
        proc = subprocess.run(
            [sys.executable, "-m", "rote.isolation", *args],
            capture_output=True,
            text=True,
            env=self.env,
            timeout=900,
        )
        if proc.returncode != 0:
            raise SystemExit(f"rote {' '.join(args[:2])} failed:\n{proc.stderr[-2000:]}")
        return proc

    def run(self, mod, item: dict) -> dict:
        started = time.time()
        proc = self.rote("run", str(self.app), "--input", json.dumps(mod.pipeline_input(item)))
        return {
            "status": "complete",
            "answer": exit_text(json.loads(proc.stdout)),
            # The whole `rote run` process, interpreter start included.
            "wall_seconds": round(time.time() - started, 1),
            "cost_usd": 0,
            "model_tokens": {"input": 0, "output": 0},
            "model_steps_in_pipeline": self.model_steps,
        }


# ── scoring, storing, printing ──────────────────────────────────────────────


def measure(skill: str, mod, out: Path, only: str | None, run) -> None:
    inputs = json.loads((HERE / skill / "inputs.json").read_text())
    done = json.loads(out.read_text()) if out.exists() else {}
    out.parent.mkdir(parents=True, exist_ok=True)
    for item in inputs:
        if item["id"] in done or (only and item["id"] != only):
            continue
        for attempt in range(3):
            before = asyncio.run(mod.reference(item))
            record = run(item)
            after = asyncio.run(mod.reference(item))
            record["reference_changed"] = not mod.same(before, after)
            record["attempt"] = attempt + 1
            if not record["reference_changed"]:
                break
        record["check"] = mod.check(record["answer"], after)
        if "tool_calls" in record:
            # Is the bracketing reference what the agent's own calls returned?
            seen = mod.own(record["tool_calls"], item)
            record["reference_is_what_the_run_saw"] = (
                None if seen is None else mod.same(seen, after)
            )
        record["reference"] = after
        record["input"] = item
        record["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        done[item["id"]] = record
        out.write_text(json.dumps(done, indent=1) + "\n")
        tokens = sum(
            v or 0 for v in (record.get("tokens") or record.get("model_tokens") or {}).values()
        )
        print(
            item["id"].ljust(26),
            "pass" if record["check"]["pass"] else "FAIL",
            f"{record['wall_seconds']} s",
            f"{tokens:,} model tokens",
            {k: v for k, v in record["check"].items() if k != "pass"},
            flush=True,
        )


def tokens_of(record: dict) -> int:
    return sum(v or 0 for v in (record.get("tokens") or record.get("model_tokens") or {}).values())


def table(skills: list[str]) -> None:
    for skill in skills:
        print(f"\n{skill}\n")
        print("| Side | Passed | Median time | Median model tokens | Median model cost |")
        print("| --- | --- | --- | --- | --- |")
        notes = []
        for label, name in SIDES:
            path = HERE / skill / "results" / name
            if not path.exists():
                continue
            runs = json.loads(path.read_text())
            records = list(runs.values())
            passed = sum(r["check"]["pass"] for r in records)
            print(
                f"| {label} | {passed} of {len(records)} | "
                f"{statistics.median(r['wall_seconds'] for r in records):.1f} s | "
                f"{statistics.median(map(tokens_of, records)):,.0f} | "
                f"${statistics.median(r['cost_usd'] or 0 for r in records):.4f} |"
            )
            failed = [key for key, r in runs.items() if not r["check"]["pass"]]
            repeated = sum(r["attempt"] > 1 for r in records)
            extra = ""
            if all("order" in r["check"] for r in records):
                extra += f"; rows in the order the skill asks: {sum(r['check']['order'] for r in records)} of {len(records)}"
            if all("layout" in r["check"] for r in records):
                extra += f"; layouts: {len({r['check']['layout'] for r in records})}"
            if any("turns" in r for r in records):
                extra += (
                    f"; median model requests: {statistics.median(r['turns'] for r in records):.0f}"
                )
            notes.append(
                f"{label}: failed {failed or 'none'}; runs repeated for a changed reference: {repeated}{extra}"
            )
        print()
        print("\n".join(notes))


def rescore(skill: str, mod) -> None:
    """Score every stored answer again and say where the verdict differs from
    the stored one. Writes nothing: the stored runs stay as first scored."""
    for path in sorted((HERE / skill / "results").glob("*.json")):
        if path.name.startswith("discarded"):
            continue  # scored by the check of the time
        runs = json.loads(path.read_text())
        fresh = {key: mod.check(answer_of(run), run["reference"]) for key, run in runs.items()}
        passed = sum(check["pass"] for check in fresh.values())
        differs = [key for key, check in fresh.items() if check != runs[key]["check"]]
        print(
            path.name.ljust(40),
            f"{passed} of {len(runs)}",
            f"differs from stored: {differs}" if differs else "",
        )


def main() -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("command", choices=["local", "original", "cloud", "table", "rescore"])
    parser.add_argument("skill", nargs="?", choices=list(SKILLS))
    parser.add_argument(
        "name", nargs="?", help="original: the model id. cloud: the pipeline's name on rote cloud"
    )
    parser.add_argument("--only", help="run this one input id")
    parser.add_argument(
        "--out", type=Path, help="where to keep the runs (default: a file that replaces nothing)"
    )
    args = parser.parse_args()
    if args.command == "table":
        return table([args.skill] if args.skill else list(SKILLS))
    if not args.skill:
        parser.error("name a skill")
    mod = module(args.skill)
    results = HERE / args.skill / "results"
    if args.command == "rescore":
        return rescore(args.skill, mod)
    if args.command == "local":
        local = Local(args.skill, mod)
        print(f"model steps in the compiled pipeline: {local.model_steps}", flush=True)
        measure(
            args.skill,
            mod,
            args.out or Path(local.dir / "compiled-local.json"),
            args.only,
            lambda item: local.run(mod, item),
        )
        return print(f"\nruns kept in {args.out or local.dir / 'compiled-local.json'}")
    if not args.name:
        parser.error("original needs a model id, cloud needs the pipeline's name")
    if args.command == "original":
        cwd = Path(tempfile.mkdtemp(prefix="rote-fresh-inputs-agent-"))
        out = (
            args.out
            or Path(tempfile.mkdtemp(prefix="rote-fresh-inputs-")) / f"original-{args.name}.json"
        )
        measure(
            args.skill,
            mod,
            out,
            args.only,
            lambda item: run_original(args.skill, mod, args.name, item, cwd),
        )
    else:
        out = (
            args.out
            or Path(tempfile.mkdtemp(prefix="rote-fresh-inputs-")) / "compiled-rote-cloud.json"
        )
        measure(args.skill, mod, out, args.only, lambda item: run_cloud(mod, args.name, item))
    print(f"\nruns kept in {out}; committed results are in {results}")


main()
