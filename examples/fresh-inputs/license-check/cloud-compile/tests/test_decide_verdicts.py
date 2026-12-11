import pytest
from extracted.decide_verdicts import decide_verdicts


def fact(mid, lic='mit', gated=False, err=False):
    return {'model_id': mid, 'license': lic, 'gated': gated, 'has_error': err, 'row': {}}


def run(*facts):
    return decide_verdicts({'models': [f['model_id'] for f in facts]}, {'model_facts': list(facts)})['verdict_rows']


def test_clean_approved():
    r = run(fact('a/b'))[0]
    assert r == {'model_id': 'a/b', 'license': 'mit', 'gated': 'no', 'verdict': 'approved'}


@pytest.mark.parametrize('lic', ['apache-2.0', 'mit', 'bsd-2-clause', 'bsd-3-clause', 'cc0-1.0', 'cc-by-4.0'])
def test_all_approved(lic):
    assert run(fact('a/b', lic))[0]['verdict'] == 'approved'


def test_error_first():
    r = run(fact('a/b', None, err=True))[0]
    assert r['verdict'] == 'not-found' and r['license'] == 'none'


def test_no_license_blocked():
    r = run(fact('a/b', None))[0]
    assert r['verdict'] == 'blocked' and r['license'] == 'none'


def test_nc_blocked():
    assert run(fact('a/b', 'cc-by-nc-4.0'))[0]['verdict'] == 'blocked'


def test_other_legal_review_and_gated():
    r = run(fact('a/b', 'llama3.1', gated=True))[0]
    assert r['verdict'] == 'legal-review' and r['gated'] == 'yes'


def test_order_and_empty():
    rows = run(fact('x/1'), fact('x/2', 'gpl-3.0'))
    assert [r['model_id'] for r in rows] == ['x/1', 'x/2']
    assert run() == []


def test_constants():
    assert decide_verdicts({}, {'model_facts': [fact('a/b', 'zzz')]}, approved_license_ids='zzz')['verdict_rows'][0]['verdict'] == 'approved'
    assert decide_verdicts({}, {'model_facts': [fact('a/b', 'x-nc')]}, non_commercial_marker='-nc')['verdict_rows'][0]['verdict'] == 'blocked'


def test_malformed():
    with pytest.raises(ValueError):
        decide_verdicts({}, {})
