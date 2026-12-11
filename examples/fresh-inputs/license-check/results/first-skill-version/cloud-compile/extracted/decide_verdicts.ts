// rote: ported from extracted/decide_verdicts.py sha256:ef52b27ba8bf747d840c680b53076c4f89806720158292188d7c76f7c5f3c8e2
const WS = '[\\t\\n\\v\\f\\r\\x1c-\\x1f \\x85\\xa0\\u1680\\u2000-\\u200a\\u2028\\u2029\\u202f\\u205f\\u3000]';
const WS_START = new RegExp('^' + WS + '+');
const WS_END = new RegExp(WS + '+$');

function pyStrip(s: string): string {
  return s.replace(WS_START, '').replace(WS_END, '');
}

function stripBackticks(s: string): string {
  let a = 0;
  let b = s.length;
  while (a < b && s[a] === '`') a++;
  while (b > a && s[b - 1] === '`') b--;
  return s.slice(a, b);
}

function isDict(v: any): boolean {
  return v !== null && typeof v === 'object' && !Array.isArray(v);
}

function text(v: any): string {
  if (typeof v === 'string') {
    const s = pyStrip(v);
    const c = s.slice(0, 1);
    if (c === '[' || c === '{' || c === '"') {
      let parsed: any;
      try {
        parsed = JSON.parse(s);
      } catch (e) {
        return v;
      }
      return text(parsed);
    }
    return v;
  }
  if (Array.isArray(v)) {
    return v.map((i) => text(i)).join('\n');
  }
  if (isDict(v)) {
    return Object.keys(v).map((k) => text(v[k])).join('\n');
  }
  return '';
}

function splitlines(t: string): string[] {
  const out: string[] = [];
  let cur = '';
  const re = /[\n\r\v\f\x1c-\x1e\x85\u2028\u2029]/;
  for (let i = 0; i < t.length; i++) {
    const ch = t[i];
    if (re.test(ch)) {
      if (ch === '\r' && t[i + 1] === '\n') i++;
      out.push(cur);
      cur = '';
    } else {
      cur += ch;
    }
  }
  if (cur.length > 0) out.push(cur);
  return out;
}

function sections(t: string): Map<string, string[]> {
  const out = new Map<string, string[]>();
  let cur: string | null = null;
  for (const line of splitlines(t)) {
    const s = pyStrip(line);
    if (s.startsWith('# ')) {
      cur = pyStrip(s.slice(2));
      out.set(cur.toLowerCase(), []);
    } else if (cur !== null) {
      (out.get(cur.toLowerCase()) as string[]).push(s);
    }
  }
  return out;
}

function pyRepr(v: any): string {
  if (typeof v === 'string') return "'" + v.replace(/\\/g, '\\\\').replace(/'/g, "\\'") + "'";
  return pyStr(v);
}

function pyStr(v: any): string {
  if (typeof v === 'string') return v;
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') return String(v);
  if (Array.isArray(v)) return '[' + v.map(pyRepr).join(', ') + ']';
  if (typeof v === 'object') {
    return '{' + Object.keys(v).map((k) => pyRepr(k) + ': ' + pyRepr(v[k])).join(', ') + '}';
  }
  return String(v);
}

function truthy(v: any): boolean {
  if (v === null || v === undefined) return false;
  if (typeof v === 'string') return v.length > 0;
  if (typeof v === 'number') return v !== 0;
  if (typeof v === 'boolean') return v;
  if (Array.isArray(v)) return v.length > 0;
  if (typeof v === 'object') return Object.keys(v).length > 0;
  return true;
}

export async function decideVerdicts(input: Record<string, any>): Promise<any> {
  const request = input.request;
  const lookup = input.lookup_models;
  const approvedLicenses: string = 'approved_licenses' in input ? input.approved_licenses : 'apache-2.0`, `mit`, `bsd-2-clause`, `bsd-3-clause`, `cc0-1.0`, `cc-by-4.0';
  const ncMarker: string = 'nc_marker' in input ? input.nc_marker : '-nc';
  if (!isDict(request) || !('models' in request)) {
    throw new Error('request.models is missing');
  }
  const models = request['models'];
  const approved = new Set<string>();
  for (const p of approvedLicenses.split(',')) {
    const q = pyStrip(stripBackticks(pyStrip(p)));
    if (q) approved.add(q.toLowerCase());
  }
  const secs = sections(text(lookup));
  if (truthy(models) && secs.size === 0) {
    throw new Error('lookup_models holds no model section (no "# owner/name" heading)');
  }
  let items: any[];
  if (Array.isArray(models)) items = models;
  else if (typeof models === 'string') items = Array.from(models);
  else if (isDict(models)) items = Object.keys(models);
  else throw new Error('models not iterable');
  const verdicts: any[] = [];
  for (const m of items) {
    const mid = pyStr(m);
    const lines = secs.has(mid.toLowerCase()) ? (secs.get(mid.toLowerCase()) as string[]) : null;
    let error = lines === null;
    let lic: string | null = null;
    let gated = 'no';
    for (const ln of lines || []) {
      if (ln.startsWith('- Error:')) {
        error = true;
      } else if (ln.startsWith('- **License:**')) {
        const v = pyStrip(ln.slice('- **License:**'.length));
        if (v) lic = v;
      } else if (ln.startsWith('- **Status:**') && ln.includes('Gated')) {
        gated = 'yes';
      }
    }
    let verdict: string;
    if (error) {
      verdict = 'not-found';
      lic = null;
    } else if (lic === null) {
      verdict = 'blocked';
    } else if (lic.toLowerCase().includes(ncMarker)) {
      verdict = 'blocked';
    } else if (approved.has(lic.toLowerCase())) {
      verdict = 'approved';
    } else {
      verdict = 'legal-review';
    }
    verdicts.push({ model_id: mid, license: lic !== null ? lic : 'none', gated: gated, verdict: verdict, row: { model_id: mid, lines: (lines || []).slice() } });
  }
  return { verdicts: verdicts };
}
