# Project Status

Last updated: 22 December 2026

This document distinguishes observed facts from planned work. It is not evidence that untested failover behaviour works.

## 1. Current operational state

### Radio server

| Item | Observed state |
|---|---|
| Host | Raspberry Pi 4, `radio-server` |
| Address | `192.0.2.12` |
| ser2net version | 4.6.4 |
| ser2net service | Enabled, active |
| radio-guard service | Enabled, inactive |
| TCP 6638 listener | Active on 0.0.0.0 |
| TCP 6639 listener | Active on 0.0.0.0 |
| nftables `inet radio_guard` | Present |
| Current firewall owner set | `192.0.2.24` |

Both radio listeners were observed owned by the running ser2net process.

The firewall currently permits the primary HA address and drops other source addresses for TCP ports 6638 and 6639.

### Radio ownership

The ownership controller and restricted primary/standby wrappers are installed.

The controller has been exercised for status and ownership operations in earlier setup work. Its live state must always be checked before any future action; do not assume the owner remains unchanged.

Runtime state is held in `/opt/radio-ownership/state.json`. It is deliberately excluded from Git.

### HA monitor

The monitor is implemented and is observation-only.

Its configured checks include:
- Gateway and local interface.
- Proxmox host.
- Primary HAOS host and HTTP endpoint.
- Zigbee2MQTT and OpenThread Border Router app state on both HAOS guests, through the HA states API.
- NAS host.
- Standby HAOS host and HTTP endpoint.
- Inadyn instance state on Proxmox and the NAS through the read-only probe agents.
- The Frigate Docker container on the NAS, as a single-instance service.
- The NextCloud Docker container and its `nextcloud-mariadb` database, as separate single-instance services.
- The shared Inadyn DDNS record.

The monitor has no failover, fencing, radio or VM-control actions enabled.

The monitor is deployed as `ha-ha-monitor.service`, running under the dedicated unprivileged `ha-monitor` account. The service is enabled at boot and configured to restart on failure. Its systemd unit applies capability, filesystem, device and privilege restrictions. On 1 December 2026, the service was observed running and all six monitored targets transitioned to HEALTHY. This verifies observation-only monitoring, not failover behaviour.

The standby HAOS host and the NPM, Home Assistant and Inadyn secondary sides are currently configured as expected stopped. While they remain stopped, the dashboard reports them as `STANDBY` rather than `UNHEALTHY`. An indeterminate probe is reported as `UNKNOWN`, not `STANDBY`, so an unreachable probe agent cannot disguise a change. Before promoting the standby, set those sides back to `expected_state: "running"` and remove `standby_ha` from `expected_stopped_hosts`.

The dashboard also reports observed infrastructure ownership:

- The Service ownership and health switchboard is the first panel, with VIP and RADIO pills showing observed ownership on the relevant rows. A compact Controller status panel at the bottom shows the controller's state, the last controller update, the last radio check and the monitor service. For control decisions, the controller's recorded owner remains authoritative when set; otherwise the active owner is inferred from the HA VIP and radio status only when both agree.
- Home Assistant shows Zigbee2MQTT and OTBR app checks as pills on the HA row. A running HA with either app stopped is `DEGRADED`, not `HEALTHY`, and the Host summary inherits that state. When a row is degraded, unhealthy or unknown, its health-line tooltip names the failing check (for example `Home Assistant=DEGRADED (OTBR=UNHEALTHY)` on the Host row).
- When `ha.controls_enabled` is `true`, the pills on the active HA side become start/stop buttons. A dialog shows the current state and one action button: Stop while running, Start while stopped. Stopping an app requires typing its name. Actions are limited to the active side, require a fresh radio owner that agrees with the HA VIP owner, and are written to `/var/lib/ha-resilience/control-audit.jsonl`. Host switching, failover and radio ownership changes remain unavailable.
- When `ha.auth_enabled` is `true`, the dashboard requires a local sign-in before any page or API request. One operator record is stored as a salted PBKDF2 hash in `/etc/ha-ha/auth.json`; sessions are in-process, the cookie is `HttpOnly`/`SameSite=Strict`, and controls require a per-session CSRF token. Sign-in fails closed if the credential file is missing, and `/api/status` stops exposing the per-process control token.
- When `ha.tls_enabled` is `true`, the dashboard serves HTTPS only, using a certificate and key under `/etc/ha-ha/tls`. `make-cert.py` creates a private CA and a server certificate with DNS and IP SAN entries; `install.sh` refuses to start with TLS enabled if the files are missing or unreadable by `ha-monitor`. Clients that do not trust the CA will show a certificate warning until it is installed. `ha-ha-certificate-renew.timer` checks daily and renews the server certificate within 30 days of expiry without replacing the CA.
- HA and NPM VIP ownership is inferred locally from ARP/neighbour MAC comparison, not from a control path. HA VIP ownership is shown as a `VIP` pill on the Home Assistant row: it sits left of the Primary column or right of the Secondary column according to the observed owner, with the VIP address and MAC in its tooltip. NPM VIP ownership is shown the same way on the Nginx Proxy Manager row, based only on which host answers locally for the VIP; it is observation-only and does not open the re-assert dialog. The radio owner is shown as a `RADIO` pill on the Host row. When ownership is unknown, stale, unreachable or inconsistent, the pill drops under the rocker as `VIP ?`/`RADIO ?` in a warning colour to flag the problem; a side that disagrees with the recorded owner shows `!` in the warning colour.
- The HA VIP is restored after an HA reboot by the `addons/vip-agent` add-on, which is exposed as a Home Assistant add-on repository via root `repository.yaml` (`https://github.com/marcuscps/ha-radio-server`; repository install slug `d1524961_vip_agent`), which asserts the configured `/32` on the host with `NET_ADMIN`/`NET_RAW` at boot and re-checks every 60 seconds. It asserts only when the host has the configured `owner_address` and removes the VIP if the host address does not match; a primary backup restored on the standby starts the add-on without moving the VIP. When it adds or restarts on the VIP, it sends gratuitous ARP with `arping` to update the network. Moving the VIP is a manual step after fencing. When controls are enabled, clicking the `VIP` pill on the Home Assistant row opens the guarded **Re-assert HA VIP** dialog, which sets the add-on's `address` and `owner_address` for the active side through the Supervisor options API and restarts it, auditing the request; the pill is clickable only when the action is eligible and its tooltip explains when it is unavailable.
- Radio ownership is published by the root `ha-radio-status.timer`, which runs `radio-ownerctl status --json` every 10 seconds and writes `/var/lib/ha-resilience/radio-status.json` for the unprivileged dashboard.
- No monitoring or repair path can acquire, release or transfer radio ownership, move the VIP to another host, or perform failover.

## 2. Host status

### Proxmox / Beelink

- Debian 12 / Proxmox VE.
- Primary HAOS VM 101 configured.
- Keepalived installed and enabled.
- Keepalived inactive because no election configuration has been installed.
- Restricted NAS-to-Proxmox fencing mechanism prepared.
- Actual VM fencing test not performed.

### NAS / TerraMaster

- Debian 13 / OMV.
- KVM/libvirt hosting standby HAOS.
- Standby HAOS domain `home-assistant`.
- Keepalived installed and enabled.
- Keepalived inactive because no election configuration has been installed.
- NFS export for the radio server configured.
- The secondary Nginx Proxy Manager runs as the Docker container `npm-secondary` on OMV using a macvlan network named `local-network`. It therefore uses the Docker sidecar VIP agent, which shares the `npm-secondary` network namespace; a host-level agent on OMV would not put the VIP in that macvlan interface. The installer runs on the OMV Docker host; the `npm-secondary` container needs no sudo, shell, systemd or image change.

### Raspberry Pi

- Debian 13.
- Git installed.
- NFS client installed.
- NFS share manually mounted and write-tested.
- Persistent NFS automount configuration outstanding.

## 3. Radio guard discrepancy — investigate

Observed on 1 December 2026:

- `radio-guard.service` is enabled but inactive.
- Its unit specifies `Type=oneshot` and `RemainAfterExit=yes`.
- ser2net declares `Requires=radio-guard.service` and `After=radio-guard.service`.
- systemd lists the guard as a dependency.
- No guard execution entries were found in the current boot journal.
- The guard's execution timestamps are empty.
- The nftables table `inet radio_guard` exists and contains `192.0.2.24`.
- Both ser2net listeners are currently active.

The reason for this discrepancy has not been established.

Do not attempt to resolve it by starting or restarting `radio-guard.service`. Its ExecStart script resets the recorded owner to null.

Any investigation or repair must first establish a safe maintenance procedure that preserves radio access and ownership integrity.

## 4. Git repository

Working tree:
- `/opt/radio-server`

Central bare repository:
- `/mnt/example-nfs/radio-server.git`

Remote:
- `nas`

The source repository is maintained on the `public-main` branch and published to GitHub. The NAS bare repository is also configured as a remote.

The `.gitignore` file excludes runtime state, lock files, credentials, generated files and logs. Environment-specific monitor configuration is not committed.

## 5. Implemented components

- [x] Primary HAOS VM on Proxmox.
- [x] Standby HAOS VM on NAS KVM/libvirt.
- [x] Independent Pi radio server.
- [x] ser2net configuration for two radio coordinators.
- [x] nftables radio ownership firewall.
- [x] Radio ownership controller.
- [x] Restricted primary and standby radio wrappers.
- [x] Manual radio recovery script.
- [x] Observation-only HA health monitor.
- [x] Generic HTTP, TCP and DNS service probes.
- [x] Home Assistant Zigbee2MQTT and OTBR app checks with a `DEGRADED` health state.
- [x] Confirmed active-side Zigbee2MQTT and OTBR start/stop controls, disabled by default and audited.
- [x] Local operator sign-in for the dashboard with salted password hashes, in-process sessions and CSRF-protected controls, disabled by default (implemented; deployment not yet verified).
- [x] Optional HTTPS on the dashboard with a private CA and SAN-checked server certificate, disabled by default (implemented; deployment not yet verified).
- [x] Daily systemd timer that renews the dashboard server certificate within 30 days of expiry while preserving the CA (implemented; deployment not yet verified).
- [x] Read-only host probe agent for Proxmox and NAS container, LXC, systemd, process and ping state.
- [x] Static dashboard assets with a service health and ownership view, read-only unless controls are enabled.
- [x] Read-only VIP ownership detection by ARP/neighbour MAC comparison.
- [x] HA VIP assertion add-on for the active guest plus guarded active-side **Re-assert HA VIP** dashboard action, disabled by default with controls and audited.
- [x] Read-only radio ownership status collector for the unprivileged dashboard.
- [x] Single-instance service rows for non-redundant services such as Frigate.
- [x] Configuration generator and non-disruptive `install.sh`.
- [x] NAS-to-Proxmox restricted fencing wrapper prepared.
- [x] NAS NFS export and Pi write test.
- [x] Git working repository and NAS bare repository.
- [x] Initial source/configuration copies.
- [x] Initial README, architecture and status documentation.

## 6. Outstanding work

### Immediate repository work

- [x] Establish the published GitHub repository on `public-main`.
- [x] Review repository contents for accidental publication of private configuration and credentials.
- [x] Add the observation-only HA monitor systemd service definition and deployment documentation.
- [ ] Continue reviewing installation and recovery documentation.
- [ ] Verify executable file modes and validate scripts without running disruptive actions.
- [ ] Configure persistent NFS automount safely.

### Radio server

- [ ] Investigate the radio-guard systemd discrepancy.
- [ ] Establish a safe, documented guard startup and recovery procedure.
- [ ] Verify radio ownership transitions under a planned test.
- [ ] Document safe manual recovery and failure cases.

### HA resilience

- [x] Deploy and verify the observation-only monitor service.
- [x] Install the probe agent on Proxmox and the NAS, restricted to the Pi's address.
- [ ] Deploy the updated dashboard assets, `install.sh`, VIP detection and radio status collector to the Pi.
- [ ] Install the HA long-lived token on the Pi as `/etc/ha-ha/ha_token`, owned `root:ha-monitor`, mode `0640`.
- [ ] Add the `frigate`, `nextcloud` and `nextcloud-mariadb` Docker targets to `/etc/ha-probe-agent/config.json` on the NAS and restart the agent.
- [ ] Verify observed HA and NPM VIP ownership against the live network.
- [ ] Verify the radio status collector reports the live recorded owner and firewall set.
- [ ] Design and review Keepalived election configuration.
- [ ] Implement guest-level fencing orchestration.
- [ ] Validate NAS-to-Proxmox fencing in a controlled maintenance window.
- [ ] Design safe standby promotion and radio ownership transfer.
- [ ] Design safe failback with 300-second primary stability.
- [ ] Deploy and verify the HA VIP agent add-on on the primary guest and confirm the VIP returns after an HA/HAOS reboot.
- [x] Implement the owner-guarded VIP agent for the NPM hosts (`scripts/host-vip-agent/`): native init services (systemd, OpenRC, SysV) and a Docker sidecar for the OMV-hosted secondary NPM container.
- [x] Deploy the owner-guarded Docker sidecar `npm-vip-agent` on OMV in the `npm-secondary` Compose stack with `VIP_OWNER_ADDRESS=10.0.10.21`. Verified it shares the macvlan namespace (`eth0` has `10.0.10.31`) and refuses to assert the VIP while the primary owns it. The NPM container's unguarded `post_start` VIP hook was removed; the host-level systemd agent is not used on OMV.
- [ ] Verify the primary NPM host still owns `10.0.10.11` and NPM is reachable after removing the secondary `post_start` hook. Deploy owner-guarded VIP persistence on the primary NPM host (native host agent if VM/LXC, Docker sidecar if containerized) with `owner_address` set to the primary's own address. Reboot-test both NPM hosts, then test the manual standby promotion after fencing the primary.
- [ ] Test split-brain prevention and failure scenarios.

## 7. Explicitly not tested or authorised

The following have not been approved for live execution:

- Stopping or force-stopping primary HAOS VM 101.
- Triggering a real HA failover.
- Triggering a real HA failback.
- Enabling Keepalived election.
- Enabling automatic guest orchestration.
- Transferring radio ownership during a live HA operation.
- Running radio recovery or guard initialisation as part of Git setup.

No automatic failover or failback should be enabled until the fencing and recovery design has been validated.

## 8. Operational priority

The immediate priority is to complete and verify the source repository without disturbing the active radio service.

The next priority is to resolve the radio guard startup discrepancy.

Only after those steps should work proceed to controlled fencing and HA failover testing.
