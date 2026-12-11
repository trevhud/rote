import json
from typing import Any


def _text(v):
    if isinstance(v, str):
        s = v.strip()
        if s[:1] in ('[', '{', '"'):
            try:
                return _text(json.loads(s))
            except ValueError:
                return v
        return v
    if isinstance(v, list):
        return '\n'.join(_text(i) for i in v)
    if isinstance(v, dict):
        return '\n'.join(_text(x) for x in v.values())
    return ''


def _sections(text):
    out = {}
    cur = None
    for line in text.splitlines():
        s = line.strip()
        if s.startswith('# '):
            cur = s[2:].strip()
            out[cur.lower()] = []
        elif cur is not None:
            out[cur.lower()].append(s)
    return out


def decide_verdicts(request: dict, lookup_models: Any, approved_licenses: str = 'apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0', nc_marker: str = '-nc') -> dict:
    if not isinstance(request, dict) or 'models' not in request:
        raise ValueError('request.models is missing')
    models = request['models']
    approved = {p.strip().strip('`').strip().lower() for p in approved_licenses.split(',') if p.strip().strip('`').strip()}
    secs = _sections(_text(lookup_models))
    if models and not secs:
        raise ValueError('lookup_models holds no model section (no "# owner/name" heading)')
    verdicts = []
    for m in models:
        mid = str(m)
        lines = secs.get(mid.lower())
        # rote: assumption: a model with no section at all is treated like one the Hub does not show (not-found).
        error = lines is None
        lic = None
        gated = 'no'
        for ln in lines or []:
            if ln.startswith('- Error:'):
                error = True
            elif ln.startswith('- **License:**'):
                v = ln[len('- **License:**'):].strip()
                if v:
                    lic = v
            elif ln.startswith('- **Status:**') and 'Gated' in ln:
                gated = 'yes'
        # skill: "| The section has an `- Error:` line | `not-found` |"
        if error:
            verdict = 'not-found'
            lic = None
        # skill: "| The model has no license | `blocked` |"
        elif lic is None:
            verdict = 'blocked'
        # skill: "| The license id contains `-nc` (non-commercial) | `blocked` |"
        elif nc_marker in lic.lower():
            verdict = 'blocked'
        # skill: "| The license id is one of `apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0` | `approved` |"
        elif lic.lower() in approved:
            verdict = 'approved'
        # skill: "| Anything else | `legal-review` |"
        else:
            verdict = 'legal-review'
        verdicts.append({'model_id': mid, 'license': lic if lic is not None else 'none', 'gated': gated, 'verdict': verdict, 'row': {'model_id': mid, 'lines': list(lines or [])}})
    return {'verdicts': verdicts}
