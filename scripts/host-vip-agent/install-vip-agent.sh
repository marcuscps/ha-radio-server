#!/bin/sh
set -eu

# Install the owner-guarded host VIP agent on a Linux systemd host.
# Run this on the host that should own the VIP, for example inside the
# primary NPM VM/LXC, not on the Raspberry Pi dashboard host.

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)

ADDRESS=
OWNER_ADDRESS=
INTERFACE=
INTERVAL=60
FORCE=0

usage() {
    cat <<'USAGE'
Usage: sudo ./scripts/host-vip-agent/install-vip-agent.sh \
         --address CIDR --owner-address IP \
         [--interface IFACE] [--interval SECONDS] [--force]

Examples:
  # Primary NPM host (its own address is 192.0.2.21)
  sudo ./scripts/host-vip-agent/install-vip-agent.sh \
    --address 192.0.2.11/32 --owner-address 192.0.2.21

  # Standby NPM host while the primary is intended to own the VIP: use the
  # PRIMARY's address, not the standby's. It will not assert the VIP there.
  sudo ./scripts/host-vip-agent/install-vip-agent.sh \
    --address 192.0.2.11/32 --owner-address 192.0.2.21

  # After fencing the primary NPM host, move the VIP to the secondary NPM
  # host (whose own address is 192.0.2.31)
  sudo ./scripts/host-vip-agent/install-vip-agent.sh \
    --address 192.0.2.11/32 --owner-address 192.0.2.31 --force

Installs /opt/ha-vip-agent/vip-agent.sh, /etc/ha-vip-agent/config.env and
ha-vip-agent.service. The agent only asserts the VIP when owner_address is
configured on this host, removes the VIP when it is not, and sends gratuitous
ARP after adding the address. owner_address is the intended owner host's own
address, never the VIP. Interface defaults to the default-route device.

Do not configure the standby with its own address while the primary is active:
both hosts would assert the VIP. Keep the old host fenced, or change its
owner_address to the new owner, before booting it again.
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --address)
            [ $# -ge 2 ] || { echo "Missing value for --address" >&2; exit 2; }
            ADDRESS=$2
            shift 2
            ;;
        --owner-address)
            [ $# -ge 2 ] || { echo "Missing value for --owner-address" >&2; exit 2; }
            OWNER_ADDRESS=$2
            shift 2
            ;;
        --interface)
            [ $# -ge 2 ] || { echo "Missing value for --interface" >&2; exit 2; }
            INTERFACE=$2
            shift 2
            ;;
        --interval)
            [ $# -ge 2 ] || { echo "Missing value for --interval" >&2; exit 2; }
            INTERVAL=$2
            shift 2
            ;;
        --force)
            FORCE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            echo "Unknown argument: $1" >&2
            usage >&2
            exit 2
            ;;
    esac
done

if [ "$(id -u)" -ne 0 ]; then
    echo "Run as root: sudo ./scripts/host-vip-agent/install-vip-agent.sh" >&2
    exit 1
fi

if [ -z "$ADDRESS" ] || [ -z "$OWNER_ADDRESS" ]; then
    echo "--address and --owner-address are required." >&2
    usage >&2
    exit 2
fi

case "$ADDRESS" in
    */*) ;;
    *)
        echo "--address must include a prefix, for example 192.0.2.11/32" >&2
        exit 1
        ;;
esac
case "$ADDRESS" in
    *[!0-9./]*)
        echo "Invalid --address: $ADDRESS" >&2
        exit 1
        ;;
esac
case "$OWNER_ADDRESS" in
    ''|*[!0-9.]*|*.*.*.*.*)
        echo "--owner-address must be the intended owner host's bare IPv4 address" >&2
        exit 1
        ;;
esac
if [ -n "$INTERFACE" ]; then
    case "$INTERFACE" in
        *[!A-Za-z0-9_.-]*)
            echo "Invalid --interface: $INTERFACE" >&2
            exit 1
            ;;
    esac
fi
case "$INTERVAL" in
    ''|*[!0-9]*)
        echo "--interval must be a non-negative integer" >&2
        exit 1
        ;;
esac

command -v systemctl >/dev/null 2>&1 || {
    echo "systemctl is required" >&2
    exit 1
}
command -v ip >/dev/null 2>&1 || {
    echo "iproute2 (ip) is required" >&2
    exit 1
}
command -v arping >/dev/null 2>&1 || {
    echo "arping is required for gratuitous ARP (install iputils-arping)" >&2
    exit 1
}

CONFIG=/etc/ha-vip-agent/config.env
if [ -f "$CONFIG" ] && [ "$FORCE" -ne 1 ]; then
    echo "Configuration already exists: $CONFIG" >&2
    echo "Use --force to replace it." >&2
    exit 1
fi

install -d -m 0755 /opt/ha-vip-agent /etc/ha-vip-agent
install -m 0755 "$ROOT/scripts/host-vip-agent/vip-agent.sh" \
    /opt/ha-vip-agent/vip-agent.sh
install -m 0644 "$ROOT/systemd/host-vip-agent/ha-vip-agent.service" \
    /etc/systemd/system/ha-vip-agent.service

TMP_CONFIG=$(mktemp)
trap 'rm -f "$TMP_CONFIG"' EXIT
cat > "$TMP_CONFIG" <<CONFIG_EOF
VIP_ADDRESS=$ADDRESS
VIP_OWNER_ADDRESS=$OWNER_ADDRESS
VIP_INTERFACE=$INTERFACE
VIP_CHECK_INTERVAL=$INTERVAL
CONFIG_EOF
install -m 0644 "$TMP_CONFIG" "$CONFIG"

systemctl daemon-reload
systemctl enable ha-vip-agent.service
systemctl restart ha-vip-agent.service

cat <<EOF

Installed ha-vip-agent.service.

  VIP:           $ADDRESS
  owner_address: $OWNER_ADDRESS
  interface:     ${INTERFACE:-default route}
  check interval: ${INTERVAL}s

Check it with:
  systemctl status ha-vip-agent.service
  journalctl -u ha-vip-agent.service -n 20
EOF
