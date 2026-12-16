"""Load, validate and derive data from the network intent file.

The intent file (intent/lab.yml) describes what the network should look like:
VLANs, devices, switchports, SVIs and the links between devices. Everything
else in the pipeline is derived from it: hardware configs, the Containerlab
twin of the lab, and the Batfish snapshot.

Validation here is deliberately limited to the file itself (references,
duplicates, address syntax). Whether the resulting network actually works,
for example whether both ends of a trunk agree, is checked by Batfish against
the rendered configs.
"""

from __future__ import annotations

import ipaddress
import re
from pathlib import Path
from typing import Any

import yaml

PLATFORMS = {"junos", "ios"}
ROLES = {"core", "access"}
MODES = {"access", "trunk"}
VLAN_NAME_RE = re.compile(r"^[A-Za-z][A-Za-z0-9_-]{0,31}$")


class IntentError(ValueError):
    """Raised when an intent file fails validation."""

    def __init__(self, errors: list[str]):
        self.errors = errors
        super().__init__("intent is invalid:\n  - " + "\n  - ".join(errors))


def load(path: str | Path) -> dict[str, Any]:
    """Read an intent file and fail with every problem found, not just the first."""
    with open(path, encoding="utf-8") as fh:
        intent = yaml.safe_load(fh)
    errors = validate(intent)
    if errors:
        raise IntentError(errors)
    return intent


def natural_key(name: str) -> list[Any]:
    """Sort key so ge-0/0/2 comes before ge-0/0/10."""
    return [int(part) if part.isdigit() else part for part in re.split(r"(\d+)", name)]


def svi_name(platform: str, vid: int) -> str:
    """Name of the layer-3 VLAN interface on a given platform."""
    return f"irb.{vid}" if platform == "junos" else f"Vlan{vid}"


def parse_endpoint(endpoint: str) -> tuple[str, str]:
    device, _, interface = endpoint.partition(":")
    return device, interface


def validate(intent: Any) -> list[str]:
    errors: list[str] = []
    if not isinstance(intent, dict):
        return ["intent must be a mapping"]

    # VLANs
    vlans = intent.get("vlans") or []
    vids: set[int] = set()
    names: set[str] = set()
    for vlan in vlans:
        vid, name = vlan.get("vid"), vlan.get("name")
        if not isinstance(vid, int) or not 1 <= vid <= 4094:
            errors.append(f"VLAN {vid!r}: vid must be an integer from 1 to 4094")
            continue
        if vid in vids:
            errors.append(f"VLAN {vid}: defined more than once")
        vids.add(vid)
        if not isinstance(name, str) or not VLAN_NAME_RE.match(name):
            errors.append(f"VLAN {vid}: name {name!r} must start with a letter and use only letters, digits, - and _ (max 32)")
        elif name in names:
            errors.append(f"VLAN {vid}: name {name} is already used by another VLAN")
        else:
            names.add(name)

    def check_vlan(where: str, vid: Any) -> None:
        if vid not in vids:
            errors.append(f"{where}: VLAN {vid!r} is not defined in vlans")

    # Devices, interfaces, SVIs
    devices = intent.get("devices") or []
    interfaces: dict[str, set[str]] = {}
    addresses: dict[ipaddress.IPv4Address, str] = {}
    for device in devices:
        dname = device.get("name")
        if not dname:
            errors.append("device without a name")
            continue
        if dname in interfaces:
            errors.append(f"device {dname}: defined more than once")
            continue
        interfaces[dname] = set()
        if device.get("platform") not in PLATFORMS:
            errors.append(f"device {dname}: platform must be one of {sorted(PLATFORMS)}")
        if device.get("role") not in ROLES:
            errors.append(f"device {dname}: role must be one of {sorted(ROLES)}")

        for iface in device.get("interfaces") or []:
            iname = iface.get("name")
            where = f"{dname} {iname}"
            if not iname:
                errors.append(f"device {dname}: interface without a name")
                continue
            if iname in interfaces[dname]:
                errors.append(f"{where}: defined more than once")
            interfaces[dname].add(iname)
            if '"' in str(iface.get("description", "")):
                errors.append(f"{where}: description can't contain double quotes")
            mode = iface.get("mode")
            if mode not in MODES:
                errors.append(f"{where}: mode must be access or trunk")
            elif mode == "access":
                check_vlan(where, iface.get("vlan"))
            else:
                trunk_vlans = iface.get("vlans") or []
                if not trunk_vlans:
                    errors.append(f"{where}: a trunk needs at least one VLAN in vlans")
                for vid in trunk_vlans:
                    check_vlan(where, vid)
                if "native_vlan" in iface:
                    check_vlan(f"{where} native_vlan", iface["native_vlan"])

        svi_vlans: set[int] = set()
        for svi in device.get("svis") or []:
            vid = svi.get("vlan")
            where = f"{dname} SVI for VLAN {vid}"
            check_vlan(where, vid)
            if vid in svi_vlans:
                errors.append(f"{where}: defined more than once")
            svi_vlans.add(vid)
            try:
                addr = ipaddress.IPv4Interface(svi.get("address"))
            except (ValueError, TypeError):
                errors.append(f"{where}: address {svi.get('address')!r} is not IPv4 address/prefix")
                continue
            if addr.ip in addresses:
                errors.append(f"{where}: {addr.ip} is already used by {addresses[addr.ip]}")
            addresses[addr.ip] = where

    # Links
    seen: dict[tuple[str, str], int] = {}
    for n, link in enumerate(intent.get("links") or [], start=1):
        if not isinstance(link, list) or len(link) != 2:
            errors.append(f"link {n}: must be a list of two device:interface endpoints")
            continue
        for endpoint in link:
            device, iface = parse_endpoint(str(endpoint))
            if device not in interfaces:
                errors.append(f"link {n}: unknown device {device!r}")
            elif iface not in interfaces[device]:
                errors.append(f"link {n}: {device} has no interface {iface!r} in intent")
            elif (device, iface) in seen:
                errors.append(f"link {n}: {device} {iface} is already used by link {seen[(device, iface)]}")
            else:
                seen[(device, iface)] = n

    return errors


# ---------------------------------------------------------------------------
# Derived data used by the templates
# ---------------------------------------------------------------------------

def vlan_names(intent: dict[str, Any]) -> dict[int, str]:
    return {v["vid"]: v["name"] for v in intent["vlans"]}


def device(intent: dict[str, Any], name: str) -> dict[str, Any]:
    for dev in intent["devices"]:
        if dev["name"] == name:
            return dev
    raise KeyError(name)


def trunk_members(iface: dict[str, Any]) -> list[int]:
    """VLANs a trunk carries, including its native VLAN.

    The native VLAN is listed explicitly so Junos (which requires it as a
    member) and IOS/EOS render the same allowed list on both ends.
    """
    members = set(iface.get("vlans") or [])
    if "native_vlan" in iface:
        members.add(iface["native_vlan"])
    return sorted(members)


def device_vlans(intent: dict[str, Any], dev: dict[str, Any]) -> list[dict[str, Any]]:
    """VLANs that must exist on a device: every VLAN its ports or SVIs use."""
    used: set[int] = set()
    for iface in dev.get("interfaces") or []:
        if iface["mode"] == "access":
            used.add(iface["vlan"])
        else:
            used.update(trunk_members(iface))
    used.update(svi["vlan"] for svi in dev.get("svis") or [])
    return [v for v in sorted(intent["vlans"], key=lambda v: v["vid"]) if v["vid"] in used]


def routes(dev: dict[str, Any]) -> bool:
    """Core switches route between VLANs; access switches only bridge."""
    return dev["role"] == "core"


def gateway_for(intent: dict[str, Any], vid: int) -> ipaddress.IPv4Interface | None:
    """The routed SVI (on a core switch) that is the gateway for a VLAN."""
    for dev in intent["devices"]:
        if not routes(dev):
            continue
        for svi in dev.get("svis") or []:
            if svi["vlan"] == vid:
                return ipaddress.IPv4Interface(svi["address"])
    return None


def default_gateway(intent: dict[str, Any], dev: dict[str, Any]) -> str | None:
    """Default gateway for a switch that doesn't route: its management SVI's gateway."""
    if routes(dev):
        return None
    for svi in dev.get("svis") or []:
        gw = gateway_for(intent, svi["vlan"])
        if gw and gw.ip in ipaddress.IPv4Interface(svi["address"]).network:
            return str(gw.ip)
    return None


def links(intent: dict[str, Any]) -> list[tuple[tuple[str, str], tuple[str, str]]]:
    return [(parse_endpoint(a), parse_endpoint(b)) for a, b in intent.get("links") or []]


def layer1_topology(intent: dict[str, Any]) -> dict[str, Any]:
    """Batfish layer-1 topology, listing each cable in both directions."""
    edges = []
    for (dev_a, if_a), (dev_b, if_b) in links(intent):
        a = {"hostname": dev_a, "interfaceName": if_a}
        b = {"hostname": dev_b, "interfaceName": if_b}
        edges.append({"node1": a, "node2": b})
        edges.append({"node1": b, "node2": a})
    return {"edges": edges}


# ---------------------------------------------------------------------------
# Containerlab twin
# ---------------------------------------------------------------------------

def twin_interface_map(intent: dict[str, Any]) -> dict[str, dict[str, int]]:
    """Map each device's physical ports to cEOS port numbers (Ethernet1, 2, ...).

    Ports are numbered in natural order so the mapping is stable as ports are
    added. Only ports that appear in the intent get a twin port.
    """
    mapping: dict[str, dict[str, int]] = {}
    for dev in intent["devices"]:
        names = sorted((i["name"] for i in dev.get("interfaces") or []), key=natural_key)
        mapping[dev["name"]] = {name: n for n, name in enumerate(names, start=1)}
    return mapping


def lab_hosts(intent: dict[str, Any]) -> list[dict[str, Any]]:
    """One Linux test host per access port whose VLAN has a gateway.

    Host addresses start at .101 in the VLAN's subnet, in port order, so the
    same intent always produces the same lab.
    """
    portmap = twin_interface_map(intent)
    counters: dict[int, int] = {}
    hosts = []
    for dev in intent["devices"]:
        for iface in sorted(dev.get("interfaces") or [], key=lambda i: natural_key(i["name"])):
            if iface["mode"] != "access":
                continue
            vid = iface["vlan"]
            gw = gateway_for(intent, vid)
            if gw is None:
                continue
            counters[vid] = counters.get(vid, 0) + 1
            address = ipaddress.IPv4Interface(f"{gw.network.network_address + 100 + counters[vid]}/{gw.network.prefixlen}")
            hosts.append({
                "name": f"h{vid}-{counters[vid]}",
                "vlan": vid,
                "address": str(address),
                "gateway": str(gw.ip),
                "switch": dev["name"],
                "switch_port": iface["name"],
                "twin_port": portmap[dev["name"]][iface["name"]],
            })
    return hosts


def mgmt_address(intent: dict[str, Any], dev: dict[str, Any]) -> str | None:
    """Address Ansible uses to reach the real switch: its SVI in the MGMT VLAN."""
    names = vlan_names(intent)
    svis = dev.get("svis") or []
    for svi in svis:
        if names.get(svi["vlan"]) == "MGMT":
            return str(ipaddress.IPv4Interface(svi["address"]).ip)
    return str(ipaddress.IPv4Interface(svis[0]["address"]).ip) if svis else None


def lab_plan(intent: dict[str, Any], mgmt_subnet: str = "172.20.30.0/24") -> dict[str, Any]:
    """Everything the lab deploy and verify playbooks need to know about the twin."""
    net = ipaddress.IPv4Network(mgmt_subnet)
    portmap = twin_interface_map(intent)
    twins = []
    for n, dev in enumerate(intent["devices"]):
        ports = portmap[dev["name"]]
        ifaces = sorted(dev.get("interfaces") or [], key=lambda i: natural_key(i["name"]))
        twins.append({
            "name": dev["name"],
            "mgmt_ip": str(net.network_address + 11 + n),
            "vlans": [v["vid"] for v in device_vlans(intent, dev)],
            "trunks": [
                {"port": f"Ethernet{ports[i['name']]}", "hardware_port": i["name"], "vlans": trunk_members(i)}
                for i in ifaces if i["mode"] == "trunk"
            ],
            "access_ports": [
                {"port": f"Ethernet{ports[i['name']]}", "hardware_port": i["name"], "vlan": i["vlan"]}
                for i in ifaces if i["mode"] == "access"
            ],
            "svis": [{"vlan": s["vlan"], "address": s["address"]} for s in dev.get("svis") or []],
        })
    hosts = lab_hosts(intent)
    pings = [{"source": h["name"], "target": h["gateway"], "reason": f"{h['name']} reaches its gateway"} for h in hosts]
    for a in hosts:
        for b in hosts:
            if a is not b:
                pings.append({
                    "source": a["name"],
                    "target": b["address"].split("/")[0],
                    "reason": f"{a['name']} (VLAN {a['vlan']}) reaches {b['name']} (VLAN {b['vlan']})",
                })
    return {"mgmt_subnet": mgmt_subnet, "twins": twins, "hosts": hosts, "pings": pings}
