# Change validation pipeline

[![Validate](https://github.com/ashtc8/change-validation-pipeline/actions/workflows/validate.yml/badge.svg)](https://github.com/ashtc8/change-validation-pipeline/actions/workflows/validate.yml)

Automation makes it easy to push a bad change to every switch at once. This
pipeline makes a network change prove it's safe before it reaches hardware.

A change starts as data in NetBox. Ansible renders it into the exact configs for
my lab's Juniper EX2300 and Cisco 2960CX. Batfish analyzes those configs, a
Containerlab copy of the lab runs them, and a person approves the result. Only
the configs that were approved can be deployed.

Write-up and lab details: [hirejosh.org](https://hirejosh.org/projects/change-pipeline.html)

## How a change moves through it

```mermaid
flowchart LR
    NB[(NetBox)] -->|make pull| IN[intent/lab.yml<br/>reviewed in git]
    IN -->|Ansible + Jinja2| HW[Junos and IOS configs]
    IN -->|same intent| TW[cEOS configs<br/>for the twin]
    HW --> G1{{Gate 1<br/>Batfish}}
    TW --> G2{{Gate 2<br/>Containerlab twin}}
    G1 --> RP[Change report]
    G2 --> RP
    RP --> G3{{Gate 3<br/>human approval}}
    G3 -->|only the approved files| SW[EX2300 and 2960CX]
```

| Step | What happens | Command |
| --- | --- | --- |
| Model the intent | VLANs, switchports, gateways and cabling live in NetBox. Pulling writes them to `intent/lab.yml`, so every change is a reviewable diff. | `make pull` |
| Render | One intent produces Junos `set` commands for the EX2300, IOS config for the 2960CX, and cEOS configs plus a Containerlab topology for the twin. | `make render` |
| **Gate 1: Batfish** | Batfish parses the hardware configs and checks them (list below). A failed check stops the change. | `make check` |
| **Gate 2: twin** | Containerlab starts cEOS copies of both switches with a test host on every access port. The playbooks configure the twin, confirm every VLAN is forwarded where it should be, and ping between every host and gateway. | `make lab-up lab-test` |
| Change report | Plain-language summary of the change, gate results, and the exact config lines added or removed. | `make report` |
| **Gate 3: approval** | A person reads the report and types the change ID. The approval records a SHA-256 hash of each config. | `make approve` |
| Deploy | Pushes only configs whose hashes match the approval. Junos uses `commit confirmed 5`, so the switch rolls back on its own if the change cuts off management. Dry run unless `CONFIRM=yes`. | `make deploy` |

## What Batfish checks

| Check | Catches |
| --- | --- |
| Every config parses, no unrecognized lines | Typos and syntax the switch would reject |
| No undefined references | A port assigned to a VLAN that was never created |
| No duplicate IP addresses | Two gateways with the same address |
| Ports match the intent | Template bugs: the rendered config must say what NetBox says |
| Trunks agree on both ends | A VLAN or native VLAN set on one side of a trunk but not the other |
| Access VLANs reach their gateway | A port whose VLAN has no trunk path to the core switch that routes it |
| Gateways are up | An SVI with no active port carrying its VLAN |

Failure messages are written for the person approving the change, for example
naming the trunk and the missing VLAN rather than printing a stack trace.

## The example changes

`examples/` holds two versions of the same change, adding VLAN 40 for an IoT
device on the access switch:

- [`good-change.yml`](examples/good-change.yml) adds the VLAN, its gateway, the
  access port, and the VLAN on both ends of the trunk. It passes.
- [`bad-change.yml`](examples/bad-change.yml) forgets the core side of the
  trunk. The intent file is valid, so a simple schema check wouldn't notice,
  but the IoT port would be cut off from its gateway. Batfish blocks it.

Every push runs all three through the Batfish gate on GitHub Actions: the
current lab intent and the good change must pass, and the bad change must fail
for the right reasons. The workflow's summary page shows the change report for
each example.

The lab intent and the good change pass all 10 checks. This is what Batfish
reported for the bad change, from the first run on GitHub Actions:

```
Trunk ends disagree, so traffic will be dropped:
core-ex2300 ge-0/0/47 <-> access-2960cx GigabitEthernet0/9: VLAN [40] allowed only on the access-2960cx end

Some ports would be cut off from their gateway:
access-2960cx GigabitEthernet0/3 (VLAN 40) can't reach its gateway on core-ex2300: core-ex2300 ge-0/0/47 doesn't carry VLAN 40

Gateways that won't come up:
core-ex2300 irb.40 (VLAN 40) is down: no active port carries the VLAN
```

## Try it without a lab

You need Python 3.11+ and Docker.

```bash
python3 -m venv .venv && . .venv/bin/activate
make install
make test                    # intent model, NetBox mapping and gate logic, no Batfish
make batfish                 # start Batfish in Docker
make check                   # Gate 1 on the current lab intent
make check INTENT=examples/bad-change.yml BUILD=build/bad   # watch it get blocked
```

Rendered configs land in `build/hardware/`, the twin in `build/lab/`, and gate
results in `build/results/`.

## Run it in the lab

[docs/lab-setup.md](docs/lab-setup.md) covers the Proxmox VM, Docker,
Containerlab, the cEOS image, the NetBox API token, and switch access. After
that, a change runs like this:

```bash
make pull                    # NetBox -> intent/lab.yml; review with git diff
make pipeline                # fast checks, Batfish, twin test, change report
make approve                 # read the report, type the change ID
make deploy                  # dry run: diff on each switch
make deploy CONFIRM=yes      # apply
make lab-down
git commit -am "Add VLAN 40 for IoT"
```

## Layout

```
intent/lab.yml          current intent, pulled from NetBox
examples/               a good and a bad version of the same change
cvp/                    Python: intent model, NetBox sync, Batfish helpers, report and approval
filter_plugins/         exposes the intent model to Ansible templates
templates/              Junos, IOS and cEOS templates, Containerlab topology
playbooks/              render, twin deploy and verify, hardware deploy
checks/                 pytest: fast checks and the Batfish gate
.github/workflows/      runs the gates on every push
```

## Design choices

- **Batfish checks the hardware configs, not the twin's.** The configs Batfish
  approves are byte-for-byte the ones that get deployed. The twin runs the same
  intent on cEOS to test behavior (forwarding and reachability) that static
  analysis can't show.
- **The intent file is committed.** NetBox stays the source of truth, but a
  pulled snapshot in git gives every change a reviewable diff and lets CI run
  without access to the lab.
- **Templates own specific sections.** VLANs, switchports, SVIs and the
  hostname are managed; users, SSH and management settings on the switches are
  left alone. Changes are merged, not replaced.
- **Approval is tied to content.** Approving records hashes, so a config edited
  after approval won't deploy.
- **Validation is split on purpose.** `cvp/intent.py` only rejects malformed
  files. Whether the network would work is Batfish's job, which is why the bad
  example passes the schema check and fails the gate.

## Status

Version 0.1 handles VLAN provisioning end to end.

| Part | State |
| --- | --- |
| Intent model, rendering, change report, approval | Done, tested in CI |
| Batfish gate | Done, runs in CI on every push: 10 checks; the bad example is blocked by 3 |
| NetBox seed and pull | Done; tested against API-shaped data, first run against my NetBox next |
| Containerlab twin | Done; first run once the lab VM has Containerlab and cEOS |
| Hardware deploy | Written, with dry run, hash check and commit confirmed; not yet run on the switches |

Next: removing VLANs safely (pruning what the intent no longer lists), a
before-and-after Batfish comparison in the change report, and MCP servers so an
AI assistant can query NetBox, run Batfish and drive the twin, without the
ability to approve or deploy.

## License

MIT
