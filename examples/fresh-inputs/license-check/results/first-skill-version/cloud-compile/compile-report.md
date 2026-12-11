# Compile report: license-check

rote wrote this report from `pipeline.yaml` and the extracted code. Each node's description is the compiler's reason for its kind; each `# skill: "..."` citation is the rule a line of code implements; each `# rote: assumption:` marker is a decision the skill does not state.

Compiled with System-1: rote decided the structure with a structure pass: anthropic/claude-haiku-5.5 via Anthropic API read the whole skill and proposed every node in 2 round(s), and code checked each one against the skill's text, its tools' schemas and the sample input; then the Clef decision model (the default: Clef, the best-measured decision model with credentials here (Workers AI)) double-checked each step, 0 disagreement(s) went back to the pass, and 0 it kept are Open questions, and the agent wrote the implementations and judge prompts. Every decision, with its confidence and rule, is in `system1/decisions.json`. Its model calls cost $0.0056 (anthropic/claude-haiku-5.5, structure pass) and $0.0022 (Clef), on top of the agent's run.

## Summary

- 3 node(s): 2 `pure_function`, 1 `external_call`, 0 `llm_judge`, 0 `agent_loop`, 0 `hitl_gate`.
- Codified (`pure_function` + `external_call`): 3 of 3 non-gate node(s), 100%.
- Implemented impl node(s): 2 of 3.
- Entry: `lookup_models`.
- Exit: `write_report`.
- Mandatory: `lookup_models`, `decide_verdicts`, `write_report`.
- Constants: `decide_verdicts.approved_licenses` = 'apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0', `decide_verdicts.nc_marker` = '-nc'.
- MCP servers: `huggingface` (lookup_models).

## Nodes

| Node | Kind | Implementation | Skill section | Description |
|---|---|---|---|---|
| `lookup_models` | external_call | `extracted/lookup_models.py:lookup_models` (stub) | 1. Look the models up | Calls hub_repo_details on the huggingface MCP server once for all input model ids and returns the markdown text with one section per model. |
| `decide_verdicts` | pure_function | `extracted/decide_verdicts.py:decide_verdicts` (implemented) | 2. Decide each model's verdict | Parses the lookup text into one record per model and decides each model's verdict (approved, legal-review, blocked or not-found) by the first matching rule. |
| `write_report` | pure_function | `extracted/write_report.py:write_report` (implemented) | 3. Write the report | Builds the markdown report: a table with one row per model in input order (id, license, gated, verdict) followed by one line of verdict totals. |

## Crystallization log

- `extracted/decide_verdicts.py` (5 skill citation(s))
  - line 59: "| The section has an `- Error:` line | `not-found` |"
  - line 63: "| The model has no license | `blocked` |"
  - line 66: "| The license id contains `-nc` (non-commercial) | `blocked` |"
  - line 69: "| The license id is one of `apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0` | `approved` |"
  - line 72: "| Anything else | `legal-review` |"
- `extracted/lookup_models.py`: 1. Look the models up: direct-API backend stub. (0 skill citation(s))
- `extracted/write_report.py`: Build the markdown license report. (3 skill citation(s))
  - line 3: "One line of totals after the table, in this form: `approved: 3, legal-review: 2, blocked: 1, not-found: 0`"
  - line 21: "A table with one row per model, in the order the input gave them, and four columns: the model id, its license id"
  - line 31: "One line of totals after the table, in this form: `approved: 3, legal-review: 2, blocked: 1, not-found: 0`"

## Open questions

### OQ-1: decide_verdicts

> a model with no section at all is treated like one the Hub does not show (not-found).

Marked `# rote: assumption:` at `extracted/decide_verdicts.py:46`.

### System-1 decision below 0.7 confidence: lookup_models

> `lookup_models` mcp.args.repo_type = {'literal': 'model'} (confidence 0.69): the structure pass fixed `repo_type` to a literal

### Contract: lookup_models

> result shape of huggingface.hub_repo_details is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it


## Suggested next steps

- Review every Open question above; each assumption is a rule the skill does not state, and each low-confidence decision took a conservative default.
- Run the pipeline once (`rote run`) and compare it with a run of the skill.
- Recompile with `rote compile` after the skill changes. The skeleton is a model's answer (anthropic/claude-haiku-5.5's structure pass), checked by code, so two compiles of one skill can differ: compare `system1/skeleton.yaml` between runs before trusting a diff.
