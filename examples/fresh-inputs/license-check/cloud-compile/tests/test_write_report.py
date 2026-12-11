import pytest
from extracted.write_report import write_report


def row(m, lic, gated, verdict):
    return {"model_id": m, "license": lic, "gated": gated, "verdict": verdict}


def test_report():
    req = {"models": ["a/x", "b/y", "c/z"]}
    dv = {"verdict_rows": [
        row("a/x", "mit", "no", "approved"),
        row("b/y", "none", "no", "not-found"),
        row("c/z", "cc-by-nc-4.0", "yes", "blocked"),
    ]}
    out = write_report(req, dv)["report"]
    lines = out.strip().split("\n")
    assert "| a/x | mit | no | approved |" in lines
    assert lines.index("| a/x | mit | no | approved |") < lines.index("| c/z | cc-by-nc-4.0 | yes | blocked |")
    assert lines[-1] == "approved: 1, legal-review: 0, blocked: 1, not-found: 1"


def test_order_follows_input():
    req = {"models": ["b/y", "a/x"]}
    dv = {"verdict_rows": [row("a/x", "mit", "no", "approved"), row("b/y", "x", "no", "legal-review")]}
    out = write_report(req, dv)["report"]
    assert out.index("b/y") < out.index("a/x")


def test_empty():
    out = write_report({"models": []}, {"verdict_rows": []})["report"]
    assert out.strip().endswith("approved: 0, legal-review: 0, blocked: 0, not-found: 0")


def test_malformed():
    with pytest.raises(ValueError):
        write_report({}, {"verdict_rows": []})
    with pytest.raises(ValueError):
        write_report({"models": ["a/x"]}, {"verdict_rows": []})
