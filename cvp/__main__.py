"""Command line for the pipeline. Run `python -m cvp --help`."""

from __future__ import annotations

import argparse
import os
import sys
import time
from pathlib import Path


def cmd_validate(args) -> int:
    from . import intent as I

    ok = True
    for path in args.files:
        errors = I.validate(__import__("yaml").safe_load(Path(path).read_text()))
        if errors:
            ok = False
            print(f"{path}: invalid")
            for err in errors:
                print(f"  - {err}")
        else:
            print(f"{path}: ok")
    return 0 if ok else 1


def cmd_pull(args) -> int:
    from . import intent as I
    from . import netbox_sync

    intent = netbox_sync.pull(args.site)
    errors = I.validate(intent)
    if errors:
        print("NetBox data doesn't form a valid intent:\n  - " + "\n  - ".join(errors), file=sys.stderr)
        return 1
    Path(args.out).write_text(netbox_sync.dump(intent))
    print(f"Wrote {args.out} from NetBox site {args.site}. Review it with: git diff {args.out}")
    return 0


def cmd_seed(args) -> int:
    from . import intent as I
    from . import netbox_sync

    for line in netbox_sync.seed(I.load(args.intent)) or ["NetBox already matches the intent"]:
        print(line)
    return 0


def cmd_wait_batfish(args) -> int:
    from pybatfish.client.session import Session

    deadline = time.monotonic() + args.timeout
    while True:
        try:
            Session(host=args.host).list_networks()
            print(f"Batfish is up on {args.host}")
            return 0
        except Exception as exc:  # noqa: BLE001 - any failure means "not ready yet"
            if time.monotonic() > deadline:
                print(f"Batfish on {args.host} didn't come up in {args.timeout}s: {exc}", file=sys.stderr)
                return 1
            time.sleep(5)


def cmd_report(args) -> int:
    from .report import build_report

    text = build_report(Path(args.before_intent), Path(args.after_intent), Path(args.before_build), Path(args.after_build))
    out = Path(args.after_build) / "change-report.md"
    out.write_text(text)
    print(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as fh:
            fh.write(text + "\n")
    return 0


def cmd_approve(args) -> int:
    from .report import approve

    path = approve(Path(args.build), allow_no_lab=args.no_lab)
    print(f"Approved. Recorded in {path}; `make deploy` will only push these exact configs.")
    return 0


def cmd_expect(args) -> int:
    """Check a gate run's outcome, e.g. that the bad example really was blocked."""
    from .report import junit_results

    results = junit_results(Path(args.junit))
    if results is None:
        print(f"No results at {args.junit}", file=sys.stderr)
        return 1
    outcome = {c["name"]: c["outcome"] for c in results["cases"]}
    problems = []
    for name in filter(None, args.fail.split(",")):
        if outcome.get(name) != "failed":
            problems.append(f"{name} should have failed but was {outcome.get(name, 'not run')}")
    for name in filter(None, args.pass_.split(",")):
        if outcome.get(name) != "passed":
            problems.append(f"{name} should have passed but was {outcome.get(name, 'not run')}")
    for line in problems:
        print(line, file=sys.stderr)
    if not problems:
        print(f"Gate behaved as expected ({len(outcome)} checks).")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m cvp", description="Change validation pipeline")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("validate", help="validate intent files")
    p.add_argument("files", nargs="+")
    p.set_defaults(func=cmd_validate)

    p = sub.add_parser("pull", help="write the intent file from NetBox")
    p.add_argument("--site", default="home-lab")
    p.add_argument("--out", default="intent/lab.yml")
    p.set_defaults(func=cmd_pull)

    p = sub.add_parser("seed", help="load an intent file into NetBox (first-time setup)")
    p.add_argument("--intent", default="intent/lab.yml")
    p.set_defaults(func=cmd_seed)

    p = sub.add_parser("wait-batfish", help="wait until the Batfish service answers")
    p.add_argument("--host", default=os.environ.get("BATFISH_HOST", "localhost"))
    p.add_argument("--timeout", type=int, default=300)
    p.set_defaults(func=cmd_wait_batfish)

    p = sub.add_parser("report", help="write the change report for review")
    p.add_argument("--before-intent", required=True)
    p.add_argument("--after-intent", required=True)
    p.add_argument("--before-build", required=True)
    p.add_argument("--after-build", required=True)
    p.set_defaults(func=cmd_report)

    p = sub.add_parser("approve", help="approve the configs in a build for hardware deploy")
    p.add_argument("--build", default="build")
    p.add_argument("--no-lab", action="store_true", help="approve without a Containerlab test (recorded)")
    p.set_defaults(func=cmd_approve)

    p = sub.add_parser("expect", help="assert which gate checks failed and passed")
    p.add_argument("--junit", required=True)
    p.add_argument("--fail", default="")
    p.add_argument("--pass", dest="pass_", default="")
    p.set_defaults(func=cmd_expect)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
