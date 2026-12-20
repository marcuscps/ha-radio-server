#!/bin/sh
set -eu

# Assert the configured virtual IP on this host.
#
# The address is added as an ordinary secondary address on the host's
# interface, which is how the HA VIP was previously maintained by hand. It is
# deliberately not removed on shutdown: when HA stops, the network goes away
# with it; when only the agent stops, removing the VIP would cause an outage.

OPTIONS=${OPTIONS:-/data/options.json}

ADDRESS=$(jq -r '.address // ""' "$OPTIONS")
INTERFACE=$(jq -r '.interface // ""' "$OPTIONS")
INTERVAL=$(jq -r '.check_interval // 30' "$OPTIONS")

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

last_state=
while :; do
    if [ -n "$INTERFACE" ]; then
        iface=$INTERFACE
    else
        iface=$(detect_interface)
    fi

    if [ -n "$iface" ] && ip link show "$iface" >/dev/null 2>&1; then
        if ip -4 -o addr show dev "$iface" | grep -Fq "inet $ADDRESS "; then
            if [ "$last_state" != "present:$iface" ]; then
                echo "VIP $ADDRESS is present on $iface"
                last_state="present:$iface"
            fi
        else
            if ip addr replace "$ADDRESS" dev "$iface"; then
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
