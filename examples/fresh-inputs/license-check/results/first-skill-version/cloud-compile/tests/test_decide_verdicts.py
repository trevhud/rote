import json
import pytest
from extracted.decide_verdicts import decide_verdicts

TEXT = (
    '# a/mit\n- **License:** mit\n\n'
    '# b/llama\n- **License:** llama3.1\n- **Status:** \U0001f512 Gated\n\n'
    '# c/nc\n- **License:** cc-by-nc-4.0\n\n'
    '# d/none\n- Downloads: 5\n\n'
    '# e/missing\n- Error: not found\n'
)
REQ = {'models': ['a/mit', 'b/llama', 'c/nc', 'd/none', 'e/missing']}


def run(lookup):
    return decide_verdicts(REQ, lookup)['verdicts']


def check(vs):
    assert [v['verdict'] for v in vs] == ['approved', 'legal-review', 'blocked', 'blocked', 'not-found']
    assert [v['license'] for v in vs] == ['mit', 'llama3.1', 'cc-by-nc-4.0', 'none', 'none']
    assert [v['gated'] for v in vs] == ['no', 'yes', 'no', 'no', 'no']
    assert [v['model_id'] for v in vs] == REQ['models']
    assert all(isinstance(v['row'], dict) for v in vs)


def test_text():
    check(run(TEXT))


def test_json_text():
    check(run(json.dumps(TEXT)))


def test_wrapper():
    check(run({'content': [{'type': 'text', 'text': TEXT}]}))


def test_list():
    check(run([TEXT]))


def test_empty_models():
    assert decide_verdicts({'models': []}, TEXT) == {'verdicts': []}


def test_malformed():
    with pytest.raises(ValueError):
        decide_verdicts(REQ, 'nothing useful')
    with pytest.raises(ValueError):
        decide_verdicts({}, TEXT)


def test_constants_and_others():
    t = '# x/y\n- **License:** bsd-3-clause\n\n# x/z\n- **License:** cc0-1.0\n'
    vs = decide_verdicts({'models': ['x/y', 'x/z']}, t)['verdicts']
    assert [v['verdict'] for v in vs] == ['approved', 'approved']
    vs = decide_verdicts({'models': ['x/y']}, t, approved_licenses='mit', nc_marker='-nc')['verdicts']
    assert vs[0]['verdict'] == 'legal-review'
