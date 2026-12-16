"""Batfish gate: checks the rendered hardware configs before anything is deployed.

These run against build/batfish (a Batfish snapshot made by playbooks/render.yml)
and need a Batfish service, for example:

    docker run -d -p 9996:9996 batfish/batfish

Each failure message says what is wrong in network terms, because the person
approving the change reads it.
"""

from __future__ import annotations

import csv
import os
from collections import deque

import pytest

from cvp import intent as I
from cvp.batfish import SWITCHPORT_PROPERTIES, Model

pytestmark = pytest.mark.batfish


@pytest.fixture(scope="session")
def bf(build_dir):
    from pybatfish.client.session import Session

    snapshot = build_dir / "batfish"
    if not (snapshot / "configs").is_dir():
        pytest.exit(f"No Batfish snapshot at {snapshot}. Run `make render` first.", returncode=2)
    session = Session(host=os.environ.get("BATFISH_HOST", "localhost"))
    session.set_network("cvp")
    session.init_snapshot(str(snapshot), name=os.environ.get("CVP_SNAPSHOT", "candidate"), overwrite=True)
    return session


@pytest.fixture(scope="session")
def model(bf, intent, build_dir):
    frame = bf.q.interfaceProperties(properties=SWITCHPORT_PROPERTIES).answer().frame()
    # Keep a copy of what Batfish saw, so a reviewer can check it.
    results = build_dir / "results"
    results.mkdir(parents=True, exist_ok=True)
    frame.to_csv(results / "batfish-interfaces.csv", index=False, quoting=csv.QUOTE_MINIMAL)
    return Model(frame.to_dict("records"), intent)


def rows(answer_frame):
    return answer_frame.to_dict("records")


# --- Does Batfish understand the configs? -----------------------------------

def test_every_config_parses(bf):
    problems = [
        f"{r['File_Name']}: {r['Status']}"
        for r in rows(bf.q.fileParseStatus().answer().frame())
        if r["Status"] != "PASSED"
    ]
    assert not problems, "Batfish could not fully parse:\n" + "\n".join(problems)


def test_every_device_is_modeled(bf, intent):
    nodes = {str(n).lower() for n in bf.q.nodeProperties().answer().frame()["Node"]}
    missing = [d["name"] for d in intent["devices"] if d["name"].lower() not in nodes]
    assert not missing, f"No Batfish model for: {', '.join(missing)}"


def test_no_unrecognized_lines(bf):
    """Unrecognized syntax usually means a typo the switch would reject too.
    Lines Batfish recognizes but doesn't model are reported, not failed."""
    unrecognized, unmodeled = [], []
    for r in rows(bf.q.parseWarning().answer().frame()):
        line = f"{r['Filename']} line {r['Line']}: {str(r['Text']).strip()}"
        comment = str(r.get("Comment") or "")
        (unrecognized if not comment or "unrecognized" in comment.lower() else unmodeled).append(f"{line} ({comment})")
    for line in unmodeled:
        print(f"note: not modeled by Batfish: {line}")
    assert not unrecognized, "Lines Batfish didn't recognize:\n" + "\n".join(unrecognized)


def test_no_conversion_errors(bf):
    errors = [
        f"{r.get('Nodes')}: {r['Type']}: {r['Details']}"
        for r in rows(bf.q.initIssues().answer().frame())
        if "error" in str(r["Type"]).lower()
    ]
    assert not errors, "Batfish hit errors building the model:\n" + "\n".join(errors)


def test_no_undefined_references(bf):
    refs = [
        f"{r['File_Name']}: {r['Struct_Type']} {r['Ref_Name']} used as {r['Context']} but never defined"
        for r in rows(bf.q.undefinedReferences().answer().frame())
    ]
    assert not refs, "Configs reference things that don't exist:\n" + "\n".join(refs)


def test_no_duplicate_ip_addresses(bf):
    dupes = [
        f"{r['IP']} on {r['Node']} {r['Interface']}"
        for r in rows(bf.q.ipOwners(duplicatesOnly=True).answer().frame())
    ]
    assert not dupes, "The same address is configured more than once:\n" + "\n".join(dupes)


# --- Do the configs say what the intent says? -------------------------------

def test_ports_match_intent(model, intent):
    """Guards against template bugs: what Batfish parsed must equal the intent."""
    problems = []
    for dev in intent["devices"]:
        for iface in dev.get("interfaces") or []:
            port = model.port(dev["name"], iface["name"])
            where = f"{dev['name']} {iface['name']}"
            if port is None:
                problems.append(f"{where}: missing from the config")
            elif iface["mode"] == "access":
                if port.mode != "ACCESS" or port.access_vlan != iface["vlan"]:
                    problems.append(f"{where}: intent is access VLAN {iface['vlan']}, config is {port.describe()}")
            else:
                want = set(I.trunk_members(iface))
                if port.mode != "TRUNK" or port.allowed != want:
                    problems.append(f"{where}: intent is trunk carrying {sorted(want)}, config is {port.describe()}")
                elif "native_vlan" in iface and port.native != iface["native_vlan"]:
                    problems.append(f"{where}: intent native VLAN {iface['native_vlan']}, config native {port.native}")
    assert not problems, "Rendered configs don't match the intent:\n" + "\n".join(problems)


# --- Will the network work? ---------------------------------------------------

def test_trunks_agree_on_both_ends(model, intent):
    problems = []
    for (dev_a, if_a), (dev_b, if_b) in I.links(intent):
        a, b = model.port(dev_a, if_a), model.port(dev_b, if_b)
        if a is None or b is None or "TRUNK" not in (a.mode, b.mode):
            continue
        where = f"{dev_a} {if_a} <-> {dev_b} {if_b}"
        if a.mode != b.mode:
            problems.append(f"{where}: one end is a trunk, the other is {b.describe() if a.mode == 'TRUNK' else a.describe()}")
            continue
        only_a, only_b = a.allowed - b.allowed, b.allowed - a.allowed
        if only_a:
            problems.append(f"{where}: VLAN {sorted(only_a)} allowed only on the {dev_a} end")
        if only_b:
            problems.append(f"{where}: VLAN {sorted(only_b)} allowed only on the {dev_b} end")
        if a.native != b.native:
            problems.append(f"{where}: native VLAN mismatch ({a.native} vs {b.native})")
    assert not problems, "Trunk ends disagree, so traffic will be dropped:\n" + "\n".join(problems)


def test_access_vlans_reach_their_gateway(model, intent):
    """Every access port's VLAN needs a layer-2 path, over trunks that carry it
    on both ends, to the core switch that routes for it."""
    neighbors: dict[str, list[tuple[str, str, str]]] = {}
    for (dev_a, if_a), (dev_b, if_b) in I.links(intent):
        neighbors.setdefault(dev_a, []).append((if_a, dev_b, if_b))
        neighbors.setdefault(dev_b, []).append((if_b, dev_a, if_a))

    gateways: dict[int, str] = {}
    for dev in intent["devices"]:
        if I.routes(dev):
            for svi in dev.get("svis") or []:
                gateways[svi["vlan"]] = dev["name"]

    problems = []
    for dev in intent["devices"]:
        for iface in dev.get("interfaces") or []:
            port = model.port(dev["name"], iface["name"])
            if not port or port.mode != "ACCESS" or port.access_vlan not in gateways:
                continue
            vid, target = port.access_vlan, gateways[port.access_vlan]
            seen, queue, blocked = {dev["name"]}, deque([dev["name"]]), []
            while queue:
                node = queue.popleft()
                for local_if, peer, peer_if in neighbors.get(node, []):
                    if peer in seen:
                        continue
                    if model.carries(node, local_if, vid) and model.carries(peer, peer_if, vid):
                        seen.add(peer)
                        queue.append(peer)
                    else:
                        missing = [f"{n} {i}" for n, i in ((node, local_if), (peer, peer_if)) if not model.carries(n, i, vid)]
                        blocked.append(f"{' and '.join(missing)} doesn't carry VLAN {vid}")
            if target not in seen:
                why = "; ".join(blocked) or "no trunk path"
                problems.append(f"{dev['name']} {iface['name']} (VLAN {vid}) can't reach its gateway on {target}: {why}")
    assert not problems, "Some ports would be cut off from their gateway:\n" + "\n".join(problems)


def test_gateways_are_up(model, intent):
    """A gateway SVI is only up if some active port carries its VLAN."""
    problems = []
    for dev in intent["devices"]:
        if not I.routes(dev):
            continue
        for svi in dev.get("svis") or []:
            port = model.svi(dev["name"], svi["vlan"])
            if port is None:
                problems.append(f"{dev['name']}: no gateway interface for VLAN {svi['vlan']}")
            elif not port.active:
                problems.append(f"{dev['name']} {port.name} (VLAN {svi['vlan']}) is down: no active port carries the VLAN")
    assert not problems, "Gateways that won't come up:\n" + "\n".join(problems)
