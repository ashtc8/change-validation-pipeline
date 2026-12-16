"""Unit tests for the Batfish gate's network logic, using a synthetic model.

The real gate (test_batfish.py) reads Batfish's answers. Here the same check
functions run against rows shaped like Batfish's interfaceProperties answer,
built straight from an intent file, so the logic can be tested without a
Batfish service: the good change must pass and the bad change must fail.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cvp import intent as I  # noqa: E402
from cvp.batfish import Model, parse_vlans  # noqa: E402

import test_batfish as gate  # noqa: E402


def synthetic_rows(intent):
    rows = []

    def row(node, name, **props):
        base = {"Interface": {"hostname": node, "interface": name}, "Active": True, "Switchport": False,
                "Switchport_Mode": "NONE", "Access_VLAN": None, "Allowed_VLANs": "", "Native_VLAN": None,
                "Primary_Address": None}
        base.update(props)
        rows.append(base)

    for dev in intent["devices"]:
        junos = dev["platform"] == "junos"
        for iface in dev.get("interfaces") or []:
            sw = {"Switchport": True}
            if iface["mode"] == "access":
                sw.update(Switchport_Mode="ACCESS", Access_VLAN=iface["vlan"])
            else:
                sw.update(Switchport_Mode="TRUNK", Allowed_VLANs=",".join(map(str, I.trunk_members(iface))))
            native = iface.get("native_vlan")
            if junos:
                row(dev["name"], iface["name"], Native_VLAN=native)
                row(dev["name"], iface["name"] + ".0", **sw)
            else:
                row(dev["name"], iface["name"], Native_VLAN=native, **sw)
        for svi in dev.get("svis") or []:
            row(dev["name"], I.svi_name(dev["platform"], svi["vlan"]), Primary_Address=svi["address"])
    return rows


def model_for(path):
    intent = I.load(path)
    return Model(synthetic_rows(intent), intent), intent


def test_parse_vlans_handles_lists_and_ranges():
    assert parse_vlans("10,20-22, 999") == {10, 20, 21, 22, 999}
    assert parse_vlans("") == set()
    assert parse_vlans(None) == set()


@pytest.mark.parametrize("name", ["intent/lab.yml", "examples/good-change.yml"])
def test_valid_changes_pass_the_gate(name):
    model, intent = model_for(ROOT / name)
    gate.test_ports_match_intent(model, intent)
    gate.test_trunks_agree_on_both_ends(model, intent)
    gate.test_access_vlans_reach_their_gateway(model, intent)


def test_bad_change_is_blocked_with_a_useful_reason():
    model, intent = model_for(ROOT / "examples/bad-change.yml")
    gate.test_ports_match_intent(model, intent)  # configs faithfully match the (wrong) intent

    with pytest.raises(AssertionError) as trunk:
        gate.test_trunks_agree_on_both_ends(model, intent)
    assert "VLAN [40] allowed only on the access-2960cx end" in str(trunk.value)

    with pytest.raises(AssertionError) as reach:
        gate.test_access_vlans_reach_their_gateway(model, intent)
    assert "access-2960cx GigabitEthernet0/3 (VLAN 40) can't reach its gateway on core-ex2300" in str(reach.value)
    assert "core-ex2300 ge-0/0/47 doesn't carry VLAN 40" in str(reach.value)


def test_template_drift_is_caught():
    model, intent = model_for(ROOT / "intent/lab.yml")
    key = ("access-2960cx", "GigabitEthernet0/1")
    model.rows[key]["Access_VLAN"] = 20
    with pytest.raises(AssertionError, match="intent is access VLAN 30, config is access port in VLAN 20"):
        gate.test_ports_match_intent(model, intent)
