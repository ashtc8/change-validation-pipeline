"""Pulling intent from NetBox, tested with API-shaped data (no NetBox needed).

fake_netbox() turns an intent file into the JSON NetBox's REST API would
return after `make seed`. Pulling that back must give the same intent.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from cvp import intent as I  # noqa: E402
from cvp import netbox_sync as nbs  # noqa: E402


def fake_netbox(intent):
    vlans = [{"id": 100 + n, "vid": v["vid"], "name": v["name"]} for n, v in enumerate(intent["vlans"])]
    vlan_obj = {v["vid"]: v for v in vlans}
    devices, interfaces, addresses = [], [], []
    peers = {}
    for (da, ia), (db, ib) in I.links(intent):
        peers[(da, ia)] = (db, ib)
        peers[(db, ib)] = (da, ia)
    for n, dev in enumerate(intent["devices"]):
        devices.append({
            "id": n + 1, "name": dev["name"],
            "role": {"slug": nbs.ROLE_SLUGS[dev["role"]]},
            "platform": {"slug": dev["platform"]},
            "device_type": {"model": dev["model"], "manufacturer": {"name": dev["manufacturer"]}},
        })
        for iface in dev["interfaces"]:
            obj = {"name": iface["name"], "device": {"name": dev["name"]},
                   "description": iface.get("description", ""), "link_peers_type": "dcim.interface",
                   "link_peers": []}
            if iface["mode"] == "access":
                obj.update(mode={"value": "access"}, untagged_vlan=vlan_obj[iface["vlan"]], tagged_vlans=[])
            else:
                obj.update(mode={"value": "tagged"}, tagged_vlans=[vlan_obj[v] for v in iface["vlans"]],
                           untagged_vlan=vlan_obj.get(iface.get("native_vlan")))
            if (dev["name"], iface["name"]) in peers:
                pd, pi = peers[(dev["name"], iface["name"])]
                obj["link_peers"] = [{"name": pi, "device": {"name": pd}}]
            interfaces.append(obj)
        for svi in dev.get("svis") or []:
            name = I.svi_name(dev["platform"], svi["vlan"])
            interfaces.append({"name": name, "device": {"name": dev["name"]}, "mode": None,
                               "type": {"value": "virtual"}, "link_peers": []})
            addresses.append({"address": svi["address"], "assigned_object_type": "dcim.interface",
                              "assigned_object": {"name": name, "device": {"name": dev["name"]}}})
    # NetBox also has things the pipeline must ignore
    devices.append({"id": 99, "name": "pve-5090", "role": {"slug": "server"}, "platform": {"slug": "proxmox"},
                    "device_type": {"model": "OptiPlex 5090", "manufacturer": {"name": "Dell"}}})
    interfaces.append({"name": "ge-0/0/30", "device": {"name": "core-ex2300"}, "mode": None, "link_peers": []})
    return vlans, devices, interfaces, addresses


def normalized(intent):
    """Compare intents ignoring order and empty fields."""
    out = {"site": intent["site"], "vlans": sorted((v["vid"], v["name"]) for v in intent["vlans"])}
    for dev in intent["devices"]:
        out[dev["name"]] = (
            dev["platform"], dev["role"], dev["model"],
            sorted((i["name"], i["mode"], i.get("vlan"), tuple(sorted(i.get("vlans", []))), i.get("native_vlan"),
                    i.get("description")) for i in dev["interfaces"]),
            sorted((s["vlan"], s["address"]) for s in dev.get("svis") or []),
        )
    out["links"] = sorted(tuple(sorted(link)) for link in intent["links"])
    return out


@pytest.mark.parametrize("name", ["intent/lab.yml", "examples/good-change.yml"])
def test_pull_round_trips_seeded_intent(name):
    original = I.load(ROOT / name)
    pulled = nbs.intent_from_netbox(original["site"], *fake_netbox(original))
    assert normalized(pulled) == normalized(original)


def test_dumped_intent_is_valid_and_stable():
    original = I.load(ROOT / "intent/lab.yml")
    pulled = nbs.intent_from_netbox(original["site"], *fake_netbox(original))
    text = nbs.dump(pulled)
    reloaded = yaml.safe_load(text)
    assert I.validate(reloaded) == []
    assert normalized(reloaded) == normalized(original)
    assert nbs.dump(reloaded) == text  # pulling twice gives the same file


def test_tagged_all_trunks_are_rejected():
    vlans, devices, interfaces, addresses = fake_netbox(I.load(ROOT / "intent/lab.yml"))
    interfaces[2]["mode"] = {"value": "tagged-all"}
    with pytest.raises(ValueError, match="isn't supported"):
        nbs.intent_from_netbox("home-lab", vlans, devices, interfaces, addresses)
