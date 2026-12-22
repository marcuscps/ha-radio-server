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
| NPM virtual IP | `192.0.2.11` |
| Radio server (Raspberry Pi) | `192.0.2.12` |
| HA virtual IP | `192.0.2.14` |
| Proxmox / Beelink | `192.0.2.20` |
| Primary NPM | `192.0.2.21` |
| Primary HAOS | `192.0.2.24` |
| NAS / OMV | `192.0.2.30` |
| Secondary NPM | `192.0.2.31` |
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

The service list is data-driven. Each side declares a probe of type `http`, `tcp`, `dns`, `agent` or `ha_entity`:

| Service | Primary probe | Secondary probe |
|---|---|---|
| NginX Proxy Manager | HTTP on Proxmox port 81 | HTTP on NAS port 81 |
| Home Assistant | HTTP on primary HAOS port 8123 | HTTP on standby HAOS port 8123 |
| Inadyn | Agent: Proxmox LXC `inadyn` | Agent: NAS Docker `inadyn-secondary` (expected stopped) |
| Inadyn DDNS record | DNS resolution of `ha.bonitoes.xyz` | Not probed |

A `dns` probe can optionally include an `expect` address; when present, the record must resolve to that address. Without it, successful resolution is treated as healthy.

Each service side can also declare `expected_state`:

- `"running"` (default) — a failed probe is `UNHEALTHY`.
- `"stopped"` — the side is normally stopped, so a failed probe is reported as `STANDBY` instead of `UNHEALTHY`. If the probe succeeds, the side is reported as `HEALTHY`. An indeterminate probe is reported as `UNKNOWN`, so a broken probe never disguises an unexpected change as a normal standby.

Host targets use the same idea through the optional `expected_stopped_hosts` list, which names entries in `targets` that are normally stopped. In the current topology the standby HAOS host is listed there, while the NPM, Home Assistant and Inadyn secondary service sides set `expected_state: "stopped"`. When those instances are promoted, remove `expected_state` (or set it to `"running"`) and remove the host from `expected_stopped_hosts` so that a missing probe becomes a real fault.

A service can also declare a `checks` list for sub-components that share the service's host. Home Assistant uses this for the two radio apps:

```json
"checks": [
  {
    "id": "zigbee2mqtt",
    "label": "Z2M",
    "control": {
      "adapter": "ha_addon",
      "addon": "45df7312_zigbee2mqtt"
    },
    "primary": {"probe": {
      "type": "ha_entity",
      "address": "192.0.2.24",
      "port": 8123,
      "entity": "binary_sensor.zigbee2mqtt_running",
      "token_file": "/etc/ha-ha/ha_token"
    }},
    "secondary": {"probe": {
      "type": "ha_entity",
      "address": "192.0.2.34",
      "port": 8123,
      "entity": "binary_sensor.zigbee2mqtt_running",
      "token_file": "/etc/ha-ha/ha_token"
    }}
  }
]
```

Each check inherits its parent side's `expected_state`. The `ha_entity` probe reads `GET /api/states/<entity>` with a long-lived token and treats `on` as healthy, `off` or `unavailable` as not running, `unknown` as indeterminate, and a missing or unreadable token or a `401`/`403` response as `UNKNOWN`. A `404` means the entity is not present and is treated as not running.

The Home Assistant row aggregates its core probe and its checks:

- Core down: `UNHEALTHY`.
- Core up and every check healthy: `HEALTHY`.
- Core up and any check down: `DEGRADED`.
- Any indeterminate probe: `UNKNOWN`.
- Expected-stopped side: `STANDBY`.

`DEGRADED` is an amber state and is included in the Host summary, so a running HA with a stopped Zigbee2MQTT or OTBR app no longer appears green. The monitor includes the same checks in its failback stability calculation.

The token path is `ha.token_file` in the definitions (default `/etc/ha-ha/ha_token`). The entity IDs are `ha.zigbee2mqtt_entity` and `ha.otbr_entity`. Install the token on the Pi as `root:ha-monitor`, mode `0640`. `install.sh` warns, but does not fail, when the token is missing or unreadable; the checks then report `UNKNOWN` rather than a false fault.

#### HA radio app controls

Each health line's tooltip reports the detailed state. For a service with checks that is the core state plus each check, and the Host row summary appends the failing component details (for example `Home Assistant=DEGRADED (OTBR=UNHEALTHY)`) so a degraded host explains why.

The dashboard is read-only unless `ha.controls_enabled` is explicitly set to `true`. When enabled, the `Z2M` and `OTBR` pills on the **active** Home Assistant side become buttons. Clicking one opens a dialog showing the current state and a single action button: **Stop** while the app is running, **Start** while it is stopped. Stopping additionally requires typing the app name (`Zigbee2MQTT` or `OTBR`). The dashboard then calls `hassio.addon_start` or `hassio.addon_stop` through the Home Assistant REST API with the add-on slug from `ha.zigbee2mqtt_addon` or `ha.otbr_addon`.

Controls are deliberately narrow:

- Only the side that the controller records as the active HA owner is controllable. If the controller has no recorded owner (`NOT INITIALISED` or `UNKNOWN`), the dashboard may infer the active side from the observed HA VIP owner, but only when a fresh, consistent radio collector records the same side. The standby side stays read-only.
- The controller state must be `PRIMARY_ACTIVE` or `SECONDARY_ACTIVE`, or an ownerless `NOT INITIALISED`/`UNKNOWN` state suitable for the observed-owner fallback. Pending, fault and invalid states are refused.
- When the radio collector is fresh, a radio owner that differs from the HA owner, or an inconsistent radio record, is refused.
- The current app state is re-probed before the call. An indeterminate state is never toggled blindly, and an app that is already in the requested state is reported without a service call.
- Requests must be same-origin JSON with the per-process control token from `/api/status` in the `X-HA-Control-Token` header. A global lock allows one control action at a time.
- Each call is appended to `/var/lib/ha-resilience/control-audit.jsonl` with the source address, signed-in user (when authentication is enabled), side, add-on, action and result.

#### Dashboard authentication

Sign-in is a server-side feature of `web.py`, not a client-side gate. It is disabled unless `ha.auth_enabled` is `true`, so an existing deployment keeps working after an upgrade. The outer firewall ACL remains the primary network boundary.

- `ha.auth_file` (default `/etc/ha-ha/auth.json`) stores one operator record: a username and a PBKDF2-HMAC-SHA256 hash with a per-record salt and iteration count. The plaintext password is never stored. Create or replace the record with `scripts/ha-ha/set-password.py`; install the file as `root:ha-monitor`, mode `0640`.
- Sessions live only in the `ha-ha-web` process. The `ha_session` cookie is `HttpOnly`, `SameSite=Strict` and `Path=/`; add `Secure` with `ha.cookie_secure` when the dashboard is served over HTTPS. Session lifetime is `ha.session_timeout_seconds` (default 43200, accepted range 300-604800) and is refreshed on each authenticated request.
- A successful sign-in returns a per-session CSRF token in `/api/status`. Controls and logout require it in the `X-CSRF-Token` header, and all state-changing requests are same-origin JSON.
- Five failed sign-ins from one source within five minutes lock that source out with an HTTP 429 and `retry_after`; a successful sign-in clears the counter. Failures are not counted per username, so lockout cannot be used to confirm whether an account exists.
- When authentication is enabled and the credential file is missing or unusable, `/api/login` returns 503 and no session can be created. The dashboard fails closed rather than disabling authentication.
- `/api/status` omits the per-process control token whenever authentication is enabled; the control path uses the session and CSRF token instead. The `X-HA-Control-Token` fallback remains only for deployments that deliberately keep authentication disabled.
- Every page and API path except the login page and its assets requires a session. Unauthenticated navigations are redirected to `/login`; unauthenticated API calls receive 401.

#### Dashboard TLS

TLS is disabled unless `ha.tls_enabled` is `true`. When enabled, `web.py` wraps its listening socket with a TLS context that requires TLS 1.2 or later and fails closed if the certificate or key cannot be loaded.

- `scripts/ha-ha/make-cert.py` creates a private CA (`ca.crt`, `ca.key`) and a server certificate (`server.crt`, `server.key`) under `/etc/ha-ha/tls`. The server certificate includes the requested DNS names and IP addresses as SAN entries; modern browsers ignore the common name for hostname matching. It also writes `certificate.json` so later renewals reuse the same names. For a certificate created before that file existed, `--renew` reads the names from the certificate itself and then writes the file.
- Give the server key to `root:ha-monitor`, mode `0640`, and keep the CA key `root:root`, mode `0600`. `install.sh` refuses to start with TLS enabled when either the certificate or key is missing or unreadable by `ha-monitor`.
- `ha.cookie_secure` must be `true` when `ha.tls_enabled` is `true`; the generator rejects other combinations.
- The dashboard accepts only HTTPS on its configured port when TLS is enabled. There is no automatic HTTP-to-HTTPS listener and no plaintext fallback.
- TLS handshakes run in per-connection handler threads rather than the accept loop, and each connection has a 15-second idle timeout. A client that opens TCP and never completes a handshake therefore cannot block other clients.
- A client that does not trust `ca.crt` receives a browser warning. The connection is encrypted, but the warning is expected until the CA is installed in that client's trust store. Leaving the CA installed on management devices avoids training users to click through warnings.
- Certificates are renewed by `ha-ha-certificate-renew.timer`, which runs the service daily and calls `make-cert.py --renew --if-expiring 30`. Renewal reuses `ca.crt` and `ca.key` and replaces only `server.crt` and `server.key`, so clients that trust the CA keep working. The service restarts `ha-ha-web.service` only after a renewal. A certificate made before renewal support existed has no `certificate.json`; the first renewal takes the names from that certificate and writes the file.
- If the CA itself must be replaced, run `make-cert.py --force` and reinstall. Every client that trusts the old CA must then trust the new `ca.crt`.
- The timer is enabled only while `ha.tls_enabled` is true. The repository uses a systemd timer rather than cron so the job uses the same journal, sandboxing model and service restart controls as the rest of the stack.
- If TLS terminates at a reverse proxy instead, leave `ha.tls_enabled` false and set `ha.cookie_secure` true. In that topology the proxy-to-dashboard hop is plaintext unless the dashboard is also given TLS.

The control token path is `ha.control_token_file`, defaulting to `ha.token_file`. It must belong to a Home Assistant admin user; a token that can read entity states is not necessarily allowed to call Supervisor services. `install.sh` warns if the token is missing or unreadable when controls is enabled. Enabling controls does not enable host switching, failover or radio ownership changes; those remain manual operations outside this page.

#### HA VIP assertion

The add-on is published as a Home Assistant add-on repository: `repository.yaml` sits at the repository root and points at the public GitHub repository, so Home Assistant can add it under **Settings → Add-ons → Add-on store → Repositories** as `https://github.com/marcuscps/ha-radio-server` and install **HA VIP Agent** without copying files. The resulting slug is `d1524961_vip_agent` for that exact URL; a local copy in `/addons/vip_agent` keeps the local slug `local_vip_agent`. `ha.vip_addon` must match the installed slug. Updating a repository add-on requires bumping `version` in `addons/vip-agent/config.yaml`.

HAOS does not persist an address added with `ip addr add`; a reboot of the HA guest clears the VIP even though HA core and the monitored host address stay healthy. `addons/vip-agent` is a small local Home Assistant add-on that keeps the VIP present on the host that should own it:

- `host_network: true` and only the `NET_ADMIN` and `NET_RAW` privileges; no listener, credentials, Docker access or Supervisor token. `NET_RAW` is used only for gratuitous ARP announcements.
- `startup: system` and `boot: auto`, so it starts before HA core and runs with the host network namespace.
- The `address` option must be a CIDR value (for example `192.0.2.14/32`) and `owner_address` must be the intended owner host's own bare IPv4 address (for example `192.0.2.24`); the add-on fails closed while either is empty. `interface` is optional and defaults to the interface of the default route. `check_interval` defaults to 60 seconds.
- At each check it first verifies that `owner_address` is configured on the host. If it is missing and the VIP is present on any interface, the add-on removes the VIP with `ip addr del`. If it matches, the add-on runs `ip addr add` when the VIP is missing. It never removes the address when the container stops, because stopping only the agent must not cause an outage.
- After the VIP is added, or when the agent starts and finds the VIP already present on the host that owns `owner_address`, it sends gratuitous ARP replies with `arping -c 3 -A -I <interface> <vip>` (falling back to `-U`) so the network updates the VIP's MAC immediately. The add-on image installs `iputils-arping` for this.
- Home Assistant backups include installed add-ons and their options. A primary backup restored on the standby brings the add-on with `owner_address` still set to the primary's address, so on the standby the add-on starts, refuses to assert the VIP and removes it if present. Moving the VIP remains manual: the old host is fenced, then `owner_address` on the new active host is set to that host's own address and the agent is restarted. The add-on performs no election or failover and never changes its own ownership condition.

When `ha.controls_enabled` is true, clicking the `VIP` pill on the Home Assistant row opens the guarded **Re-assert HA VIP** dialog; there is no separate Infrastructure panel row. The pill is only clickable when the action is eligible, and otherwise its tooltip explains why re-assert is unavailable. On the active HA side the action uses the admin token to open Home Assistant's WebSocket API, calls the Supervisor passthrough command (Home Assistant's current `supervisor/api` command, falling back to the legacy `hassio/api` name when it reports `Unknown command`) with `GET /addons/<addon>/info` to read the existing options, merges in `address` (the configured VIP as `/32`) and `owner_address` (the active host's own address), and posts them to `POST /addons/<addon>/options`. It then calls `hassio.addon_restart` (falling back to `hassio.addon_start`) for the slug in `ha.vip_addon` (default `d1524961_vip_agent`, the slug produced by installing from the repository URL above). If the options cannot be read or updated, the action fails without restarting the add-on.

The action is offered only when a recorded active owner exists, or when the controller has no owner and a fresh, consistent radio owner or observed HA VIP owner identifies the active side; it is refused when the HA VIP is observed on the other side or the active side is unknown. It only configures and restarts the agent on the active side and never switches hosts, failover, radio ownership or moves the VIP to another host on its own. The add-on's `owner_address` host check still applies. The call is recorded in the control audit log with action `vip`.

#### NPM VIP assertion (host agent or Docker sidecar)

Nginx Proxy Manager is not a Home Assistant add-on, so it cannot use `addons/vip-agent`. The same owner-guarded assertion is available as either a native host service or a Docker sidecar, depending on where the NPM network interface actually lives:

- Agent script: `scripts/host-vip-agent/vip-agent.sh`, installed to `/opt/ha-vip-agent/vip-agent.sh` by the host installer.
- Native host service (NPM in a VM, LXC or bare-metal host with its own init):
  - Configuration: `/etc/ha-vip-agent/config.env`.
  - Service definitions: `systemd/host-vip-agent/ha-vip-agent.service` for systemd, `scripts/host-vip-agent/ha-vip-agent.openrc` for OpenRC, and `scripts/host-vip-agent/ha-vip-agent.init` for SysV `/etc/init.d` (Debian/Devuan-style, or chkconfig hosts).
  - Installer: `sudo ./scripts/host-vip-agent/install-vip-agent.sh --address 192.0.2.11/32 --owner-address 192.0.2.21` on the host that should own the NPM VIP (add `--interface` to override the default-route interface, `--init systemd|openrc|sysv` to override init detection, and `--force` to replace an existing configuration).
  - The installer auto-detects systemd, OpenRC (`rc-service`/`rc-update`) or SysV init (`/etc/init.d` with `update-rc.d` or `chkconfig`) and installs the matching service script. The SysV and OpenRC services start the agent in the background and log to `/var/log/ha-vip-agent.log` (`/etc/init.d/ha-vip-agent status` or `rc-service ha-vip-agent status`).
  - Requirements on that host: a supported init system, `ip` (`iproute2`) and `arping` (`iputils-arping`).
- Docker sidecar (NPM runs as a Docker container, for example the secondary NPM container on OpenMediaVault):
  - Image: `scripts/host-vip-agent/Dockerfile` (Alpine with `iproute2` and `iputils-arping`, entrypoint `/vip-agent.sh`).
  - Installer: run on the **Docker host** (for example the OMV host), not inside the NPM container: `sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh --container NAME --address 192.0.2.11/32 --owner-address 192.0.2.21` (add `--interface`, `--interval`, `--name` or `--force` as needed). The NPM container itself needs no sudo, shell, systemd or image modification. The installer builds `ha-vip-agent:local` and runs a sidecar with `--network container:<NAME>`, `--cap-drop ALL`, only `NET_ADMIN` and `NET_RAW`, `no-new-privileges`, a read-only root filesystem and `--restart unless-stopped`. It never uses privileged mode, host networking or Docker socket access.
  - Compose alternative: `scripts/host-vip-agent/docker-compose.example.yml` adds the same sidecar to NPM's Compose project with `network_mode: "service:<NPM_SERVICE>"`. This is preferable on OMV because recreating the NPM container requires recreating any sidecar sharing its namespace; Compose creates and recreates both together.
  - The sidecar shares NPM's network namespace, so it adds the VIP to the interface NPM actually uses. This is required when NPM has its own LAN address via a macvlan or ipvlan Docker network, and it also works for host-networked containers.
  - A container on ordinary Docker bridge networking with published ports is different: the VIP should be asserted on the Docker host interface with the native host installer, because Docker's published ports accept traffic on any host address. A sidecar inside the container's bridge namespace cannot add a LAN VIP to the host side of the bridge.
  - Do **not** use the host installer on a Docker host for a container on a macvlan/ipvlan network. The OMV host has its own address (for example `192.0.2.30`), not the NPM container's macvlan address (`192.0.2.31`), so a host agent configured with the NPM owner address never sees that owner address and never asserts the VIP. Even if it did, the VIP would land on the OMV host interface instead of the NPM container's macvlan interface. Use the sidecar or Compose form for that topology.
  - Sidecars sharing another container's network namespace must be created while the target container is running. The Docker installer refuses to start a stopped target. If a standby NPM container is intentionally stopped, add the sidecar to its Compose stack (or create both when the standby is started), configured with the primary's `owner_address` so it will not assert the VIP until a planned move.
  - Remove any competing VIP manager from the NPM container and its Compose configuration before using the sidecar. In particular, a Compose `post_start` hook or entrypoint that unconditionally runs `ip addr add <vip>` and ARP announcement bypasses the owner guard and creates a split-brain VIP whenever the standby starts. The sidecar removes that stray address on its next check, but the unguarded hook re-adds it on every container start. Keep only the sidecar managing the VIP; NPM's entrypoint may still configure the container's own address (for example macvlan DHCP).

Install the agent on **both** NPM hosts so the standby is provisioned before a move:

- Primary NPM host: use its own address as `owner_address` (for example `192.0.2.21`).
- Secondary/standby NPM while the primary is intended owner: use the **primary's** address as `owner_address`, not the secondary's own address. The secondary does not have the primary's address, so it logs `Not asserting ...` and removes any stray VIP if present. Do not configure the standby with its own address while the primary is active: both hosts would satisfy the owner check and assert the same VIP.
- To move the VIP after fencing the primary, update the secondary agent to its own address (native installer with `--force`, or Docker sidecar/Compose recreated with the secondary's own `owner_address`, for example `192.0.2.31`). Before the old primary is returned to service, keep it fenced or update its `owner_address` to the new owner so it cannot re-assert the VIP on boot.

The agent has the same safety rules as the HA add-on:

- `owner_address` is the intended owner's own address (host or NPM container), never the VIP. The agent asserts the VIP only while that address is configured in its network namespace. On a standby provisioned with the primary's address, the check intentionally fails.
- If the namespace does not have `owner_address`, it refuses to add the VIP and removes it from any interface where it is already present. Cloning or promoting the wrong host therefore cannot keep the VIP.
- It runs `ip addr add` only when the address is absent, never `ip addr replace` or `ip addr flush`, and checks every 60 seconds by default.
- After adding the VIP, or on startup when it is already present on the rightful host, it sends gratuitous ARP with `arping -c 3 -A -I <interface> <vip>` (falling back to `-U`).
- Stopping the agent alone does not remove the VIP. Moving the VIP remains manual: fence the old NPM host, then reconfigure/restart the agent on the target with `owner_address` set to the target's own address. On a SysV/OpenRC host, use the installed init script; for the Docker sidecar, recreate it with `--force` or `docker compose up -d` after changing the environment.
- The dashboard continues to observe NPM VIP ownership through local ARP only and offers no re-assert control for NPM.

The `services` list is required and must be non-empty. There is no built-in fallback: a configuration without services is rejected rather than silently monitoring less than intended.

Inadyn runs as an LXC on Proxmox and as a Docker container on the NAS. Both instances maintain the same `ha.bonitoes.xyz` record and do not listen on a port. The Pi therefore queries the host probe agents for instance state: the Proxmox LXC and the NAS Docker container. A separate single-sided service checks the shared DNS record. The agent check proves the instance state; the DNS check proves the observable result. Neither check alone proves the other.

### Host probe agents

Some services have no network endpoint to probe. Inadyn is the current example: it is a DDNS client, not a server. The read-only probe agent fills that gap without exposing the Docker or Proxmox APIs.

- Source: `scripts/agent/probe_agent.py`.
- Systemd unit: `systemd/agent/ha-probe-agent.service`.
- Configuration: `/etc/ha-probe-agent/config.json`, owned by root.
- Example configurations: `config/agent/proxmox.example.json` and `config/agent/nas.example.json`. The NAS example includes the single-instance `frigate`, `nextcloud` and `nextcloud-mariadb` Docker containers.
- Installer: `scripts/agent/install-agent.sh --config FILE`.

A `docker` target's `name` must match `docker inspect` exactly. A Compose-created container is often named `<project>-<service>-1`, not just `<service>`, so check `docker ps` rather than assuming the service name. The NAS example uses the observed names `frigate`, `nextcloud` and `nextcloud-mariadb`.

The agent binds to the address and port in its configuration (port 8099 in the examples) and exposes:

- `GET /healthz` — agent liveness.
- `GET /status` — all configured targets.
- `GET /status/<target>` — one target.

Each target declares a type, or the agent infers it from the target keys:

| Type | Keys | Check |
|---|---|---|
| `lxc` | `name` or `lxc` | `pct list` |
| `docker` | `name` or `container` | `docker inspect` |
| `systemd` | `unit` | `systemctl is-active` |
| `process` | `name` or `process` | `pgrep -x` |
| `ping` | `address` | `ping` |

The agent returns `running`, `stopped` or `unknown`. It only runs the fixed commands above against targets listed in its root-owned configuration. It accepts no command input from HTTP clients and cannot start, stop or modify anything.

The agent runs as root because `pct` and `docker` require host privileges. Restrict its port to the Pi's address with the host firewall. It is a narrow read-only shim, not a general command runner.

The Pi uses an `agent` probe:

```json
{
  "type": "agent",
  "address": "192.0.2.20",
  "port": 8099,
  "target": "inadyn-primary"
}
```

A `stopped` result is `UNHEALTHY` for an expected-running side and `STANDBY` for a side with `expected_state: "stopped"`. An unreachable agent or an unknown target is `UNKNOWN`.

Services that exist on only one host declare only the side for that host. For example, a NAS-hosted service uses only a `secondary` side, so its health appears in the NAS column and the Primary side stays unprobed. The service does not contribute to the HA host-switch summary unless it also declares a `component`. Frigate, NextCloud and the NextCloud MariaDB container all use this shape. NextCloud and its database are separate rows so a database failure is distinguishable from an application failure.

Current configuration includes:
- 5-second monitoring interval.
- 3 consecutive failures before unhealthy state.
- 30 seconds of successful recovery probes before healthy state.
- 300 seconds of primary stability before the failback stability threshold is considered reached.

The monitor does not perform failover, fencing, radio ownership changes or VM control.

### Infrastructure verification

Observed ownership is shown on the switchboard rows as read-only pills, while the Infrastructure verification panel keeps gateway and interface.

**Ownership pills.** The Home Assistant row carries a `VIP` pill and the Host row carries a `RADIO` pill. Both are read-only indicators, not controls.

- The `VIP` pill sits immediately left of the Primary column when the HA VIP MAC is observed on the primary host and immediately right of the Secondary column when it is observed on the secondary host. Its tooltip shows the VIP address, observed side, observed MAC and whether that side matches the controller's recorded owner.
- If the VIP is missing, unreachable, or its MAC matches neither HA host, the pill moves under the rocker as `VIP ?` in a warning colour and its tooltip explains the problem. If the observed owner differs from the controller's recorded owner, the pill stays on the observed side as `VIP !` in the warning colour.
- The `RADIO` pill follows the same wing placement from the fresh, consistent recorded radio owner. Its tooltip shows the radio owner, firewall owner IPs, consistency and last check time.
- If radio status is missing, stale, has collector errors, has no recorded owner, or its firewall owner is inconsistent, the pill moves under the rocker as `RADIO ?` in the warning colour. If a fresh consistent radio owner differs from the controller's recorded host owner, the pill stays on the radio side as `RADIO !` in the warning colour.
- Unknown and inconsistent pill states are rendered as problems, distinct from the neutral `UNKNOWN` status colour used elsewhere.

**VIP ownership.** The rendered configuration contains a `vips` block:

```json
"vips": {
  "ha":  {"address": "...", "primary": "...", "secondary": "..."},
  "npm": {"address": "...", "primary": "...", "secondary": "..."}
}
```

The dashboard resolves the VIP's MAC address and each side's MAC address, then reports which side shares the VIP's MAC. The lookup uses `ip neigh show` when available and falls back to `/proc/net/arp`. If the address is not yet in the neighbour cache, it is pinged once and resolved again.

- HA VIP comes from `addresses.ha_vip`; its sides are `addresses.primary_ha` and `addresses.standby_ha`. It drives the `VIP` pill on the Home Assistant row.
- NPM VIP comes from `endpoints.npm_vip`; its sides are `endpoints.primary_npm` and `endpoints.secondary_npm`. It is shown as an observation-only `VIP` pill on the Nginx Proxy Manager row and sits on whichever side's host MAC locally answers for the VIP; it is not compared with a recorded owner because that record does not prove where the VIP actually answers. The pill does not open the HA VIP re-assert dialog.
- The result shows the detected owner and MAC. For the HA VIP an owner that disagrees with the controller's recorded owner is a problem (`UNHEALTHY`). An unmatched or unreachable MAC marks either pill as a problem (`UNKNOWN` with a warning colour).

This is an inference, not proof of exclusivity. It assumes the VIP uses the owning host's normal interface MAC, which is true for a VIP assigned inside a guest or host. Proxy ARP, a shared virtual MAC, or an intermediate router that answers ARP would make the result ambiguous; the dashboard reports the observed MAC so that case is visible.

**Radio ownership.** The unprivileged dashboard cannot read `/opt/radio-ownership` or query nftables, so a root collector publishes the controller's own status:

- Script: `scripts/radio-server/radio-status`, installed as `/usr/local/sbin/radio-status`.
- Units: `systemd/radio-server/ha-radio-status.service` and `.timer`, enabled by `install.sh`.
- The timer runs every 10 seconds and invokes `radio-ownerctl status --json`.
- Output: `/var/lib/ha-resilience/radio-status.json`, mode `0644`, owned by root.
- The payload includes the recorded owner, ser2net states, firewall owner IPs, expected owner IP, consistency result, sessions and any errors.

The dashboard reports the recorded owner and firewall owner IPs through the `RADIO` pill on the Host row. A recorded owner that disagrees with the firewall is a problem under the rocker; collector errors, a missing owner or a status file older than 60 seconds are also problem states under the rocker. The collector only calls the existing read-only `status` command; it never acquires, releases or takes over ownership.

**Panel order and controller status.** The Service ownership and health switchboard is the first panel, because service health and ownership are the primary operational view. Infrastructure verification and Recent controller events follow.

A compact **Controller status** panel sits at the bottom for diagnostics rather than day-to-day monitoring:

- `Controller state` is the controller's validated state.
- `Last state update` is the controller's `updated_at`, or `never recorded`.
- `Last ownership check` is the radio collector's `checked_at`, or `not available`.
- `Monitor service` is the monitor's current state.

Observed ownership is not repeated in this panel: the `VIP` and `RADIO` pills already show it against the relevant rows. Internally the controller's recorded owner remains authoritative for control decisions when set; when the controller has no owner (`NOT INITIALISED` or `UNKNOWN`), the control gate may infer the active owner from the HA VIP and radio status only when the radio collector is fresh, consistent and records the same side. The panel does not initialise or mutate controller state.

`install.sh` creates `/var/lib/ha-resilience` owned by `ha-monitor` so the monitor can keep writing controller state, while the root collector writes the status file alongside it.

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

The service was observed running, and the monitored targets configured at the time transitioned to HEALTHY during the deployment check on 1 December 2026. This confirms monitoring operation only; it does not validate failover or fencing.

The dashboard runs as `ha-ha-web.service`:

- Unit source: rendered from `config/templates/ha-ha/ha-ha-web.service`; installed as `/etc/systemd/system/ha-ha-web.service`.
- Runtime script: `/opt/ha-ha/web.py`.
- Static assets: `scripts/ha-ha/dashboard/` deployed as `/opt/ha-ha/dashboard/`.
- Dashboard firewall source: rendered from `config/templates/ha-ha/ha-dashboard.nft`; installed as `/etc/ha-dashboard.nft`.
- The firewall allows loopback, the sources in `endpoints.dashboard_clients` (which defaults to the two NPM addresses), and always the VPN client network `192.168.3.0/24`. Set `dashboard_clients` in `DEFS.json` to allow additional direct management access; the VPN network is appended by the generator and cannot be removed.
- The page loads only same-origin HTML, CSS and ES modules. The Content-Security-Policy disallows inline scripts and styles.
- `POST` is rejected with HTTP 405 except for `/api/login`, `/api/logout` and `/api/control`. Control is available only when `ha.controls_enabled` is true; it can start or stop the configured HA radio apps on the active side and restart the HA VIP agent on the active side, and cannot switch hosts, failover, or change radio ownership.
- When `ha.auth_enabled` is true, the credential file is `/etc/ha-ha/auth.json` by default, owned `root:ha-monitor` with mode `0640`. `install.sh` refuses to install with authentication enabled if that file is missing or unreadable by `ha-monitor`. Create it with `sudo python3 /opt/ha-ha/set-password.py` (or the repository copy before the first authenticated install).
- When `ha.tls_enabled` is true, the certificate and key default to `/etc/ha-ha/tls/server.crt` and `/etc/ha-ha/tls/server.key`, owned `root:ha-monitor` (key mode `0640`). `install.sh` refuses to install if either file is missing or unreadable by `ha-monitor`. Create them with `sudo python3 /opt/ha-ha/make-cert.py --ip <radio-server-ip>`, then set `ha.cookie_secure` to true.
- With TLS enabled, `install.sh` enables `ha-ha-certificate-renew.timer`. It runs daily, renews when fewer than 30 days remain, keeps the CA, and restarts only `ha-ha-web.service` after a renewal. The timer is disabled when local TLS is disabled. Certificates created before renewal support are upgraded on the first renewal, which writes the missing name metadata.

On the radio server, `sudo ./install.sh` renders configuration from `config/DEFS.json`, installs the dashboard, monitor, generated configuration, radio scripts and systemd units, and restarts only the HA dashboard services. It installs radio-side files without activating them: it never restarts ser2net or radio-guard and never runs `radio-guard-init`, because that resets the recorded radio owner.

The probe agent is installed separately on the hosts it queries, from a checkout of this repository on that host:

```bash
# On Proxmox
sudo ./scripts/agent/install-agent.sh --config config/agent/proxmox.example.json

# On the NAS
sudo ./scripts/agent/install-agent.sh --config config/agent/nas.example.json
```

Replace the example addresses and target names with the real values first, and restrict port 8099 to the Pi's address with the host firewall.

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
