#!/bin/sh
set -eu

# Install the owner-guarded VIP agent as a Docker sidecar for an NPM container
# that has no systemd or sudo (for example Nginx Proxy Manager running as a
# Docker container on OpenMediaVault). Run this on the Docker host (OMV), not
# inside the NPM container. The NPM container itself is not modified and needs
# no sudo, shell or systemd; only the Docker daemon on the host is used.
#
# The sidecar shares the NPM container's network namespace, so it adds the VIP
# to the interface that NPM actually uses (for example a macvlan interface with
# the NPM container's LAN address). It never runs privileged or uses host
# networking, and it only gets NET_ADMIN and NET_RAW.

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)

CONTAINER=
ADDRESS=
OWNER_ADDRESS=
INTERFACE=
INTERVAL=60
FORCE=0
AGENT_NAME=ha-vip-agent

usage() {
    cat <<'USAGE'
Usage: sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh \
         --container NAME --address CIDR --owner-address IP \
         [--interface IFACE] [--interval SECONDS] [--name AGENT] [--force]

Examples:
  # Primary NPM container (NPM container has its own address 192.0.2.21)
  sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh \
    --container nginx-proxy-manager \
    --address 192.0.2.11/32 --owner-address 192.0.2.21

  # Standby NPM container while the primary is intended to own the VIP:
  # use the PRIMARY's address, not the standby's. It will not assert the VIP.
  sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh \
    --container nginx-proxy-manager \
    --address 192.0.2.11/32 --owner-address 192.0.2.21

  # After fencing the primary NPM host, move the VIP to the secondary NPM
  # (the target container's own address is 192.0.2.31)
  sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh \
    --container nginx-proxy-manager \
    --address 192.0.2.11/32 --owner-address 192.0.2.31 --force

Builds the local image ha-vip-agent:local from this directory and starts the
ha-vip-agent sidecar with --network container:<NAME>, NET_ADMIN and NET_RAW.
owner_address is the intended owner host's/container's own address, never the
VIP. The target NPM container must exist and be running when the sidecar is
created or recreated.

If the NPM container is recreated (not just restarted), the sidecar must be
recreated too so it attaches to the new network namespace. Prefer defining the
sidecar in the same Docker Compose stack with network_mode:
"service:<NPM_SERVICE>"; see docker-compose.example.yml.
USAGE
}

while [ $# -gt 0 ]; do
    case "$1" in
        --container)
            [ $# -ge 2 ] || { echo "Missing value for --container" >&2; exit 2; }
            CONTAINER=$2
            shift 2
            ;;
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
        --name)
            [ $# -ge 2 ] || { echo "Missing value for --name" >&2; exit 2; }
            AGENT_NAME=$2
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
    echo "Run as root: sudo ./scripts/host-vip-agent/install-vip-agent-docker.sh" >&2
    exit 1
fi

if [ -z "$CONTAINER" ] || [ -z "$ADDRESS" ] || [ -z "$OWNER_ADDRESS" ]; then
    echo "--container, --address and --owner-address are required." >&2
    usage >&2
    exit 2
fi

case "$CONTAINER" in
    *[!A-Za-z0-9_.-]*)
        echo "Invalid --container name: $CONTAINER" >&2
        exit 1
        ;;
esac
case "$AGENT_NAME" in
    ''|*[!A-Za-z0-9_.-]*)
        echo "Invalid --name: $AGENT_NAME" >&2
        exit 1
        ;;
esac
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
        echo "--owner-address must be the intended owner's bare IPv4 address" >&2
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

command -v docker >/dev/null 2>&1 || {
    echo "docker is required" >&2
    exit 1
}

if ! docker inspect --format '{{.State.Running}}' "$CONTAINER" 2>/dev/null \
    | grep -qx true; then
    echo "Target container must exist and be running: $CONTAINER" >&2
    echo "The sidecar shares the target's network namespace and cannot be" >&2
    echo "created while the target is stopped. If the standby NPM is stopped," >&2
    echo "add the sidecar to the NPM Compose stack instead (see" >&2
    echo "scripts/host-vip-agent/docker-compose.example.yml)." >&2
    exit 1
fi

NETWORK_MODE=$(docker inspect --format '{{.HostConfig.NetworkMode}}' "$CONTAINER" 2>/dev/null || true)
case "$NETWORK_MODE" in
    default|bridge)
        echo "WARNING: $CONTAINER uses Docker bridge networking ($NETWORK_MODE)" >&2
        echo "with published ports. The VIP should normally be asserted on the" >&2
        echo "Docker host interface with install-vip-agent.sh instead, because a" >&2
        echo "shared container network namespace cannot add a LAN VIP to the" >&2
        echo "host's bridge in this mode." >&2
        ;;
    host)
        echo "Note: $CONTAINER uses host networking. A host-level agent" >&2
        echo "(install-vip-agent.sh) on this Docker host is usually simpler." >&2
        ;;
esac

if docker inspect "$AGENT_NAME" >/dev/null 2>&1; then
    if [ "$FORCE" -ne 1 ]; then
        echo "Container already exists: $AGENT_NAME" >&2
        echo "Use --force to replace it." >&2
        exit 1
    fi
    docker rm -f "$AGENT_NAME" >/dev/null
fi

docker build -t ha-vip-agent:local "$SCRIPT_DIR"

set -- \
    --name "$AGENT_NAME" \
    --restart unless-stopped \
    --network "container:$CONTAINER" \
    --cap-drop ALL \
    --cap-add NET_ADMIN \
    --cap-add NET_RAW \
    --security-opt no-new-privileges \
    --read-only \
    -e "VIP_ADDRESS=$ADDRESS" \
    -e "VIP_OWNER_ADDRESS=$OWNER_ADDRESS" \
    -e "VIP_INTERFACE=$INTERFACE" \
    -e "VIP_CHECK_INTERVAL=$INTERVAL" \
    ha-vip-agent:local

docker run -d "$@" >/dev/null

cat <<EOF

Started container $AGENT_NAME sharing the network namespace of $CONTAINER.

  VIP:            $ADDRESS
  owner_address:  $OWNER_ADDRESS
  interface:      ${INTERFACE:-NPM container default-route interface}
  check interval: ${INTERVAL}s

Check it with:
  docker logs $AGENT_NAME
  docker inspect --format '{{.State.Status}}' $AGENT_NAME

If $CONTAINER is recreated (not just restarted), recreate $AGENT_NAME too so
it attaches to the new network namespace. Prefer defining this sidecar in the
same Docker Compose stack with network_mode: "service:<NPM_SERVICE>" so both
are created and recreated together. See docker-compose.example.yml.
EOF
