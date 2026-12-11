import json
import pytest
from extracted.write_report import write_report

REQ = {"resources": ["A", "B"]}
MBR = {"missing_by_region": [
    {"region_id": "us-west-2", "missing": [], "missing_count": 0, "row": {}},
    {"region_id": "eu-west-1", "missing": ["B"], "missing_count": 1, "row": {}},
    {"region_id": "ap-south-1", "missing": ["A", "B"], "missing_count": 2, "row": {}},
    {"region_id": "us-east-1", "missing": [], "missing_count": 0, "row": {}},
    {"region_id": "af-south-1", "missing": ["A"], "missing_count": 1, "row": {}},
]}
REGS = [
    {"region_id": "us-west-2", "region_long_name": "US West (Oregon)"},
    {"region_id": "us-east-1", "region_long_name": "US East (N. Virginia)"},
    {"region_id": "eu-west-1", "region_long_name": "Europe (Ireland)"},
]


def check(r):
    s = r["report"]
    assert s.index("- us-east-1 (US East (N. Virginia))") < s.index("- us-west-2 (US West (Oregon))")
    rows = [l for l in s.splitlines() if l.startswith("| ") and "---" not in l][1:]
    assert [x.split(" | ")[0] for x in rows] == ["| af-south-1", "| eu-west-1", "| ap-south-1"]
    assert rows[2].endswith("| 2 | A, B |")


def test_list():
    check(write_report(REQ, MBR, REGS))


def test_wrapper():
    check(write_report(REQ, MBR, {"result": REGS}))


def test_json_text():
    check(write_report(REQ, MBR, json.dumps(REGS)))


def test_wrapped_field_and_number():
    regs = [{"region_id": {"value": "us-west-2"}, "region_long_name": {"v": "US West (Oregon)"}},
            {"region_id": "us-east-1", "region_long_name": "US East (N. Virginia)"}]
    check(write_report(REQ, MBR, regs))


def test_empty():
    r = write_report(REQ, {"missing_by_region": []}, REGS)
    assert "Ready regions" in r["report"] and "Blocked regions" in r["report"]


def test_malformed():
    with pytest.raises(ValueError):
        write_report(REQ, MBR, "not json")
    with pytest.raises(ValueError):
        write_report(REQ, MBR, [{"name": "x"}])
