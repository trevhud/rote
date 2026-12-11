---
name: region-fit
description: Find which AWS regions can host a stack. Takes the stack's CloudFormation resource types, checks each one's availability in every AWS region, and reports the regions that have them all and what each other region is missing.
---

# Region fit

The input is `resources`: the CloudFormation resource types a stack uses
(for example `AWS::Lambda::Function`), at most 9 of them.

## Tools

### aws

| Tool | Use |
| --- | --- |
| `aws___list_regions` | Every AWS region |
| `aws___get_regional_availability` | Whether resource types are available in regions |

## 1. List the regions

Call `aws___list_regions` on the `aws` MCP server. It takes no arguments.
The answer is JSON text: `content.result` is a list of objects with
`region_id` and `region_long_name`.

## 2. Check availability, ten regions at a time

`aws___get_regional_availability` accepts at most 10 regions a call. Split
the region ids into groups of 10, in the order step 1 returned them, and
call the tool once per group with:

- `resource_type`: `cfn`
- `regions`: the group's region ids
- `filters`: the input's resource types

The answer is JSON text: `content.result.cfn_resources` maps each resource
type to an object that maps each region id to a status. When a group holds
a single region, the tool returns the status itself in place of that object.
An answer with `errorMessage` in place of `content` is a failure: stop and
report its message.

## 3. Work out what each region is missing

A resource type is available in a region only when its status there is
exactly `isAvailableIn`. Any other status (`isNotAvailableIn`,
`isPlannedIn`, `Not Found`) counts as missing.

For each region, list the resource types that are missing, in the order
the input gave them.

## 4. Write the report

Return a markdown document with two sections:

- **Ready regions**: one bullet per region that is missing nothing, as
  `region id (long name)`, sorted by region id.
- **Blocked regions**: a table with one row per other region and three
  columns: the region id, how many resource types are missing, and the
  missing resource types separated by commas. Sort the rows by the number
  missing, fewest first, then by region id.
