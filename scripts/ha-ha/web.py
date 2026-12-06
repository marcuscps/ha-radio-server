#!/usr/bin/env python3
"""Read-only web dashboard for HA resilience diagnostics."""

import argparse
import concurrent.futures
import json
import logging
import os
import shutil
import socket
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

CONFIG = Path("/opt/ha-ha/config.json")
STATE_FILE = Path("/var/lib/ha-resilience/state.json")
JOURNAL = Path("/var/lib/ha-resilience/journal.jsonl")
RADIO_STATUS = Path("/var/lib/ha-resilience/radio-status.json")
DASHBOARD_DIR = Path(os.environ.get(
    "HA_DASHBOARD_DIR",
    str(Path(__file__).resolve().parent / "dashboard"),
))

STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/api.js": ("api.js", "text/javascript; charset=utf-8"),
    "/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/styles.css": ("styles.css", "text/css; charset=utf-8"),
}

CONTENT_SECURITY_POLICY = (
    "default-src 'none'; "
    "script-src 'self'; "
    "style-src 'self'; "
    "connect-src 'self'; "
    "img-src 'self' data:; "
    "base-uri 'none'; "
    "form-action 'none'; "
    "frame-ancestors 'none'"
)


def read_config():
    config = json.loads(CONFIG.read_text())
    required = {
        "interface", "gateway", "targets", "services",
        "ha_http_port", "probe_timeout_seconds",
    }
    missing = required - set(config)
    if missing:
        raise ValueError("Missing config keys: " + ", ".join(sorted(missing)))
    return config


def interface_state(interface):
    try:
        return (
            "HEALTHY"
            if Path(f"/sys/class/net/{interface}/operstate")
            .read_text().strip() == "up"
            else "UNHEALTHY"
        )
    except OSError:
        return "UNKNOWN"


def ping(address):
    try:
        result = subprocess.run(
            ["/usr/bin/ping", "-n", "-c", "1", "-W", "2", address],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=3,
        )
        return result.returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return None


def read_neighbor(address):
    ip = shutil.which("ip")
    if ip:
        try:
            result = subprocess.run(
                [ip, "neigh", "show", address],
                capture_output=True, text=True, timeout=2,
            )
        except (OSError, subprocess.TimeoutExpired):
            return None

        fields = result.stdout.split()
        if "lladdr" in fields:
            index = fields.index("lladdr")
            if index + 1 < len(fields):
                mac = fields[index + 1].lower()
                if mac != "00:00:00:00:00:00":
                    return mac
        return None

    try:
        lines = Path("/proc/net/arp").read_text().splitlines()
    except OSError:
        return None

    for line in lines[1:]:
        fields = line.split()
        if len(fields) >= 4 and fields[0] == address:
            mac = fields[3].lower()
            if mac != "00:00:00:00:00:00":
                return mac
    return None


def arp_mac(address):
    # Ping first so the kernel revalidates a stale neighbour entry. The MAC is
    # still learned from the ARP exchange even if ICMP is filtered.
    ping(address)
    return read_neighbor(address)


def vip_owner(spec):
    address = spec.get("address")
    if not isinstance(address, str) or not address:
        return None

    vip_mac = arp_mac(address)
    if not vip_mac:
        return None

    matches = {}
    for side in ("primary", "secondary"):
        candidate = spec.get(side)
        if isinstance(candidate, str) and candidate:
            mac = arp_mac(candidate)
            if mac:
                matches[mac] = side

    return {"owner": matches.get(vip_mac), "mac": vip_mac}


def vip_fact(result, expected_owner=None):
    if not isinstance(result, dict):
        return {"text": "unreachable", "status": "UNKNOWN"}

    owner = result.get("owner")
    mac = result.get("mac")
    if owner:
        status = "HEALTHY"
        if (
            expected_owner in {"primary", "secondary"}
            and owner != expected_owner
        ):
            status = "UNHEALTHY"
        return {"text": f"{owner} ({mac})", "status": status}

    return {"text": f"unknown ({mac})", "status": "UNKNOWN"}


def radio_fact():
    try:
        data = json.loads(RADIO_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        return {"text": "not available", "status": "UNKNOWN"}

    if not isinstance(data, dict):
        return {"text": "invalid status", "status": "UNKNOWN"}

    if data.get("error"):
        return {"text": "error", "status": "UNKNOWN"}

    checked = data.get("checked_at")
    if not isinstance(checked, str):
        return {"text": "stale", "status": "UNKNOWN"}
    try:
        parsed = datetime.fromisoformat(checked)
    except ValueError:
        return {"text": "stale", "status": "UNKNOWN"}
    if parsed.tzinfo is None:
        return {"text": "stale", "status": "UNKNOWN"}
    if (
        datetime.now(timezone.utc) - parsed
    ).total_seconds() > 60:
        return {"text": "stale", "status": "UNKNOWN"}

    owner = data.get("recorded_owner")
    firewall = data.get("firewall_owner_ips")
    if not isinstance(firewall, list):
        firewall = []

    if owner in {"primary", "secondary"}:
        text = owner
        if firewall:
            text += f" ({', '.join(str(ip) for ip in firewall)})"
    else:
        text = "none"

    if data.get("errors"):
        return {"text": text, "status": "UNKNOWN"}
    if data.get("owner_consistent") is False:
        return {"text": text + " (mismatch)", "status": "UNHEALTHY"}
    return {"text": text, "status": "HEALTHY"}


def http_probe(address, port, timeout, path="/"):
    request = urllib.request.Request(
        f"http://{address}:{port}{path}",
        headers={"User-Agent": "ha-resilience-dashboard/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def read_token(path):
    try:
        token = Path(path).read_text().strip()
    except (OSError, UnicodeError):
        return None
    return token or None


def ha_entity_probe(address, port, entity, token_file, timeout):
    """Return True/False/None for a Home Assistant entity state.

    ``on`` is healthy, ``off`` and ``unavailable`` are not running, and an
    unreadable token or an authorisation failure is indeterminate. A missing
    entity is treated as not running.
    """
    token = read_token(token_file)
    if token is None:
        return None

    url = (
        f"http://{address}:{port}/api/states/"
        f"{urllib.parse.quote(entity, safe='')}"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "ha-resilience-dashboard/1.0",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.load(response)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            return False
        return None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return False

    state = payload.get("state") if isinstance(payload, dict) else None
    if state == "on":
        return True
    if state in {"off", "unavailable"}:
        return False
    return None


EXPECTED_STATES = ("running", "stopped")


def expected_stopped(side_spec):
    """Return True when this side is normally stopped.

    A side that is expected to be stopped is reported as STANDBY when the
    probe does not find it running, instead of UNHEALTHY.
    """
    value = side_spec.get("expected_state", "running")
    if value not in EXPECTED_STATES:
        raise ValueError(
            "expected_state must be 'running' or 'stopped'; "
            f"got {value!r}"
        )
    return value == "stopped"


def expected_stopped_hosts(config):
    names = config.get("expected_stopped_hosts", [])
    if not isinstance(names, list) or not all(
        isinstance(name, str) for name in names
    ):
        raise ValueError(
            "config.expected_stopped_hosts must be a list of host names"
        )
    unknown = set(names) - set(config["targets"])
    if unknown:
        raise ValueError(
            "config.expected_stopped_hosts contains unknown hosts: "
            + ", ".join(sorted(unknown))
        )
    return frozenset(names)


def service_specs(config):
    services = config.get("services")
    if not isinstance(services, list) or not services:
        raise ValueError(
            "config.services must be a non-empty list; "
            "regenerate the monitor configuration"
        )

    for service in services:
        if not isinstance(service, dict):
            continue
        for side in ("primary", "secondary"):
            side_spec = service.get(side)
            if (
                isinstance(side_spec, dict)
                and isinstance(side_spec.get("probe"), dict)
            ):
                expected_stopped(side_spec)

    return services


def probe_value(spec, timeout):
    """Run a generic probe. Returns True, False, or None for unsupported input."""
    if not isinstance(spec, dict):
        return None

    kind = spec.get("type")

    try:
        if kind == "http":
            address = spec["address"]
            port = spec["port"]
            path = spec.get("path", "/")
            if (
                not isinstance(address, str)
                or isinstance(port, bool)
                or not isinstance(port, int)
                or not isinstance(path, str)
                or not path.startswith("/")
            ):
                return None
            return http_probe(address, port, timeout, path)

        if kind == "tcp":
            address = spec["address"]
            port = spec["port"]
            if (
                not isinstance(address, str)
                or isinstance(port, bool)
                or not isinstance(port, int)
            ):
                return None
            with socket.create_connection((address, port), timeout=timeout):
                return True

        if kind == "agent":
            address = spec.get("address")
            port = spec.get("port")
            target = spec.get("target")
            if (
                not isinstance(address, str)
                or isinstance(port, bool)
                or not isinstance(port, int)
                or not isinstance(target, str)
                or not target
            ):
                return None

            url = (
                f"http://{address}:{port}/status/"
                f"{urllib.parse.quote(target, safe='')}"
            )
            request = urllib.request.Request(
                url,
                headers={"User-Agent": "ha-resilience-dashboard/1.0"},
            )
            try:
                with urllib.request.urlopen(
                    request, timeout=timeout
                ) as response:
                    payload = json.load(response)
            except (
                urllib.error.URLError,
                TimeoutError,
                OSError,
                ValueError,
            ):
                return None

            state = payload.get("state") if isinstance(payload, dict) else None
            if state == "running":
                return True
            if state == "stopped":
                return False
            return None

        if kind == "ha_entity":
            address = spec.get("address")
            port = spec.get("port")
            entity = spec.get("entity")
            token_file = spec.get("token_file")
            if (
                not isinstance(address, str)
                or isinstance(port, bool)
                or not isinstance(port, int)
                or not isinstance(entity, str)
                or not entity
                or not isinstance(token_file, str)
                or not token_file
            ):
                return None
            return ha_entity_probe(
                address, port, entity, token_file, timeout
            )

        if kind == "dns":
            name = spec["name"]
            if not isinstance(name, str) or not name.strip():
                return None

            getent = shutil.which("getent")
            if not getent:
                return None

            result = subprocess.run(
                [getent, "hosts", name],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=timeout,
            )
            if result.returncode != 0:
                return False

            expect = spec.get("expect")
            if isinstance(expect, str) and expect:
                addresses = [
                    line.split()[0]
                    for line in result.stdout.splitlines()
                    if line.split()
                ]
                return expect in addresses

            return True

    except (KeyError, OSError, subprocess.TimeoutExpired, ValueError):
        return False

    return None


def describe_probe(spec):
    if not isinstance(spec, dict):
        return "invalid probe"

    kind = spec.get("type")
    if kind == "http":
        return (
            f"HTTP {spec.get('address')}:{spec.get('port')}"
            f"{spec.get('path', '/')}"
        )
    if kind == "tcp":
        return f"TCP {spec.get('address')}:{spec.get('port')}"
    if kind == "dns":
        return f"DNS {spec.get('name')}"
    if kind == "agent":
        return (
            f"Agent {spec.get('address')}:{spec.get('port')} "
            f"{spec.get('target')}"
        )
    if kind == "ha_entity":
        return (
            f"HA entity {spec.get('entity')} via "
            f"{spec.get('address')}:{spec.get('port')}"
        )
    return "unsupported probe"


def service_checks(service):
    """Return the well-formed add-on checks declared on a service."""
    checks = service.get("checks")
    if not isinstance(checks, list):
        return []

    result = []
    for check in checks:
        if (
            isinstance(check, dict)
            and isinstance(check.get("id"), str)
            and check["id"]
        ):
            result.append(check)
    return result


def check_side_probe(check, side):
    side_spec = check.get(side)
    if not isinstance(side_spec, dict):
        return None
    probe = side_spec.get("probe")
    return probe if isinstance(probe, dict) else None


def ha_side_health(core_value, check_values, expected_stopped=False):
    """Aggregate HA core with its add-on checks.

    A down core is UNHEALTHY. A healthy core with a failed check is DEGRADED.
    An indeterminate core or check is UNKNOWN. On an expected-stopped side,
    the normal stopped state remains STANDBY.
    """
    core = health(core_value, expected_stopped)
    if core == "UNHEALTHY":
        return "UNHEALTHY"
    if core == "STANDBY":
        return "STANDBY"
    if core == "UNKNOWN":
        return "UNKNOWN"

    states = [health(value, expected_stopped) for value in check_values]
    if "UNHEALTHY" in states:
        return "DEGRADED"
    if "UNKNOWN" in states:
        return "UNKNOWN"
    if "STANDBY" in states:
        return "STANDBY" if expected_stopped else "DEGRADED"
    return "HEALTHY"


def service_side_health(service, service_id, side, side_spec, results):
    stopped = expected_stopped(side_spec)
    values = [
        results.get(f"check:{service_id}:{side}:{check['id']}")
        for check in service_checks(service)
        if check_side_probe(check, side) is not None
    ]
    return ha_side_health(
        results.get(f"service:{service_id}:{side}"),
        values,
        stopped,
    )


def build_service_rows(services, results, components):
    rows = []

    for service in services:
        if not isinstance(service, dict):
            continue

        service_id = service.get("id")
        if not isinstance(service_id, str) or not service_id:
            continue

        row = {
            "id": service_id,
            "label": service.get("label") or service_id,
        }
        if service.get("separator") is True:
            row["separator"] = True

        for side in ("primary", "secondary"):
            side_spec = service.get(side)
            probe = (
                side_spec.get("probe")
                if isinstance(side_spec, dict)
                else None
            )
            if not isinstance(probe, dict):
                row[side] = None
                continue

            stopped = expected_stopped(side_spec)
            core_status = health(
                results.get(f"service:{service_id}:{side}"), stopped
            )
            status = service_side_health(
                service, service_id, side, side_spec, results
            )

            checks = []
            for check in service_checks(service):
                if check_side_probe(check, side) is None:
                    continue
                checks.append({
                    "id": check["id"],
                    "label": check.get("label") or check["id"],
                    "health": health(
                        results.get(
                            f"check:{service_id}:{side}:{check['id']}"
                        ),
                        stopped,
                    ),
                })

            if checks:
                detail = "; ".join(
                    [f"HA core={core_status}"]
                    + [f"{item['label']}={item['health']}" for item in checks]
                )
            else:
                detail = f"{describe_probe(probe)}: {core_status}"
            if stopped:
                detail += " (expected stopped)"

            row[side] = {
                "label": side_spec.get("label") or side.title(),
                "health": status,
                "detail": detail,
            }
            if checks:
                row[side]["checks"] = checks

        component = service.get("component")
        if isinstance(component, str) and component:
            owner = components.get(component, {}).get("active_owner")
            row["ownership"] = {
                "owner": owner,
                "note": (
                    f"{row['label']} ownership: {owner or 'UNKNOWN'}. "
                    "No selection means component ownership is not recorded."
                ),
            }

        rows.append(row)

    return rows


def build_host_row(services, results, controller_data, stopped_hosts=()):
    primary_checks = [
        (
            "Proxmox",
            health(
                results.get("host:proxmox"),
                "proxmox" in stopped_hosts,
            ),
        ),
        (
            "Primary HAOS",
            health(
                results.get("host:primary_ha"),
                "primary_ha" in stopped_hosts,
            ),
        ),
    ]
    secondary_checks = [
        (
            "NAS",
            health(results.get("host:nas"), "nas" in stopped_hosts),
        ),
        (
            "Standby HAOS",
            health(
                results.get("host:standby_ha"),
                "standby_ha" in stopped_hosts,
            ),
        ),
    ]

    for service in services:
        if not isinstance(service, dict) or not service.get("component"):
            continue
        service_id = service.get("id")
        if not isinstance(service_id, str) or not service_id:
            continue
        label = service.get("label") or service_id
        for side, checks in (
            ("primary", primary_checks),
            ("secondary", secondary_checks),
        ):
            side_spec = service.get(side)
            if (
                isinstance(side_spec, dict)
                and isinstance(side_spec.get("probe"), dict)
            ):
                checks.append((
                    label,
                    service_side_health(
                        service, service_id, side, side_spec, results
                    ),
                ))

    def summarise(checks):
        return "; ".join(
            f"{label}={state}" for label, state in checks
        )

    primary = aggregate_health(
        *(host_health(state) for _, state in primary_checks)
    )
    secondary = aggregate_health(
        *(host_health(state) for _, state in secondary_checks)
    )

    owner = str(controller_data.get("owner", "UNKNOWN")).lower()
    if owner not in {"primary", "secondary"}:
        owner = None

    return {
        "id": "host",
        "label": "Host",
        "primary": {
            "label": "Primary",
            "health": primary,
            "detail": summarise(primary_checks),
        },
        "secondary": {
            "label": "Secondary",
            "health": secondary,
            "detail": summarise(secondary_checks),
        },
        "ownership": {
            "owner": owner,
            "note": (
                f"Recorded overall controller ownership: {owner or 'UNKNOWN'}. "
                "This is a display only, not a switching control."
            ),
        },
    }


def health(value, expected_stopped=False):
    if value is True:
        return "HEALTHY"
    if value is False:
        return "STANDBY" if expected_stopped else "UNHEALTHY"
    return "UNKNOWN"


def host_health(state):
    """Host summary health: an expected standby is a satisfied state."""
    return "HEALTHY" if state == "STANDBY" else state


def aggregate_health(*values):
    """AND health values: failure wins, then degraded, unknown, standby."""
    if any(value == "UNHEALTHY" for value in values):
        return "UNHEALTHY"
    if any(value == "DEGRADED" for value in values):
        return "DEGRADED"
    if any(value == "UNKNOWN" for value in values):
        return "UNKNOWN"
    if any(value == "STANDBY" for value in values):
        return "STANDBY"
    if values and all(value == "HEALTHY" for value in values):
        return "HEALTHY"
    return "UNKNOWN"


def monitor_status():
    try:
        result = subprocess.run(
            ["systemctl", "is-active", "ha-ha-monitor.service"],
            capture_output=True, text=True, timeout=3,
        )
        return result.stdout.strip() or "UNKNOWN"
    except (OSError, subprocess.TimeoutExpired):
        return "UNKNOWN"


# Load the controller library from the installed dashboard directory.
# Importing it does not run its CLI or perform controller operations.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import resilience as controller


def controller_snapshot(limit=10):
    """Return controller status and recent events from one validated read."""
    controller.STATE_FILE = STATE_FILE
    controller.JOURNAL = JOURNAL

    state_exists = STATE_FILE.exists()
    journal_exists = JOURNAL.exists()

    if not state_exists and not journal_exists:
        return (
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "NOT INITIALISED",
                "components": {},
            },
            [],
        )

    if state_exists != journal_exists:
        return (
            {
                "state": "INVALID",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "INVALID",
                "components": {},
            },
            [],
        )

    try:
        state = json.loads(STATE_FILE.read_text())
        controller.validate_state(state)

        events = controller.read_journal()
        journal_state = controller.state_from_journal(events)

        if state != journal_state:
            raise RuntimeError("State file and journal disagree")

        status = {
            "state": state["state"],
            "owner": state["active_owner"] or "UNKNOWN",
            "updated_at": state["updated_at"],
            "validation": "VALID",
            "components": state.get("components", {}),
        }

        recent = [
            {
                key: event.get(key)
                for key in (
                    "timestamp", "event", "state",
                    "active_owner", "reason",
                )
            }
            for event in events[-limit:]
        ]

        return status, recent

    except (OSError, ValueError, RuntimeError, json.JSONDecodeError):
        return (
            {
                "state": "INVALID",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "INVALID",
                "components": {},
            },
            [],
        )


def controller_status():
    return controller_snapshot()[0]


def recent_events(limit=10):
    return controller_snapshot(limit)[1]


def collect_status():
    config = read_config()
    targets = config["targets"]
    services = service_specs(config)
    stopped_hosts = expected_stopped_hosts(config)
    timeout = config["probe_timeout_seconds"]

    interface = config["interface"]
    interface_status = interface_state(interface)

    gateway = (
        ping(config["gateway"])
        if interface_status == "HEALTHY"
        else None
    )

    jobs = {
        "host:proxmox": lambda: ping(targets["proxmox"]),
        "host:primary_ha": lambda: ping(targets["primary_ha"]),
        "host:nas": lambda: ping(targets["nas"]),
        "host:standby_ha": lambda: ping(targets["standby_ha"]),
    }

    for service in services:
        if not isinstance(service, dict):
            continue
        service_id = service.get("id")
        if not isinstance(service_id, str) or not service_id:
            continue

        for side in ("primary", "secondary"):
            side_spec = service.get(side)
            probe = (
                side_spec.get("probe")
                if isinstance(side_spec, dict)
                else None
            )
            if not isinstance(probe, dict):
                continue
            jobs[f"service:{service_id}:{side}"] = (
                lambda spec=probe: probe_value(spec, timeout)
            )

        for check in service_checks(service):
            for side in ("primary", "secondary"):
                probe = check_side_probe(check, side)
                if probe is None:
                    continue
                jobs[
                    f"check:{service_id}:{side}:{check['id']}"
                ] = lambda spec=probe: probe_value(spec, timeout)

    vips = config.get("vips")
    if isinstance(vips, dict):
        for name, spec in vips.items():
            if (
                isinstance(spec, dict)
                and isinstance(spec.get("address"), str)
                and spec["address"]
            ):
                jobs[f"vip:{name}"] = lambda spec=spec: vip_owner(spec)

    if gateway is True:
        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(jobs)
        ) as pool:
            futures = {
                name: pool.submit(job) for name, job in jobs.items()
            }
            results = {}
            for name, future in futures.items():
                try:
                    results[name] = future.result()
                except Exception:
                    results[name] = None
    else:
        results = {name: None for name in jobs}

    controller_data, events = controller_snapshot()
    components = controller_data.get("components", {})

    infrastructure = {
        f"Pi interface ({interface})": interface_status,
        f"Gateway ({config['gateway']})": health(gateway),
    }

    if isinstance(vips, dict):
        for name, spec in vips.items():
            if not isinstance(spec, dict):
                continue
            address = spec.get("address")
            if not isinstance(address, str) or not address:
                continue
            label = spec.get("label") or f"{name.upper()} VIP"
            expected = None
            if name == "ha":
                owner = controller_data.get("owner")
                if isinstance(owner, str):
                    expected = owner.lower()
            elif name == "npm":
                owner = components.get("nginx_proxy_manager", {}).get(
                    "active_owner"
                )
                if isinstance(owner, str):
                    expected = owner.lower()
            infrastructure[f"{label} ownership ({address})"] = vip_fact(
                results.get(f"vip:{name}"), expected
            )

    infrastructure["Radio ownership"] = radio_fact()

    return {
        "services": [
            build_host_row(
                services, results, controller_data, stopped_hosts
            ),
            *build_service_rows(services, results, components),
        ],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "controller": controller_data,
        "monitor": monitor_status(),
        "infrastructure": infrastructure,
        "events": events,
        "mode": "READ_ONLY",
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "HAResilienceDashboard/1.0"

    def do_GET(self):
        path = self.path.split("?", 1)[0]

        if path == "/api/status":
            self.send_status()
            return

        route = STATIC_ROUTES.get(path)
        if route is None:
            self.send_error(404)
            return

        filename, content_type = route
        try:
            body = (DASHBOARD_DIR / filename).read_bytes()
        except OSError:
            logging.exception("Dashboard asset unavailable: %s", filename)
            self.send_error(503, "Dashboard asset unavailable")
            return

        self.respond(200, content_type, body)

    def send_status(self):
        try:
            body = json.dumps(
                collect_status(), separators=(",", ":")
            ).encode()
        except Exception:
            logging.exception("Status collection failed")
            body = json.dumps({
                "error": "Status collection failed",
                "mode": "READ_ONLY",
            }).encode()
            self.respond(503, "application/json", body)
            return

        self.respond(200, "application/json", body)

    def respond(self, status, content_type, body):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        self.send_error(405, "Read-only dashboard")

    def log_message(self, fmt, *args):
        logging.info("%s - %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True
    logging.info("Read-only dashboard listening on %s:%s",
                 args.host, args.port)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
