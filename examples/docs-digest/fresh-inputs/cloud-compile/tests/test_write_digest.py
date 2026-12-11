import pytest
from extracted.write_digest import write_digest

REQ = {"repo": "a/b", "topic": "t"}
PICK = {"reading_list": [{"title": "T1", "url": "http://x/1", "row": {}}, {"title": "T2", "url": "http://x/2", "row": {}}]}


def test_text():
    d = write_digest(REQ, PICK, "- Overview\n- Setup")["digest"]
    assert "- [T1](http://x/1)" in d
    assert "- [T2](http://x/2)" in d
    assert "## Reading list" in d
    assert d.endswith("- Overview\n- Setup")
    assert d.index("Reading list") < d.index("Repo outline")


def test_wrapper():
    d = write_digest(REQ, PICK, {"result": "outline here"})["digest"]
    assert d.endswith("outline here")


def test_empty_list():
    d = write_digest(REQ, {"reading_list": []}, "o")["digest"]
    assert "## Repo outline" in d


def test_missing():
    with pytest.raises(ValueError):
        write_digest(REQ, {}, "o")
    with pytest.raises(ValueError):
        write_digest(REQ, PICK, None)
