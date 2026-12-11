// rote: ported from extracted/group_regions.py sha256:d44c18f5bdfd1356d1b821bfda8ffc9d2225eef1b8d6166d279840920ecc4da9
function isDict(x: any): boolean {
  return x !== null && typeof x === 'object' && !Array.isArray(x);
}

function has(o: any, k: string): boolean {
  return Object.prototype.hasOwnProperty.call(o, k);
}

function parseVal(value: any): any {
  if (typeof value === 'string') {
    let parsed: any;
    try {
      parsed = JSON.parse(value);
    } catch (e) {
      throw new Error('list_regions is text that is not JSON');
    }
    return parseVal(parsed);
  }
  return value;
}

function findList(value: any): any[] {
  value = parseVal(value);
  if (Array.isArray(value)) return value;
  if (isDict(value)) {
    if (has(value, 'result')) {
      const r = parseVal(value['result']);
      if (Array.isArray(r)) return r;
    }
    if (has(value, 'content')) {
      try {
        return findList(value['content']);
      } catch (e) {
        // ignore
      }
    }
    for (const k of Object.keys(value)) {
      try {
        return findList(value[k]);
      } catch (e) {
        continue;
      }
    }
  }
  throw new Error('list_regions holds no list of regions');
}

function pyFloat(n: number): string {
  if (Number.isNaN(n)) return 'nan';
  if (!Number.isFinite(n)) return n > 0 ? 'inf' : '-inf';
  if (Number.isInteger(n)) {
    if (Math.abs(n) < 1e16) return String(n);
    return BigInt(n).toString();
  }
  const a = Math.abs(n);
  if (a >= 1e-4 && a < 1e16) {
    let s = String(n);
    if (s.indexOf('e') < 0) return s;
    s = n.toFixed(20).replace(/0+$/, '');
    return s;
  }
  let e = n.toExponential();
  const m = e.match(/^(-?[\d.]+)e([+-])(\d+)$/);
  if (m) {
    const exp = m[3].length < 2 ? '0' + m[3] : m[3];
    return m[1] + 'e' + m[2] + exp;
  }
  return e;
}

function pyStrRepr(s: string): string {
  const q = s.indexOf("'") >= 0 && s.indexOf('"') < 0 ? '"' : "'";
  let out = q;
  for (const ch of s) {
    if (ch === q || ch === '\\') out += '\\' + ch;
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else out += ch;
  }
  return out + q;
}

function pyRepr(v: any): string {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') return pyFloat(v);
  if (typeof v === 'string') return pyStrRepr(v);
  if (Array.isArray(v)) return '[' + v.map(pyRepr).join(', ') + ']';
  return '{' + Object.keys(v).map((k) => pyStrRepr(k) + ': ' + pyRepr(v[k])).join(', ') + '}';
}

function pyStr(v: any): string {
  if (typeof v === 'string') return v;
  return pyRepr(v);
}

function regionId(rec: any): string {
  if (typeof rec === 'string') return rec;
  if (isDict(rec) && has(rec, 'region_id')) {
    const v = rec['region_id'];
    if (isDict(v)) {
      for (const k of Object.keys(v)) {
        const inner = v[k];
        if (typeof inner === 'string' || typeof inner === 'boolean' || (typeof inner === 'number' && Number.isInteger(inner))) {
          return pyStr(inner);
        }
      }
      throw new Error('region_id has no value');
    }
    if (v === null || v === undefined) throw new Error('region_id is missing');
    return pyStr(v);
  }
  throw new Error('region record lacks region_id');
}

export async function groupRegions(input: Record<string, any>): Promise<any> {
  const listRegions = input['list_regions'];
  const gs = input['group_size'] === undefined ? 10 : input['group_size'];
  const records = findList(listRegions);
  const ids = records.map((r) => regionId(r));
  if (gs === 0) throw new Error('range() arg 3 must not be zero');
  const items: string[][] = [];
  if (gs > 0) {
    for (let i = 0; i < ids.length; i += gs) {
      items.push(ids.slice(i, i + gs));
    }
  }
  return { items };
}
