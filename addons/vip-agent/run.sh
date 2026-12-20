#!/bin/sh
set -eu

# Assert the configured virtual IP on this host.
#
# The address is added as an ordinary secondary address on the host's
# interface, which is how the HA VIP was previously maintained by hand. It is
# deliberately not removed on shutdown: when HA stops, the network goes away
# with it; when only the agent stops, removing the VIP would cause an outage.
#
# Home Assistant backups include this add-on and its options. The VIP is only
# asserted when the host owns the configured owner_address, which is the host's
# own address rather than the VIP. A primary backup restored on the standby
# therefore starts this agent without asserting the VIP, because the standby
# does not have the primary's address. Moving the VIP is a manual step: set
# owner_address to the target host's address and restart the agent.

OPTIONS=${OPTIONS:-/data/options.json}

ADDRESS=$(jq -r '.address // ""' "$OPTIONS")
OWNER_ADDRESS=$(jq -r '.owner_address // ""' "$OPTIONS")
INTERFACE=$(jq -r '.interface // ""' "$OPTIONS")
INTERVAL=$(jq -r '.check_interval // 60' "$OPTIONS")

case "$ADDRESS" in
    */*) ;;
    *)
        echo "ERROR: address must include a prefix, for example 192.0.2.14/32" >&2
        exit 1
        ;;
esac
case "$ADDRESS" in
    *[!0-9./]*)
        echo "ERROR: invalid address: $ADDRESS" >&2
        exit 1
        ;;
esac
case "$OWNER_ADDRESS" in
    ''|*[!0-9.]*|*.*.*.*.*)
        echo "ERROR: owner_address must be a bare IPv4 address of this host, for example 192.0.2.24" >&2
        exit 1
        ;;
esac
if [ -n "$INTERFACE" ]; then
    case "$INTERFACE" in
        *[!A-Za-z0-9_.-]*)
            echo "ERROR: invalid interface: $INTERFACE" >&2
            exit 1
            ;;
    esac
fi
case "$INTERVAL" in
    ''|*[!0-9]*)
        echo "ERROR: check_interval must be a non-negative integer" >&2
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

last_state=
while :; do
    if [ -n "$INTERFACE" ]; then
        iface=$INTERFACE
    else
        iface=$(detect_interface)
    fi

    if [ -n "$iface" ] && ip link show "$iface" >/dev/null 2>&1; then
        if ! host_has_owner_address; then
            if [ "$last_state" != "not-owner" ]; then
                echo "Not asserting $ADDRESS: owner address $OWNER_ADDRESS is not configured on this host"
                last_state="not-owner"
            fi
        elif ip -4 -o addr show dev "$iface" | grep -Fq "inet $ADDRESS "; then
            if [ "$last_state" != "present:$iface" ]; then
                echo "VIP $ADDRESS is present on $iface"
                last_state="present:$iface"
            fi
        else
            if ip addr add "$ADDRESS" dev "$iface"; then
                echo "Asserted $ADDRESS on $iface"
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
