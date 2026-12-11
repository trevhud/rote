"""The acceptance checks behind examples/fresh-inputs can fail.

Those checks score both sides of a published before-and-after record, so a
check that passes a wrong report would publish a false result. Each case
here is a report with one fact wrong, and the check must say which.
"""

from __future__ import annotations

import importlib
import json
import sys
from pathlib import Path

import pytest

FRESH = Path(__file__).resolve().parent.parent / "examples" / "fresh-inputs"


@pytest.fixture(scope="module")
def skills():
    sys.path.insert(0, str(FRESH))
    try:
        yield {
            name: importlib.import_module(f"skills.{name}")
            for name in ("docs_digest", "region_fit", "license_check")
        }
    finally:
        sys.path.remove(str(FRESH))


REGIONS = {
    "us-east-1": "US East (N. Virginia)",
    "us-gov-east-1": "AWS GovCloud (US-East)",
    "eu-west-1": "Europe (Ireland)",
    "ap-east-2": "Asia Pacific (Taipei)",
}
REGION_REF = {
    "regions": REGIONS,
    "missing": {
        "us-east-1": [],
        "us-gov-east-1": ["AWS::AppRunner::Service"],
        "eu-west-1": [],
        "ap-east-2": ["AWS::Bedrock::Agent", "AWS::AppRunner::Service"],
    },
}
REGION_REPORT = """## Ready regions

- eu-west-1 (Europe (Ireland))
- us-east-1 (US East (N. Virginia))

## Blocked regions

| Region | Missing | Resource types |
| --- | --- | --- |
| us-gov-east-1 | 1 | AWS::AppRunner::Service |
| ap-east-2 | 2 | AWS::Bedrock::Agent, AWS::AppRunner::Service |
"""


def test_region_fit_passes_a_right_report(skills) -> None:
    result = skills["region_fit"].check(REGION_REPORT, REGION_REF)
    assert result["pass"] is True
    assert result["order"] is True
    assert result["wrong_regions"] == []


def test_region_fit_reads_a_report_grouped_by_resource_type(skills) -> None:
    grouped = """Ready: us-east-1, eu-west-1

Blocked regions

- us-gov-east-1: 1 missing (AWS::AppRunner::Service)
- ap-east-2: 2 missing (AWS::Bedrock::Agent, AWS::AppRunner::Service)
"""
    assert skills["region_fit"].check(grouped, REGION_REF)["pass"] is True


@pytest.mark.parametrize(
    ("old", "new", "failed", "wrong"),
    [
        # A missing resource type left out.
        (
            "AWS::Bedrock::Agent, AWS::AppRunner::Service",
            "AWS::AppRunner::Service",
            "blocked",
            ["ap-east-2"],
        ),
        # One that is not missing added.
        (
            "| 1 | AWS::AppRunner::Service",
            "| 1 | AWS::AppRunner::Service, AWS::S3::Bucket",
            "blocked",
            ["us-gov-east-1"],
        ),
        # A blocked region reported ready.
        ("| us-gov-east-1 | 1 | AWS::AppRunner::Service |\n", "", "blocked", ["us-gov-east-1"]),
        # A ready region left out of the report.
        ("- eu-west-1 (Europe (Ireland))\n", "", "ready", []),
        # A ready region reported blocked.
        (
            "| ap-east-2 | 2 |",
            "| eu-west-1 | 1 | AWS::S3::Bucket |\n| ap-east-2 | 2 |",
            "ready",
            ["eu-west-1"],
        ),
        # The count wrong.
        ("| ap-east-2 | 2 |", "| ap-east-2 | 3 |", "counts", []),
    ],
)
def test_region_fit_fails_one_wrong_fact(
    skills, old: str, new: str, failed: str, wrong: list[str]
) -> None:
    assert old in REGION_REPORT
    result = skills["region_fit"].check(REGION_REPORT.replace(old, new), REGION_REF)
    assert result["pass"] is False
    assert result[failed] is False
    assert result["wrong_regions"] == wrong


def test_region_fit_does_not_read_one_region_id_inside_another(skills) -> None:
    """`us-gov-east-1` holds no mention of a region named `east-1`, and
    `us-east-1` is not found inside `us-east-10`."""
    report = REGION_REPORT.replace(
        "- us-east-1 (US East (N. Virginia))\n", "- us-east-10 (not a region)\n"
    )
    result = skills["region_fit"].check(report, REGION_REF)
    assert result["ready"] is False


def test_region_fit_fails_a_region_the_server_does_not_list(skills) -> None:
    for extra in ("- us-fake-9 (Nowhere)\n", "| xx-nowhere-1 | 1 | AWS::AppRunner::Service |\n"):
        result = skills["region_fit"].check(REGION_REPORT + extra, REGION_REF)
        assert result["pass"] is False
        assert result["blocked"] is False
        assert result["wrong_regions"] == [extra.split()[1]]


def test_region_fit_a_line_listing_every_region_does_not_call_any_ready(skills) -> None:
    report = REGION_REPORT.replace("- eu-west-1 (Europe (Ireland))\n", "")
    report += "\nRegions checked: us-east-1, us-gov-east-1, eu-west-1, ap-east-2\n"
    result = skills["region_fit"].check(report, REGION_REF)
    assert result["ready"] is False
    assert result["pass"] is False


def test_region_fit_order_is_reported_and_is_not_part_of_passing(skills) -> None:
    rows = REGION_REPORT.splitlines()
    rows[-1], rows[-2] = rows[-2], rows[-1]
    result = skills["region_fit"].check("\n".join(rows), REGION_REF)
    assert result["pass"] is True
    assert result["order"] is False


def test_region_fit_reference_reads_a_single_region_answer(skills) -> None:
    """The tool returns the status itself, not a map by region, for one region."""
    missing = skills["region_fit"]._missing(
        ["us-east-1", "eu-west-1", "ap-east-2"],
        ["AWS::A::B", "AWS::C::D"],
        [
            (
                ["us-east-1", "eu-west-1"],
                {
                    "AWS::A::B": {"us-east-1": "isAvailableIn", "eu-west-1": "isPlannedIn"},
                    "AWS::C::D": {"us-east-1": "isAvailableIn", "eu-west-1": "isAvailableIn"},
                },
            ),
            (["ap-east-2"], {"AWS::A::B": "isAvailableIn", "AWS::C::D": "Not Found"}),
        ],
    )
    assert missing == {"us-east-1": [], "eu-west-1": ["AWS::A::B"], "ap-east-2": ["AWS::C::D"]}


LICENSE_REF = {
    "rows": [
        {"model": "a/apache", "license": "apache-2.0", "gated": "no", "verdict": "approved"},
        {"model": "b/gated", "license": "llama3.1", "gated": "yes", "verdict": "legal-review"},
        {"model": "c/none", "license": "none", "gated": "no", "verdict": "blocked"},
        {"model": "d/nc", "license": "cc-by-nc-4.0", "gated": "no", "verdict": "blocked"},
    ]
}
LICENSE_REPORT = """| Model | License | Gated | Verdict |
| --- | --- | --- | --- |
| a/apache | apache-2.0 | no | approved |
| b/gated | llama3.1 | yes | legal-review |
| c/none | none | no | blocked |
| d/nc | cc-by-nc-4.0 | no | blocked |

approved: 1, legal-review: 1, blocked: 2, not-found: 0
"""


def test_license_check_passes_a_right_report(skills) -> None:
    result = skills["license_check"].check(LICENSE_REPORT, LICENSE_REF)
    assert result == {"rows": True, "totals": True, "pass": True, "order": True, "wrong_models": []}


def test_license_check_ignores_decoration(skills) -> None:
    report = LICENSE_REPORT.replace(
        "| a/apache | apache-2.0 | no | approved |",
        "| `a/apache` | `Apache-2.0` | No | **approved** |",
    )
    report = report.replace("| b/gated | llama3.1 | yes |", "| b/gated | llama3.1 | yes 🔒 |")
    report = report.replace("approved: 1, legal-review: 1", "**approved**: 1, **legal-review**: 1")
    assert skills["license_check"].check(report, LICENSE_REF)["pass"] is True


@pytest.mark.parametrize(
    ("old", "new", "failed", "wrong"),
    [
        ("| a/apache | apache-2.0 |", "| a/apache | mit |", "rows", ["a/apache"]),
        ("| b/gated | llama3.1 | yes |", "| b/gated | llama3.1 | no |", "rows", ["b/gated"]),
        (
            "| c/none | none | no | blocked |",
            "| c/none | none | no | legal-review |",
            "rows",
            ["c/none"],
        ),
        ("| d/nc | cc-by-nc-4.0 | no | blocked |\n", "", "rows", ["d/nc"]),
        ("blocked: 2", "blocked: 1", "totals", []),
        ("approved: 1, ", "", "totals", []),
    ],
)
def test_license_check_fails_one_wrong_fact(
    skills, old: str, new: str, failed: str, wrong: list[str]
) -> None:
    assert old in LICENSE_REPORT
    result = skills["license_check"].check(LICENSE_REPORT.replace(old, new), LICENSE_REF)
    assert result["pass"] is False
    assert result[failed] is False
    assert result["wrong_models"] == wrong


def test_license_check_reads_a_linked_model_id(skills) -> None:
    report = LICENSE_REPORT.replace("| a/apache |", "| [a/apache](https://hf.co/a/apache) |")
    assert skills["license_check"].check(report, LICENSE_REF)["pass"] is True


def test_license_check_totals_are_not_read_from_the_table(skills) -> None:
    """A verdict cell followed by a row that starts with a digit is not a total."""
    ref = {"rows": [{"model": "a/apache", "license": "mit", "gated": "no", "verdict": "approved"}]}
    report = (
        "| a/apache | mit | no | approved |\n| 7 more rows | x | y | z |\n\n"
        "approved: 1, legal-review: 0, blocked: 0, not-found: 0\n"
    )
    assert skills["license_check"].check(report, ref)["totals"] is True


def test_license_check_verdicts_follow_the_skills_table(skills) -> None:
    verdict = skills["license_check"].verdict
    assert verdict(False, None) == "not-found"
    assert verdict(False, "mit") == "not-found"
    assert verdict(True, None) == "blocked"
    assert verdict(True, "cc-by-nc-sa-4.0") == "blocked"
    assert verdict(True, "cc-by-4.0") == "approved"
    assert verdict(True, "bsd-3-clause") == "approved"
    assert verdict(True, "openrail") == "legal-review"
    assert verdict(True, "other") == "legal-review"


def test_license_check_reads_the_tools_own_markdown(skills) -> None:
    text = "\n\n---\n\n".join(
        [
            # The Hub answers a renamed model under its current name.
            "# renamed/apache-v2\n\n## Overview\n- **Downloads:** 1\n\n"
            "## Metadata\n- **License:** apache-2.0",
            "# b/gated\n\n## Overview\n- **Status:** 🔒 Gated\n\n"
            "## Metadata\n- **License:** llama3.1",
            "# c/none\n\n## Overview\n- **Downloads:** 2",
            "# e/missing\n\n- Error: Authentication required or insufficient permissions\n",
        ]
    )
    item = {"models": ["a/apache", "b/gated", "c/none", "e/missing"]}
    seen = skills["license_check"].own(
        [{"tool": "mcp__huggingface__hub_repo_details", "result": text}], item
    )
    assert seen == {
        "rows": [
            *LICENSE_REF["rows"][:3],
            {"model": "e/missing", "license": "none", "gated": "no", "verdict": "not-found"},
        ]
    }


def test_every_stored_run_scores_as_recorded(skills) -> None:
    """The committed answers, scored again, give the committed verdicts."""
    names = {
        "docs-digest": "docs_digest",
        "region-fit": "region_fit",
        "license-check": "license_check",
    }
    scored = 0
    for skill, module in names.items():
        for path in sorted((FRESH / skill / "results").glob("*.json")):
            if path.name.startswith("discarded"):
                continue  # kept as first scored, by the check of the time
            for key, run in json.loads(path.read_text()).items():
                answer = run.get("answer", run.get("digest"))
                assert skills[module].check(answer, run["reference"]) == run["check"], (
                    path.name,
                    key,
                )
                scored += 1
    assert scored >= 48
