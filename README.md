# Home Assistant Resilience and Radio Server

This repository contains the source code, configuration templates and operational documentation for a Home Assistant resilience project.

It covers:

- Primary Home Assistant OS (HAOS) on Proxmox.
- Standby HAOS on a TerraMaster NAS running Debian/OMV with KVM/libvirt.
- An independent Raspberry Pi radio server providing network access to two USB radio coordinators.
- Radio ownership control and firewall enforcement.
- An observation-only HA health monitor.
- A Git-based source and configuration management workflow.

## Current status

The radio server and its ownership-control components are operational.

The HA monitor is observation-only. Automatic HA failover and failback are not yet implemented or authorised for live testing.

See [STATUS.md](STATUS.md) for the verified state and outstanding work.

## Repository layout

| Path | Purpose |
|---|---|
| `scripts/ha-ha/` | HA health monitoring and resilience controller |
| `scripts/ha-ha/dashboard/` | Static dashboard assets (HTML, CSS, ES modules) |
| `scripts/radio-server/` | Radio ownership and recovery scripts |
| `scripts/agent/` | Read-only host probe agent for Proxmox and the NAS |
| `scripts/host-vip-agent/` | Owner-guarded VIP agent for the NPM hosts (native service for systemd/OpenRC/SysV init, or Docker sidecar) |
| `scripts/config/` | Configuration generator |
| `install.sh` | Build from `DEFS.json` and install on the radio server |
| `repository.yaml` | Home Assistant add-on repository metadata for `addons/vip-agent` |
| `config/DEFS.example.json` | Safe example definitions |
| `config/templates/` | Parameterised configuration templates |
| `config/agent/` | Example host probe agent configurations |
| `config/radio-server/` | Static firewall configuration |
| `config/DEFS.json` | Local definitions; excluded from Git |
| `config/generated/` | Generated output; excluded from Git |
| `systemd/agent/` | Host probe agent systemd unit |
| `systemd/host-vip-agent/` | Native host VIP agent systemd unit |
| `systemd/radio-server/` | Systemd unit and drop-in files |
| `docs/` | Architecture and operational documentation |
| `docs/archive/` | Historical script versions |

## Configuration generation

Copy `config/DEFS.example.json` to `config/DEFS.json` and replace the example values with your actual network addresses, service endpoints, radio ports, USB serial device paths and the shared Inadyn DDNS name.

Generate configurations with `python3 scripts/config/generate.py`.

The generator validates definitions and writes seven files under `config/generated/`. It refuses example serial paths and hostnames and will not overwrite existing output. It does not install, deploy, apply or restart anything. Review generated files before any separately authorised deployment.

The optional `endpoints.dashboard_clients` value is a comma-separated list of IPv4 addresses or CIDRs allowed to reach the dashboard on port 8080. It defaults to the two NPM addresses. Add a management workstation or subnet if you open the dashboard directly instead of through NPM.

On the radio server, `sudo ./install.sh` builds from `config/DEFS.json` and installs the dashboard, monitor, generated configuration, radio scripts and systemd units. It restarts only the HA dashboard services. Radio-side files are installed but not activated: `install.sh` never restarts ser2net or radio-guard and never runs `radio-guard-init`, because that resets the recorded radio owner.

The generated HA monitor configuration contains a `services` list. A service may define a `primary` side, a `secondary` side, or only one of them, each with a probe of type `http`, `tcp`, `dns` or `agent`. A side that is normally stopped can set `"expected_state": "stopped"`; a failed probe is then reported as `STANDBY` rather than `UNHEALTHY`. Hosts that are normally stopped are listed in `expected_stopped_hosts`. The repository template defines Nginx Proxy Manager, Home Assistant, Inadyn instance checks through the host probe agents, and a separate shared Inadyn DDNS record check. The standby host and secondary service sides are marked as expected stopped; edit the generated configuration if your environment exposes different endpoints or when a standby is promoted. A missing or empty `services` list is a configuration error: the monitor and dashboard do not fall back to a built-in service set.

The `agent` probe queries a read-only agent on Proxmox or the NAS. Install it on those hosts with `scripts/agent/install-agent.sh --config FILE`, using `config/agent/proxmox.example.json` or `config/agent/nas.example.json` as a starting point. Restrict the agent port to the Pi's address with the host firewall. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the agent's target types and security model.

The NPM VIP can be kept asserted across reboots with the same owner-address guard as the HA VIP add-on. Choose the form that matches where the NPM interface lives:

- **Native host service** (NPM in a VM, LXC or bare-metal host with systemd, OpenRC or SysV init):

  ```sh
  sudo ./scripts/host-vip-agent/install-vip-agent.sh \
    --address 192.0.2.11/32 --owner-address 192.0.2.21
  ```

- **Docker sidecar** (NPM runs as a Docker container, such as the secondary NPM container on OpenMediaVault). Run this on the **Docker host** (OMV), not inside the NPM container; the container itself needs no sudo, shell or systemd:

  ```sh
  sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh \
    --container nginx-proxy-manager \
    --address 192.0.2.11/32 --owner-address 192.0.2.21
  ```

  The sidecar is a separate container that shares the NPM container's network namespace and has only `NET_ADMIN` and `NET_RAW`. Remove any old in-container VIP mechanism first, such as a Compose `post_start` hook that unconditionally adds the VIP: it bypasses the owner guard and conflicts with the sidecar. Do not use the host installer on OMV when the NPM container is on a macvlan/ipvlan network: the OMV host does not own the container's NPM address, so a host-level agent cannot assert the container's VIP. Add the sidecar to NPM's Compose project using `scripts/host-vip-agent/docker-compose.example.yml` (`network_mode: "service:<npm-service>"`) so the sidecar is recreated whenever the NPM container is. The standalone Docker installer cannot attach a sidecar while the target container is stopped; for the intentionally stopped secondary NPM, add the sidecar to its Compose stack with the primary's `owner_address` while the primary owns the VIP.

`owner-address` is the intended owner host's/container's own address, not the VIP. The agent adds the VIP only when it is missing, sends gratuitous ARP, and removes the VIP if `owner_address` is not present in its network namespace. Install it on both NPM hosts: configure the standby with the primary's address while the primary is intended owner, so it will not assert the VIP. Moving the VIP is manual: fence the old NPM host, reconfigure the new owner with its own address, and keep the old host fenced or reconfigure its owner address before it returns. Native requirements are `iproute2` and `iputils-arping`; the Docker image includes them. See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for deployment details, including the macvlan versus bridge distinction and the Compose alternative.

The dashboard is read-only by default. Setting `ha.controls_enabled` to `true` turns the Zigbee2MQTT and OTBR pills on the active HA side into confirmed start/stop controls. The control token must belong to a Home Assistant admin user, and every action is audited. This does not enable host switching, failover, or radio ownership changes.

Dashboard sign-in is opt-in. Create the operator password with `sudo python3 scripts/ha-ha/set-password.py`, then set `ha.auth_enabled` to `true` and reinstall. When enabled, the dashboard requires a local session for every page and API request, and control requests also require a per-session CSRF token. If the credential file is missing or invalid, sign-in fails closed rather than falling back to unauthenticated access. Network access restriction by nftables remains the outer boundary.

HTTPS is also opt-in. Create a private CA and server certificate with `sudo python3 scripts/ha-ha/make-cert.py --ip 192.0.2.12`, set `ha.tls_enabled` to `true`, set `ha.cookie_secure` to `true`, and reinstall. The helper writes `/etc/ha-ha/tls/ca.crt`, `server.crt` and `server.key`. Clients that do not trust `ca.crt` will show a certificate warning, but the connection is still encrypted. The dashboard serves HTTPS on the same port; plain HTTP is no longer accepted. The certificate must include every DNS name or IP address you use to reach the dashboard, so pass additional `--host` or `--ip` values when needed. If you front the dashboard with a TLS reverse proxy instead, leave `ha.tls_enabled` false and set `ha.cookie_secure` to `true`.

When local TLS is enabled, `install.sh` also enables `ha-ha-certificate-renew.timer`. It checks daily and renews the server certificate once it has less than 30 days left. Renewal reuses the existing private CA, so clients that trust `ca.crt` do not need to change anything. This is a systemd timer rather than cron so the renewal shares the existing service logging and restart controls. If the certificate was created before renewal support existed, the first renewal reads its names and records them for later.

The local definitions file and generated output are excluded from Git.

## Important safety rules

1. Never allow both HAOS instances to control the radios simultaneously.
2. Never promote the standby HAOS instance unless the primary guest has been positively fenced.
3. Radio fencing alone does not prove that the old HAOS instance is stopped.
4. If fencing cannot be confirmed, do not promote the standby.
5. Do not run `radio-guard-init` casually: it resets the recorded radio owner to `null`.
6. Do not run recovery, takeover or VM-control commands as routine installation steps.
7. Keep runtime state, locks, logs and private keys outside Git.
8. Keep the live radio services independent of the NAS Git repository.

Prefer an outage over split-brain operation.

## Licence

This project is licensed under the MIT License. See [LICENSE](LICENSE).

## Contributing

Contribution guidelines, including configuration sanitisation and safety requirements, are in [CONTRIBUTING.md](CONTRIBUTING.md).

## Git workflow

The working repository is `/opt/radio-server` on the Raspberry Pi.

The central bare repository is on the NAS at:

`/mnt/example-nfs/radio-server.git`

The remote is named `nas`.

Git is for source control and recovery documentation. The live services must not depend on the NAS being available.

## Changes and deployment

Changes should be made in the Git working tree, reviewed, validated and committed before any deployment.

Do not deploy configuration changes directly from the repository without reviewing their effect on the running system.

See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [STATUS.md](STATUS.md).
