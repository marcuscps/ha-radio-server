#!/bin/sh
set -eu

# Install the read-only probe agent on Proxmox or the NAS.
# Run this on the host that will be queried, not on the Pi.

SCRIPT_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
ROOT=$(CDPATH= cd -- "$SCRIPT_DIR/../.." && pwd)

CONFIG=
FORCE=0

usage() {
    cat <<'EOF'
Usage: sudo ./scripts/agent/install-agent.sh --config FILE [--force]

Installs /opt/ha-probe-agent/probe_agent.py and the ha-probe-agent systemd
unit. The configuration is copied to /etc/ha-probe-agent/config.json.

Use config/agent/proxmox.example.json or config/agent/nas.example.json as a
starting point. The existing configuration is not overwritten unless --force
is supplied.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --config)
            [ $# -ge 2 ] || { echo "Missing value for --config" >&2; exit 2; }
            CONFIG=$2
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
    echo "Run as root: sudo ./scripts/agent/install-agent.sh" >&2
    exit 1
fi

command -v python3 >/dev/null 2>&1 || {
    echo "python3 is required" >&2
    exit 1
}

if [ -n "$CONFIG" ] && [ ! -f "$CONFIG" ]; then
    echo "Configuration file not found: $CONFIG" >&2
    exit 1
fi

install -d -m 0755 /opt/ha-probe-agent
install -m 0755 "$ROOT/scripts/agent/probe_agent.py" \
    /opt/ha-probe-agent/probe_agent.py
install -m 0644 "$ROOT/systemd/agent/ha-probe-agent.service" \
    /etc/systemd/system/ha-probe-agent.service

install -d -m 0755 /etc/ha-probe-agent
if [ -n "$CONFIG" ]; then
    if [ -f /etc/ha-probe-agent/config.json ] && [ "$FORCE" -ne 1 ]; then
        echo "Configuration already exists: /etc/ha-probe-agent/config.json" >&2
        echo "Use --force to overwrite it." >&2
        exit 1
    fi
    install -o root -g root -m 0640 "$CONFIG" \
        /etc/ha-probe-agent/config.json
elif [ ! -f /etc/ha-probe-agent/config.json ]; then
    echo "No configuration installed. Re-run with --config FILE." >&2
    exit 1
fi

systemctl daemon-reload
systemctl enable --now ha-probe-agent.service

cat <<'EOF'

Installed ha-probe-agent.service.

The agent listens on the address and port in
/etc/ha-probe-agent/config.json. Restrict that port to the Pi's address with
the host firewall. The agent is read-only and only runs fixed commands from
its root-owned configuration.

Check it with:
  curl -s http://<listen-address>:<port>/healthz
  curl -s http://<listen-address>:<port>/status
EOF
