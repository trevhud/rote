import json
import pytest
from extracted.group_regions import group_regions


def recs(n):
    return [{"region_id": "r%d" % i, "region_long_name": "R %d" % i} for i in range(n)]


REQ = {"resources": ["AWS::Lambda::Function"]}


def test_list_groups():
    out = group_regions(REQ, recs(25))
    assert [len(g) for g in out["items"]] == [10, 10, 5]
    assert out["items"][0][0] == "r0"
    assert out["items"][2][-1] == "r24"


def test_exact_ten():
    assert len(group_regions(REQ, recs(10))["items"]) == 1
    assert len(group_regions(REQ, recs(11))["items"]) == 2


def test_wrapper_and_json_text():
    w = {"content": {"result": recs(3)}}
    assert group_regions(REQ, w)["items"] == [["r0", "r1", "r2"]]
    assert group_regions(REQ, json.dumps(w))["items"] == [["r0", "r1", "r2"]]


def test_wrapped_and_numeric_id():
    r = [{"region_id": {"value": "a"}}, {"region_id": 5}]
    assert group_regions(REQ, r)["items"] == [["a", "5"]]


def test_group_size_param():
    assert [len(g) for g in group_regions(REQ, recs(5), group_size=2)["items"]] == [2, 2, 1]


def test_empty():
    assert group_regions(REQ, [])["items"] == []


def test_malformed():
    with pytest.raises(ValueError):
        group_regions(REQ, "not json")
    with pytest.raises(ValueError):
        group_regions(REQ, [{"name": "x"}])
