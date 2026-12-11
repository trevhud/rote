import json
import pytest
from extracted.parse_sections import parse_sections

TEXT = """# a/renamed
- **License:** mit
- **Status:** 🔒 Gated

# b/two
- Downloads: 5

# c/three
- Error: not found
"""
REQ = {"models": ["a/old", "b/two", "c/three"]}


def check(r):
    f = r["model_facts"]
    assert [x["model_id"] for x in f] == ["a/old", "b/two", "c/three"]
    assert f[0]["license"] == "mit" and f[0]["gated"] is True
    assert f[1]["license"] is None and f[1]["gated"] is False
    assert f[2]["has_error"] is True and f[0]["has_error"] is False
    assert isinstance(f[0]["row"], dict)


def test_text():
    check(parse_sections(REQ, TEXT))


def test_json_text():
    check(parse_sections(REQ, json.dumps(TEXT)))


def test_wrapper():
    check(parse_sections(REQ, {"content": [{"type": "text", "text": TEXT}]}))


def test_list():
    check(parse_sections(REQ, [TEXT]))


def test_too_few():
    with pytest.raises(ValueError):
        parse_sections(REQ, "# a/x\n- **License:** mit")


def test_missing_models():
    with pytest.raises(ValueError):
        parse_sections({}, TEXT)
