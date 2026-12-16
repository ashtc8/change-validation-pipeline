"""Helpers for reading Batfish answers about switchports and SVIs."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from . import intent as I

SWITCHPORT_PROPERTIES = "Active,Switchport,Switchport_Mode,Access_VLAN,Allowed_VLANs,Native_VLAN,Primary_Address,Description"


def parse_vlans(value: Any) -> set[int]:
    """Batfish reports allowed VLANs as text such as '10,20,30' or '1-4094'."""
    if value is None:
        return set()
    if isinstance(value, (list, tuple, set)):
        return {int(v) for v in value}
    vlans: set[int] = set()
    for part in str(value).replace(" ", "").split(","):
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            vlans.update(range(int(lo), int(hi) + 1))
        else:
            vlans.add(int(part))
    return vlans


def _int_or_none(value: Any) -> int | None:
    try:
        return None if value is None or value != value else int(value)  # value != value: NaN
    except (TypeError, ValueError):
        return None


@dataclass
class Port:
    """What Batfish's model says about one switch port."""

    node: str
    name: str
    mode: str = "NONE"
    access_vlan: int | None = None
    allowed: set[int] = field(default_factory=set)
    native: int | None = None
    active: bool | None = None
    address: str | None = None

    def describe(self) -> str:
        if self.mode == "TRUNK":
            native = f", native {self.native}" if self.native is not None else ""
            return f"trunk carrying {sorted(self.allowed)}{native}"
        if self.mode == "ACCESS":
            return f"access port in VLAN {self.access_vlan}"
        return "not a switchport"


class Model:
    """Index Batfish's interfaceProperties answer by (node, interface)."""

    def __init__(self, rows: list[dict[str, Any]], intent: dict[str, Any]):
        self.intent = intent
        self.rows = {}
        for row in rows:
            iface = row["Interface"]
            node = getattr(iface, "hostname", None) or iface["hostname"]
            name = getattr(iface, "interface", None) or iface["interface"]
            self.rows[(node.lower(), name)] = row
        self.platform = {d["name"]: d["platform"] for d in intent["devices"]}

    def _candidates(self, node: str, name: str) -> list[dict[str, Any]]:
        # Junos keeps switching settings on logical unit 0 and the native VLAN
        # on the physical port, so look at both.
        names = [f"{name}.0", name] if self.platform.get(node) == "junos" else [name]
        return [self.rows[(node.lower(), n)] for n in names if (node.lower(), n) in self.rows]

    def port(self, node: str, name: str) -> Port | None:
        rows = self._candidates(node, name)
        if not rows:
            return None
        port = Port(node=node, name=name)
        for row in rows:
            mode = str(row.get("Switchport_Mode") or "NONE").upper()
            if row.get("Switchport") and mode != "NONE" and port.mode == "NONE":
                port.mode = mode
                port.access_vlan = _int_or_none(row.get("Access_VLAN"))
                port.allowed = parse_vlans(row.get("Allowed_VLANs"))
            if port.native is None:
                port.native = _int_or_none(row.get("Native_VLAN"))
            if port.active is None and row.get("Active") is not None:
                port.active = bool(row.get("Active"))
        return port

    def svi(self, node: str, vid: int) -> Port | None:
        name = I.svi_name(self.platform[node], vid)
        row = self.rows.get((node.lower(), name))
        if row is None:
            return None
        address = row.get("Primary_Address")
        return Port(node=node, name=name, active=bool(row.get("Active")),
                    address=str(address) if address else None)

    def carries(self, node: str, name: str, vid: int) -> bool:
        port = self.port(node, name)
        return bool(port and port.mode == "TRUNK" and vid in port.allowed)
