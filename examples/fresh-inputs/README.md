# Three skills on fresh inputs: as an agent, and compiled

Three skills, each run as an agent and as its compiled pipeline, on twelve
inputs the compile never saw, with one acceptance check applied to both
sides. Everything here is the record of real runs on 2026-12-10 and
2026-12-11 (UTC): the inputs, the checks, the script, every answer, and the
pipelines rote cloud compiled.

## The question

What does a skill cost in model tokens before and after it is compiled, on
inputs it was not compiled against, and does the compiled pipeline still
meet the same acceptance check?

## The result

Median model tokens for one run, and how many of the twelve inputs passed:

| Skill | Agent, Claude Haiku 5.5 | Agent, Claude Sonnet 5.5 | Compiled on rote cloud |
| --- | --- | --- | --- |
| [`docs-digest`](../docs-digest/skill/SKILL.md) | 25,866 tokens, 9 of 12 | 24,326 tokens, 12 of 12 | 0 tokens, 12 of 12 |
| [`region-fit`](../region-fit/skill/SKILL.md) | 38,289 tokens, 11 of 12 | 32,984 tokens, 12 of 12 | 0 tokens, 12 of 12 |
| [`license-check`](../license-check/skill/SKILL.md) | 23,650 tokens, 9 of 12 | 21,688 tokens, 11 of 12 | 0 tokens, 12 of 12 |

None of the three skills has a step that needs judgment, so each compiled
pipeline is tool calls and code, with no model call at all. That is why the
compiled column is zero, and it is the kind of skill rote is for. A skill
with a judgment step keeps a model call for that step, and these numbers say
nothing about one.

## Run it yourself

The compiled side needs no model, no API key and no account. It takes about
a minute per skill:

```sh
pip install 'rote-cli[dbos]'
git clone https://github.com/trevhud/rote && cd rote/examples/fresh-inputs
python run.py local region-fit       # or docs-digest, license-check
```

That emits the committed pipeline (`<skill>/cloud-compile/`) for DBOS on
SQLite, runs it on each of the twelve inputs against the live public
servers, and scores every answer with the same check. It keeps rote's own
state in a temp folder, so it does not read or change your rote setup. It
prints the number of model steps in the pipeline (0) and runs with every
model API key removed from its environment.

The agent side needs the `claude` CLI and bills your Claude subscription
for twelve runs (about $0.03 to $0.06 on Haiku 5.5 and $0.60 to $0.90 on
Sonnet 5.5 at list prices):

```sh
python run.py original region-fit claude-haiku-5-5
```

The stored runs print and score again with no model call and no server call:

```sh
python run.py table              # the tables below
python run.py rescore region-fit # score the stored answers again; writes nothing
```

To measure a skill of your own the same way, compile it and run
`rote eval <compile dir> --run --input <input.json>`. Its Measured table has
wall time and cost for both sides, and model tokens too on the current main
branch.

## The skills

All three use public MCP servers that need no login, so anyone can repeat
the runs.

| Skill | What it does | Servers | Agent run |
| --- | --- | --- | --- |
| `docs-digest` | Searches Microsoft Learn for a topic, keeps the first five results, adds the DeepWiki outline of a repository | Microsoft Learn, DeepWiki | 3 model requests, 2 tool calls |
| `region-fit` | Checks a stack's CloudFormation resource types in every AWS region (37), ten regions a call, and reports which regions have them all and what each other region is missing | AWS Knowledge | 6 model requests, 5 tool calls |
| `license-check` | Looks up a shortlist of Hugging Face models and gives each a verdict from a license policy table | Hugging Face | 2 model requests, 1 tool call |

`docs-digest` is the example rote's own demo uses. `region-fit` and
`license-check` were written for this record, to have live public data of
other kinds: a wide table to reduce, and a policy to apply.

## The two sides

- **Original:** `claude -p` follows SKILL.md, once per input, on Claude
  Haiku 5.5 and again on Claude Sonnet 5.5. The agent gets the skill's MCP
  servers and nothing else: no other tools, no user settings, no memory. A
  real session carries more context than that, so these token counts are a
  floor.
- **Compiled:** `rote compile ../<skill>/skill --cloud` compiled the skill
  on rote cloud and deployed it there. Each input is one run of that
  pipeline through the hosted API. The compiled pipelines are in
  `<skill>/cloud-compile/`: each code step written in Python, tested,
  ported to TypeScript and checked against the Python tests' own calls
  (`ts-ports.json`).
- **Compiled, run locally** is the same committed pipeline run by
  `python run.py local` on a fresh install of rote-cli 0.19.4. It is the
  run-it-yourself path, and it passed 36 of 36.

## The inputs

Twelve per skill, in `<skill>/inputs.json`. Each compile saw one other
input (`../<skill>/skill/input.json`) and none of these.

- `docs-digest`: topic and repository pairs. Microsoft Learn's search does
  not always answer the same way twice (for 4 of the first 10 topics tried,
  five calls in a row returned two or three different top-five lists), so
  the twelve are topics whose search returned the same top five in six
  calls in a row. This screens the search, not either side.
- `region-fit`: twelve stacks of seven to nine real CloudFormation resource
  types (a serverless API, a data lake, an ML platform and so on). Between
  7 and 35 of the 37 regions are ready, depending on the stack.
- `license-check`: twelve shortlists of eight or nine real models
  (embeddings, speech, image generation and so on), with permissive,
  restricted, non-commercial, missing and gated licenses among them.

## The acceptance checks

One per skill, in [`skills/`](skills/), each written from the skill's own
words. The same function scores both sides and reads the answer text only.
What a pass means:

- **`docs-digest`:** the links are exactly the first five Microsoft Learn
  results, in order, with the titles and URLs the server returned, and every
  entry of DeepWiki's outline is present, in order, with its text and depth
  unchanged.
- **`region-fit`:** every region that is missing nothing is named as ready,
  every other region is given exactly its missing resource types, each count
  is right, and no region is named that AWS does not list.
- **`license-check`:** every model's license, gated flag and verdict are
  right, and the totals line is right.

The checker gets its own reference right before and right after each run,
and a run whose two references differ is repeated (none was). For
`docs-digest` and `region-fit` the reference comes from the same public
server. For `license-check` it comes from the Hugging Face Hub's REST API,
which is not the server the skill calls. On the agent side the agent's own
tool results were recorded too, and the reference matched what the agent
saw in 72 of 72 scored runs.

The checks are about facts, not layout. Whether the rows are sorted the way
the skill asks is recorded (`order`) and is not part of passing. The tests
in `tests/test_fresh_inputs_checks.py` hold each check to a report with one
fact wrong.

## Results

Printed by `python run.py table` from `<skill>/results/`.

**docs-digest**

| Side | Passed | Median time | Median model tokens | Median model cost |
| --- | --- | --- | --- | --- |
| Original skill, Claude Haiku 5.5 | 9 of 12 | 7.9 s | 25,866 | $0.0031 |
| Original skill, Claude Sonnet 5.5 | 12 of 12 | 8.7 s | 24,326 | $0.0623 |
| Compiled pipeline on rote cloud | 12 of 12 | 4.1 s | 0 | $0.0000 |
| Compiled pipeline, run locally | 12 of 12 | 6.0 s | 0 | $0.0000 |

Haiku rewrote two reading-list titles, dropped a `#fragment` from a link,
and moved an outline entry one level deeper. It also laid the digest out
five different ways across twelve runs.

**region-fit**

| Side | Passed | Median time | Median model tokens | Median model cost |
| --- | --- | --- | --- | --- |
| Original skill, Claude Haiku 5.5 | 11 of 12 | 20.1 s | 38,289 | $0.0050 |
| Original skill, Claude Sonnet 5.5 | 12 of 12 | 19.5 s | 32,984 | $0.0764 |
| Compiled pipeline on rote cloud | 12 of 12 | 7.0 s | 0 | $0.0000 |
| Compiled pipeline, run locally | 12 of 12 | 5.0 s | 0 | $0.0000 |

Haiku reported a resource type missing in a region where it is available
(`AWS::Grafana::Workspace` in `ap-northeast-2`, on `iot-telemetry`).

**license-check**

| Side | Passed | Median time | Median model tokens | Median model cost |
| --- | --- | --- | --- | --- |
| Original skill, Claude Haiku 5.5 | 9 of 12 | 6.6 s | 23,650 | $0.0026 |
| Original skill, Claude Sonnet 5.5 | 11 of 12 | 6.1 s | 21,688 | $0.0462 |
| Compiled pipeline on rote cloud | 12 of 12 | 3.6 s | 0 | $0.0000 |
| Compiled pipeline, run locally | 12 of 12 | 2.5 s | 0 | $0.0000 |

Every agent failure here is a miscount: each row of the table was right and
the totals line was one short (`approved: 5` for six approved models). Both
models did it, Sonnet once and Haiku three times.

Each compile took a few minutes and $0.15 to $0.33 of model use
(`docs-digest` $0.15, `license-check` $0.20, `region-fit` $0.33, which
includes one repair round). At Sonnet's cost a run, a compile is paid back
in three to five runs. At Haiku's it takes 50 to 80.

## What went wrong on the way

**The first `license-check` compile failed 4 of 12, and the skill was the
cause.** Its first text said each section of the tool's answer starts with
the model's `owner/name`. The Hub renames models
(`cross-encoder/ms-marco-MiniLM-L-6-v2` is now `...-L6-v2`,
`CohereForAI` is now `CohereLabs`) and answers under the new name. The
compiled code looked each model up by the id it asked for, found no
section, and reported `not-found`. The agent read the same answer and
matched the sections by position without being told to: Sonnet passed all
four of those inputs and Haiku three.

That is the trade a compile makes. An agent tolerates a skill that is wrong
about its tool. Code does what the skill says. The fix was one sentence in
SKILL.md (sections come in the order asked, so match by position), and a
recompile. Because the skill changed, both sides were run again from the
start, and the tables above are those runs. The first version is kept in
[`license-check/results/first-skill-version/`](license-check/results/first-skill-version/)
with its skill text, its compiled pipeline and all 36 runs (Haiku 9 of 12,
Sonnet 11 of 12, compiled 8 of 12), and is counted nowhere.

**The `docs-digest` check was loosened twice in the original's favour**,
before any compiled run was scored. Its first version required
`## Reading list` and `## Repo outline` headings and the server's one-line
preamble above the outline, which failed the original on layout the skill
never asks for. The original's first ten runs, scored by that first check
against topics whose search was not stable, are in
`docs-digest/results/discarded-first-batch-original-haiku.json` and are
counted nowhere.

**One smoke run per new skill came before its batch**, to check the script
(`smoke-original-haiku.json`). They are counted nowhere.

**An independent review of this folder found two holes in the `region-fit`
check**: a report could name a region AWS does not list, or leave a ready
region out of its ready list while mentioning it elsewhere, and still pass.
Both are closed. Every stored answer scores the same under the tighter check.

**Two cloud compiles started together hit the model gateway's rate limit.**
One failed and was run again alone. The compiler now waits before it asks a
rate-limited call again.

## What the numbers are, and are not

- **Model tokens** for the original are every token `claude -p` reported
  for the run: input, cache writes, cache reads and output. Most of an
  agent's input is the same context read again on each request, which is
  why `region-fit` (six requests) costs more than `license-check` (two)
  even though its data is smaller. The compiled side made no model call.
- **Model cost** for the original is `claude -p`'s own estimate
  (`total_cost_usd`) on a subscription, at list rates. Cloudflare Workflows
  bills the platform for steps and CPU time, which these tables do not
  price.
- **Time** for the original is the wall time of the `claude -p` process.
  For rote cloud it is the platform's own record of the run, start to
  finish. For a local run it is the whole `rote run` process. Every side
  spends most of its time waiting on the same servers.
- **Twelve inputs, one run each.** Enough to see that the agents change or
  miscount data they should copy and that the compiled pipelines do not.
  Not enough for a failure rate.
- **Not customer data.** The inputs are public topics, resource types and
  models. No customer's workload is in this folder.
- **Skills with no judgment step.** They say nothing about a skill whose
  work is judgment. rote keeps a model call for such a step, and for some
  skills compiling costs more than it saves.
- **A compiled pipeline is fixed to its tool's answer shape.** If AWS or
  Hugging Face changes what a tool returns, the agent adapts and the
  pipeline fails until it is compiled again.

## What had to be fixed first

Before the first of these runs, no skill with a code step could run on rote
cloud. The compile wrote code steps in Python only and rote cloud runs
TypeScript, so a cloud compile deployed a stub that raised on its first
run. Four fixes made this record possible:

1. The compile ports each code step to TypeScript and checks the port
   against the Python (trevhud/rote#388).
2. The structure pass's answer schema fits the model API's grammar limit,
   so a compile on the API driver gets past its first call
   (trevhud/rote#389).
3. rote cloud's tool proxy returns a tool's own value. DeepWiki's outline
   had reached the pipeline wrapped in an object and printed as
   `[object Object]`.
4. rote cloud's compile job emits with the ported steps and runs generated
   code inside a sandbox.

`docs-digest` was compiled twice (once before the last compiler fix merged,
once after), and the first compile's pipeline also passed all twelve
(`docs-digest/results/compiled-rote-cloud-first-compile.json`).

## Run the rest again

```sh
python run.py cloud region-fit region-fit   # needs `rote login`, and a tenant
                                            # where the skill is compiled and
                                            # its servers are connected
```

A run writes to a temp file unless `--out` names one, so it never replaces
a stored result.
