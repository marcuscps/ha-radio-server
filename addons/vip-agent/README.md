# HA VIP Agent

A small local Home Assistant add-on that keeps the HA virtual IP present on
the host when it should own it.

HAOS does not persist an address that was added with `ip addr add`. A reboot
of the HA VM (for example during a Proxmox or HAOS update) leaves the VIP
missing, so Home Assistant appears offline through NPM even though the HA core
is healthy.

The add-on runs with `host_network: true` and only `NET_ADMIN` and `NET_RAW`.
It has no listener, no credentials and no access to Docker. Every
`check_interval` seconds it checks the host interface, runs `ip addr add` when
the configured address is missing, and sends a gratuitous ARP announcement
with `arping` so switches and clients learn the new VIP MAC. It starts at boot
before Home Assistant core.

## Safety rule

Home Assistant backups contain installed add-ons and their options. A backup
of the primary restored on the standby therefore brings this add-on too, so it
cannot rely on being installed on one side only.

The add-on therefore only asserts the VIP when the host has the configured
`owner_address`, which is the intended owner's own address, not the VIP. A
primary backup restored on the standby starts the add-on, but the standby does
not have the primary's address, so the add-on logs a refusal and does not add
the VIP. If the VIP is present on an interface while `owner_address` does not
match the host, the add-on removes it with `ip addr del`. Moving the VIP is
always a manual step.

## Install

### From the add-on repository (recommended)

The repository contains `repository.yaml`, so Home Assistant can install and
update the add-on directly from Git. This needs a one-time repository setup
in the UI; no SSH or copying files is required.

1. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ →
   Repositories**. Add this URL and close the dialog:

   ```text
   https://github.com/marcuscps/ha-radio-server
   ```

2. Refresh the store if needed. **HA VIP Agent** appears under **HA Radio
   Server Add-ons**.
3. Install **HA VIP Agent**.
4. The Supervisor prefixes store add-on slugs with the repository hash. For
   the exact URL above the installed slug is `d1524961_vip_agent`, which is
   also the generated default for `ha.vip_addon`. If you add the URL with a
   different spelling (for example with `.git`), read the actual slug from
   the add-on page or the Supervisor API and set `ha.vip_addon` to match it;
   the dashboard's **Re-assert HA VIP** action uses that slug.
5. Set `address` to the HA VIP in CIDR form (for example `192.0.2.14/32`),
   set `owner_address` to this host's own address (for example `192.0.2.24`
   on the primary), leave `interface` empty to use the default-route
   interface, and leave `check_interval` at 60 seconds. The add-on refuses
   to start while either address is empty.
6. Start the add-on and check its log. It should print either
   `VIP 192.0.2.14/32 is present on <interface>` or
   `Asserted 192.0.2.14/32 on <interface>`, followed by
   `Announced 192.0.2.14 on <interface> with gratuitous ARP`. On a host that
   does not have `owner_address`, it prints
   `Not asserting 192.0.2.14/32: owner address 192.0.2.24 is not configured on this host`
   and leaves the network unchanged. If the VIP was present on that host, it
   is removed first.

After installation, the address is restored automatically after every reboot
of the owning host. When `addons/vip-agent` changes in the repository, bump
`version` in `addons/vip-agent/config.yaml`; Home Assistant then offers the
update in the add-on store.

### Local add-on (alternative)

If you prefer not to add the repository, copy this directory to
`/addons/vip_agent` on the active Home Assistant host instead. From the
repository checkout, using the Advanced SSH & Web Terminal add-on:

```sh
tar -C addons/vip-agent -czf - . | \
  ssh <ha-user>@<active-ha-address> \
    'sudo mkdir -p /addons/vip_agent && sudo tar -C /addons/vip_agent -xzf -'
```

Then check for updates in the add-on store; the add-on appears under **Local
add-ons** with slug `local_vip_agent`. Set `ha.vip_addon` to
`local_vip_agent` in that case, then install and configure it as above.

### Moving the VIP

At the VIP-move step of a planned handover, the old host must be fenced
first. Then set `owner_address` on the new active host to that host's own
address (for example `192.0.2.34`) and restart the add-on. The add-on does
not elect an owner, detect a failover or move the VIP by itself.

When `ha.controls_enabled` is true and `ha.vip_addon` matches the add-on slug
(`d1524961_vip_agent` for the repository install by default), clicking the
`VIP` pill on the Home Assistant row opens the dashboard's **Re-assert HA VIP**
dialog, which does this from the Radio Server. It sets both `address` (the configured HA
VIP) and `owner_address` (the active host's own address) through the
Supervisor options API using Home Assistant's admin WebSocket API, then
restarts the add-on on the active side. It refuses to act if the VIP is
observed on the other side or the active owner is unknown, and it still
obeys the host address check. The action is never automatic and is recorded
in the control audit log.
