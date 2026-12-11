"""Call the rote cloud API as the logged-in CLI user. Never prints the token."""
import json, sys, urllib.request, urllib.error
from pathlib import Path
cred = json.loads((Path.home() / ".local/share/rote/cloud.json").read_text())
token = next(v for k, v in cred.items() if isinstance(v, str) and v.startswith("rote_"))
base = next(v for k, v in cred.items() if isinstance(v, str) and v.startswith("http"))
def call(method, path, body=None):
    req = urllib.request.Request(base + path, method=method,
        data=None if body is None else json.dumps(body).encode(),
        headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json", "User-Agent": "rote-cli"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            return r.status, json.loads(r.read() or b"null")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()[:2000]
if __name__ == "__main__":
    body = json.loads(sys.argv[3]) if len(sys.argv) > 3 else None
    status, out = call(sys.argv[1], sys.argv[2], body)
    print(status); print(json.dumps(out, indent=1)[:6000] if not isinstance(out, str) else out)
