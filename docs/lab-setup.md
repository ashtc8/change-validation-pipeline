# Lab setup

Everything runs on one Linux VM on Proxmox. Batfish and the Containerlab twin
are containers; NetBox and the switches are reached over the network.

## 1. The VM

An Ubuntu Server 24.04 VM on Proxmox with:

- 4 vCPUs, 8 GB RAM (each cEOS node uses about 1.5 GB; Batfish wants 2 GB)
- 40 GB disk
- A network path to NetBox and to the switches' MGMT VLAN

## 2. Docker and Containerlab

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker "$USER"          # log out and back in afterwards
bash -c "$(curl -sL https://get.containerlab.dev)"
```

## 3. The cEOS image

cEOS is free but needs an Arista account.

1. Sign in at arista.com, open **Software Downloads**, then **cEOS-lab**.
2. Download the 64-bit image, for example `cEOS64-lab-4.33.2F.tar.xz`.
3. Import it and tag it so the topology finds it:

```bash
docker import cEOS64-lab-4.33.2F.tar.xz ceos:4.33.2F
docker tag ceos:4.33.2F ceos:latest
```

To pin a version instead of `latest`, run make with `CEOS_IMAGE=ceos:4.33.2F`.

## 4. This repo

```bash
sudo apt install -y python3-venv make git
git clone https://github.com/ashtc8/change-validation-pipeline.git
cd change-validation-pipeline
python3 -m venv .venv && . .venv/bin/activate
make install
make test
make batfish
make check
```

## 5. NetBox

1. In NetBox, create an API token (user menu, **API Tokens**). Seeding needs
   write access; pulling only needs read.
2. Export it for this shell:

   ```bash
   export NETBOX_URL=https://netbox.lab.example   # your NetBox address
   export NETBOX_TOKEN=...                         # paste the token
   export NETBOX_INSECURE=1                        # only if NetBox uses a self-signed certificate
   ```

3. **Before seeding, edit `intent/lab.yml` to match the real cabling:** the
   ports the Proxmox hosts use, the trunk ports between the switches, and the
   VLAN IDs and addresses you want.
4. Load it into NetBox, then pull it back. The pull should match what you
   seeded, so `git diff` shows no meaningful change:

   ```bash
   make seed
   make pull
   git diff intent/lab.yml
   ```

From now on, make changes in NetBox and run `make pull`.

## 6. The twin

```bash
make lab-up          # starts cEOS twins of both switches plus test hosts
make lab-test        # configures the twins and runs the checks
make lab-down
```

`containerlab` needs root, so `make lab-up` uses `sudo` (override with
`CLAB=containerlab` if your user is in the `clab_admins` group). `make lab-test`
uses `docker exec`, so your user must be in the `docker` group.

## 7. The switches

Only when you're ready to deploy for real.

- **EX2300:** enable NETCONF over SSH: `set system services netconf ssh`
- **2960CX:** SSH enabled, a user with privilege 15 (or enable).
- The switches must be reachable on the MGMT SVI addresses in the intent (see
  `build/hardware/inventory.yml` after `make render`).

```bash
export CVP_SWITCH_USER=netadmin
make report && make approve
make deploy                # dry run: prints the diff on each switch
make deploy CONFIRM=yes    # asks for the switch password, then applies
```

The deploy merges the managed sections (VLANs, switchports, SVIs, hostname).
On the EX2300 it uses `commit confirmed 5`: if the switch stops answering after
the change, it rolls back on its own within five minutes.
