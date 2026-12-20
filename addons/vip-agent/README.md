# HA VIP Agent

A small local Home Assistant add-on that keeps the HA virtual IP present on
the host when it should own it.

HAOS does not persist an address that was added with `ip addr add`. A reboot
of the HA VM (for example during a Proxmox or HAOS update) leaves the VIP
missing, so Home Assistant appears offline through NPM even though the HA core
is healthy.

The add-on runs with `host_network: true` and `NET_ADMIN` only. It has no
listener, no credentials and no access to Docker. Every `check_interval`
seconds it checks the host interface and runs `ip addr replace` when the
configured address is missing. It starts at boot before Home Assistant core.

## Safety rule

Install and run this add-on only on the side that should own the VIP. If the
standby ever runs it while the primary still owns the VIP, both hosts will
answer for the same address. During a planned failover, stop or uninstall the
agent on the old side before starting it on the new side.

## Install

1. Copy this directory to `/addons/vip_agent` on the active Home Assistant
   host. From the repository checkout, using the Advanced SSH & Web Terminal
   add-on:

   ```sh
   tar -C addons/vip-agent -czf - . | \
     ssh <ha-user>@<active-ha-address> \
       'sudo mkdir -p /addons/vip_agent && sudo tar -C /addons/vip_agent -xzf -'
   ```

2. In Home Assistant: **Settings → Add-ons → Add-on store → ⋮ → Check for
   updates**. The add-on appears under **Local add-ons** as **HA VIP Agent**
   (slug `local_vip_agent`).
3. Install **HA VIP Agent**. Set `address` to the HA VIP in CIDR form
   (for example `192.0.2.14/32`), leave `interface` empty to use the
   default-route interface, and leave `check_interval` at 60 seconds. The
   add-on refuses to start while `address` is empty.
4. Start the add-on and check its log. It should print either
   `VIP 192.0.2.14/32 is present on <interface>` or
   `Asserted 192.0.2.14/32 on <interface>`.

After installation, the address is restored automatically after every reboot.
When `ha.controls_enabled` is true and `ha.vip_addon` matches the add-on slug
(`local_vip_agent` by default), the dashboard's **Re-assert HA VIP** button
restarts this add-on on the active side when the VIP has disappeared without
a reboot. It refuses to act if the VIP is observed on the other side or the
active owner is unknown.
