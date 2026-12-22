#!/bin/sh
set -eu

# Keep the NPM (or other non-HA) virtual IP present on the host or container
# namespace that should own it. This is the host/sidecar counterpart of
# addons/vip-agent.
#
# The VIP is an ordinary secondary address on the interface of the default
# route. It is deliberately not removed when this service stops: stopping the
# agent alone must not cause an outage.
#
# Moving the VIP remains manual. Fence the old host, set owner_address to the
# new host's own address, then restart this service. owner_address is the
# intended owner host's own address, not the VIP. A host that does not have
# owner_address never asserts the VIP and removes it if it is somehow present.
# Install the standby while the primary should own the VIP with owner_address
# still set to the primary's address, so the standby cannot assert the VIP.

ADDRESS=${VIP_ADDRESS:-}
OWNER_ADDRESS=${VIP_OWNER_ADDRESS:-}
INTERFACE=${VIP_INTERFACE:-}
INTERVAL=${VIP_CHECK_INTERVAL:-60}

command -v ip >/dev/null 2>&1 || {
    echo "ERROR: iproute2 (ip) is required" >&2
    exit 1
}

case "$ADDRESS" in
    */*) ;;
    *)
        echo "ERROR: VIP_ADDRESS must include a prefix, for example 192.0.2.11/32" >&2
        exit 1
        ;;
esac
case "$ADDRESS" in
    *[!0-9./]*)
        echo "ERROR: invalid VIP_ADDRESS: $ADDRESS" >&2
        exit 1
        ;;
esac
case "$OWNER_ADDRESS" in
    ''|*[!0-9.]*|*.*.*.*.*)
        echo "ERROR: VIP_OWNER_ADDRESS must be the intended owner host's bare IPv4 address, for example 192.0.2.21" >&2
        exit 1
        ;;
esac
if [ -n "$INTERFACE" ]; then
    case "$INTERFACE" in
        *[!A-Za-z0-9_.-]*)
            echo "ERROR: invalid VIP_INTERFACE: $INTERFACE" >&2
            exit 1
            ;;
    esac
fi
case "$INTERVAL" in
    ''|*[!0-9]*)
        echo "ERROR: VIP_CHECK_INTERVAL must be a non-negative integer" >&2
        exit 1
        ;;
esac

detect_interface() {
    ip route show default 2>/dev/null | awk '
        /^default/ {
            for (i = 1; i <= NF; i++) {
                if ($i == "dev") {
                    print $(i + 1)
                    exit
                }
            }
        }
    '
}

host_has_owner_address() {
    ip -4 -o addr show 2>/dev/null | awk '
        $3 == "inet" {
            address = $4
            sub(/\/.*/, "", address)
            print address
        }
    ' | grep -Fxq "$OWNER_ADDRESS"
}

vip_interfaces() {
    ip -4 -o addr show 2>/dev/null | awk -v target="$ADDRESS" '
        $3 == "inet" && $4 == target {
            iface = $2
            sub(/@.*/, "", iface)
            print iface
        }
    '
}

remove_vip_everywhere() {
    vip_interfaces | sort -u | while IFS= read -r vip_iface; do
        if ip addr del "$ADDRESS" dev "$vip_iface"; then
            echo "Removed $ADDRESS from $vip_iface: owner address $OWNER_ADDRESS is not configured on this host"
        else
            echo "WARNING: failed to remove $ADDRESS from $vip_iface" >&2
        fi
    done
}

announce_vip() {
    vip_ip=${ADDRESS%/*}
    if ! command -v arping >/dev/null 2>&1; then
        echo "WARNING: arping is not installed; skipped gratuitous ARP for $vip_ip" >&2
        return 0
    fi
    if arping -c 3 -A -I "$1" "$vip_ip" >/dev/null 2>&1 \
        || arping -c 3 -U -I "$1" "$vip_ip" >/dev/null 2>&1; then
        echo "Announced $vip_ip on $1 with gratuitous ARP"
    else
        echo "WARNING: gratuitous ARP failed for $vip_ip on $1" >&2
    fi
}

last_state=
while :; do
    if [ -n "$INTERFACE" ]; then
        iface=$INTERFACE
    else
        iface=$(detect_interface)
    fi

    if ! host_has_owner_address; then
        if vip_interfaces | grep -q .; then
            remove_vip_everywhere
        fi
        if [ "$last_state" != "not-owner" ]; then
            echo "Not asserting $ADDRESS: owner address $OWNER_ADDRESS is not configured on this host"
            last_state="not-owner"
        fi
    elif [ -n "$iface" ] && ip link show "$iface" >/dev/null 2>&1; then
        if vip_interfaces | grep -q .; then
            if [ "$last_state" != "present:$iface" ]; then
                echo "VIP $ADDRESS is present on $iface"
                announce_vip "$iface"
                last_state="present:$iface"
            fi
        else
            if ip addr add "$ADDRESS" dev "$iface"; then
                echo "Asserted $ADDRESS on $iface"
                announce_vip "$iface"
                last_state="present:$iface"
            else
                echo "WARNING: failed to assert $ADDRESS on $iface" >&2
                last_state="failed:$iface"
            fi
        fi
    else
        if [ "$last_state" != "waiting" ]; then
            echo "Waiting for a default-route interface..."
            last_state="waiting"
        fi
    fi

    if [ "$INTERVAL" -le 0 ]; then
        break
    fi
    sleep "$INTERVAL"
done
