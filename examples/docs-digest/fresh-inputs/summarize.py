"""Print the results table from the stored runs: no model call, no server call."""
import json
import statistics
from pathlib import Path

HERE = Path(__file__).resolve().parent
SIDES = [
    ("Original skill, Claude Haiku 5.5", "original-haiku.json"),
    ("Original skill, Claude Sonnet 5.5", "original-sonnet.json"),
    ("Compiled pipeline on rote cloud", "compiled-rote-cloud.json"),
]


def tokens(run: dict) -> int:
    counted = run.get("tokens") or run.get("model_tokens") or {}
    return sum(v or 0 for v in counted.values())


def main() -> None:
    print("| Side | Passed | Median time | Median model tokens | Median model cost | Layouts |")
    print("| --- | --- | --- | --- | --- | --- |")
    for label, name in SIDES:
        runs = list(json.loads((HERE / "results" / name).read_text()).values())
        passed = sum(r["check"]["pass"] for r in runs)
        wall = statistics.median(r["wall_seconds"] for r in runs)
        cost = statistics.median(r["cost_usd"] or 0 for r in runs)
        layouts = len({r["check"]["layout"] for r in runs})
        print(
            f"| {label} | {passed} of {len(runs)} | {wall:.1f} s | "
            f"{statistics.median(tokens(r) for r in runs):,.0f} | ${cost:.4f} | {layouts} |"
        )
    print()
    for label, name in SIDES:
        runs = json.loads((HERE / "results" / name).read_text())
        failed = [k for k, r in runs.items() if not r["check"]["pass"]]
        reruns = sum(r["attempt"] > 1 for r in runs.values())
        print(f"{label}: failed {failed or 'none'}; runs repeated for a changed reference: {reruns}")


main()
