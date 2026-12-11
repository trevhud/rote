// rote: ported from extracted/pick_reading_list.py sha256:df00aa564e374e4e9036b4e47f8735201798417a9cad31938817eb4b4bfd6007
function isDict(x: any): boolean {
  return x !== null && typeof x === 'object' && !Array.isArray(x);
}

function has(o: any, k: string): boolean {
  return Object.prototype.hasOwnProperty.call(o, k);
}

function pyNum(v: number): string {
  if (Number.isNaN(v)) return 'nan';
  if (v === Infinity) return 'inf';
  if (v === -Infinity) return '-inf';
  if (Number.isInteger(v) && Math.abs(v) < 1e16) return String(v);
  const e = v.toExponential();
  const idx = e.indexOf('e');
  const mant = e.slice(0, idx);
  const exp = parseInt(e.slice(idx + 1), 10);
  if (exp >= -4 && exp < 16) {
    return String(v);
  }
  const sign = exp < 0 ? '-' : '+';
  let ae = String(Math.abs(exp));
  if (ae.length < 2) ae = '0' + ae;
  return mant + 'e' + sign + ae;
}

function unwrapList(value: any): any[] {
  if (typeof value === 'string') {
    try {
      value = JSON.parse(value);
    } catch (e) {
      throw new Error('search_docs is text that is not JSON; no results can be read');
    }
  }
  if (Array.isArray(value)) return value;
  if (isDict(value)) {
    if (Array.isArray(value['results'])) return value['results'];
    const vals = Object.keys(value).map((k) => value[k]);
    for (const v of vals) {
      if (Array.isArray(v)) return v;
    }
    for (const v of vals) {
      if (isDict(v) || typeof v === 'string') {
        try {
          return unwrapList(v);
        } catch (e) {
          continue;
        }
      }
    }
  }
  throw new Error('search_docs has no list of results');
}

function text(value: any, keys: string[]): any {
  if (isDict(value)) {
    for (const k of keys) {
      if (has(value, k)) return text(value[k], keys);
    }
    for (const k of Object.keys(value)) {
      const r = text(value[k], keys);
      if (r !== null) return r;
    }
    return null;
  }
  if (value === null || value === undefined) return null;
  if (typeof value === 'boolean') return value ? 'true' : 'false';
  if (typeof value === 'string') return value;
  if (typeof value === 'number') return pyNum(value);
  return null;
}

export async function pickReadingList(input: Record<string, any>): Promise<any> {
  const searchDocs = input['search_docs'];
  const kept = has(input, 'kept_results') ? input['kept_results'] : 5;
  const results = unwrapList(searchDocs);
  const out: any[] = [];
  for (const row of results.slice(0, kept)) {
    if (!isDict(row)) throw new Error('result record is not an object');
    const t = has(row, 'title') ? text(row['title'], ['value', 'text', 'title']) : null;
    if (t === null) throw new Error("field 'title' is missing from a search result");
    let url: any = null;
    for (const key of ['contentUrl', 'url', 'link']) {
      if (has(row, key)) {
        url = text(row[key], ['value', 'url', key]);
        if (url !== null) break;
      }
    }
    if (url === null) throw new Error("field 'contentUrl' is missing from a search result");
    out.push({ title: t, url: url, row: row });
  }
  return { reading_list: out };
}
