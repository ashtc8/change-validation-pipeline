"""Move intent between NetBox and intent/lab.yml.

    pull: NetBox -> intent file (the normal direction; NetBox is the source of truth)
    seed: intent file -> NetBox (first-time setup of an empty NetBox, safe to re-run)

How the intent maps onto NetBox's data model:

    intent                          NetBox
    ------------------------------  ---------------------------------------------
    site                            dcim site (slug)
    vlans                           ipam VLANs assigned to the site
    device role core/access         device role slug core-switch / access-switch
    device platform junos/ios       platform slug
    access port, vlan N             interface mode "access", untagged VLAN N
    trunk, vlans [..], native N     interface mode "tagged", tagged VLANs [..], untagged VLAN N
    SVI for VLAN N                  virtual interface irb.N (Junos) / VlanN (IOS) with an IP address
    links                           cables between interfaces

Tested against NetBox 4.x. Needs NETBOX_URL and NETBOX_TOKEN in the environment.
"""

from __future__ import annotations

import os
import re
from typing import Any, Iterable

from . import intent as I

ROLE_SLUGS = {"core": "core-switch", "access": "access-switch"}
PLATFORM_NAMES = {"junos": "Junos", "ios": "Cisco IOS"}
SVI_RE = {"junos": re.compile(r"^irb\.(\d+)$"), "ios": re.compile(r"^Vlan(\d+)$", re.IGNORECASE)}


def slugify(text: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")


def connect():
    import pynetbox

    url, token = os.environ.get("NETBOX_URL"), os.environ.get("NETBOX_TOKEN")
    if not url or not token:
        raise SystemExit("Set NETBOX_URL and NETBOX_TOKEN (an API token with write access for seeding).")
    nb = pynetbox.api(url, token=token)
    if os.environ.get("NETBOX_INSECURE") == "1":  # self-signed lab certificate
        nb.http_session.verify = False
    return nb


# ---------------------------------------------------------------------------
# Pull: NetBox records -> intent
# ---------------------------------------------------------------------------

def _get(obj: Any, *path: str) -> Any:
    for key in path:
        if obj is None:
            return None
        obj = obj.get(key) if isinstance(obj, dict) else getattr(obj, key, None)
    return obj


def intent_from_netbox(site: str, vlans: Iterable[dict], devices: Iterable[dict],
                       interfaces: Iterable[dict], addresses: Iterable[dict]) -> dict[str, Any]:
    """Build an intent document from NetBox API objects (plain dicts).

    Kept free of API calls so it can be tested with recorded API responses.
    """
    role_by_slug = {v: k for k, v in ROLE_SLUGS.items()}
    out_devices: dict[str, dict[str, Any]] = {}
    for dev in sorted(devices, key=lambda d: d["name"]):
        role = role_by_slug.get(_get(dev, "role", "slug"))
        platform = _get(dev, "platform", "slug")
        if role is None or platform not in I.PLATFORMS:
            continue  # not a switch this pipeline manages
        out_devices[dev["name"]] = {
            "name": dev["name"],
            "model": _get(dev, "device_type", "model"),
            "manufacturer": _get(dev, "device_type", "manufacturer", "name"),
            "platform": platform,
            "role": role,
            "interfaces": [],
            "svis": [],
        }

    address_by_iface: dict[tuple[str, str], str] = {}
    for ip in addresses:
        if ip.get("assigned_object_type") != "dcim.interface":
            continue
        obj = ip.get("assigned_object") or {}
        address_by_iface[(_get(obj, "device", "name"), obj.get("name"))] = ip["address"]

    cables: set[tuple[str, str]] = set()
    for iface in sorted(interfaces, key=lambda i: (_get(i, "device", "name"), I.natural_key(i["name"]))):
        dname = _get(iface, "device", "name")
        dev = out_devices.get(dname)
        if dev is None:
            continue
        mode = _get(iface, "mode", "value")
        name = iface["name"]
        svi_match = SVI_RE[dev["platform"]].match(name)
        if svi_match and (dname, name) in address_by_iface:
            dev["svis"].append({"vlan": int(svi_match.group(1)), "address": address_by_iface[(dname, name)]})
            continue
        if mode is None:
            continue  # unused port
        entry: dict[str, Any] = {"name": name}
        untagged = _get(iface, "untagged_vlan", "vid")
        if mode == "access":
            entry.update(mode="access", vlan=untagged)
        elif mode == "tagged":
            tagged = sorted(v["vid"] for v in iface.get("tagged_vlans") or [] if v["vid"] != untagged)
            entry.update(mode="trunk", vlans=tagged)
            if untagged is not None:
                entry["native_vlan"] = untagged
        else:
            raise ValueError(f"{dname} {name}: NetBox mode {mode!r} isn't supported; list the trunk's VLANs (mode 'tagged')")
        if iface.get("description"):
            entry["description"] = iface["description"]
        dev["interfaces"].append(entry)

        for peer in iface.get("link_peers") or []:
            pdev = _get(peer, "device", "name")
            if pdev in out_devices and iface.get("link_peers_type", "dcim.interface") == "dcim.interface":
                ends = sorted([f"{dname}:{name}", f"{pdev}:{peer['name']}"])
                cables.add((ends[0], ends[1]))

    for dev in out_devices.values():
        dev["svis"].sort(key=lambda s: s["vlan"])
        if not dev["svis"]:
            del dev["svis"]

    return {
        "site": site,
        "vlans": [{"vid": v["vid"], "name": v["name"]} for v in sorted(vlans, key=lambda v: v["vid"])],
        "devices": list(out_devices.values()),
        "links": [list(c) for c in sorted(cables)],
    }


def pull(site_slug: str) -> dict[str, Any]:
    nb = connect()
    site = nb.dcim.sites.get(slug=site_slug)
    if site is None:
        raise SystemExit(f"NetBox has no site with slug {site_slug!r}")
    as_dicts = lambda records: [dict(r) for r in records]  # noqa: E731
    devices = as_dicts(nb.dcim.devices.filter(site_id=site.id))
    addresses = [a for d in devices for a in as_dicts(nb.ipam.ip_addresses.filter(device_id=d["id"]))]
    return intent_from_netbox(
        site.slug,
        as_dicts(nb.ipam.vlans.filter(site_id=site.id)),
        devices,
        as_dicts(nb.dcim.interfaces.filter(site_id=site.id)),
        addresses,
    )


def dump(intent: dict[str, Any]) -> str:
    """Write intent in the same compact layout as the hand-written file, so diffs stay readable."""
    import yaml

    def flow(item: dict[str, Any]) -> str:
        return yaml.safe_dump(item, default_flow_style=True, sort_keys=False, width=1000).strip()

    lines = [
        "# Network intent for the home lab, pulled from NetBox by `make pull`.",
        "# Edit the data in NetBox, then pull; don't edit this file by hand.",
        "",
        f"site: {intent['site']}",
        "",
        "vlans:",
        *[f"  - {flow(v)}" for v in intent["vlans"]],
        "",
        "devices:",
    ]
    for n, dev in enumerate(intent["devices"]):
        if n:
            lines.append("")
        lines += [f"  - name: {dev['name']}"]
        lines += [f"    {k}: {dev[k]}" for k in ("model", "manufacturer", "platform", "role") if dev.get(k)]
        lines.append("    interfaces:")
        lines += [f"      - {flow(i)}" for i in dev["interfaces"]]
        if dev.get("svis"):
            lines.append("    svis:")
            lines += [f"      - {flow(s)}" for s in dev["svis"]]
    lines += ["", "links:", *[f"  - [{a}, {b}]" for a, b in intent["links"]]]
    return "\n".join(lines) + "\n"


# ---------------------------------------------------------------------------
# Seed: intent -> NetBox
# ---------------------------------------------------------------------------

def _get_or_create(endpoint, lookup: dict[str, Any], create: dict[str, Any], log: list[str], label: str):
    obj = endpoint.get(**lookup)
    if obj is None:
        obj = endpoint.create(**create)
        log.append(f"created {label}")
    return obj


def seed(intent: dict[str, Any]) -> list[str]:
    """Create whatever is missing in NetBox to match the intent. Safe to re-run."""
    nb = connect()
    log: list[str] = []
    site = _get_or_create(nb.dcim.sites, {"slug": slugify(intent["site"])},
                          {"name": intent["site"], "slug": slugify(intent["site"]), "status": "active"},
                          log, f"site {intent['site']}")

    vlan_ids: dict[int, int] = {}
    for vlan in intent["vlans"]:
        obj = _get_or_create(nb.ipam.vlans, {"vid": vlan["vid"], "site_id": site.id},
                             {"vid": vlan["vid"], "name": vlan["name"], "site": site.id, "status": "active"},
                             log, f"VLAN {vlan['vid']} {vlan['name']}")
        if obj.name != vlan["name"]:
            obj.update({"name": vlan["name"]})
            log.append(f"renamed VLAN {vlan['vid']} to {vlan['name']}")
        vlan_ids[vlan["vid"]] = obj.id

    iface_ids: dict[tuple[str, str], Any] = {}
    for dev in intent["devices"]:
        maker = dev.get("manufacturer") or "Generic"
        mfr = _get_or_create(nb.dcim.manufacturers, {"slug": slugify(maker)},
                             {"name": maker, "slug": slugify(maker)}, log, f"manufacturer {maker}")
        dtype = _get_or_create(nb.dcim.device_types, {"slug": slugify(dev["model"])},
                               {"manufacturer": mfr.id, "model": dev["model"], "slug": slugify(dev["model"])},
                               log, f"device type {dev['model']}")
        role_slug = ROLE_SLUGS[dev["role"]]
        role = _get_or_create(nb.dcim.device_roles, {"slug": role_slug},
                              {"name": role_slug.replace("-", " ").title(), "slug": role_slug,
                               "color": "00a3ad" if dev["role"] == "core" else "607d8b"},
                              log, f"role {role_slug}")
        platform = _get_or_create(nb.dcim.platforms, {"slug": dev["platform"]},
                                  {"name": PLATFORM_NAMES[dev["platform"]], "slug": dev["platform"]},
                                  log, f"platform {dev['platform']}")
        device = _get_or_create(nb.dcim.devices, {"name": dev["name"], "site_id": site.id},
                                {"name": dev["name"], "device_type": dtype.id, "role": role.id,
                                 "site": site.id, "platform": platform.id, "status": "active"},
                                log, f"device {dev['name']}")

        for iface in dev.get("interfaces") or []:
            obj = _get_or_create(nb.dcim.interfaces, {"device_id": device.id, "name": iface["name"]},
                                 {"device": device.id, "name": iface["name"], "type": "1000base-t"},
                                 log, f"interface {dev['name']} {iface['name']}")
            if iface["mode"] == "access":
                want = {"mode": "access", "untagged_vlan": vlan_ids[iface["vlan"]], "tagged_vlans": []}
            else:
                want = {"mode": "tagged", "tagged_vlans": [vlan_ids[v] for v in iface["vlans"]],
                        "untagged_vlan": vlan_ids.get(iface.get("native_vlan"))}
            want["description"] = iface.get("description", "")
            obj.update(want)
            iface_ids[(dev["name"], iface["name"])] = obj

        for svi in dev.get("svis") or []:
            name = I.svi_name(dev["platform"], svi["vlan"])
            obj = _get_or_create(nb.dcim.interfaces, {"device_id": device.id, "name": name},
                                 {"device": device.id, "name": name, "type": "virtual"},
                                 log, f"interface {dev['name']} {name}")
            _get_or_create(nb.ipam.ip_addresses, {"address": svi["address"], "interface_id": obj.id},
                           {"address": svi["address"], "status": "active",
                            "assigned_object_type": "dcim.interface", "assigned_object_id": obj.id},
                           log, f"address {svi['address']} on {dev['name']} {name}")

    for (dev_a, if_a), (dev_b, if_b) in I.links(intent):
        a, b = iface_ids[(dev_a, if_a)], iface_ids[(dev_b, if_b)]
        a = nb.dcim.interfaces.get(a.id)
        if a.cable:
            continue
        nb.dcim.cables.create(
            a_terminations=[{"object_type": "dcim.interface", "object_id": a.id}],
            b_terminations=[{"object_type": "dcim.interface", "object_id": b.id}],
            status="connected",
        )
        log.append(f"created cable {dev_a} {if_a} <-> {dev_b} {if_b}")
    return log
