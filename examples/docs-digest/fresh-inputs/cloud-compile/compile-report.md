# Compile report: docs-digest

rote wrote this report from `pipeline.yaml` and the extracted code. Each node's description is the compiler's reason for its kind; each `# skill: "..."` citation is the rule a line of code implements; each `# rote: assumption:` marker is a decision the skill does not state.

Compiled with System-1: rote decided the structure with a structure pass: anthropic/claude-haiku-5.5 via Anthropic API read the whole skill and proposed every node in 1 round(s), and code checked each one against the skill's text, its tools' schemas and the sample input; then the Clef decision model (the default: Clef, the best-measured decision model with credentials here (Workers AI)) double-checked each step, 0 disagreement(s) went back to the pass, and 0 it kept are Open questions, and the agent wrote the implementations and judge prompts. Every decision, with its confidence and rule, is in `system1/decisions.json`. Its model calls cost $0.0026 (anthropic/claude-haiku-5.5, structure pass) and $0.0026 (Clef), on top of the agent's run.

## Summary

- 4 node(s): 2 `pure_function`, 2 `external_call`, 0 `llm_judge`, 0 `agent_loop`, 0 `hitl_gate`.
- Codified (`pure_function` + `external_call`): 4 of 4 non-gate node(s), 100%.
- Implemented impl node(s): 2 of 4.
- Entry: `search_docs`, `read_repo_outline`.
- Exit: `write_digest`.
- Mandatory: `search_docs`, `pick_reading_list`, `read_repo_outline`, `write_digest`.
- Constants: `pick_reading_list.kept_results` = 5 (count).
- MCP servers: `deepwiki` (read_repo_outline), `mslearn` (search_docs).

## Nodes

| Node | Kind | Implementation | Skill section | Description |
|---|---|---|---|---|
| `search_docs` | external_call | `extracted/search_docs.py:search_docs` (stub) | 1. Search Microsoft Learn | Searches Microsoft Learn with the topic and returns the tool's structured result, an object whose results array holds the matching documentation chunks. |
| `pick_reading_list` | pure_function | `extracted/pick_reading_list.py:pick_reading_list` (implemented) | 2. Pick the reading list | Keeps the first 5 search results and, for each, its title and link. |
| `read_repo_outline` | external_call | `extracted/read_repo_outline.py:read_repo_outline` (stub) | 3. Read the repo's wiki outline | Reads the wiki outline of the GitHub repository from DeepWiki and returns it as text, as the server returned it. |
| `write_digest` | pure_function | `extracted/write_digest.py:write_digest` (implemented) | 4. Write the digest | Builds the markdown digest with a Reading list section of linked titles and a Repo outline section holding the wiki outline. |

## Crystallization log

- `extracted/pick_reading_list.py` (1 skill citation(s))
  - line 50: "Keep the first 5 results. For each, keep its title and its link."
- `extracted/read_repo_outline.py`: 3. Read the repo's wiki outline: direct-API backend stub. (0 skill citation(s))
- `extracted/search_docs.py`: 1. Search Microsoft Learn: direct-API backend stub. (0 skill citation(s))
- `extracted/write_digest.py` (1 skill citation(s))
  - line 31: "one bullet per kept result, the title linked to its URL."

## Open questions

### Contract: search_docs

> result shape of mslearn.microsoft_docs_search is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it

### Contract: read_repo_outline

> result shape of deepwiki.read_wiki_structure is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it


## Suggested next steps

- Review every Open question above; each assumption is a rule the skill does not state, and each low-confidence decision took a conservative default.
- Run the pipeline once (`rote run`) and compare it with a run of the skill.
- Recompile with `rote compile` after the skill changes. The skeleton is a model's answer (anthropic/claude-haiku-5.5's structure pass), checked by code, so two compiles of one skill can differ: compare `system1/skeleton.yaml` between runs before trusting a diff.
