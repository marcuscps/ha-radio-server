# System Architecture

## 1. Purpose

The system is designed to provide resilience for Home Assistant while maintaining exclusive access to two USB radio coordinators.

The design separates three responsibilities:

- HA availability and primary/standby orchestration.
- Radio ownership and access control.
- Independent monitoring and fencing authority.

The Raspberry Pi radio server is independent of both HA hosts.

## 2. Network

LAN: `192.0.2.0/24`

| Component | Address |
|---|---|
| Router / gateway | `192.0.2.1` |
| Radio server (Raspberry Pi) | `192.0.2.12` |
| HA virtual IP (planned) | `192.0.2.14` |
| Proxmox / Beelink | `192.0.2.20` |
| Primary HAOS | `192.0.2.24` |
| NAS / OMV | `192.0.2.30` |
| Standby HAOS | `192.0.2.34` |

The HA virtual IP is intended to exist inside the active HAOS guest, not on either hypervisor.

The two Nginx Proxy Manager endpoints are configured separately as `endpoints.primary_npm` and `endpoints.secondary_npm`. The example values are `192.0.2.21` and `192.0.2.31`. Set them to the actual NPM addresses; they may be the Proxmox and NAS host addresses or separate service addresses.

Original client source addresses should be preserved. The design does not rely on SNAT or DNAT to access the radio server.

## 3. Primary HA host

Hardware: Beelink SEi12, Intel i5-12450H, 16 GB RAM, 1 TB SSD.

Software: Debian 12 and Proxmox VE.

Primary HAOS:
- VM ID: `101`
- Address: `192.0.2.24`
- 2 virtual CPU cores
- 8 GB RAM
- 80 GB local-lvm disk
- QEMU Guest Agent enabled
- VM configured to start at host boot

Keepalived is installed but has no active election configuration.

## 4. Standby HA host

Hardware: TerraMaster F4-425 Plus.

Software: Debian 13, OpenMediaVault and native KVM/libvirt.

The NAS remains an OMV host; it is not running Proxmox.

Standby HAOS:
- libvirt domain: `home-assistant`
- Address: `192.0.2.34`
- Network: `br0`

Keepalived is installed but has no active election configuration.

The NAS also hosts the central bare Git repository through an NFS export.

## 5. Radio server

Hardware: Raspberry Pi 4.

Address: `192.0.2.12`.

The Pi is independent of both HA hosts and provides network access to two USB serial devices through ser2net.

### Radio endpoints

| Radio | TCP port | Serial speed |
|---|---:|---:|
| Nabu Casa SkyConnect | 6638 | 115200 |
| Home Assistant Connect ZBT-1 | 6639 | 460800 |

Both endpoints listen on `0.0.0.0`.

The active configuration is `/etc/ser2net.yaml`. The systemd service obtains its configuration path from `/etc/default/ser2net`.

Installed ser2net version: 4.6.4.

### Firewall

The firewall is implemented by the nftables table `inet radio_guard`.

It contains:
- An IPv4 set named `ha_owners`.
- An accept rule for ports 6638 and 6639 from addresses in that set.
- A subsequent drop rule for those ports from all other source addresses.

The currently observed set contains `192.0.2.24`.

The active firewall configuration is `/etc/radio-guard.nft`.

`/etc/nftables.conf` is also retained as a separate system configuration file. Do not assume it is the source of the radio ownership rules.

### Radio ownership controller

Active scripts:

- `/usr/local/sbin/radio-ownerctl`
- `/usr/local/sbin/radio-owner-primary`
- `/usr/local/sbin/radio-owner-standby`
- `/usr/local/sbin/radio-guard-init`
- `/usr/local/sbin/radio-guard-recover`

The ownership controller maintains runtime state under `/opt/radio-ownership`.

Runtime files include:
- `state.json`
- `controller.lock`

These are not source files and must not be committed to Git.

The controller uses nftables, active TCP session inspection and systemd service controls to manage radio access.

The controller is designed to fence existing sessions before granting access to a new owner. Failure to establish safe fencing must not result in granting ownership.

The recovery script is a deliberate manual operation, not a routine deployment action.

## 6. Radio guard startup dependency

The systemd unit `/etc/systemd/system/radio-guard.service` is a oneshot service with `RemainAfterExit=yes`.

The ser2net drop-in `/etc/systemd/system/ser2net.service.d/radio-guard.conf` declares:

- `Requires=radio-guard.service`
- `After=radio-guard.service`

Both units are enabled.

An inconsistency was observed on 1 December 2026:
- The firewall table was loaded and contained the primary HA address.
- Both ser2net listeners were active.
- `radio-guard.service` was reported inactive.
- No guard execution entries were found in the current boot journal.
- Its systemd execution timestamps were empty.

This discrepancy is unresolved. Do not assume the guard startup dependency is functioning correctly merely because the firewall table currently exists.

Do not start or restart the guard as an investigative step: its initialisation script resets the recorded owner to `null`.

## 7. HA monitoring

The Pi hosts an observation-only monitor.

Source:
- `/opt/ha-ha/monitor.py`

Configuration:
- `/opt/ha-ha/config.json`

It monitors:
- The local network interface.
- The gateway.
- Proxmox and the NAS.
- Primary and standby HAOS host reachability.
- A configurable list of services, each with a primary and secondary side.

The service list is data-driven. Each side declares a probe of type `http`, `tcp` or `dns`:

| Service | Primary probe | Secondary probe |
|---|---|---|
| NginX Proxy Manager | HTTP on Proxmox port 81 | HTTP on NAS port 81 |
| Home Assistant | HTTP on primary HAOS port 8123 | HTTP on standby HAOS port 8123 |
| Inadyn | DNS resolution of `ha.bonitoes.xyz` | Not independently probed |

A `dns` probe can optionally include an `expect` address; when present, the record must resolve to that address. Without it, successful resolution is treated as healthy.

Each service side can also declare `expected_state`:

- `"running"` (default) — a failed probe is `UNHEALTHY`.
- `"stopped"` — the side is normally stopped, so a failed or indeterminate probe is reported as `STANDBY` instead of `UNHEALTHY`. If the probe succeeds, the side is reported as `HEALTHY`.

Host targets use the same idea through the optional `expected_stopped_hosts` list, which names entries in `targets` that are normally stopped. In the current topology the standby HAOS host is listed there, together with the NPM and Home Assistant secondary sides. When those instances are promoted, remove `expected_state` (or set it to `"running"`) and remove the host from `expected_stopped_hosts` so that a missing probe becomes a real fault.

The `services` list is required and must be non-empty. There is no built-in fallback: a configuration without services is rejected rather than silently monitoring less than intended.

Inadyn runs as an LXC on Proxmox and as a Docker container on the NAS. Both instances use the same configuration and maintain the same `ha.bonitoes.xyz` record, and they do not listen on a port. The monitor therefore performs one shared DNS check rather than pretending to distinguish the two instances. This verifies the observable result of the service; it does not prove that either daemon is running when the record is unchanged. For independent per-instance health, give each instance its own DDNS record or a small HTTP/TCP health endpoint and split the service into two probed sides. A `tcp` or `http` probe can be substituted in configuration if a management endpoint is added later.

Current configuration includes:
- 5-second monitoring interval.
- 3 consecutive failures before unhealthy state.
- 30 seconds of successful recovery probes before healthy state.
- 300 seconds of primary stability before the failback stability threshold is considered reached.

The monitor does not perform failover, fencing, radio ownership changes or VM control.

### Deployment

The monitor runs as the systemd service `ha-ha-monitor.service`.

- Unit source: `systemd/ha-ha/ha-ha-monitor.service`.
- Live unit: `/etc/systemd/system/ha-ha-monitor.service`.
- Runtime script: `/opt/ha-ha/monitor.py`.
- Runtime configuration: `/opt/ha-ha/config.json` (excluded from Git because it contains environment-specific values).
- Dedicated unprivileged account: `ha-monitor`.
- The account has read-only access to the monitor script and configuration.
- The systemd unit applies filesystem, device, capability and privilege restrictions.
- The service is enabled at boot and configured to restart on failure.

The service was observed running, and all six monitored targets transitioned to HEALTHY during the deployment check on 1 December 2026. This confirms monitoring operation only; it does not validate failover or fencing.

The dashboard runs as `ha-ha-web.service`:

- Unit source: rendered from `config/templates/ha-ha/ha-ha-web.service`; installed as `/etc/systemd/system/ha-ha-web.service`.
- Runtime script: `/opt/ha-ha/web.py`.
- Static assets: `scripts/ha-ha/dashboard/` deployed as `/opt/ha-ha/dashboard/`.
- Dashboard firewall source: rendered from `config/templates/ha-ha/ha-dashboard.nft`; installed as `/etc/ha-dashboard.nft`.
- The page loads only same-origin HTML, CSS and ES modules. The Content-Security-Policy disallows inline scripts and styles.
- `POST` is rejected with HTTP 405; the service cannot switch or control infrastructure.

Useful operational commands:

```bash
sudo systemctl status ha-ha-monitor.service
sudo systemctl is-enabled ha-ha-monitor.service
sudo journalctl -u ha-ha-monitor.service -n 50 --no-pager
```

## 8. Intended failover design

The intended architecture is:

1. The Pi independently monitors the HA hosts and their availability.
2. The hypervisors participate in an election using Keepalived.
3. The old HAOS guest must be positively fenced before standby promotion.
4. The standby HAOS guest may then be promoted.
5. The HA virtual IP must be managed inside the active HAOS guest.
6. Radio access must be transferred exclusively to the active HAOS instance.
7. Failback must require the primary to remain stable for at least 300 seconds.
8. The former active instance must be safely fenced before ownership is transferred back.

The intended election and orchestration mechanisms are not yet fully implemented.

Keepalived alone does not provide guest-level fencing or safely manage the HA virtual IP inside a guest.

## 9. Fencing

A restricted SSH mechanism has been prepared for the NAS to request fencing of the primary HAOS VM on Proxmox.

The command is restricted to a specific source address and command wrapper.

The wrapper attempts graceful shutdown and then force-stops the VM if necessary, verifying the result.

The mechanism has not been validated by actually stopping the primary VM. It must not be invoked without explicit approval and a planned maintenance/test window.

Radio fencing and HA guest fencing are separate safety requirements.

## 10. Storage and Git

The Pi working repository:

`/opt/radio-server`

The NAS NFS export:

`NAS_HOST:/export/example`

Pi mount point:

`/mnt/example-nfs`

Central bare repository:

`/mnt/example-nfs/radio-server.git`

The NFS mount was manually mounted and write-tested. Persistent automount configuration remains outstanding.

The live radio service must continue operating if the NAS or NFS mount is unavailable. Do not place active runtime scripts, locks or state files on NFS.

## 11. Design principles

- Avoid split brain.
- Preserve original client addresses.
- Keep the radio server independent.
- Require positive fencing before promotion.
- Fail closed when ownership cannot be established safely.
- Keep runtime state separate from version-controlled source.
- Make deployment explicit and reversible.
- Prefer an outage over unsafe concurrent operation.
