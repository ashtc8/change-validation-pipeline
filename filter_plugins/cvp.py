"""Expose the intent helpers in cvp/intent.py to Ansible templates."""

from __future__ import annotations

import ipaddress
import sys
from pathlib import Path

from ansible.errors import AnsibleFilterError

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from cvp import intent as cvp_intent  # noqa: E402


def load_intent(path):
    try:
        return cvp_intent.load(path)
    except cvp_intent.IntentError as exc:
        raise AnsibleFilterError(str(exc)) from exc


def ios_address(cidr):
    """10.10.10.2/24 -> '10.10.10.2 255.255.255.0' for IOS."""
    iface = ipaddress.IPv4Interface(cidr)
    return f"{iface.ip} {iface.netmask}"


def check_twin(show_vlan, twin):
    """Compare `show vlan | json` from a cEOS twin with its part of the lab plan."""
    vlans = (show_vlan or {}).get("vlans", {})
    name = twin["name"]
    failures = []
    for vid in twin["vlans"]:
        entry = vlans.get(str(vid))
        if entry is None:
            failures.append(f"{name}: VLAN {vid} doesn't exist")
        elif entry.get("status") != "active":
            failures.append(f"{name}: VLAN {vid} is {entry.get('status')}")
    for trunk in twin["trunks"]:
        for vid in trunk["vlans"]:
            members = (vlans.get(str(vid)) or {}).get("interfaces", {})
            if trunk["port"] not in members:
                failures.append(f"{name} {trunk['port']} ({trunk['hardware_port']}): trunk isn't forwarding VLAN {vid}")
    for port in twin["access_ports"]:
        members = (vlans.get(str(port["vlan"])) or {}).get("interfaces", {})
        if port["port"] not in members:
            failures.append(f"{name} {port['port']} ({port['hardware_port']}): not in VLAN {port['vlan']}")
    return failures


def count_twin_checks(twin):
    return len(twin["vlans"]) + sum(len(t["vlans"]) for t in twin["trunks"]) + len(twin["access_ports"])


class FilterModule:
    def filters(self):
        return {
            "cvp_load_intent": load_intent,
            "cvp_device_vlans": cvp_intent.device_vlans,
            "cvp_trunk_members": cvp_intent.trunk_members,
            "cvp_vlan_names": cvp_intent.vlan_names,
            "cvp_default_gateway": cvp_intent.default_gateway,
            "cvp_routes": cvp_intent.routes,
            "cvp_mgmt_address": cvp_intent.mgmt_address,
            "cvp_layer1": cvp_intent.layer1_topology,
            "cvp_twin_map": cvp_intent.twin_interface_map,
            "cvp_lab_hosts": cvp_intent.lab_hosts,
            "cvp_lab_plan": cvp_intent.lab_plan,
            "cvp_natural_sort": lambda items, attr="name": sorted(items, key=lambda i: cvp_intent.natural_key(i[attr])),
            "cvp_ios_address": ios_address,
            "cvp_check_twin": check_twin,
            "cvp_count_twin_checks": count_twin_checks,
        }
