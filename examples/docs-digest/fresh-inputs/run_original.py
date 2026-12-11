"""Run the original docs-digest skill as an agent on each fresh input.

One `claude -p` call per input, on the Claude subscription, isolated from
the user's own settings, with only the two public MCP servers the skill
names and only the two tools it uses. The agent's final message is the
digest. Each answer is scored by check.py against a reference fetched right
before and right after the run; a run whose two references differ is
recorded as `reference_changed` and run again.
"""
from __future__ import annotations

import asyncio, json, os, subprocess, sys, time
from pathlib import Path

import check

HERE = Path(__file__).resolve().parent
SKILL = (HERE.parent / "skill" / "SKILL.md").read_text(encoding="utf-8")
MCP = {"mcpServers": {
    "mslearn": {"type": "http", "url": check.MSLEARN},
    "deepwiki": {"type": "http", "url": check.DEEPWIKI},
}}
TOOLS = "mcp__mslearn__microsoft_docs_search,mcp__deepwiki__read_wiki_structure"


def run(model: str, item: dict) -> dict:
    prompt = (
        "Follow this skill exactly and reply with its result only, no preamble.\n\n"
        f"<skill>\n{SKILL}\n</skill>\n\n"
        f"Input: {json.dumps({'topic': item['topic'], 'repo': item['repo']})}\n"
    )
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    started = time.time()
    proc = subprocess.run(
        ["claude", "-p", "--model", model, "--output-format", "stream-json", "--verbose",
         "--setting-sources", "", "--settings", '{"autoMemoryEnabled": false}',
         "--strict-mcp-config", "--mcp-config", json.dumps(MCP),
         "--permission-mode", "dontAsk", "--allowedTools", TOOLS, "--tools", ""],
        input=prompt, capture_output=True, text=True, timeout=600, env=env, cwd=HERE / "cwd",
    )
    wall = time.time() - started
    events = [json.loads(line) for line in proc.stdout.splitlines() if line.strip().startswith("{")]
    envelope = next(e for e in reversed(events) if e.get("type") == "result")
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
                text = content if isinstance(content, str) else "".join(
                    part.get("text", "") for part in content or [] if isinstance(part, dict))
                calls.append({**names[block["tool_use_id"]], "result": text})
    usage = envelope.get("usage") or {}
    return {
        "digest": envelope.get("result") or "",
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
    }


def saw(record: dict) -> dict | None:
    """The first five results and the outline the agent's own calls returned."""
    found: dict = {}
    for call in record["tool_calls"]:
        try:
            if call["tool"].endswith("microsoft_docs_search"):
                data = json.loads(call["result"])
                results = data.get("results", data) if isinstance(data, dict) else data
                found["reading_list"] = [{"title": x["title"], "url": x["contentUrl"]} for x in results[:5]]
                found["query"] = (call.get("arguments") or {}).get("query")
            elif call["tool"].endswith("read_wiki_structure"):
                # DeepWiki answers a string wrapped as {"result": ...}.
                try:
                    wrapped = json.loads(call["result"])
                except ValueError:
                    wrapped = None
                found["outline"] = wrapped["result"] if isinstance(wrapped, dict) else call["result"]
        except (ValueError, KeyError, TypeError):
            return None
    return found if {"reading_list", "outline"} <= found.keys() else None


def main() -> None:
    model, out = sys.argv[1], Path(sys.argv[2])
    (HERE / "cwd").mkdir(exist_ok=True)
    inputs = json.loads((HERE / "inputs.json").read_text())
    done = json.loads(out.read_text()) if out.exists() else {}
    for item in inputs:
        if item["id"] in done:
            continue
        for attempt in range(3):
            before = asyncio.run(check.reference(item["topic"], item["repo"]))
            record = run(model, item)
            after = asyncio.run(check.reference(item["topic"], item["repo"]))
            record["reference_changed"] = before != after
            record["attempt"] = attempt + 1
            if not record["reference_changed"]:
                break
        record["check"] = check.check(record["digest"], after)
        own = saw(record)
        record["own_results"] = own
        # Does the bracketing reference equal what the agent's own calls returned?
        record["reference_is_what_the_run_saw"] = None if own is None else (
            own["reading_list"] == after["reading_list"] and own["outline"].strip() == after["outline"].strip())
        record["query_is_the_topic"] = None if own is None else own.get("query") == item["topic"]
        record["reference"] = after
        record["input"] = item
        record["model"] = model
        record["at"] = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        done[item["id"]] = record
        out.write_text(json.dumps(done, indent=1))
        print(item["id"], record["check"], "ref=saw:", record["reference_is_what_the_run_saw"], "q=topic:", record["query_is_the_topic"], "attempt", record["attempt"], record["wall_seconds"], record["turns"], round(record["cost_usd"] or 0, 4), flush=True)


main()
