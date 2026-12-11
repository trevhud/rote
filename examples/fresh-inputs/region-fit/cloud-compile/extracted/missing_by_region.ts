// rote: ported from extracted/missing_by_region.py sha256:592b1e83c5ae891b76df694bed315c1899453bd6495b1aba9191fcc5f832fe01
function isDict(v: any): boolean { return typeof v === 'object' && v !== null && !Array.isArray(v); }
function has(o: any, k: string): boolean { return Object.prototype.hasOwnProperty.call(o, k); }
function truthy(v: any): boolean {
  if (v === null || v === undefined || v === false || v === 0 || v === '') return false;
  if (Array.isArray(v)) return v.length > 0;
  if (isDict(v)) return Object.keys(v).length > 0;
  return true;
}
function pyNum(n: number): string {
  if (Number.isInteger(n)) return String(n);
  let s = String(n);
  s = s.replace(/e([+-])(\d)$/, 'e$10$2');
  return s;
}
function pyReprStr(s: string): string {
  const q = s.indexOf("'") >= 0 && s.indexOf('"') < 0 ? '"' : "'";
  let out = q;
  for (const ch of s) {
    if (ch === '\\') out += '\\\\';
    else if (ch === q) out += '\\' + q;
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
  if (typeof v === 'number') return pyNum(v);
  if (typeof v === 'string') return pyReprStr(v);
  if (Array.isArray(v)) return '[' + v.map(pyRepr).join(', ') + ']';
  return '{' + Object.keys(v).map((k) => pyReprStr(k) + ': ' + pyRepr(v[k])).join(', ') + '}';
}
function pyStr(v: any): string {
  return typeof v === 'string' ? v : pyRepr(v);
}
function load(v: any): any {
  if (typeof v === 'string') {
    try { return JSON.parse(v); } catch (e) { return v; }
  }
  return v;
}
function find(obj0: any): any {
  const obj = load(obj0);
  if (isDict(obj)) {
    if (has(obj, 'errorMessage') && !has(obj, 'content')) {
      throw new Error('availability check failed: ' + pyStr(obj['errorMessage']));
    }
    if (has(obj, 'cfn_resources')) return load(obj['cfn_resources']);
    for (const k of Object.keys(obj)) {
      const r = find(obj[k]);
      if (r !== null && r !== undefined) return r;
    }
  } else if (Array.isArray(obj)) {
    for (const v of obj) {
      const r = find(v);
      if (r !== null && r !== undefined) return r;
    }
  }
  return null;
}
function status(v0: any): string {
  let v = v0;
  if (isDict(v)) {
    if (!has(v, 'status')) throw new Error('status field missing in availability record');
    v = v['status'];
  }
  return typeof v === 'string' ? v : pyStr(v);
}
function itemRegions(item0: any): any {
  const item = load(item0);
  if (!isDict(item)) return null;
  let regs = has(item, 'regions') ? item['regions'] : null;
  if (regs === null && isDict(item['arguments'])) {
    const a = item['arguments'];
    regs = has(a, 'regions') ? a['regions'] : null;
  }
  return regs;
}
export async function missingByRegion(input: Record<string, any>): Promise<any> {
  const request = input.request;
  const checkAvailability = input.check_availability;
  if (!isDict(request)) throw new Error('bad request');
  const resources = has(request, 'resources') ? request['resources'] : null;
  if (!Array.isArray(resources)) throw new Error('resources is required');
  let items = load(checkAvailability);
  if (!Array.isArray(items)) items = [items];
  const records = new Map<any, Map<string, any>>();
  const setrec = (region: any, rtype: string, val: any) => {
    if (typeof region === 'object' && region !== null) throw new Error('unhashable');
    let m = records.get(region);
    if (!m) { m = new Map(); records.set(region, m); }
    m.set(rtype, val);
  };
  for (const item of items) {
    const cfn = find(item);
    if (cfn === null || cfn === undefined) throw new Error('cfn_resources missing from availability answer');
    if (!isDict(cfn)) throw new Error('cfn_resources is not a mapping');
    for (const rtype of Object.keys(cfn)) {
      const val = cfn[rtype];
      if (isDict(val) && !(has(val, 'status') && Object.keys(val).length === 1)) {
        for (const region of Object.keys(val)) setrec(region, rtype, val[region]);
      } else {
        const regs = itemRegions(item);
        if (!truthy(regs)) throw new Error('single-region answer needs its region id (regions)');
        let len: number;
        let first: any;
        if (typeof regs === 'string') {
          const cps = Array.from(regs);
          len = cps.length;
          first = cps[0];
        } else if (Array.isArray(regs)) {
          len = regs.length;
          first = regs[0];
        } else if (isDict(regs)) {
          len = Object.keys(regs).length;
          if (len !== 1) throw new Error('single-region answer needs its region id (regions)');
          throw new Error('KeyError');
        } else {
          throw new Error('TypeError');
        }
        if (len !== 1) throw new Error('single-region answer needs its region id (regions)');
        setrec(first, rtype, val);
      }
    }
  }
  const out: any[] = [];
  for (const [region, rec] of records) {
    const missing: any[] = [];
    for (const rt of resources) {
      if (typeof rt === 'object' && rt !== null) throw new Error('unhashable');
      const st = typeof rt === 'string' && rec.has(rt) ? status(rec.get(rt)) : 'Not Found';
      if (st !== 'isAvailableIn') missing.push(rt);
    }
    const row: Record<string, any> = {};
    for (const [k, v] of rec) row[k] = v;
    out.push({ region_id: region, missing: missing, missing_count: missing.length, row: row });
  }
  return { missing_by_region: out };
}
