#!/usr/bin/env python3

import concurrent.futures
import json
import logging
import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

CONFIG = json.loads(Path("/opt/ha-ha/config.json").read_text())

INTERVAL = CONFIG["interval_seconds"]
FAILURES_REQUIRED = CONFIG["failure_threshold"]
RECOVERY_SECONDS = CONFIG["recovery_seconds"]
FAILBACK_SECONDS = CONFIG["failback_stability_seconds"]
INTERFACE = CONFIG["interface"]
GATEWAY = CONFIG["gateway"]
TARGETS = CONFIG["targets"]
TIMEOUT = CONFIG["probe_timeout_seconds"]

SERVICES = CONFIG.get("services")
if not isinstance(SERVICES, list) or not SERVICES:
    raise SystemExit(
        "config.services must be a non-empty list; "
        "regenerate /opt/ha-ha/config.json"
    )

EXPECTED_STOPPED_HOSTS = CONFIG.get("expected_stopped_hosts", [])
if not isinstance(EXPECTED_STOPPED_HOSTS, list) or not all(
    isinstance(name, str) for name in EXPECTED_STOPPED_HOSTS
):
    raise SystemExit(
        "config.expected_stopped_hosts must be a list of host names; "
        "regenerate /opt/ha-ha/config.json"
    )

unknown_hosts = set(EXPECTED_STOPPED_HOSTS) - set(TARGETS)
if unknown_hosts:
    raise SystemExit(
        "config.expected_stopped_hosts contains unknown hosts: "
        + ", ".join(sorted(unknown_hosts))
    )


def expected_stopped(side_spec):
    value = side_spec.get("expected_state", "running")
    if value not in ("running", "stopped"):
        raise SystemExit(
            "service expected_state must be 'running' or 'stopped'; "
            f"got {value!r}"
        )
    return value == "stopped"

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)


class HealthTracker:
    def __init__(self, name, expected_stopped=False):
        self.name = name
        self.expected_stopped = expected_stopped
        self.state = "UNKNOWN"
        self.failures = 0
        self.success_since = None

    def update(self, healthy):
        now = time.monotonic()

        if healthy is None:
            self.set_unknown("probe result is indeterminate")
            return

        if self.expected_stopped and healthy is False:
            self.success_since = None
            self.failures += 1

            if self.state != "STANDBY":
                self.state = "STANDBY"
                logging.info(
                    "%s state changed to STANDBY (expected stopped)",
                    self.name,
                )
            return

        if healthy:
            self.failures = 0

            if self.state == "HEALTHY":
                self.success_since = None
                return

            if self.success_since is None:
                self.success_since = now

            if now - self.success_since >= RECOVERY_SECONDS:
                self.state = "HEALTHY"
                self.success_since = None
                logging.info("%s state changed to HEALTHY", self.name)

        else:
            self.success_since = None
            self.failures += 1

            if self.failures >= FAILURES_REQUIRED and self.state != "UNHEALTHY":
                self.state = "UNHEALTHY"
                logging.warning(
                    "%s state changed to UNHEALTHY after %s consecutive failures",
                    self.name,
                    self.failures,
                )

        return

    def set_unknown(self, reason="Pi network is unavailable"):
        self.failures = 0
        self.success_since = None

        if self.state != "UNKNOWN":
            self.state = "UNKNOWN"
            logging.warning(
                "%s state changed to UNKNOWN because %s",
                self.name,
                reason,
            )


def interface_up():
    try:
        state = Path(f"/sys/class/net/{INTERFACE}/operstate").read_text().strip()
        return state == "up"
    except OSError:
        return False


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
        return False


def http_healthy(spec):
    url = f"http://{spec['address']}:{spec['port']}{spec.get('path', '/')}"
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "ha-ha-observer/1.0"},
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            return response.status == 200
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def tcp_healthy(spec):
    with socket.create_connection(
        (spec["address"], spec["port"]), timeout=TIMEOUT
    ):
        return True


def agent_healthy(spec):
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
        headers={"User-Agent": "ha-ha-observer/1.0"},
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            payload = json.load(response)
    except (urllib.error.URLError, TimeoutError, OSError, ValueError):
        return None

    state = payload.get("state") if isinstance(payload, dict) else None
    if state == "running":
        return True
    if state == "stopped":
        return False
    return None


def dns_healthy(spec):
    getent = shutil.which("getent")
    if not getent:
        return None

    result = subprocess.run(
        [getent, "hosts", spec["name"]],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
        timeout=TIMEOUT,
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


def ha_entity_healthy(spec):
    token_file = spec.get("token_file")
    entity = spec.get("entity")
    if (
        not isinstance(token_file, str)
        or not token_file
        or not isinstance(entity, str)
        or not entity
    ):
        return None

    try:
        token = Path(token_file).read_text().strip()
    except (OSError, UnicodeError):
        return None
    if not token:
        return None

    url = (
        f"http://{spec['address']}:{spec['port']}/api/states/"
        f"{urllib.parse.quote(entity, safe='')}"
    )
    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"Bearer {token}",
            "User-Agent": "ha-ha-observer/1.0",
        },
    )

    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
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


PROBES = {
    "http": http_healthy,
    "tcp": tcp_healthy,
    "agent": agent_healthy,
    "dns": dns_healthy,
    "ha_entity": ha_entity_healthy,
}


def run_probe(spec):
    if not isinstance(spec, dict):
        return None

    probe = PROBES.get(spec.get("type"))
    if probe is None:
        return None

    try:
        return probe(spec)
    except (
        KeyError, OSError, TypeError,
        subprocess.TimeoutExpired, ValueError,
    ):
        return False


trackers = {
    "host:proxmox": HealthTracker(
        "Proxmox host", "proxmox" in EXPECTED_STOPPED_HOSTS
    ),
    "host:primary_ha": HealthTracker(
        "Primary HAOS host", "primary_ha" in EXPECTED_STOPPED_HOSTS
    ),
    "host:nas": HealthTracker(
        "NAS host", "nas" in EXPECTED_STOPPED_HOSTS
    ),
    "host:standby_ha": HealthTracker(
        "Standby HAOS host", "standby_ha" in EXPECTED_STOPPED_HOSTS
    ),
}

ha_service_id = None
ha_service = None


def service_checks(service):
    checks = service.get("checks")
    if not isinstance(checks, list):
        return []
    return [
        check for check in checks
        if isinstance(check, dict)
        and isinstance(check.get("id"), str)
        and check["id"]
    ]


def check_side_probe(check, side):
    side_spec = check.get(side)
    if not isinstance(side_spec, dict):
        return None
    probe = side_spec.get("probe")
    return probe if isinstance(probe, dict) else None


for service in SERVICES:
    if not isinstance(service, dict):
        continue

    service_id = service.get("id")
    if not isinstance(service_id, str) or not service_id:
        continue

    if service.get("component") == "home_assistant":
        ha_service_id = service_id
        ha_service = service

    label = service.get("label") or service_id
    for side in ("primary", "secondary"):
        side_spec = service.get(side)
        if (
            not isinstance(side_spec, dict)
            or not isinstance(side_spec.get("probe"), dict)
        ):
            continue
        trackers[f"service:{service_id}:{side}"] = HealthTracker(
            f"{label} ({side_spec.get('label') or side.title()})",
            expected_stopped(side_spec),
        )

    for check in service_checks(service):
        check_label = check.get("label") or check["id"]
        for side in ("primary", "secondary"):
            if check_side_probe(check, side) is None:
                continue
            parent_side = service.get(side)
            stopped = (
                expected_stopped(parent_side)
                if isinstance(parent_side, dict)
                else False
            )
            trackers[f"check:{service_id}:{side}:{check['id']}"] = (
                HealthTracker(
                    f"{label} {check_label} "
                    f"({side.title()})",
                    stopped,
                )
            )

logging.info("Observation-only HA monitor starting")
logging.info("Monitoring interval: %ss", INTERVAL)
logging.info(
    "Monitoring %s hosts and %s services",
    4,
    len(SERVICES),
)
logging.info("No failover, fencing, radio or VM-control actions are enabled")

proxmox_stable_since = None
failback_stability_reported = False
network_was_available = None

while True:
    cycle_start = time.monotonic()

    network_available = interface_up() and ping(GATEWAY)

    if not network_available:
        if network_was_available is not False:
            logging.warning(
                "Pi network unavailable: interface=%s gateway=%s; target health is UNKNOWN",
                "up" if interface_up() else "down",
                GATEWAY,
            )
        network_was_available = False

        for tracker in trackers.values():
            tracker.set_unknown()

        proxmox_stable_since = None
        failback_stability_reported = False

    else:
        if network_was_available is not True:
            logging.info("Pi network available: interface and gateway responding")
        network_was_available = True

        jobs = {
            "host:proxmox": (ping, TARGETS["proxmox"]),
            "host:primary_ha": (ping, TARGETS["primary_ha"]),
            "host:nas": (ping, TARGETS["nas"]),
            "host:standby_ha": (ping, TARGETS["standby_ha"]),
        }

        for service in SERVICES:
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
                jobs[f"service:{service_id}:{side}"] = (run_probe, probe)

            for check in service_checks(service):
                for side in ("primary", "secondary"):
                    probe = check_side_probe(check, side)
                    if probe is None:
                        continue
                    jobs[
                        f"check:{service_id}:{side}:{check['id']}"
                    ] = (run_probe, probe)

        with concurrent.futures.ThreadPoolExecutor(
            max_workers=len(jobs)
        ) as pool:
            futures = {
                name: pool.submit(function, argument)
                for name, (function, argument) in jobs.items()
            }

            results = {
                name: future.result()
                for name, future in futures.items()
            }

        for name, healthy in results.items():
            trackers[name].update(healthy)

        # Failback stability uses raw results, not debounced health states.
        # Any failed primary probe resets the 300-second stability timer.
        primary_checks = ["host:proxmox", "host:primary_ha"]
        if ha_service_id:
            ha_key = f"service:{ha_service_id}:primary"
            if ha_key in results:
                primary_checks.append(ha_key)
            if ha_service is not None:
                for check in service_checks(ha_service):
                    if check_side_probe(check, "primary") is None:
                        continue
                    primary_checks.append(
                        f"check:{ha_service_id}:primary:{check['id']}"
                    )

        primary_healthy = all(results.get(name) for name in primary_checks)

        if primary_healthy:
            if proxmox_stable_since is None:
                proxmox_stable_since = time.monotonic()
                failback_stability_reported = False

            stable_for = time.monotonic() - proxmox_stable_since

            if stable_for >= FAILBACK_SECONDS and not failback_stability_reported:
                logging.info(
                    "Primary has been continuously healthy for %ss; "
                    "configured failback stability threshold reached",
                    FAILBACK_SECONDS,
                )
                failback_stability_reported = True
        else:
            proxmox_stable_since = None
            failback_stability_reported = False

    elapsed = time.monotonic() - cycle_start
    time.sleep(max(0, INTERVAL - elapsed))
