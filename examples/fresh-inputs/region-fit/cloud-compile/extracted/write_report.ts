// rote: ported from extracted/write_report.py sha256:7c065b0fb68351fda3ecb1051e248c7b6ac9d4b0a6dbc2c170bce633090a766f
function isDict(x: any): boolean {
  return x !== null && typeof x === 'object' && !Array.isArray(x);
}
function has(o: any, k: string): boolean {
  return Object.prototype.hasOwnProperty.call(o, k);
}
function truthy(x: any): boolean {
  if (x === null || x === undefined) return false;
  if (typeof x === 'boolean') return x;
  if (typeof x === 'number') return x !== 0;
  if (typeof x === 'string') return x.length > 0;
  if (Array.isArray(x)) return x.length > 0;
  if (typeof x === 'object') return Object.keys(x).length > 0;
  return true;
}
function floatStr(n: number): string {
  if (Number.isNaN(n)) return 'nan';
  if (n === Infinity) return 'inf';
  if (n === -Infinity) return '-inf';
  const a = Math.abs(n);
  if (n !== 0 && (a < 1e-4 || a >= 1e16)) {
    const s = n.toExponential();
    const m = s.match(/^(.*)e([+-])(\d+)$/);
    if (m) {
      return m[1] + 'e' + m[2] + (m[3].length < 2 ? '0' + m[3] : m[3]);
    }
    return s;
  }
  return String(n);
}
function pyRepr(x: any): string {
  if (typeof x === 'string') {
    const q = x.indexOf("'") >= 0 && x.indexOf('"') < 0 ? '"' : "'";
    let out = '';
    for (const ch of x) {
      if (ch === '\\') out += '\\\\';
      else if (ch === q) out += '\\' + q;
      else if (ch === '\n') out += '\\n';
      else if (ch === '\t') out += '\\t';
      else if (ch === '\r') out += '\\r';
      else out += ch;
    }
    return q + out + q;
  }
  return pyStr(x);
}
function pyStr(x: any): string {
  if (x === null || x === undefined) return 'None';
  if (typeof x === 'boolean') return x ? 'True' : 'False';
  if (typeof x === 'number') return floatStr(x);
  if (typeof x === 'string') return x;
  if (Array.isArray(x)) return '[' + x.map(pyRepr).join(', ') + ']';
  if (typeof x === 'object') {
    return '{' + Object.keys(x).map((k) => pyRepr(k) + ': ' + pyRepr(x[k])).join(', ') + '}';
  }
  return String(x);
}
function findList(value: any): any[] {
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch (e) {
      throw new Error('list_regions: text is not JSON; cannot find region_id');
    }
  }
  if (Array.isArray(value)) return value;
  if (isDict(value)) {
    if (has(value, 'region_id')) return [value];
    for (const v of Object.values(value)) {
      let found: any[];
      try {
        found = findList(v);
      } catch (e) {
        continue;
      }
      if (found.length > 0 && found.every((x) => isDict(x))) return found;
    }
  }
  throw new Error('list_regions: no list of regions with region_id found');
}
function text(value: any): string {
  if (isDict(value)) {
    for (const v of Object.values(value)) {
      if (typeof v === 'string' || typeof v === 'number') return pyStr(v);
    }
    return '';
  }
  if (value === null || value === undefined) return '';
  return pyStr(value);
}
function get(e: any, k: string): any {
  if (!isDict(e) || !has(e, k)) throw new Error('KeyError');
  return e[k];
}
function isZero(x: any): boolean {
  return (typeof x === 'number' && x === 0) || x === false;
}
function cpCmp(a: string, b: string): number {
  const A = Array.from(a);
  const B = Array.from(b);
  const n = Math.min(A.length, B.length);
  for (let i = 0; i < n; i++) {
    const x = A[i].codePointAt(0) as number;
    const y = B[i].codePointAt(0) as number;
    if (x !== y) return x < y ? -1 : 1;
  }
  return A.length === B.length ? 0 : A.length < B.length ? -1 : 1;
}
function num(x: any): number | null {
  if (typeof x === 'number') return x;
  if (typeof x === 'boolean') return x ? 1 : 0;
  return null;
}
function cmp(a: any, b: any): number {
  if (typeof a === 'string' && typeof b === 'string') return cpCmp(a, b);
  const x = num(a);
  const y = num(b);
  if (x !== null && y !== null) return x < y ? -1 : x > y ? 1 : 0;
  throw new Error('TypeError');
}
function stableSort(arr: any[], keyCmp: (a: any, b: any) => number): any[] {
  return arr
    .map((v, i) => ({ v, i }))
    .sort((p, q) => keyCmp(p.v, q.v) || p.i - q.i)
    .map((p) => p.v);
}
function joinItems(m: any): string {
  let items: any[];
  if (Array.isArray(m)) items = m;
  else if (typeof m === 'string') items = Array.from(m);
  else if (isDict(m)) items = Object.keys(m);
  else throw new Error('TypeError');
  for (const it of items) if (typeof it !== 'string') throw new Error('TypeError');
  return items.join(', ');
}
function fmtD(x: any): string {
  if (typeof x === 'boolean') return x ? '1' : '0';
  if (typeof x === 'number') {
    if (!Number.isFinite(x)) throw new Error('ValueError');
    const t = Math.trunc(x);
    return String(t === 0 ? 0 : t);
  }
  throw new Error('TypeError');
}
export async function writeReport(input: Record<string, any>): Promise<any> {
  const missing_by_region = input['missing_by_region'];
  const list_regions = input['list_regions'];
  if (!has(input, 'request') || !has(input, 'missing_by_region') || !has(input, 'list_regions')) {
    throw new Error('TypeError');
  }
  const names = new Map<string, string>();
  for (const rec of findList(list_regions)) {
    if (!isDict(rec) || !has(rec, 'region_id')) {
      throw new Error('list_regions: record lacks field region_id');
    }
    names.set(text(rec['region_id']), text(has(rec, 'region_long_name') ? rec['region_long_name'] : null));
  }
  let entries: any;
  if (isDict(missing_by_region)) {
    entries = has(missing_by_region, 'missing_by_region') ? missing_by_region['missing_by_region'] : null;
  } else {
    entries = missing_by_region;
  }
  if (!Array.isArray(entries)) {
    throw new Error('missing_by_region: expected a list');
  }
  const readyRaw = entries.filter((e: any) => isZero(get(e, 'missing_count')) && !truthy(get(e, 'missing')));
  const ready = stableSort(readyRaw, (a, b) => cmp(a['region_id'], b['region_id']));
  const blockedRaw = entries.filter((e: any) => truthy(get(e, 'missing')) || truthy(get(e, 'missing_count')));
  const blocked = stableSort(blockedRaw, (a, b) => {
    const c = cmp(get(a, 'missing_count'), get(b, 'missing_count'));
    if (c !== 0) return c;
    return cmp(get(a, 'region_id'), get(b, 'region_id'));
  });
  const lines: string[] = ['## Ready regions', ''];
  for (const e of ready) {
    const rid = get(e, 'region_id');
    if (rid !== null && typeof rid === 'object') throw new Error('TypeError');
    const nm = typeof rid === 'string' && names.has(rid) ? (names.get(rid) as string) : '';
    lines.push('- ' + pyStr(rid) + ' (' + nm + ')');
  }
  lines.push('', '## Blocked regions', '', '| Region | Missing count | Missing resource types |', '| --- | --- | --- |');
  for (const e of blocked) {
    lines.push('| ' + pyStr(get(e, 'region_id')) + ' | ' + fmtD(get(e, 'missing_count')) + ' | ' + joinItems(get(e, 'missing')) + ' |');
  }
  return { report: lines.join('\n') + '\n' };
}
