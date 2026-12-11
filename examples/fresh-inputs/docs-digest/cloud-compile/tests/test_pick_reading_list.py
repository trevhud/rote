import json
import pytest
from extracted.pick_reading_list import pick_reading_list

REQ = {"repo": "a/b", "topic": "t"}


def rows(n):
    return [{"title": f"T{i}", "contentUrl": f"https://x/{i}", "content": "c"} for i in range(n)]


def test_list_first_five():
    r = rows(8)
    out = pick_reading_list(REQ, r)["reading_list"]
    assert len(out) == 5
    assert out[0] == {"title": "T0", "url": "https://x/0", "row": r[0]}
    assert out[4]["title"] == "T4"


def test_fewer_and_empty():
    assert len(pick_reading_list(REQ, rows(3))["reading_list"]) == 3
    assert pick_reading_list(REQ, [])["reading_list"] == []


def test_wrapper_and_json_text():
    r = rows(2)
    assert len(pick_reading_list(REQ, {"results": r})["reading_list"]) == 2
    assert len(pick_reading_list(REQ, json.dumps({"results": r}))["reading_list"]) == 2


def test_wrapped_and_number_fields():
    r = [{"title": {"value": "A"}, "contentUrl": {"url": "https://u"}}, {"title": 5, "url": "https://v"}]
    out = pick_reading_list(REQ, r)["reading_list"]
    assert out[0]["title"] == "A" and out[0]["url"] == "https://u"
    assert out[1]["title"] == "5"


def test_constant_param():
    assert len(pick_reading_list(REQ, rows(8), kept_results=2)["reading_list"]) == 2


def test_malformed():
    with pytest.raises(ValueError):
        pick_reading_list(REQ, "not json")
    with pytest.raises(ValueError):
        pick_reading_list(REQ, [{"contentUrl": "u"}])
    with pytest.raises(ValueError):
        pick_reading_list(REQ, [{"title": "x"}])
