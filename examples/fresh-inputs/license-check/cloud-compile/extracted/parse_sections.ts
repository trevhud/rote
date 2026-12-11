// rote: ported from extracted/parse_sections.py sha256:546275c7fd16b2fdf21faed3bd10ff138a61f8989c79232465c12bf24afc848d
function pyStr(v: any): string {
  if (v === null || v === undefined) return "None";
  if (v === true) return "True";
  if (v === false) return "False";
  return String(v);
}

function isDict(v: any): boolean {
  return v !== null && typeof v === "object" && !Array.isArray(v);
}

function toText(value: any): string {
  if (value === null || value === undefined) {
    throw new Error("lookup_models is empty");
  }
  if (typeof value === "string") {
    const s = value.trim();
    const c = s.slice(0, 1);
    if (c === "{" || c === "[" || c === '"') {
      try {
        return toText(JSON.parse(s));
      } catch (e) {
        return value;
      }
    }
    return value;
  }
  if (Array.isArray(value)) {
    const parts = value.map((v) => toText(v));
    return parts.join("\n");
  }
  if (isDict(value)) {
    if ("text" in value) {
      const t = value["text"];
      if (typeof t === "string" || (t !== null && typeof t === "object")) {
        return toText(t);
      }
    }
    for (const key of ["content", "result", "structuredContent", "output", "data"]) {
      if (key in value) {
        return toText(value[key]);
      }
    }
    for (const k of Object.keys(value)) {
      const v = value[k];
      if (typeof v === "string" || (v !== null && typeof v === "object")) {
        return toText(v);
      }
    }
    throw new Error("lookup_models has no text field");
  }
  return pyStr(value);
}

function splitLines(text: string): string[] {
  if (text === "") return [];
  const parts = text.split(/\r\n|[\n\r\v\f\x1c\x1d\x1e\x85\u2028\u2029]/);
  if (parts[parts.length - 1] === "") parts.pop();
  return parts;
}

export async function parseSections(input: Record<string, any>): Promise<any> {
  const request = input.request;
  const lookup_models = input.lookup_models;
  if (!isDict(request) || !("models" in request)) {
    throw new Error("request.models is missing");
  }
  const modelsRaw = request["models"];
  const text = toText(lookup_models);
  const sections: string[][] = [];
  let current: string[] | null = null;
  for (const line of splitLines(text)) {
    if (/^#\s+\S/.test(line)) {
      current = [line];
      sections.push(current);
    } else if (current !== null) {
      current.push(line);
    }
  }
  let models: any[];
  if (Array.isArray(modelsRaw)) models = modelsRaw;
  else if (typeof modelsRaw === "string") models = Array.from(modelsRaw);
  else if (isDict(modelsRaw)) models = Object.keys(modelsRaw);
  else throw new Error("bad models");
  if (sections.length < models.length) {
    throw new Error(
      "lookup_models has " + sections.length + " sections for " + models.length + " models"
    );
  }
  const facts: any[] = [];
  const n = Math.min(models.length, sections.length);
  for (let i = 0; i < n; i++) {
    const modelId = models[i];
    const lines = sections[i];
    let license: string | null = null;
    let gated = false;
    let hasError = false;
    for (const line of lines) {
      const st = line.trim();
      const m = /^- \*\*License:\*\*\s*(\S+)/.exec(st);
      if (m && license === null) {
        license = m[1];
      }
      if (/^- \*\*Status:\*\*.*Gated/.test(st)) {
        gated = true;
      }
      if (st.startsWith("- Error:")) {
        hasError = true;
      }
    }
    facts.push({
      model_id: pyStr(modelId),
      license: license,
      gated: gated,
      has_error: hasError,
      row: { heading: lines[0].trim(), text: lines.join("\n") },
    });
  }
  return { model_facts: facts };
}
