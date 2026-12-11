# docs-digest on fresh inputs: the skill as an agent, and compiled on rote cloud

A before-and-after run of one skill on inputs the compile never saw, with one
acceptance check applied to both sides. Everything here is the record of real
runs on 2026-12-11 (UTC): the inputs, the check, the scripts, every answer,
and the pipeline rote cloud compiled.

## The question

Can a hosted compile replace a recurring model call, on inputs it was not
compiled against, and still meet the same acceptance check?

## The skill

[`docs-digest`](../skill/SKILL.md): given a topic and a GitHub repository,
search Microsoft Learn, keep the first five results, read the repository's
wiki outline from DeepWiki, and return a digest with both. Run as an agent it
is one model session with two tool calls. Both servers are public and need no
login, so anyone can repeat this.

It is a small skill, chosen because its data is public and live. Nothing in it
needs judgment, so the compiled pipeline keeps no model call at all. A skill
with a judgment step keeps a model call for that step.

## The two sides

- **Original:** `claude -p` follows SKILL.md with the two tools, once per
  input, on Claude Haiku 5.5 and again on Claude Sonnet 5.5
  ([`run_original.py`](run_original.py)).
- **Compiled:** `rote compile ../skill --cloud` compiled the skill on rote
  cloud and deployed it there. Each input is one run of that pipeline through
  the hosted API ([`run_cloud.py`](run_cloud.py)). The compiled pipeline is in
  [`cloud-compile/`](cloud-compile/): two tool calls and two code steps, each
  code step written in Python, tested, ported to TypeScript and checked
  against the Python tests' own calls
  ([`cloud-compile/ts-ports.json`](cloud-compile/ts-ports.json)).

## The inputs

Twelve topic and repository pairs in [`inputs.json`](inputs.json). The compile
saw one other pair (`../skill/input.json`) and none of these.

Microsoft Learn's search does not always answer the same way twice: for 4 of
the first 10 topics tried, five calls in a row returned two or three different
top-five lists. A run cannot be checked against a reference when the reference
itself moves, so the twelve inputs are topics whose search returned the same
top five in six calls in a row. This screens the search, not either side.

## The acceptance check

[`check.py`](check.py), from the skill's own words. A digest passes when:

1. Its links are exactly the first five Microsoft Learn results, in order,
   with the titles and URLs the server returned, and no other link.
2. Every entry of DeepWiki's outline is present, in order, with its text and
   its depth unchanged.

The checker fetches its own reference from both servers right before and right
after each run. If the two differ the run is repeated (it never was). For the
original side the agent's own tool results were also recorded, and the
reference matched what the agent saw in 24 of 24 runs, so the reference is a
fair stand-in for what each run was given.

The check is about content, not layout. Its first version also required
`## Reading list` and `## Repo outline` headings and the server's one-line
preamble above the outline. Both were dropped after the original's first
answers, and before any compiled run was scored, because they failed the
original on layout the skill never asks for. `layout` is recorded and is not
part of passing.

## Results

Printed by [`summarize.py`](summarize.py) from [`results/`](results/):

| Side | Passed | Median time | Median model tokens | Median model cost | Layouts |
| --- | --- | --- | --- | --- | --- |
| Original skill, Claude Haiku 5.5 | 9 of 12 | 7.9 s | 25,866 | $0.0031 | 5 |
| Original skill, Claude Sonnet 5.5 | 12 of 12 | 8.7 s | 24,326 | $0.0623 | 1 |
| Compiled pipeline on rote cloud | 12 of 12 | 4.1 s | 0 | $0.0000 | 1 |

The three Haiku failures are small and real: two reading-list titles
rewritten (`azure-sdk-python-auth`), a `#fragment` dropped from a link
(`azure-functions-bindings`), and an outline entry moved one level deeper
(`fluent-ui-react`). Haiku also laid the digest out five different ways across
twelve runs. Sonnet made no such change, at about twenty times the cost a run.

The compiled pipeline passed all twelve with no model call. The skill was
compiled twice (once before the last compiler fix merged, once after), and
that first compile's pipeline also passed all twelve
([`results/compiled-rote-cloud-first-compile.json`](results/compiled-rote-cloud-first-compile.json)).

The compile itself took 199 seconds and about $0.15 of model use ($0.08 for
the pipeline and its Python, $0.07 for the two TypeScript ports).

## What the numbers are, and are not

- **Model cost** for the original is `claude -p`'s own estimate
  (`total_cost_usd`) on a subscription, at Haiku 5.5 and Sonnet 5.5 list
  rates. The compiled side used no model tokens. Cloudflare Workflows bills
  the platform for steps and CPU time, which this table does not price.
- **Time** for the original is the wall time of the `claude -p` process. For
  the compiled side it is the platform's own record of the run (`wall_ms`),
  start to finish, which includes the wait before its first step starts. Both sides spend most of the rest waiting on the same two
  servers.
- **Twelve inputs, one run each.** Enough to see that Haiku changes data it
  should copy and that the compiled pipeline does not. Not enough for a
  failure rate.
- **Not customer data.** The inputs are public topics and repositories. No
  customer's workload is in this folder.
- **One skill.** It says nothing about a skill whose work is judgment.

## What had to be fixed first

Before this run, no skill with a code step could run on rote cloud. The
compile wrote code steps in Python only and rote cloud runs TypeScript, so a
cloud compile deployed a stub that raised on its first run. Four fixes made
this record possible:

1. The compile ports each code step to TypeScript and checks the port against
   the Python (trevhud/rote#388).
2. The structure pass's answer schema fits the model API's grammar limit, so
   a compile on the API driver gets past its first call (trevhud/rote#389).
3. rote cloud's tool proxy returns a tool's own value. DeepWiki's outline had
   reached the pipeline wrapped in an object and printed as `[object Object]`.
4. rote cloud's compile job emits with the ported steps and runs generated
   code inside a sandbox.

[`results/discarded-first-batch-original-haiku.json`](results/discarded-first-batch-original-haiku.json)
is the original's first ten runs, scored by the first check against topics
whose search was not stable. They are kept so the change of method is visible,
and are counted nowhere.

## Run it again

```sh
pip install rote-cli fastmcp
python summarize.py                               # the table, from the stored runs
python rescore.py results/original-haiku.json     # score stored answers with check.py
python run_original.py claude-haiku-5-5 out.json  # needs the claude CLI; pays for 12 runs
```

`run_cloud.py docs-digest out.json` needs a rote cloud login (`rote login`)
and a tenant where the skill is compiled and `mslearn` and `deepwiki` are
connected.
