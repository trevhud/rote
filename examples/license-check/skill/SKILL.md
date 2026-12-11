---
name: license-check
description: Check a shortlist of Hugging Face models against the company's model license policy. Looks up each model's license and whether it is gated, and returns a verdict for each one.
---

# License check

The input is `models`: a shortlist of Hugging Face model ids in
`owner/name` form (for example `openai/whisper-large-v3`), at most 10.

## Tools

### huggingface

| Tool | Use |
| --- | --- |
| `hub_repo_details` | A model's card details: license, downloads, gating |

## 1. Look the models up

Call `hub_repo_details` on the `huggingface` MCP server, once, with:

- `repo_ids`: the input's model ids
- `repo_type`: `model`

The answer is one markdown text with a section per model, in the order of
`repo_ids`. Each section starts with a `# owner/name` heading line. The Hub
renames models, and a renamed model's heading carries its current name, not
the id you asked for. So match sections to models by position, and report
each model under the id the input gave. In a section:

- The license is on the line `- **License:** <license id>`. A section with
  no such line has no license.
- A gated model has the line `- **Status:** 🔒 Gated`.
- A model the Hub does not have, or does not show, has a line that starts
  with `- Error:`.

## 2. Decide each model's verdict

Apply the first rule that matches:

| Rule | Verdict |
| --- | --- |
| The section has an `- Error:` line | `not-found` |
| The model has no license | `blocked` |
| The license id contains `-nc` (non-commercial) | `blocked` |
| The license id is one of `apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0` | `approved` |
| Anything else | `legal-review` |

## 3. Write the report

Return a markdown document with:

- A table with one row per model, in the order the input gave them, and
  four columns: the model id, its license id (`none` when it has no
  license or was not found), whether it is gated (`yes` or `no`), and the
  verdict.
- One line of totals after the table, in this form:
  `approved: 3, legal-review: 2, blocked: 1, not-found: 0`
