from typing import Any


def _split_ids(text: str) -> list:
    return [p.strip().lower() for p in text.split(',') if p.strip()]


def decide_verdicts(request: dict, parse_sections: dict, approved_license_ids: str = 'apache-2.0, mit, bsd-2-clause, bsd-3-clause, cc0-1.0, cc-by-4.0', non_commercial_marker: str = '-nc') -> dict:
    """Apply the first matching license rule to each parsed model section."""
    if not isinstance(parse_sections, dict) or 'model_facts' not in parse_sections:
        raise ValueError('parse_sections must contain model_facts')
    facts = parse_sections['model_facts']
    if not isinstance(facts, list):
        raise ValueError('model_facts must be a list')
    approved = _split_ids(approved_license_ids)
    rows = []
    for fact in facts:
        if not isinstance(fact, dict) or 'model_id' not in fact:
            raise ValueError('each model fact needs a model_id')
        lic = fact.get('license')
        has_error = bool(fact.get('has_error'))
        lic_norm = lic.strip().lower() if isinstance(lic, str) else ''
        # skill: "The section has an `- Error:` line"
        if has_error:
            verdict = 'not-found'  # skill: "The section has an `- Error:` line | `not-found`"
        # skill: "The model has no license"
        elif not lic_norm:
            verdict = 'blocked'  # skill: "The model has no license | `blocked`"
        # skill: "The license id contains `-nc` (non-commercial)"
        elif non_commercial_marker in lic_norm:
            verdict = 'blocked'  # skill: "The license id contains `-nc` (non-commercial)"
        elif lic_norm in approved:
            verdict = 'approved'  # skill: "The license id is one of `apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0`"
        else:
            verdict = 'legal-review'  # skill: "Anything else | `legal-review`"
        rows.append({
            'model_id': fact['model_id'],
            'license': lic_norm and lic or 'none',
            'gated': 'yes' if fact.get('gated') else 'no',
            'verdict': verdict,
        })
    return {'verdict_rows': rows}
