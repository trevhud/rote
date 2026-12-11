// rote: ported from extracted/write_report.py sha256:85b90927398213556bd7c396ccbb820af40e135dfeca1ef021b3a5680f46362d
function isDict(x: any): boolean { return x !== null && typeof x === 'object' && !Array.isArray(x); }

function pyRepr(x: any): string {
  if (x === null || x === undefined) return 'None';
  if (x === true) return 'True';
  if (x === false) return 'False';
  if (typeof x === 'number') {
    if (Number.isInteger(x)) return String(x);
    return String(x);
  }
  if (typeof x === 'string') {
    let q = "'";
    if (x.indexOf("'") >= 0 && x.indexOf('"') < 0) q = '"';
    let s = '';
    for (const ch of x) {
      if (ch === '\\') s += '\\\\';
      else if (ch === q) s += '\\' + q;
      else if (ch === '\n') s += '\\n';
      else if (ch === '\t') s += '\\t';
      else if (ch === '\r') s += '\\r';
      else s += ch;
    }
    return q + s + q;
  }
  if (Array.isArray(x)) return '[' + x.map(pyRepr).join(', ') + ']';
  if (typeof x === 'object') {
    return '{' + Object.keys(x).map((k) => pyRepr(k) + ': ' + pyRepr(x[k])).join(', ') + '}';
  }
  return String(x);
}

function pyStr(x: any): string {
  if (typeof x === 'string') return x;
  return pyRepr(x);
}

function keyOf(x: any): string {
  if (x === null) return 'n:';
  if (typeof x === 'object') throw new Error('unhashable');
  if (typeof x === 'boolean') return 'd:' + (x ? 1 : 0);
  if (typeof x === 'number') return 'd:' + String(x);
  return 's:' + String(x);
}

function has(o: any, k: string): boolean {
  return Object.prototype.hasOwnProperty.call(o, k);
}

export async function writeReport(input: Record<string, any>): Promise<any> {
  const request = input.request;
  const dv = input.decide_verdicts;
  const VERDICTS = ['approved', 'legal-review', 'blocked', 'not-found'];
  if (!isDict(request) || !Array.isArray(request.models)) {
    throw new Error("request must contain a 'models' list");
  }
  if (!isDict(dv) || !Array.isArray(dv.verdict_rows)) {
    throw new Error("decide_verdicts must contain a 'verdict_rows' list");
  }
  const byId = new Map<string, any>();
  for (const r of dv.verdict_rows) {
    if (!isDict(r) || !has(r, 'model_id')) throw new Error('bad row');
    byId.set(keyOf(r.model_id), r);
  }
  const lines: string[] = [
    '| Model | License | Gated | Verdict |',
    '| --- | --- | --- | --- |',
  ];
  const counts: Record<string, number> = {};
  for (const v of VERDICTS) counts[v] = 0;
  for (const mid of request.models) {
    const k = keyOf(mid);
    if (!byId.has(k)) {
      throw new Error('no verdict row for model ' + pyStr(mid));
    }
    const r = byId.get(k);
    if (!has(r, 'license') || !has(r, 'gated') || !has(r, 'verdict')) throw new Error('missing key');
    lines.push('| ' + pyStr(mid) + ' | ' + pyStr(r.license) + ' | ' + pyStr(r.gated) + ' | ' + pyStr(r.verdict) + ' |');
    if (typeof r.verdict === 'object' && r.verdict !== null) throw new Error('unhashable');
    if (typeof r.verdict !== 'string' || VERDICTS.indexOf(r.verdict) < 0) {
      throw new Error('unknown verdict ' + pyStr(r.verdict));
    }
    counts[r.verdict] += 1;
  }
  const totals = VERDICTS.map((v) => v + ': ' + counts[v]).join(', ');
  return { report: lines.join('\n') + '\n\n' + totals + '\n' };
}
