# Example: Region fit

Given the CloudFormation resource types a stack uses, find which AWS regions
can host it. The skill lists every region, checks the resource types ten
regions at a time, and reports the regions that have them all and what each
other region is missing.

It uses one public MCP server that needs no login:

| Server | URL | Tools |
| --- | --- | --- |
| `aws` | https://knowledge-mcp.global.api.aws | `aws___list_regions`, `aws___get_regional_availability` |

Nothing in the skill needs judgment. Compiled, it is five tool calls (one
fans out over the groups of regions) and three code steps, with no model
call. Run as an agent it is six model requests and about 33,000 to 38,000
model tokens.

[`../fresh-inputs/`](../fresh-inputs/) has the measured before-and-after on
twelve stacks, and one command that runs the compiled pipeline on your
machine:

```sh
pip install 'rote-cli[dbos]'
cd examples/fresh-inputs && python run.py local region-fit
```
