// rote: ported from extracted/write_report.py sha256:da18afbec01f91618adf318d1fde5db287c8e54365c6a85a0b1a996688f205ca
function pyRepr(x: any): string {
  if (typeof x === 'string') return "'" + x + "'";
  return pyStr(x);
}

function pyStr(x: any): string {
  if (x === null || x === undefined) return 'None';
  if (x === true) return 'True';
  if (x === false) return 'False';
  if (typeof x === 'string') return x;
  if (typeof x === 'number') return String(x);
  if (Array.isArray(x)) return '[' + x.map(pyRepr).join(', ') + ']';
  if (typeof x === 'object') {
    return '{' + Object.keys(x).map((k) => pyRepr(k) + ': ' + pyRepr(x[k])).join(', ') + '}';
  }
  return String(x);
}

function isDict(x: any): boolean {
  return x !== null && typeof x === 'object' && !Array.isArray(x);
}

function checkHashable(k: any): void {
  if (k !== null && typeof k === 'object') throw new Error('unhashable');
}

function need(v: any, key: string): any {
  if (!isDict(v) || !Object.prototype.hasOwnProperty.call(v, key)) throw new Error('KeyError');
  return v[key];
}

export async function writeReport(input: Record<string, any>): Promise<any> {
  const request = input.request;
  const dv = input.decide_verdicts;
  if (!isDict(request) || !Array.isArray(request.models)) {
    throw new Error("request must contain a 'models' list");
  }
  if (!isDict(dv) || !Array.isArray(dv.verdicts)) {
    throw new Error("decide_verdicts must contain a 'verdicts' list");
  }
  const byId = new Map<any, any>();
  for (const v of dv.verdicts) {
    const id = need(v, 'model_id');
    checkHashable(id);
    byId.set(id, v);
  }
  const ordered: any[] = [];
  for (const mid of request.models) {
    checkHashable(mid);
    if (!byId.has(mid)) {
      throw new Error('no verdict for model ' + pyStr(mid));
    }
    ordered.push(byId.get(mid));
  }
  const lines: string[] = [
    '| Model | License | Gated | Verdict |',
    '| --- | --- | --- | --- |',
  ];
  const order = ['approved', 'legal-review', 'blocked', 'not-found'];
  const counts = new Map<any, number>();
  for (const k of order) counts.set(k, 0);
  for (const v of ordered) {
    const a = need(v, 'model_id');
    const b = need(v, 'license');
    const c = need(v, 'gated');
    const d = need(v, 'verdict');
    lines.push('| ' + pyStr(a) + ' | ' + pyStr(b) + ' | ' + pyStr(c) + ' | ' + pyStr(d) + ' |');
    checkHashable(d);
    counts.set(d, (counts.get(d) || 0) + 1);
  }
  const totals = order.map((k) => k + ': ' + String(counts.get(k))).join(', ');
  return { report: lines.join('\n') + '\n\n' + totals + '\n' };
}
