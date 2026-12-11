import json
import re
from typing import Any


def _to_text(value: Any) -> str:
    if value is None:
        raise ValueError("lookup_models is empty")
    if isinstance(value, str):
        s = value.strip()
        if s[:1] in ("{", "[", '"'):
            try:
                return _to_text(json.loads(s))
            except (ValueError, RecursionError):
                return value
        return value
    if isinstance(value, list):
        parts = [_to_text(v) for v in value]
        return "\n".join(parts)
    if isinstance(value, dict):
        if "text" in value and isinstance(value["text"], (str, list, dict)):
            return _to_text(value["text"])
        for key in ("content", "result", "structuredContent", "output", "data"):
            if key in value:
                return _to_text(value[key])
        for v in value.values():
            if isinstance(v, (str, list, dict)):
                return _to_text(v)
        raise ValueError("lookup_models has no text field")
    return str(value)


def parse_sections(request: dict, lookup_models: Any) -> dict:
    if not isinstance(request, dict) or "models" not in request:
        raise ValueError("request.models is missing")
    models = request["models"]
    text = _to_text(lookup_models)
    sections = []
    current = None
    for line in text.splitlines():
        if re.match(r"^#\s+\S", line):
            current = [line]
            sections.append(current)
        elif current is not None:
            current.append(line)
    if len(sections) < len(models):
        raise ValueError(
            "lookup_models has %d sections for %d models" % (len(sections), len(models))
        )
    facts = []
    for model_id, lines in zip(models, sections):
        license_id = None
        gated = False
        has_error = False
        for line in lines:
            st = line.strip()
            m = re.match(r"^- \*\*License:\*\*\s*(\S+)", st)
            if m and license_id is None:
                license_id = m.group(1)
            if re.match(r"^- \*\*Status:\*\*.*Gated", st):
                gated = True
            if st.startswith("- Error:"):
                has_error = True
        facts.append(
            {
                "model_id": str(model_id),
                "license": license_id,
                "gated": gated,
                "has_error": has_error,
                "row": {"heading": lines[0].strip(), "text": "\n".join(lines)},
            }
        )
    return {"model_facts": facts}
