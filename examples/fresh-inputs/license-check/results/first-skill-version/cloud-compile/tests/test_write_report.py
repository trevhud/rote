import pytest
from extracted.write_report import write_report


def _v(mid, lic, gated, verdict):
    return {"model_id": mid, "license": lic, "gated": gated, "verdict": verdict, "row": {}}


def test_report():
    req = {"models": ["a/b", "c/d", "e/f"]}
    dv = {"verdicts": [
        _v("c/d", "none", "no", "not-found"),
        _v("a/b", "mit", "yes", "approved"),
        _v("e/f", "cc-by-nc-4.0", "no", "blocked"),
    ]}
    r = write_report(req, dv)["report"]
    lines = r.strip().split("\n")
    assert "| a/b | mit | yes | approved |" == lines[2]
    assert "| c/d | none | no | not-found |" == lines[3]
    assert "| e/f | cc-by-nc-4.0 | no | blocked |" == lines[4]
    assert lines[-1] == "approved: 1, legal-review: 0, blocked: 1, not-found: 1"


def test_empty():
    r = write_report({"models": []}, {"verdicts": []})["report"]
    assert r.strip().endswith("approved: 0, legal-review: 0, blocked: 0, not-found: 0")


def test_malformed():
    with pytest.raises(ValueError):
        write_report({}, {"verdicts": []})
    with pytest.raises(ValueError):
        write_report({"models": ["x/y"]}, {"verdicts": []})
