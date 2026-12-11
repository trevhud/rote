// rote: ported from extracted/decide_verdicts.py sha256:0ffc1b43dfa33bc569edead4f4b15bfee5040779dad5645d87487c94ba8f8ec9
function truthy(x: any): boolean {
  if (x === null || x === undefined || x === false || x === 0 || x === "") return false;
  if (typeof x === "number" && isNaN(x)) return false;
  if (Array.isArray(x)) return x.length > 0;
  if (typeof x === "object") return Object.keys(x).length > 0;
  return true;
}

function isDict(x: any): boolean {
  return x !== null && typeof x === "object" && !Array.isArray(x);
}

function splitIds(text: any): string[] {
  if (typeof text !== "string") throw new Error("TypeError");
  return text.split(",").map((p) => p.trim().toLowerCase()).filter((p) => p.length > 0);
}

export async function decideVerdicts(input: Record<string, any>): Promise<any> {
  const parse_sections = input["parse_sections"];
  const approvedText = "approved_license_ids" in input ? input["approved_license_ids"] : "apache-2.0, mit, bsd-2-clause, bsd-3-clause, cc0-1.0, cc-by-4.0";
  const marker = "non_commercial_marker" in input ? input["non_commercial_marker"] : "-nc";
  if (!isDict(parse_sections) || !("model_facts" in parse_sections)) {
    throw new Error("parse_sections must contain model_facts");
  }
  const facts = parse_sections["model_facts"];
  if (!Array.isArray(facts)) {
    throw new Error("model_facts must be a list");
  }
  const approved = splitIds(approvedText);
  const rows: any[] = [];
  for (const fact of facts) {
    if (!isDict(fact) || !("model_id" in fact)) {
      throw new Error("each model fact needs a model_id");
    }
    const lic = "license" in fact ? fact["license"] : null;
    const hasError = truthy(fact["has_error"]);
    const licNorm = typeof lic === "string" ? lic.trim().toLowerCase() : "";
    let verdict: string;
    if (hasError) {
      verdict = "not-found";
    } else if (!licNorm) {
      verdict = "blocked";
    } else if (typeof marker !== "string") {
      throw new Error("TypeError");
    } else if (licNorm.includes(marker)) {
      verdict = "blocked";
    } else if (approved.includes(licNorm)) {
      verdict = "approved";
    } else {
      verdict = "legal-review";
    }
    rows.push({
      model_id: fact["model_id"],
      license: licNorm ? lic : "none",
      gated: truthy(fact["gated"]) ? "yes" : "no",
      verdict: verdict,
    });
  }
  return { verdict_rows: rows };
}
