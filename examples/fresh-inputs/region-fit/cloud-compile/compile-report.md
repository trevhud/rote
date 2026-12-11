# Compile report: region-fit

rote wrote this report from `pipeline.yaml` and the extracted code. Each node's description is the compiler's reason for its kind; each `# skill: "..."` citation is the rule a line of code implements; each `# rote: assumption:` marker is a decision the skill does not state.

Compiled with System-1: rote decided the structure with a structure pass: anthropic/claude-haiku-5.5 via Anthropic API read the whole skill and proposed every node in 1 round(s), and code checked each one against the skill's text, its tools' schemas and the sample input; then the Clef decision model (the default: Clef, the best-measured decision model with credentials here (Workers AI)) double-checked each step, 0 disagreement(s) went back to the pass, and 0 it kept are Open questions, and the agent wrote the implementations and judge prompts. Every decision, with its confidence and rule, is in `system1/decisions.json`. Its model calls cost $0.0028 (anthropic/claude-haiku-5.5, structure pass) and $0.0026 (Clef), on top of the agent's run.

## Summary

- 5 node(s): 3 `pure_function`, 2 `external_call`, 0 `llm_judge`, 0 `agent_loop`, 0 `hitl_gate`.
- Codified (`pure_function` + `external_call`): 5 of 5 non-gate node(s), 100%.
- Implemented impl node(s): 3 of 5.
- Entry: `list_regions`.
- Exit: `write_report`.
- Mandatory: `list_regions`, `group_regions`, `check_availability`, `missing_by_region`, `write_report`.
- Fan-out: `check_availability`.
- Constants: `group_regions.group_size` = 10 (count).
- MCP servers: `aws` (check_availability, list_regions).

## Nodes

| Node | Kind | Implementation | Skill section | Description |
|---|---|---|---|---|
| `list_regions` | external_call | `extracted/list_regions.py:list_regions` (stub) | 1. List the regions | Calls the aws___list_regions tool and returns its decoded result, a list of AWS regions each with a region id and a long name. |
| `group_regions` | pure_function | `extracted/group_regions.py:group_regions` (implemented) | 2. Check availability, ten regions at a time | Splits the region ids from the region list into groups of at most 10, in the order the list gave them, returned as an object whose items array holds one group per entry. |
| `check_availability` | external_call | `extracted/check_availability.py:check_availability` (stub) | 2. Check availability, ten regions at a time | Calls the AWS regional availability tool once per group of up to 10 regions for the input's CloudFormation resource types and returns the decoded result. |
| `missing_by_region` | pure_function | `extracted/missing_by_region.py:missing_by_region` (implemented) | 3. Work out what each region is missing | For each region, lists the resource types that are missing there, in the order the input gave them, counting any status other than isAvailableIn as missing. |
| `write_report` | pure_function | `extracted/write_report.py:write_report` (implemented) | 4. Write the report | Builds the markdown report listing ready regions as bullets and blocked regions as a table sorted by missing count then region id. |

## Crystallization log

- `extracted/check_availability.py`: 2. Check availability, ten regions at a time: direct-API backend stub. (0 skill citation(s))
- `extracted/group_regions.py` (1 skill citation(s))
  - line 56: "Split the region ids into groups of 10, in the order step 1 returned them"
- `extracted/list_regions.py`: 1. List the regions: direct-API backend stub. (0 skill citation(s))
- `extracted/missing_by_region.py` (1 skill citation(s))
  - line 81: "A resource type is available in a region only when its status there is"
- `extracted/write_report.py` (3 skill citation(s))
  - line 49: "one bullet per region that is missing nothing, as `region id (long name)`, sorted by region id."
  - line 55: "Sort the rows by the number missing, fewest first, then by region id."
  - line 61: "Return a markdown document with two sections:"

## Open questions

### System-1 decision below 0.7 confidence: check_availability

> `check_availability` mcp.args.resource_type = {'literal': 'cfn'} (confidence 0.69): the structure pass fixed `resource_type` to a literal

### Contract: list_regions

> result shape of aws.aws___list_regions is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it

### Contract: check_availability

> result shape of aws.aws___get_regional_availability is assumed, not recorded; downstream nodes read the whole result. Run `rote baseline` against the real server to record it


## Suggested next steps

- Review every Open question above; each assumption is a rule the skill does not state, and each low-confidence decision took a conservative default.
- Run the pipeline once (`rote run`) and compare it with a run of the skill.
- Recompile with `rote compile` after the skill changes. The skeleton is a model's answer (anthropic/claude-haiku-5.5's structure pass), checked by code, so two compiles of one skill can differ: compare `system1/skeleton.yaml` between runs before trusting a diff.
