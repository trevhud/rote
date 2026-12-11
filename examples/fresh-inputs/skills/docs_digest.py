"""The acceptance check for one docs-digest run.

The skill's own text is the specification:

  "Keep the first 5 results. For each, keep its title and its link."
  "Reading list: one bullet per kept result, the title linked to its URL."
  "Repo outline: the wiki outline, as the server returned it."

A digest passes when both of these hold against a reference the checker
fetches itself from the two public servers, for the same topic and repository:

  1. reading_list: the markdown links in the digest are exactly the first 5
     Microsoft Learn results, in order, each with the title and URL the
     server returned, and no other link.
  2. outline: every entry of DeepWiki's wiki outline (each `- 1.2 Title`
     line) is in the digest, in order, with its text unchanged and its
     depth unchanged relative to the other entries.

The check is about content, not layout. The skill names its two sections in
bold and never says how to mark them, so headings, bold labels, no labels and
a code fence around the outline all pass. `layout` records which the digest
used, and is not part of passing.

History: the first version also required `## Reading list` and
`## Repo outline` headings. It was loosened after the original skill's first
answers used other, equally reasonable layouts, and before any compiled run
was scored. A stricter check would have failed the original on layout alone.
For the same reason the outline check covers the outline's entries and not
the server's one-line preamble ("Available pages for ..."), which three of
the original's answers left out, and it ignores an indent applied to the
whole outline.

The same function scores the original skill's answer and the compiled
pipeline's. It reads the digest text only: nothing about who produced it.
"""

from __future__ import annotations

import json
import re

MSLEARN = "https://learn.microsoft.com/api/mcp"
DEEPWIKI = "https://mcp.deepwiki.com/mcp"

SKILL = "docs-digest"
SERVERS = {"mslearn": MSLEARN, "deepwiki": DEEPWIKI}
TOOLS = ["mcp__mslearn__microsoft_docs_search", "mcp__deepwiki__read_wiki_structure"]


def pipeline_input(item: dict) -> dict:
    return {"topic": item["topic"], "repo": item["repo"]}


async def reference(item: dict) -> dict:
    from fastmcp import Client

    topic, repo = item["topic"], item["repo"]
    async with Client(MSLEARN) as c:
        r = await c.call_tool("microsoft_docs_search", {"query": topic})
        results = (r.structured_content or {}).get("results")
        if results is None:
            results = json.loads(r.content[0].text)
            results = results.get("results", results) if isinstance(results, dict) else results
    async with Client(DEEPWIKI) as c:
        r = await c.call_tool("read_wiki_structure", {"repoName": repo})
        outline = (r.structured_content or {}).get("result") or r.content[0].text
    return {
        "reading_list": [{"title": x["title"], "url": x["contentUrl"]} for x in results[:5]],
        "outline": outline,
    }


def layout(digest: str) -> str:
    """How the digest marks its two sections and its outline."""

    def mark(name: str) -> str:
        if re.search(rf"^#{{1,6}}\s*{name}\s*$", digest, flags=re.MULTILINE | re.IGNORECASE):
            return "heading"
        if re.search(rf"^\*\*{name}:?\*\*:?\s*$", digest, flags=re.MULTILINE | re.IGNORECASE):
            return "bold"
        return "none"

    fence = "fenced" if "```" in digest else "plain"
    return f"{mark('Reading list')}/{mark('Repo outline')}/{fence}"


ENTRY = re.compile(r"^(\s*)[-*] (\d+(?:\.\d+)* .*?)\s*$")


def entries(text: str) -> list[tuple[int, str]]:
    """The outline entries in ``text`` as ``(depth in spaces, text)``, with
    the indent shared by all of them removed."""
    found = [
        (len(m.group(1).expandtabs(4)), m.group(2))
        for m in map(ENTRY.match, text.splitlines())
        if m
    ]
    base = min((depth for depth, _ in found), default=0)
    return [(depth - base, entry) for depth, entry in found]


def _in_order(needed: list, have: list) -> bool:
    position = 0
    for item in needed:
        try:
            position = have.index(item, position) + 1
        except ValueError:
            return False
    return True


def check(digest: str, ref: dict) -> dict:
    links = re.findall(r"\[((?:[^\[\]]|\\.)*)\]\((\S+?)\)(?=\s|$)", digest, flags=re.MULTILINE)
    # Markdown escapes inside a title (about\_Remote) are the same title.
    got = [(re.sub(r"\\(.)", r"\1", title), url) for title, url in links]
    want = [(x["title"], x["url"]) for x in ref["reading_list"]]
    reading_ok = got == want
    outline_ok = entries(ref["outline"]) != [] and _in_order(
        entries(ref["outline"]), entries(digest)
    )
    return {
        "reading_list": reading_ok,
        "outline": outline_ok,
        "pass": reading_ok and outline_ok,
        "layout": layout(digest),
    }


def own(calls: list[dict], item: dict) -> dict | None:
    """The reference as the agent's own tool results give it, or None."""
    found: dict = {}
    for call in calls:
        try:
            if call["tool"].endswith("microsoft_docs_search"):
                data = json.loads(call["result"])
                results = data.get("results", data) if isinstance(data, dict) else data
                found["reading_list"] = [
                    {"title": x["title"], "url": x["contentUrl"]} for x in results[:5]
                ]
            elif call["tool"].endswith("read_wiki_structure"):
                # DeepWiki answers a string wrapped as {"result": ...}.
                try:
                    wrapped = json.loads(call["result"])
                except ValueError:
                    wrapped = None
                found["outline"] = (
                    wrapped["result"] if isinstance(wrapped, dict) else call["result"]
                )
        except (ValueError, KeyError, TypeError):
            return None
    return found if {"reading_list", "outline"} <= found.keys() else None


def same(a: dict, b: dict) -> bool:
    return a["reading_list"] == b["reading_list"] and a["outline"].strip() == b["outline"].strip()
