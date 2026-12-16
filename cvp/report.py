"""Change report and approval gate.

The report is what a reviewer reads before approving: what the change does in
plain terms, the exact config lines it adds or removes, and the results of the
Batfish and lab gates. Approval records who approved which exact configs, so
the hardware deploy can refuse anything that wasn't approved.
"""

from __future__ import annotations

import difflib
import getpass
import hashlib
import json
import os
import sys
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import intent as I


# --- Gate results -------------------------------------------------------------

def junit_results(path: Path) -> dict[str, Any] | None:
    """Summarize a pytest JUnit XML file: counts plus each test's outcome."""
    if not path.exists():
        return None
    root = ET.parse(path).getroot()
    cases = []
    for case in root.iter("testcase"):
        outcome, message = "passed", ""
        for tag in ("failure", "error", "skipped"):
            el = case.find(tag)
            if el is not None:
                outcome = {"failure": "failed", "error": "error", "skipped": "skipped"}[tag]
                message = (el.get("message") or el.text or "").strip()
                break
        cases.append({"name": case.get("name"), "outcome": outcome, "message": message})
    failed = sum(c["outcome"] in ("failed", "error") for c in cases)
    return {"total": len(cases), "failed": failed, "passed": sum(c["outcome"] == "passed" for c in cases),
            "cases": cases}


def lab_results(path: Path) -> dict[str, Any] | None:
    return json.loads(path.read_text()) if path.exists() else None


# --- What changed -------------------------------------------------------------

def _port_text(iface: dict[str, Any] | None) -> str:
    if iface is None:
        return "not managed"
    if iface["mode"] == "access":
        return f"access VLAN {iface['vlan']}"
    native = f", native {iface['native_vlan']}" if "native_vlan" in iface else ""
    return f"trunk {sorted(iface['vlans'])}{native}"


def intent_changes(before: dict[str, Any], after: dict[str, Any]) -> list[str]:
    """Plain-language list of what the change does."""
    lines: list[str] = []
    b_vlans, a_vlans = I.vlan_names(before), I.vlan_names(after)
    for vid in sorted(a_vlans.keys() - b_vlans.keys()):
        lines.append(f"Add VLAN {vid} ({a_vlans[vid]})")
    for vid in sorted(b_vlans.keys() - a_vlans.keys()):
        lines.append(f"Remove VLAN {vid} ({b_vlans[vid]})")
    for vid in sorted(a_vlans.keys() & b_vlans.keys()):
        if a_vlans[vid] != b_vlans[vid]:
            lines.append(f"Rename VLAN {vid} from {b_vlans[vid]} to {a_vlans[vid]}")

    b_devs = {d["name"]: d for d in before["devices"]}
    for dev in after["devices"]:
        old = b_devs.get(dev["name"], {"interfaces": [], "svis": []})
        old_if = {i["name"]: i for i in old.get("interfaces") or []}
        new_if = {i["name"]: i for i in dev.get("interfaces") or []}
        for name in sorted(old_if.keys() | new_if.keys(), key=I.natural_key):
            b, a = old_if.get(name), new_if.get(name)
            if _port_text(b) != _port_text(a):
                lines.append(f"{dev['name']} {name}: {_port_text(b)} -> {_port_text(a)}")
        old_svi = {s["vlan"]: s["address"] for s in old.get("svis") or []}
        new_svi = {s["vlan"]: s["address"] for s in dev.get("svis") or []}
        for vid in sorted(new_svi.keys() - old_svi.keys()):
            lines.append(f"{dev['name']}: add gateway {new_svi[vid]} for VLAN {vid}")
        for vid in sorted(old_svi.keys() - new_svi.keys()):
            lines.append(f"{dev['name']}: remove gateway {old_svi[vid]} for VLAN {vid}")
        for vid in sorted(old_svi.keys() & new_svi.keys()):
            if old_svi[vid] != new_svi[vid]:
                lines.append(f"{dev['name']}: change VLAN {vid} gateway {old_svi[vid]} -> {new_svi[vid]}")
    return lines


def config_diffs(before_dir: Path, after_dir: Path) -> dict[str, str]:
    diffs = {}
    names = sorted({p.name for p in before_dir.glob("*.cfg")} | {p.name for p in after_dir.glob("*.cfg")})
    for name in names:
        a = (before_dir / name).read_text().splitlines() if (before_dir / name).exists() else []
        b = (after_dir / name).read_text().splitlines() if (after_dir / name).exists() else []
        diff = "\n".join(difflib.unified_diff(a, b, f"before/{name}", f"after/{name}", lineterm="", n=1))
        if diff:
            diffs[name] = diff
    return diffs


def config_hashes(hardware_dir: Path) -> dict[str, str]:
    return {p.stem: hashlib.sha256(p.read_bytes()).hexdigest() for p in sorted(hardware_dir.glob("*.cfg"))}


def change_id(hashes: dict[str, str]) -> str:
    return hashlib.sha256(json.dumps(hashes, sort_keys=True).encode()).hexdigest()[:10]


# --- Report -------------------------------------------------------------------

def build_report(before_intent: Path, after_intent: Path, before_build: Path, after_build: Path) -> str:
    before, after = I.load(before_intent), I.load(after_intent)
    hashes = config_hashes(after_build / "hardware")
    cid = change_id(hashes)
    batfish = junit_results(after_build / "results" / "batfish.xml")
    lab = lab_results(after_build / "results" / "lab-verify.json")

    out = [f"# Change {cid}", "", f"Candidate: `{after_intent}`  ", f"Compared with: `{before_intent}`", ""]
    out += ["## What it does", ""]
    out += [f"- {line}" for line in intent_changes(before, after)] or ["- No change to the intent"]

    out += ["", "## Gates", "", "| Gate | Result |", "| --- | --- |"]
    if batfish is None:
        out.append("| Batfish | not run |")
    else:
        verdict = "passed" if batfish["failed"] == 0 else f"**{batfish['failed']} failed**"
        out.append(f"| Batfish ({batfish['total']} checks) | {verdict} |")
    if lab is None:
        out.append("| Containerlab twin | not run |")
    else:
        verdict = "passed" if lab["passed"] else f"**{len(lab['failures'])} failed**"
        out.append(f"| Containerlab twin ({lab['checks']} checks) | {verdict} |")

    failures = [c for c in (batfish or {}).get("cases", []) if c["outcome"] in ("failed", "error")]
    if failures or (lab and not lab["passed"]):
        out += ["", "## Why it was blocked", ""]
        for case in failures:
            out += [f"**{case['name']}**", "", "```", case["message"], "```", ""]
        for failure in (lab or {}).get("failures", []):
            out.append(f"- Lab: {failure}")

    diffs = config_diffs(before_build / "hardware", after_build / "hardware")
    out += ["", "## Config changes", ""]
    if not diffs:
        out.append("No config lines change.")
    for name, diff in diffs.items():
        out += [f"### {name}", "", "```diff", diff, "```", ""]
    return "\n".join(out).rstrip() + "\n"


# --- Approval -----------------------------------------------------------------

def approve(build: Path, allow_no_lab: bool = False, stdin=sys.stdin) -> Path:
    """Record a human approval for the exact configs in build/hardware."""
    batfish = junit_results(build / "results" / "batfish.xml")
    lab = lab_results(build / "results" / "lab-verify.json")
    problems = []
    if batfish is None:
        problems.append("Batfish hasn't run on this build (make check).")
    elif batfish["failed"] or batfish["total"] == 0:
        problems.append(f"Batfish: {batfish['failed']} of {batfish['total']} checks failed.")
    if lab is None and not allow_no_lab:
        problems.append("The Containerlab twin hasn't been tested (make lab-test), or pass --no-lab.")
    elif lab is not None and not lab["passed"]:
        problems.append(f"Containerlab twin: {len(lab['failures'])} checks failed.")
    if problems:
        raise SystemExit("Can't approve:\n  " + "\n  ".join(problems))
    if not stdin.isatty():
        raise SystemExit("Approval needs a person at a terminal; it can't run unattended.")

    hashes = config_hashes(build / "hardware")
    cid = change_id(hashes)
    report = build / "change-report.md"
    print(report.read_text() if report.exists() else f"(No report at {report}; run make report to see the diff.)")
    answer = input(f"\nType the change ID ({cid}) to approve deploying these configs to hardware: ").strip()
    if answer != cid:
        raise SystemExit("Not approved.")
    record = {
        "change_id": cid,
        "approved_by": os.environ.get("CVP_APPROVER") or getpass.getuser(),
        "approved_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "configs": hashes,
        "batfish": f"{batfish['passed']}/{batfish['total']} passed",
        "lab": "passed" if lab else "skipped (--no-lab)",
    }
    path = build / "approval.json"
    path.write_text(json.dumps(record, indent=2) + "\n")
    return path
