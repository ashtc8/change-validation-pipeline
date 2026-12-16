"""Fast checks on the intent model and rendering helpers. No Batfish needed."""

from __future__ import annotations

import copy
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cvp import intent as I  # noqa: E402

EXAMPLES = [ROOT / "intent" / "lab.yml", *sorted((ROOT / "examples").glob("*.yml"))]


@pytest.mark.parametrize("path", EXAMPLES, ids=lambda p: p.name)
def test_intent_files_are_valid(path):
    """Every committed intent file loads cleanly. Bad *network* changes are
    Batfish's job; this only rejects files that are malformed."""
    I.load(path)


@pytest.fixture
def base():
    return yaml.safe_load((ROOT / "intent" / "lab.yml").read_text())


def errors_for(intent):
    return "\n".join(I.validate(intent))


def test_rejects_undefined_access_vlan(base):
    base["devices"][1]["interfaces"][0]["vlan"] = 77
    assert "VLAN 77 is not defined" in errors_for(base)


def test_rejects_undefined_trunk_vlan(base):
    base["devices"][0]["interfaces"][2]["vlans"].append(88)
    assert "VLAN 88 is not defined" in errors_for(base)


def test_rejects_duplicate_vlan_ids_and_names(base):
    base["vlans"].append({"vid": 10, "name": "MGMT"})
    errs = errors_for(base)
    assert "VLAN 10: defined more than once" in errs


def test_rejects_duplicate_gateway_address(base):
    base["devices"][1]["svis"][0]["address"] = "10.10.10.1/24"
    assert "10.10.10.1 is already used" in errors_for(base)


def test_rejects_link_to_missing_port(base):
    base["links"].append(["core-ex2300:ge-0/0/5", "access-2960cx:GigabitEthernet0/1"])
    assert "has no interface 'ge-0/0/5'" in errors_for(base)


def test_rejects_port_used_by_two_links(base):
    base["links"].append(["core-ex2300:ge-0/0/47", "access-2960cx:GigabitEthernet0/1"])
    assert "is already used by link 1" in errors_for(base)


def test_rejects_bad_vlan_name(base):
    base["vlans"][0]["name"] = "MGMT VLAN"
    assert "must start with a letter" in errors_for(base)


def test_reports_every_problem_at_once(base):
    base["devices"][1]["interfaces"][0]["vlan"] = 77
    base["vlans"][0]["name"] = "bad name"
    assert len(I.validate(base)) >= 2


def test_trunk_members_include_native_vlan():
    assert I.trunk_members({"vlans": [30, 10], "native_vlan": 999}) == [10, 30, 999]


def test_natural_port_order():
    names = ["ge-0/0/10", "ge-0/0/2", "ge-0/0/1"]
    assert sorted(names, key=I.natural_key) == ["ge-0/0/1", "ge-0/0/2", "ge-0/0/10"]


def test_svi_names_per_platform():
    assert I.svi_name("junos", 20) == "irb.20"
    assert I.svi_name("ios", 20) == "Vlan20"


def test_access_switch_uses_core_gateway(base):
    access = I.device(base, "access-2960cx")
    assert I.default_gateway(base, access) == "10.10.10.1"
    assert I.default_gateway(base, I.device(base, "core-ex2300")) is None


def test_twin_ports_are_stable_when_a_port_is_added(base):
    before = I.twin_interface_map(base)["access-2960cx"]
    changed = copy.deepcopy(base)
    changed["devices"][1]["interfaces"].append(
        {"name": "GigabitEthernet0/3", "mode": "access", "vlan": 30})
    after = I.twin_interface_map(changed)["access-2960cx"]
    assert after["GigabitEthernet0/1"] == before["GigabitEthernet0/1"]
    assert after["GigabitEthernet0/3"] == 3


def test_lab_hosts_get_addresses_in_their_vlan(base):
    hosts = {h["name"]: h for h in I.lab_hosts(base)}
    assert hosts["h30-1"]["address"] == "10.10.30.101/24"
    assert hosts["h30-1"]["gateway"] == "10.10.30.1"
    assert hosts["h20-2"]["switch_port"] == "ge-0/0/1"


def test_lab_plan_pings_cover_gateways_and_every_other_host(base):
    plan = I.lab_plan(base)
    n = len(plan["hosts"])
    assert len(plan["pings"]) == n + n * (n - 1)


def test_layer1_topology_lists_cable_both_ways(base):
    edges = I.layer1_topology(base)["edges"]
    assert len(edges) == 2 * len(base["links"])
