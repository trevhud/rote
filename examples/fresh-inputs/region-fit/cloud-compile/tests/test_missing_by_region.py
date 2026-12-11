import json
import pytest
from extracted.missing_by_region import missing_by_region

REQ = {"resources": ["A::B::C", "D::E::F"]}


def ans(cfn):
    return {"content": {"result": {"cfn_resources": cfn}}}


FULL = ans({"A::B::C": {"r1": "isAvailableIn", "r2": "isPlannedIn"},
            "D::E::F": {"r1": "isAvailableIn", "r2": "Not Found"}})


def check(res):
    by = {e["region_id"]: e for e in res["missing_by_region"]}
    assert by["r1"]["missing"] == []
    assert by["r1"]["missing_count"] == 0
    assert by["r2"]["missing"] == ["A::B::C", "D::E::F"]
    assert by["r2"]["missing_count"] == 2
    assert by["r2"]["row"]["A::B::C"] == "isPlannedIn"


def test_list():
    check(missing_by_region(REQ, [FULL]))


def test_json_text():
    check(missing_by_region(REQ, [json.dumps(FULL)]))


def test_wrapper_and_text_result():
    w = {"content": json.dumps({"result": {"cfn_resources": FULL["content"]["result"]["cfn_resources"]}})}
    check(missing_by_region(REQ, [w]))


def test_wrapped_status():
    a = ans({"A::B::C": {"r1": {"status": "isNotAvailableIn"}}, "D::E::F": {"r1": "isAvailableIn"}})
    r = missing_by_region(REQ, [a])
    assert r["missing_by_region"][0]["missing"] == ["A::B::C"]


def test_input_order():
    a = ans({"D::E::F": {"r1": "isNotAvailableIn"}, "A::B::C": {"r1": "isNotAvailableIn"}})
    r = missing_by_region(REQ, [a])
    assert r["missing_by_region"][0]["missing"] == ["A::B::C", "D::E::F"]


def test_single_region():
    a = ans({"A::B::C": "isAvailableIn", "D::E::F": "isPlannedIn"})
    a["regions"] = ["r9"]
    r = missing_by_region(REQ, [a])
    assert r["missing_by_region"][0]["region_id"] == "r9"
    assert r["missing_by_region"][0]["missing"] == ["D::E::F"]


def test_error():
    with pytest.raises(ValueError):
        missing_by_region(REQ, [{"errorMessage": "boom"}])


def test_malformed():
    with pytest.raises(ValueError):
        missing_by_region(REQ, ["not json"])
    with pytest.raises(ValueError):
        missing_by_region({}, [FULL])


def test_empty():
    assert missing_by_region(REQ, []) == {"missing_by_region": []}
