# Compile report: license-check

rote wrote this report from `pipeline.yaml` and the extracted code. Each node's description is the compiler's reason for its kind; each `# skill: "..."` citation is the rule a line of code implements; each `# rote: assumption:` marker is a decision the skill does not state.

Compiled with System-1: rote decided the structure with a structure pass: anthropic/claude-haiku-5.5 via Anthropic API read the whole skill and proposed every node in 1 round(s), and code checked each one against the skill's text, its tools' schemas and the sample input; then the Clef decision model (the default: Clef, the best-measured decision model with credentials here (Workers AI)) double-checked each step, 0 disagreement(s) went back to the pass, and 0 it kept are Open questions, and the agent wrote the implementations and judge prompts. Every decision, with its confidence and rule, is in `system1/decisions.json`. Its model calls cost $0.0033 (anthropic/claude-haiku-5.5, structure pass) and $0.0022 (Clef), on top of the agent's run.

## Summary

- 4 node(s): 3 `pure_function`, 1 `external_call`, 0 `llm_judge`, 0 `agent_loop`, 0 `hitl_gate`.
- Codified (`pure_function` + `external_call`): 4 of 4 non-gate node(s), 100%.
- Implemented impl node(s): 3 of 4.
- Entry: `lookup_models`.
- Exit: `write_report`.
- Mandatory: `lookup_models`, `parse_sections`, `decide_verdicts`, `write_report`.
- Constants: `decide_verdicts.approved_license_ids` = 'apache-2.0, mit, bsd-2-clause, bsd-3-clause, cc0-1.0, cc-by-4.0', `decide_verdicts.non_commercial_marker` = '-nc'.
- MCP servers: `huggingface` (lookup_models).

## Nodes

| Node | Kind | Implementation | Skill section | Description |
|---|---|---|---|---|
| `lookup_models` | external_call | `extracted/lookup_models.py:lookup_models` (stub) | 1. Look the models up | Calls the Hugging Face hub_repo_details tool once for all model ids and returns its markdown text answer, with one section per model. |
| `parse_sections` | pure_function | `extracted/parse_sections.py:parse_sections` (implemented) | 1. Look the models up | Splits the lookup text into one section per requested model, matched by position, and reads out each model's id, license, gated flag and error state. |
| `decide_verdicts` | pure_function | `extracted/decide_verdicts.py:decide_verdicts` (implemented) | 2. Decide each model's verdict | Applies the first matching license rule to each parsed model section and returns a verdict row per model, in input order. |
| `write_report` | pure_function | `extracted/write_report.py:write_report` (implemented) | 3. Write the report | Builds the markdown report: a table with one row per model in input order (id, license, gated, verdict) followed by a line of verdict totals. |

## Crystallization log

- `extracted/decide_verdicts.py` (8 skill citation(s))
  - line 23: "The section has an `- Error:` line"
  - line 25: "The section has an `- Error:` line | `not-found`"
  - line 26: "The model has no license"
  - line 28: "The model has no license | `blocked`"
  - line 29: "The license id contains `-nc` (non-commercial)"
  - line 31: "The license id contains `-nc` (non-commercial)"
  - line 33: "The license id is one of `apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0`"
  - line 35: "Anything else | `legal-review`"
- `extracted/lookup_models.py`: 1. Look the models up: direct-API backend stub. (0 skill citation(s))
- `extracted/parse_sections.py` (0 skill citation(s))
- `extracted/write_report.py` (1 skill citation(s))
  - line 2: "approved: 3, legal-review: 2, blocked: 1, not-found: 0"

## Open questions

### System-1 decision below 0.7 confidence: lookup_models

> `lookup_models` mcp.args.repo_type = {'literal': 'model'} (confidence 0.69): the structure pass fixed `repo_type` to a literal

### Contract: lookup_models

> result shape of huggingface.hub_repo_details is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it


## Suggested next steps

- Review every Open question above; each assumption is a rule the skill does not state, and each low-confidence decision took a conservative default.
- Run the pipeline once (`rote run`) and compare it with a run of the skill.
- Recompile with `rote compile` after the skill changes. The skeleton is a model's answer (anthropic/claude-haiku-5.5's structure pass), checked by code, so two compiles of one skill can differ: compare `system1/skeleton.yaml` between runs before trusting a diff.
