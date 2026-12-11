# Example: License check

Check a shortlist of Hugging Face models against a license policy. The skill
looks the models up in one call, reads each one's license and whether it is
gated, and gives each a verdict from a table in the skill: `approved`,
`legal-review`, `blocked` or `not-found`.

It uses one public MCP server that needs no login:

| Server | URL | Tool |
| --- | --- | --- |
| `huggingface` | https://huggingface.co/mcp | `hub_repo_details` |

Nothing in the skill needs judgment. Compiled, it is one tool call and three
code steps, with no model call. Run as an agent it is two model requests and
about 22,000 to 24,000 model tokens.

The tool answers in markdown, and the skill says how to read it. One
sentence there matters: the Hub renames models and answers under the new
name, so sections are matched to models by position. Without it the first
compile reported renamed models as not found.
[`../fresh-inputs/`](../fresh-inputs/) keeps that first version beside the
measured before-and-after on twelve shortlists, and has one command that
runs the compiled pipeline on your machine:

```sh
pip install 'rote-cli[dbos]'
cd examples/fresh-inputs && python run.py local license-check
```
