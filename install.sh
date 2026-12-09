#!/bin/sh
set -eu

# Build configuration from DEFS.json and install the HA resilience stack
# on the radio server.
#
# Radio-side files are installed but deliberately not activated. Restarting
# ser2net or radio-guard, or running radio-guard-init, can interrupt radio
# access and reset the recorded owner.

ROOT=$(CDPATH= cd -- "$(dirname -- "$0")" && pwd)
DEFS="$ROOT/config/DEFS.json"
TMP=

usage() {
    cat <<'EOF'
Usage: sudo ./install.sh [--defs PATH]

Builds configuration from DEFS.json and installs:
  - HA dashboard, monitor and generated configuration
  - radio ownership configuration and scripts
  - ser2net and radio-guard configuration files
  - systemd units

Only the HA dashboard services are restarted. Radio-side files are installed
but not activated. radio-guard-init is never run: it resets the recorded
radio owner.
EOF
}

while [ $# -gt 0 ]; do
    case "$1" in
        --defs)
            [ $# -ge 2 ] || { echo "Missing value for --defs" >&2; exit 2; }
            DEFS=$2
            shift 2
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
    echo "Run as root: sudo ./install.sh" >&2
    exit 1
fi

if [ ! -f "$DEFS" ]; then
    echo "Definitions file not found: $DEFS" >&2
    exit 1
fi

command -v python3 >/dev/null 2>&1 || {
    echo "python3 is required" >&2
    exit 1
}

cleanup() {
    [ -n "$TMP" ] && rm -rf "$TMP"
}
trap cleanup EXIT

TMP=$(mktemp -d)
OUT="$TMP/generated"

echo "==> Generating configuration from $DEFS"
python3 "$ROOT/scripts/config/generate.py" --defs "$DEFS" --output "$OUT"

if command -v nft >/dev/null 2>&1; then
    echo "==> Checking nftables syntax"
    nft -c -f "$OUT/etc/radio-guard.nft"
    nft -c -f "$OUT/etc/ha-dashboard.nft"
fi

echo "==> Ensuring the ha-monitor account exists"
if ! getent group ha-monitor >/dev/null 2>&1; then
    groupadd --system ha-monitor
fi
if ! getent passwd ha-monitor >/dev/null 2>&1; then
    useradd --system --gid ha-monitor --home-dir /nonexistent \
        --no-create-home --shell /usr/sbin/nologin ha-monitor
fi

echo "==> Ensuring the resilience state directory exists"
install -d -o ha-monitor -g ha-monitor -m 0755 /var/lib/ha-resilience

echo "==> Checking dashboard authentication"
HA_AUTH_ENABLED=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("auth_enabled", False))' \
    "$OUT/opt/ha-ha/config.json")
HA_AUTH_FILE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("auth_file", ""))' \
    "$OUT/opt/ha-ha/config.json")
HA_COOKIE_SECURE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("cookie_secure", False))' \
    "$OUT/opt/ha-ha/config.json")
if [ "$HA_AUTH_ENABLED" = "True" ]; then
    if [ -z "$HA_AUTH_FILE" ] || [ ! -f "$HA_AUTH_FILE" ]; then
        echo "ERROR: Dashboard authentication is enabled but $HA_AUTH_FILE is missing." >&2
        echo "       Create it first with:" >&2
        echo "       sudo python3 $ROOT/scripts/ha-ha/set-password.py --file $HA_AUTH_FILE" >&2
        exit 1
    fi
    if command -v runuser >/dev/null 2>&1 \
        && ! runuser -u ha-monitor -- test -r "$HA_AUTH_FILE" 2>/dev/null; then
        echo "ERROR: $HA_AUTH_FILE is not readable by ha-monitor." >&2
        echo "       Install it as root:ha-monitor with mode 0640." >&2
        exit 1
    fi
    echo "    Dashboard sign-in is enabled ($HA_AUTH_FILE)"
    if [ "$HA_COOKIE_SECURE" != "True" ]; then
        echo "    WARNING: ha.cookie_secure is false." >&2
        echo "             Enable it when the dashboard is served over HTTPS." >&2
    fi
else
    echo "    Dashboard sign-in is disabled; access relies on the dashboard firewall."
fi

echo "==> Checking dashboard TLS"
HA_TLS_ENABLED=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("tls_enabled", False))' \
    "$OUT/opt/ha-ha/config.json")
HA_TLS_CERT_FILE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("tls_cert_file", ""))' \
    "$OUT/opt/ha-ha/config.json")
HA_TLS_KEY_FILE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("tls_key_file", ""))' \
    "$OUT/opt/ha-ha/config.json")
if [ "$HA_TLS_ENABLED" = "True" ]; then
    if [ -z "$HA_TLS_CERT_FILE" ] || [ ! -f "$HA_TLS_CERT_FILE" ]; then
        echo "ERROR: Dashboard TLS is enabled but the certificate is missing:" >&2
        echo "       ${HA_TLS_CERT_FILE:-<not configured>}" >&2
        echo "       Create it first with:" >&2
        echo "       sudo python3 $ROOT/scripts/ha-ha/make-cert.py --ip <server-ip>" >&2
        exit 1
    fi
    if [ -z "$HA_TLS_KEY_FILE" ] || [ ! -f "$HA_TLS_KEY_FILE" ]; then
        echo "ERROR: Dashboard TLS is enabled but the private key is missing:" >&2
        echo "       ${HA_TLS_KEY_FILE:-<not configured>}" >&2
        echo "       Create it first with:" >&2
        echo "       sudo python3 $ROOT/scripts/ha-ha/make-cert.py --ip <server-ip>" >&2
        exit 1
    fi
    for file in "$HA_TLS_CERT_FILE" "$HA_TLS_KEY_FILE"; do
        if command -v runuser >/dev/null 2>&1 \
            && ! runuser -u ha-monitor -- test -r "$file" 2>/dev/null; then
            echo "ERROR: $file is not readable by ha-monitor." >&2
            echo "       Install it as root:ha-monitor and make the key mode 0640." >&2
            exit 1
        fi
    done
    TLS_KEY_MODE=$(stat -c %a "$HA_TLS_KEY_FILE" 2>/dev/null || echo "")
    case "$TLS_KEY_MODE" in
        *4|*5|*6|*7)
            echo "    WARNING: the TLS private key is readable by other users (mode $TLS_KEY_MODE)." >&2
            echo "             Use mode 0640 and group ha-monitor." >&2
            ;;
    esac
    if [ "$HA_COOKIE_SECURE" != "True" ]; then
        echo "    WARNING: TLS is enabled but ha.cookie_secure is false." >&2
        echo "             Session cookies could be sent over plain HTTP." >&2
    fi
    echo "    Dashboard TLS is enabled ($HA_TLS_CERT_FILE)"
else
    echo "    Dashboard TLS is disabled."
    if [ "$HA_COOKIE_SECURE" = "True" ]; then
        echo "    Secure cookies are enabled; a TLS reverse proxy must front the dashboard."
    fi
fi

echo "==> Installing HA dashboard and monitor"
install -d -m 0755 /opt/ha-ha /opt/ha-ha/dashboard
install -m 0755 \
    "$ROOT/scripts/ha-ha/web.py" \
    "$ROOT/scripts/ha-ha/monitor.py" \
    "$ROOT/scripts/ha-ha/resilience.py" \
    "$ROOT/scripts/ha-ha/auth.py" \
    "$ROOT/scripts/ha-ha/set-password.py" \
    "$ROOT/scripts/ha-ha/make-cert.py" \
    /opt/ha-ha/
install -m 0644 "$ROOT"/scripts/ha-ha/dashboard/* /opt/ha-ha/dashboard/
install -o root -g ha-monitor -m 0640 \
    "$OUT/opt/ha-ha/config.json" /opt/ha-ha/config.json

echo "==> Checking the HA long-lived token"
HA_TOKEN_FILE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("token_file", ""))' \
    "$OUT/opt/ha-ha/config.json")
if [ -n "$HA_TOKEN_FILE" ]; then
    if [ ! -f "$HA_TOKEN_FILE" ]; then
        echo "WARNING: HA token not found at $HA_TOKEN_FILE" >&2
        echo "         Zigbee2MQTT and OTBR checks will report UNKNOWN until it is installed." >&2
    elif command -v runuser >/dev/null 2>&1 \
        && ! runuser -u ha-monitor -- test -r "$HA_TOKEN_FILE" 2>/dev/null; then
        echo "WARNING: $HA_TOKEN_FILE is not readable by ha-monitor" >&2
        echo "         Install it as root:ha-monitor with mode 0640." >&2
    else
        echo "    $HA_TOKEN_FILE is present"
    fi
fi

HA_CONTROLS=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("controls_enabled", False))' \
    "$OUT/opt/ha-ha/config.json")
HA_CONTROL_TOKEN_FILE=$(python3 -c \
    'import json,sys; print(json.load(open(sys.argv[1])).get("ha", {}).get("control_token_file", ""))' \
    "$OUT/opt/ha-ha/config.json")
if [ "$HA_CONTROLS" = "True" ]; then
    echo "    HA radio app controls are enabled"
    echo "    The control token must belong to a Home Assistant admin user."
    if [ -n "$HA_CONTROL_TOKEN_FILE" ] \
        && [ "$HA_CONTROL_TOKEN_FILE" != "$HA_TOKEN_FILE" ]; then
        if [ ! -f "$HA_CONTROL_TOKEN_FILE" ]; then
            echo "WARNING: HA control token not found at $HA_CONTROL_TOKEN_FILE" >&2
            echo "         App start and stop will fail until it is installed." >&2
        elif command -v runuser >/dev/null 2>&1 \
            && ! runuser -u ha-monitor -- test -r "$HA_CONTROL_TOKEN_FILE" 2>/dev/null; then
            echo "WARNING: $HA_CONTROL_TOKEN_FILE is not readable by ha-monitor" >&2
            echo "         Install it as root:ha-monitor with mode 0640." >&2
        else
            echo "    $HA_CONTROL_TOKEN_FILE is present"
        fi
    fi
else
    echo "    HA radio app controls are disabled"
fi

echo "==> Installing radio ownership configuration and scripts"
install -d -m 0755 /opt/radio-ownership
install -o root -g root -m 0644 \
    "$OUT/opt/radio-ownership/config.json" /opt/radio-ownership/config.json
install -m 0755 \
    "$ROOT/scripts/radio-server/radio-ownerctl" \
    "$ROOT/scripts/radio-server/radio-owner-primary" \
    "$ROOT/scripts/radio-server/radio-owner-standby" \
    "$ROOT/scripts/radio-server/radio-guard-init" \
    "$ROOT/scripts/radio-server/radio-guard-recover" \
    "$ROOT/scripts/radio-server/radio-status" \
    /usr/local/sbin/

echo "==> Installing ser2net and radio-guard configuration"
install -m 0644 "$OUT/etc/ser2net.yaml" /etc/ser2net.yaml
install -m 0644 "$OUT/etc/default/ser2net" /etc/default/ser2net
install -m 0644 "$OUT/etc/radio-guard.nft" /etc/radio-guard.nft

echo "==> Installing dashboard firewall configuration"
install -m 0644 "$OUT/etc/ha-dashboard.nft" /etc/ha-dashboard.nft

echo "==> Installing systemd units"
install -m 0644 \
    "$ROOT/systemd/ha-ha/ha-dashboard-firewall.service" \
    "$ROOT/systemd/ha-ha/ha-ha-monitor.service" \
    /etc/systemd/system/
install -m 0644 "$OUT/etc/systemd/system/ha-ha-web.service" \
    /etc/systemd/system/ha-ha-web.service
install -m 0644 \
    "$OUT/etc/systemd/system/ha-ha-certificate-renew.service" \
    "$ROOT/systemd/ha-ha/ha-ha-certificate-renew.timer" \
    /etc/systemd/system/
install -m 0644 \
    "$ROOT/systemd/radio-server/radio-guard.service" \
    "$ROOT/systemd/radio-server/ha-radio-status.service" \
    "$ROOT/systemd/radio-server/ha-radio-status.timer" \
    /etc/systemd/system/
install -d -m 0755 /etc/systemd/system/ser2net.service.d
install -m 0644 \
    "$ROOT/systemd/radio-server/ser2net.service.d/radio-guard.conf" \
    /etc/systemd/system/ser2net.service.d/radio-guard.conf

systemctl daemon-reload

echo "==> Enabling and restarting HA services"
systemctl enable ha-dashboard-firewall.service ha-ha-monitor.service ha-ha-web.service
systemctl restart ha-dashboard-firewall.service
systemctl restart ha-ha-monitor.service
systemctl restart ha-ha-web.service

if [ "$HA_TLS_ENABLED" = "True" ]; then
    echo "==> Enabling dashboard certificate renewal timer"
    systemctl enable --now ha-ha-certificate-renew.timer
else
    systemctl disable --now ha-ha-certificate-renew.timer 2>/dev/null || true
fi

echo "==> Starting read-only radio status collector"
systemctl enable --now ha-radio-status.timer
if ! systemctl start ha-radio-status.service; then
    echo "WARNING: radio status collector did not run; the dashboard will show UNKNOWN" >&2
fi

cat <<'EOF'

Installed.

HA services restarted:
  ha-dashboard-firewall.service
  ha-ha-monitor.service
  ha-ha-web.service

Read-only radio status collector enabled:
  ha-radio-status.timer
  ha-radio-status.service (runs radio-ownerctl status --json)

Radio-side files were installed but NOT activated:
  /etc/ser2net.yaml
  /etc/default/ser2net
  /etc/radio-guard.nft
  /etc/systemd/system/radio-guard.service
  /etc/systemd/system/ser2net.service.d/radio-guard.conf

Do not restart ser2net or radio-guard as part of a routine deployment:
radio-guard-init resets the recorded radio owner to null. Apply radio-side
changes deliberately during a maintenance window.

Set or replace the dashboard password with:
  sudo python3 /opt/ha-ha/set-password.py
Then set ha.auth_enabled to true in DEFS.json and reinstall.

Create or replace the dashboard TLS certificate with:
  sudo python3 /opt/ha-ha/make-cert.py --ip <radio-server-ip>
Then set ha.tls_enabled and ha.cookie_secure to true in DEFS.json and
reinstall. Clients that do not trust /etc/ha-ha/tls/ca.crt will show a
certificate warning; the connection is still encrypted.

When TLS is enabled, ha-ha-certificate-renew.timer checks daily and renews
the server certificate when it has less than 30 days left. Renewal keeps the
private CA, so clients that trust it do not need to change.

/etc/nftables.conf was not modified.
EOF
