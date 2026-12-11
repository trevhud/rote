// rote: ported from extracted/write_digest.py sha256:8e090a48b416407ed07c40a4b2bc4aab33956babaee83b7dcd9ddae6de382d75
function isObj(v: any): boolean { return v !== null && typeof v === 'object' && !Array.isArray(v); }

function fmtNum(x: number): string {
  if (Number.isInteger(x)) return BigInt(x).toString();
  const a = Math.abs(x);
  if (a < 1e-4) {
    const s = x.toExponential();
    const m = s.match(/^(-?[\d.]+)e([+-])(\d+)$/);
    if (m) {
      return m[1] + 'e' + m[2] + (m[3].length < 2 ? '0' + m[3] : m[3]);
    }
    return s;
  }
  return String(x);
}

function jstr(s: string): string {
  let out = '"';
  for (let i = 0; i < s.length; i++) {
    const c = s.charCodeAt(i);
    const ch = s[i];
    if (ch === '"') out += '\\"';
    else if (ch === '\\') out += '\\\\';
    else if (ch === '\n') out += '\\n';
    else if (ch === '\r') out += '\\r';
    else if (ch === '\t') out += '\\t';
    else if (ch === '\b') out += '\\b';
    else if (ch === '\f') out += '\\f';
    else if (c < 0x20 || c > 0x7e && c !== 0x7f) out += '\\u' + c.toString(16).padStart(4, '0');
    else out += ch;
  }
  return out + '"';
}

function dumps(v: any, indent: number | null, level: number): string {
  if (v === null || v === undefined) return 'null';
  if (v === true) return 'true';
  if (v === false) return 'false';
  if (typeof v === 'number') return fmtNum(v);
  if (typeof v === 'string') return jstr(v);
  if (Array.isArray(v)) {
    if (v.length === 0) return '[]';
    if (indent === null) return '[' + v.map((x) => dumps(x, indent, level + 1)).join(', ') + ']';
    const pad = '\n' + ' '.repeat(indent * (level + 1));
    return '[' + pad + v.map((x) => dumps(x, indent, level + 1)).join(',' + pad) + '\n' + ' '.repeat(indent * level) + ']';
  }
  const keys = Object.keys(v);
  if (keys.length === 0) return '{}';
  if (indent === null) return '{' + keys.map((k) => jstr(k) + ': ' + dumps(v[k], indent, level + 1)).join(', ') + '}';
  const pad = '\n' + ' '.repeat(indent * (level + 1));
  return '{' + pad + keys.map((k) => jstr(k) + ': ' + dumps(v[k], indent, level + 1)).join(',' + pad) + '\n' + ' '.repeat(indent * level) + '}';
}

function pyrepr(v: any): string {
  if (v === null || v === undefined) return 'None';
  if (v === true) return 'True';
  if (v === false) return 'False';
  if (typeof v === 'number') return fmtNum(v);
  if (typeof v === 'string') {
    if (v.includes("'") && !v.includes('"')) return '"' + v + '"';
    return "'" + v.replace(/\\/g, '\\\\').replace(/'/g, "\\'").replace(/\n/g, '\\n') + "'";
  }
  if (Array.isArray(v)) return '[' + v.map(pyrepr).join(', ') + ']';
  return '{' + Object.keys(v).map((k) => pyrepr(k) + ': ' + pyrepr(v[k])).join(', ') + '}';
}

function pystr(v: any): string {
  if (typeof v === 'string') return v;
  return pyrepr(v);
}

function has(o: any, k: string): boolean {
  return Object.prototype.hasOwnProperty.call(o, k);
}

function outlineText(value: any): string {
  if (value === null || value === undefined) {
    throw new Error('read_repo_outline is missing: no wiki outline arrived');
  }
  if (typeof value === 'string') return value;
  if (isObj(value)) {
    if (has(value, 'result')) return outlineText(value['result']);
    for (const key of ['outline', 'text', 'content', 'structure']) {
      if (has(value, key)) return outlineText(value[key]);
    }
    const keys = Object.keys(value);
    if (keys.length === 1) return outlineText(value[keys[0]]);
    return dumps(value, 2, 0);
  }
  if (Array.isArray(value)) {
    if (value.every((v) => typeof v === 'string')) return value.join('\n');
    return dumps(value, 2, 0);
  }
  return dumps(value, null, 0);
}

export async function writeDigest(input: Record<string, any>): Promise<any> {
  if (!('request' in input) || !('pick_reading_list' in input) || !('read_repo_outline' in input)) {
    throw new Error('missing argument');
  }
  const prl = input['pick_reading_list'];
  if (!isObj(prl) || !has(prl, 'reading_list')) {
    throw new Error('pick_reading_list.reading_list is missing');
  }
  const lines: string[] = ['## Reading list', ''];
  const rl = prl['reading_list'];
  if (Array.isArray(rl)) {
    for (const item of rl) {
      if (!isObj(item) || !has(item, 'title') || !has(item, 'url')) throw new Error('bad item');
      lines.push('- [' + pystr(item['title']) + '](' + pystr(item['url']) + ')');
    }
  } else if (isObj(rl) && Object.keys(rl).length === 0) {
    // empty iteration
  } else if (rl === '') {
    // empty iteration
  } else {
    throw new Error('bad reading_list');
  }
  const outline = outlineText(input['read_repo_outline']);
  lines.push('', '## Repo outline', '', outline);
  return { digest: lines.join('\n') };
}
