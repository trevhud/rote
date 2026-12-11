"""Score stored runs again with check.py: no model call, no server call.

    python rescore.py results/original-haiku.json

Each record keeps the digest and the reference fetched around its run, so
anyone can change check.py and see what the stored answers score.
"""
import json
import sys
from pathlib import Path

import check

path = Path(sys.argv[1])
runs = json.loads(path.read_text())
for name, run in runs.items():
    run["check"] = check.check(run["digest"], run["reference"])
    print(name.ljust(26), run["check"])
path.write_text(json.dumps(runs, indent=1) + "\n")
