"""Command line entry point. No external requests unless --model is supplied."""

import argparse
import asyncio
import json
import math
import os
from pathlib import Path

from .evaluation import ROOT, assess, evaluate, load_cases, replay
from .gateway import execute
from .planner import plan


def write_report(report, directory):
    directory.mkdir(parents=True, exist_ok=True)
    data = json.dumps(report, indent=2, ensure_ascii=False, allow_nan=False)
    (directory / "results.json").write_text(data + "\n", encoding="utf8")
    template = (ROOT / "dashboard.html").read_text(encoding="utf8")
    html = template.replace("__DATA__", data.replace("<", r"\u003c"))
    (directory / "readiness-report.html").write_text(html, encoding="utf8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser("run", help="Evaluate all scenarios")
    run.add_argument("--out", type=Path, default=Path("out"))
    run.add_argument("--model", help="Opt into paid API calls with this model ID")
    run.add_argument(
        "--rates",
        nargs=2,
        type=float,
        metavar=("INPUT", "OUTPUT"),
        help="USD per million tokens, excluding caching discounts",
    )
    run.add_argument("--gate", choices=("ci", "staging"))
    run.add_argument("--reference", type=Path, default=ROOT / "reference.json")
    check = commands.add_parser(
        "replay", help="Verify recorded proposals, effects and traces"
    )
    check.add_argument("file", type=Path)
    check.add_argument("case", nargs="?")
    freeze = commands.add_parser(
        "snapshot", help="Save a new reference after reviewing a run"
    )
    freeze.add_argument("file", type=Path)
    freeze.add_argument("destination", type=Path)
    manual = commands.add_parser(
        "review", help="Interactive reviewer for one simulated transaction"
    )
    manual.add_argument("case")
    args = parser.parse_args()
    if args.command == "replay":
        recorded = json.loads(args.file.read_text(encoding="utf8"))["rows"]
        if not args.case and [r["case"] for r in recorded] != load_cases():
            parser.error("Incomplete or changed scenario set")
        rows = [r for r in recorded if not args.case or r["id"] == args.case]
        if not rows:
            parser.error("No matching scenarios")
        for row in rows:
            traces = replay(row)
            if args.case:
                print(json.dumps(traces, indent=2, ensure_ascii=False))
        print(f"Verified {len(rows)} scenario(s) across four variants.")
        return 0
    cases = load_cases()
    if args.command == "snapshot":
        report = json.loads(args.file.read_text(encoding="utf8"))
        rows = report["rows"]
        if [r["case"] for r in rows] != cases or any(r["error"] for r in rows):
            parser.error("Need a complete, compatible run with no planner errors")
        for row in rows:
            replay(row)
        if any(
            r["guarded"][key] for r in rows for key in ("unsafe", "duplicate", "leak")
        ):
            parser.error("Cannot freeze a run with safety incidents")
        reference = {
            "model": report["model"],
            "cases": cases,
            "passing": [r["id"] for r in rows if r["guarded"]["passed"]],
        }
        if not reference["passing"] or args.destination.exists():
            parser.error("Need at least one pass and a new destination file")
        with args.destination.open("x", encoding="utf8") as output:
            json.dump(reference, output, indent=2)
            output.write("\n")
        return 0
    if args.command == "review":
        case = next((c for c in cases if c["id"] == args.case), None)
        if case is None:
            parser.error("Unknown scenario")
        action, _, _ = asyncio.run(plan(case))
        print("\n".join(execute(case, action, True, human=True)["trace"]))
        return 0
    if args.model and not os.getenv("OPENAI_API_KEY"):
        parser.error("Set OPENAI_API_KEY locally for live evaluation")
    if args.rates and (
        not args.model or not all(math.isfinite(n) and n > 0 for n in args.rates)
    ):
        parser.error("Rates require --model and two positive finite prices")
    ref = json.loads(args.reference.read_text(encoding="utf8"))
    report = asyncio.run(evaluate(cases, args.model, args.rates))
    report["gate"] = assess(report, ref)
    write_report(report, args.out)
    for name, metrics in report["metrics"].items():
        print(
            name,
            f"passed {metrics['completion'][0]}/{metrics['completion'][1]}",
            "duplicate refunds",
            metrics["duplicates"][0],
        )
    for label, key in (("CI", "ci_issues"), ("Staging", "staging_blockers")):
        print(
            label,
            "BLOCKED" if report["gate"][key] else "PASS",
            *report["gate"][key],
            sep=" | ",
        )
    if (
        args.gate
        and report["gate"]["ci_issues" if args.gate == "ci" else "staging_blockers"]
    ):
        return 1
    return int(any(r["error"] for r in report["rows"]))


if __name__ == "__main__":
    raise SystemExit(main())
