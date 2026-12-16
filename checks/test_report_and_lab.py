"""Change report wording and the twin's VLAN check (no Batfish or lab needed)."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cvp import intent as I  # noqa: E402
from cvp.report import intent_changes  # noqa: E402

import importlib.util  # noqa: E402

spec = importlib.util.spec_from_file_location("cvp_filters", ROOT / "filter_plugins" / "cvp.py")
filters = importlib.util.module_from_spec(spec)
spec.loader.exec_module(filters)


def test_report_describes_the_good_change_in_network_terms():
    before = I.load(ROOT / "intent/lab.yml")
    after = I.load(ROOT / "examples/good-change.yml")
    assert intent_changes(before, after) == [
        "Add VLAN 40 (IOT)",
        "core-ex2300 ge-0/0/47: trunk [10, 20, 30], native 999 -> trunk [10, 20, 30, 40], native 999",
        "core-ex2300: add gateway 10.10.40.1/24 for VLAN 40",
        "access-2960cx GigabitEthernet0/3: not managed -> access VLAN 40",
        "access-2960cx GigabitEthernet0/9: trunk [10, 20, 30], native 999 -> trunk [10, 20, 30, 40], native 999",
    ]


def show_vlan(**vlans):
    return {"vlans": {str(vid): {"status": "active", "interfaces": {p: {} for p in ports}} for vid, ports in vlans.items()}}


def twin_for(name, path="intent/lab.yml"):
    plan = I.lab_plan(I.load(ROOT / path))
    return next(t for t in plan["twins"] if t["name"] == name)


def test_twin_check_passes_when_eos_matches_the_plan():
    twin = twin_for("access-2960cx")
    output = {"vlans": {}}
    for vid in twin["vlans"]:
        output["vlans"][str(vid)] = {"status": "active", "interfaces": {"Cpu": {}}}
    for trunk in twin["trunks"]:
        for vid in trunk["vlans"]:
            output["vlans"][str(vid)]["interfaces"][trunk["port"]] = {}
    for port in twin["access_ports"]:
        output["vlans"][str(port["vlan"])]["interfaces"][port["port"]] = {}
    assert filters.check_twin(output, twin) == []


def test_twin_check_names_the_real_port_when_a_trunk_drops_a_vlan():
    twin = twin_for("core-ex2300")
    output = show_vlan(**{"10": ["Ethernet3"], "20": ["Ethernet1", "Ethernet2", "Ethernet3"],
                          "30": [], "999": ["Ethernet3"]})
    assert filters.check_twin(output, twin) == [
        "core-ex2300 Ethernet3 (ge-0/0/47): trunk isn't forwarding VLAN 30",
    ]
