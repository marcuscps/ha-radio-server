#!/usr/bin/env python3
"""Web dashboard for HA resilience diagnostics."""

import argparse
import base64
import concurrent.futures
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth  # noqa: E402

CONFIG = Path("/opt/ha-ha/config.json")
STATE_FILE = Path("/var/lib/ha-resilience/state.json")
JOURNAL = Path("/var/lib/ha-resilience/journal.jsonl")
RADIO_STATUS = Path("/var/lib/ha-resilience/radio-status.json")
DASHBOARD_DIR = Path(os.environ.get(
    "HA_DASHBOARD_DIR",
    str(Path(__file__).resolve().parent / "dashboard"),
))

CONTROL_AUDIT = Path("/var/lib/ha-resilience/control-audit.jsonl")
CONTROL_TOKEN = secrets.token_urlsafe(32)
CONTROL_LOCK = threading.Lock()
CONTROL_TIMEOUT = 15
CONTROL_MAX_BODY = 4096
CONTROL_ACTIONS = {"start": "addon_start", "stop": "addon_stop"}
VIP_ACTION = "vip"
ACTIVE_CONTROLLER_STATES = {"PRIMARY_ACTIVE", "SECONDARY_ACTIVE"}

SESSION_COOKIE = "ha_session"
SESSION_TIMEOUT = 12 * 60 * 60
SESSION_MIN_TIMEOUT = 5 * 60
SESSION_MAX_TIMEOUT = 7 * 24 * 60 * 60
SESSIONS = {}
SESSION_LOCK = threading.Lock()
LOGIN_FAILURES = {}
LOGIN_MAX_FAILURES = 5
LOGIN_FAILURE_WINDOW = 5 * 60
LOGIN_MAX_BODY = 4096
PUBLIC_PATHS = {"/login", "/login.js", "/styles.css"}
TLS_CERT_FILE = "/etc/ha-ha/tls/server.crt"
TLS_KEY_FILE = "/etc/ha-ha/tls/server.key"

STATIC_ROUTES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/login": ("login.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/api.js": ("api.js", "text/javascript; charset=utf-8"),
    "/ui.js": ("ui.js", "text/javascript; charset=utf-8"),
    "/login.js": ("login.js", "text/javascript; charset=utf-8"),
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


def observed_ha_owner(config):
    """Return the HA VIP owner inferred from ARP, or None."""
    vips = config.get("vips")
    if not isinstance(vips, dict):
        return None
    spec = vips.get("ha")
    if not isinstance(spec, dict):
        return None
    result = vip_owner(spec)
    if not isinstance(result, dict):
        return None
    owner = result.get("owner")
    return owner if owner in {"primary", "secondary"} else None


def controller_side(controller_data):
    """Return the controller's recorded owner as primary or secondary."""
    if not isinstance(controller_data, dict):
        return None
    owner = controller_data.get("owner")
    if isinstance(owner, str):
        owner = owner.strip().lower()
    return owner if owner in {"primary", "secondary"} else None


def vip_marker(result, address, expected_owner=None):
    """Describe HA VIP ownership as a pill for the Home Assistant row."""
    expected = (
        expected_owner
        if expected_owner in {"primary", "secondary"}
        else None
    )
    owner = None
    mac = None
    if isinstance(result, dict):
        owner = result.get("owner")
        if owner not in {"primary", "secondary"}:
            owner = None
        mac = result.get("mac")

    if owner:
        mismatch = expected is not None and owner != expected
        parts = [f"HA VIP {address}", f"observed on {owner}"]
        if mac:
            parts[-1] += f" ({mac})"
        if mismatch:
            status = "UNHEALTHY"
            problem = True
            parts.append(f"problem: expected on {expected}")
        else:
            status = "HEALTHY"
            problem = False
            parts.append(
                "matches recorded owner"
                if expected
                else "no recorded owner to compare"
            )
    else:
        status = "UNKNOWN"
        problem = True
        if result is None:
            parts = [
                f"HA VIP {address}",
                "not detected",
                "problem: VIP is missing or unreachable",
            ]
        elif mac:
            parts = [
                f"HA VIP {address}",
                f"owner unknown ({mac})",
                "problem: VIP MAC matches neither HA host",
            ]
        else:
            parts = [
                f"HA VIP {address}",
                "owner unknown",
                "problem: VIP was not observed",
            ]
        if expected:
            parts.append(f"expected on {expected}")

    return {
        "kind": "vip",
        "label": "VIP",
        "address": address,
        "owner": owner,
        "expected_owner": expected,
        "mac": mac,
        "status": status,
        "problem": problem,
        "note": " · ".join(parts),
    }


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


def radio_status_fresh(data):
    checked = data.get("checked_at")
    if not isinstance(checked, str):
        return False
    try:
        parsed = datetime.fromisoformat(checked)
    except ValueError:
        return False
    if parsed.tzinfo is None:
        return False
    return (datetime.now(timezone.utc) - parsed).total_seconds() <= 60


def radio_control_state():
    """Return the recorded radio owner only when the collector is fresh."""
    missing = {
        "owner": None,
        "consistent": None,
        "fresh": False,
        "checked_at": None,
    }
    try:
        data = json.loads(RADIO_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        return missing

    if not isinstance(data, dict) or data.get("error"):
        return missing

    owner = data.get("recorded_owner")
    if owner not in {"primary", "secondary"}:
        owner = None

    return {
        "owner": owner,
        "consistent": data.get("owner_consistent"),
        "fresh": radio_status_fresh(data),
        "checked_at": data.get("checked_at"),
    }


def ownership_owner(controller_data, observed_owner, radio_state):
    """Return (owner, source) for display, mirroring the control gate."""
    validation = controller_data.get("validation")
    state = controller_data.get("state")
    recorded = controller_data.get("owner")

    if (
        validation == "VALID"
        and state in ACTIVE_CONTROLLER_STATES
        and recorded in {"primary", "secondary"}
    ):
        return recorded, "recorded"

    if (
        validation in {"VALID", "NOT INITIALISED"}
        and state in {"NOT INITIALISED", "UNKNOWN"}
        and observed_owner in {"primary", "secondary"}
        and bool(radio_state.get("fresh"))
        and radio_state.get("consistent") is not False
        and radio_state.get("owner") == observed_owner
    ):
        return observed_owner, "observed"

    return None, None


def ownership_summary(controller_data, observed_owner, radio_state):
    """Describe recorded and observed ownership for the top panel."""
    recorded = controller_data.get("owner")
    if recorded not in {"primary", "secondary"}:
        recorded = None

    fresh = bool(radio_state.get("fresh"))
    owner, source = ownership_owner(
        controller_data, observed_owner, radio_state
    )

    return {
        "recorded_owner": recorded,
        "recorded_updated_at": controller_data.get("updated_at"),
        "observed_ha_owner": observed_owner,
        "radio_owner": radio_state.get("owner"),
        "radio_checked_at": radio_state.get("checked_at"),
        "radio_fresh": fresh,
        "radio_consistent": radio_state.get("consistent"),
        "effective_owner": owner,
        "source": source,
    }


def radio_fact():
    try:
        data = json.loads(RADIO_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        return {"text": "not available", "status": "UNKNOWN"}

    if not isinstance(data, dict):
        return {"text": "invalid status", "status": "UNKNOWN"}

    if data.get("error"):
        return {"text": "error", "status": "UNKNOWN"}

    if not radio_status_fresh(data):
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


def radio_marker(controller_owner=None):
    """Describe radio ownership as a pill for the Host row."""
    if controller_owner not in {"primary", "secondary"}:
        controller_owner = None

    def result(owner, status, problem, note, **extra):
        payload = {
            "kind": "radio",
            "label": "RADIO",
            "owner": owner,
            "recorded_owner": None,
            "controller_owner": controller_owner,
            "consistent": None,
            "fresh": False,
            "checked_at": None,
            "firewall_owner_ips": [],
            "status": status,
            "problem": problem,
            "note": note,
        }
        payload.update(extra)
        return payload

    try:
        data = json.loads(RADIO_STATUS.read_text())
    except (OSError, json.JSONDecodeError):
        return result(
            None, "UNKNOWN", True,
            "Radio ownership unavailable · problem: status file is "
            "missing or unreadable",
        )
    if not isinstance(data, dict):
        return result(
            None, "UNKNOWN", True,
            "Radio ownership invalid · problem: status file is not an "
            "object",
        )
    if data.get("error"):
        return result(
            None, "UNKNOWN", True,
            f"Radio ownership error: {data.get('error')} · problem: "
            "collector reported an error",
        )

    checked = data.get("checked_at")
    recorded = data.get("recorded_owner")
    if recorded not in {"primary", "secondary"}:
        recorded = None
    firewall = data.get("firewall_owner_ips")
    if not isinstance(firewall, list):
        firewall = []
    firewall_text = (
        f" ({', '.join(str(ip) for ip in firewall)})" if firewall else ""
    )
    common = {
        "recorded_owner": recorded,
        "checked_at": checked,
        "firewall_owner_ips": firewall,
    }

    if not radio_status_fresh(data):
        note = "Radio ownership: stale"
        if recorded:
            note += f" (last recorded {recorded})"
        note += (
            f" · last checked {checked or 'never'} · problem: status is "
            "older than 60 seconds or has no timestamp"
        )
        return result(
            None, "UNKNOWN", True, note, fresh=False, **common
        )

    if recorded is None:
        return result(
            None, "UNKNOWN", True,
            "Radio ownership: none recorded · problem: no radio owner is "
            "recorded",
            fresh=True, **common,
        )

    errors = data.get("errors")
    if errors:
        detail = "; ".join(str(item) for item in errors) if isinstance(
            errors, list
        ) else str(errors)
        return result(
            None, "UNKNOWN", True,
            f"Radio ownership: {recorded}{firewall_text} · collector "
            f"errors: {detail} · problem: collector reported errors",
            fresh=True, **common,
        )

    consistent = data.get("owner_consistent")
    if consistent is False:
        return result(
            None, "UNHEALTHY", True,
            f"Radio ownership: {recorded}{firewall_text} · problem: "
            "firewall owner does not match the recorded radio owner",
            fresh=True, consistent=False, **common,
        )

    consistency = (
        "firewall owner matches"
        if consistent is True
        else "firewall consistency not reported"
    )
    checked_text = checked or "unknown"
    if controller_owner and recorded != controller_owner:
        return result(
            recorded, "UNHEALTHY", True,
            f"Radio ownership: {recorded}{firewall_text} · {consistency} "
            f"· checked {checked_text} · problem: recorded host owner is "
            f"{controller_owner}",
            fresh=True, consistent=consistent, **common,
        )

    return result(
        recorded, "HEALTHY", False,
        f"Radio ownership: {recorded}{firewall_text} · {consistency} "
        f"· checked {checked_text}",
        fresh=True, consistent=consistent, **common,
    )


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


def ha_settings(config):
    ha = config.get("ha")
    return ha if isinstance(ha, dict) else {}


def controls_enabled(config):
    return ha_settings(config).get("controls_enabled") is True


def auth_settings(config):
    """Return the dashboard authentication settings."""
    ha = ha_settings(config)

    timeout = ha.get("session_timeout_seconds", SESSION_TIMEOUT)
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, int)
        or not SESSION_MIN_TIMEOUT <= timeout <= SESSION_MAX_TIMEOUT
    ):
        timeout = SESSION_TIMEOUT

    auth_file = ha.get("auth_file")
    if (
        not isinstance(auth_file, str)
        or not auth_file.startswith("/")
    ):
        auth_file = "/etc/ha-ha/auth.json"

    return {
        "enabled": ha.get("auth_enabled") is True,
        "file": auth_file,
        "cookie_secure": ha.get("cookie_secure") is True,
        "session_timeout": timeout,
    }


def tls_settings(config):
    """Return the dashboard TLS settings."""
    ha = ha_settings(config)

    def absolute(key, default):
        value = ha.get(key)
        if not isinstance(value, str) or not value.startswith("/"):
            return default
        return value

    return {
        "enabled": ha.get("tls_enabled") is True,
        "cert_file": absolute("tls_cert_file", TLS_CERT_FILE),
        "key_file": absolute("tls_key_file", TLS_KEY_FILE),
    }


def cookie_value(header, name):
    for part in (header or "").split(";"):
        key, _, value = part.strip().partition("=")
        if key == name:
            return value
    return None


def _purge_sessions_locked(now):
    expired = [
        sid
        for sid, session in SESSIONS.items()
        if now - session["last_seen"] > session["timeout"]
    ]
    for sid in expired:
        SESSIONS.pop(sid, None)


def create_session(username, timeout, now=None):
    """Create a session and return (id, session snapshot)."""
    now = time.monotonic() if now is None else now
    sid = secrets.token_urlsafe(32)
    session = {
        "username": username,
        "role": "operator",
        "csrf": secrets.token_urlsafe(32),
        "created": now,
        "last_seen": now,
        "timeout": timeout,
    }
    with SESSION_LOCK:
        _purge_sessions_locked(now)
        SESSIONS[sid] = session
    return sid, dict(session)


def get_session(sid, now=None):
    """Return a live session snapshot, or None."""
    if not isinstance(sid, str) or not sid:
        return None
    now = time.monotonic() if now is None else now
    with SESSION_LOCK:
        _purge_sessions_locked(now)
        session = SESSIONS.get(sid)
        if session is None:
            return None
        if now - session["last_seen"] > session["timeout"]:
            SESSIONS.pop(sid, None)
            return None
        session["last_seen"] = now
        return dict(session)


def delete_session(sid):
    if not isinstance(sid, str) or not sid:
        return
    with SESSION_LOCK:
        SESSIONS.pop(sid, None)


def session_for_request(handler, settings):
    if not settings["enabled"]:
        return None
    sid = cookie_value(
        handler.headers.get("Cookie", ""), SESSION_COOKIE
    )
    return get_session(sid)


def login_retry_after(source, now=None):
    """Return seconds until another login attempt is allowed, or 0."""
    now = time.monotonic() if now is None else now
    with SESSION_LOCK:
        attempts = [
            attempt
            for attempt in LOGIN_FAILURES.get(source, ())
            if now - attempt < LOGIN_FAILURE_WINDOW
        ]
        if attempts:
            LOGIN_FAILURES[source] = attempts
        else:
            LOGIN_FAILURES.pop(source, None)
        if len(attempts) < LOGIN_MAX_FAILURES:
            return 0
        return max(1, int(LOGIN_FAILURE_WINDOW - (now - attempts[0])))


def record_login_failure(source, now=None):
    now = time.monotonic() if now is None else now
    with SESSION_LOCK:
        attempts = [
            attempt
            for attempt in LOGIN_FAILURES.get(source, ())
            if now - attempt < LOGIN_FAILURE_WINDOW
        ]
        attempts.append(now)
        LOGIN_FAILURES[source] = attempts


def clear_login_failures(source):
    with SESSION_LOCK:
        LOGIN_FAILURES.pop(source, None)


def session_cookie(sid, settings):
    parts = [
        f"{SESSION_COOKIE}={sid}",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        f"Max-Age={settings['session_timeout']}",
    ]
    if settings["cookie_secure"]:
        parts.append("Secure")
    return "; ".join(parts)


def cleared_session_cookie(settings):
    parts = [
        f"{SESSION_COOKIE}=",
        "Path=/",
        "HttpOnly",
        "SameSite=Strict",
        "Max-Age=0",
    ]
    if settings["cookie_secure"]:
        parts.append("Secure")
    return "; ".join(parts)


def constant_time_equal(left, right):
    """Compare two strings without leaking their common prefix length."""
    if not isinstance(left, str) or not isinstance(right, str):
        return False
    return hmac.compare_digest(
        left.encode("utf-8"), right.encode("utf-8")
    )


def csrf_matches(session, token):
    return (
        isinstance(session, dict)
        and isinstance(token, str)
        and bool(token)
        and constant_time_equal(token, session.get("csrf", ""))
    )


def control_context(
    config, controller_data, radio_state=None, observed_owner=None
):
    """Decide whether the active HA side may be controlled.

    The controller's recorded owner is authoritative when it is valid and
    active. If the controller has no owner yet, fall back to the observed HA
    VIP owner only when a fresh radio collector agrees. Pending, fault and
    invalid controller states are always refused.
    """
    context = {
        "enabled": controls_enabled(config),
        "active": False,
        "owner": None,
        "source": None,
        "state": controller_data.get("state"),
        "reason": None,
    }
    if not context["enabled"]:
        context["reason"] = "Controls are disabled in the configuration."
        return context

    validation = controller_data.get("validation")
    state = context["state"]
    owner = controller_data.get("owner")

    if (
        validation == "VALID"
        and state in ACTIVE_CONTROLLER_STATES
        and owner in {"primary", "secondary"}
    ):
        context["source"] = "controller"
    elif (
        validation in {"VALID", "NOT INITIALISED"}
        and state in {"NOT INITIALISED", "UNKNOWN"}
    ):
        if observed_owner is None:
            observed_owner = observed_ha_owner(config)
        if observed_owner not in {"primary", "secondary"}:
            context["reason"] = (
                "The active Home Assistant owner is unknown; "
                "the controller has no recorded owner and the HA VIP "
                "owner could not be observed."
            )
            return context

        if radio_state is None:
            radio_state = radio_control_state()
        if not radio_state["fresh"]:
            context["reason"] = (
                "Radio ownership is not fresh; refusing to infer the "
                "active Home Assistant side."
            )
            return context
        if radio_state["consistent"] is False:
            context["reason"] = (
                "Radio ownership is inconsistent; refusing to control apps."
            )
            return context
        if radio_state["owner"] != observed_owner:
            context["reason"] = (
                f"HA VIP ownership is observed as {observed_owner}, "
                f"but radio ownership is recorded as "
                f"{radio_state['owner'] or 'none'}."
            )
            return context

        owner = observed_owner
        context["source"] = "observed"
    else:
        if validation != "VALID":
            context["reason"] = "Controller state is not valid."
        elif state not in ACTIVE_CONTROLLER_STATES:
            context["reason"] = (
                f"Controller state is {state}; "
                "controls require an active owner."
            )
        else:
            context["reason"] = (
                "The active Home Assistant owner is unknown."
            )
        return context

    if radio_state is None:
        radio_state = radio_control_state()

    if radio_state["fresh"] and radio_state["consistent"] is False:
        context["reason"] = (
            "Radio ownership is inconsistent; refusing to control apps."
        )
        return context

    if (
        radio_state["fresh"]
        and radio_state["owner"] in {"primary", "secondary"}
        and radio_state["owner"] != owner
    ):
        context["reason"] = (
            f"Radio ownership is recorded as {radio_state['owner']}, "
            f"not {owner}."
        )
        return context

    context["owner"] = owner
    context["active"] = True
    return context


def control_status(context):
    payload = {
        "enabled": context["enabled"],
        "active": context["active"],
        "owner": context["owner"],
        "source": context["source"],
        "reason": context["reason"],
    }
    if context["enabled"]:
        payload["token"] = CONTROL_TOKEN
    return payload


def check_control(check, side, value, context):
    """Return the UI control state for a check, or None if not controllable."""
    spec = check.get("control")
    if not isinstance(spec, dict) or spec.get("adapter") != "ha_addon":
        return None
    addon = spec.get("addon")
    if not isinstance(addon, str) or not addon:
        return None
    if not context["enabled"]:
        return None

    confirm_name = (
        spec.get("confirm_name")
        or check.get("label")
        or check["id"]
    )

    if not context["active"]:
        return {
            "enabled": False,
            "action": None,
            "reason": context["reason"] or "Controls are not available.",
            "confirm_name": confirm_name,
        }
    if context["owner"] != side:
        return {
            "enabled": False,
            "action": None,
            "reason": (
                "Only the active Home Assistant side can be controlled."
            ),
            "confirm_name": confirm_name,
        }
    if value is None:
        return {
            "enabled": False,
            "action": None,
            "reason": "The current app state is unknown.",
            "confirm_name": confirm_name,
        }
    return {
        "enabled": True,
        "action": "stop" if value else "start",
        "reason": None,
        "confirm_name": confirm_name,
    }


def find_control_check(services, service_id, check_id):
    for service in services:
        if not isinstance(service, dict):
            continue
        if service_id is not None and service.get("id") != service_id:
            continue
        for check in service_checks(service):
            if check.get("id") != check_id:
                continue
            spec = check.get("control")
            if (
                isinstance(spec, dict)
                and spec.get("adapter") == "ha_addon"
                and isinstance(spec.get("addon"), str)
                and spec["addon"]
            ):
                return service, check
    return None, None


def ha_service_call(
    address, port, token, domain, service, data, timeout=CONTROL_TIMEOUT
):
    """Call a Home Assistant service. Returns (ok, detail)."""
    url = f"http://{address}:{port}/api/services/{domain}/{service}"
    request = urllib.request.Request(
        url,
        data=json.dumps(data).encode(),
        method="POST",
        headers={
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "User-Agent": "ha-resilience-dashboard/1.0",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            if response.status == 200:
                return True, f"Home Assistant accepted {service}."
            return False, f"Home Assistant returned HTTP {response.status}."
    except urllib.error.HTTPError as error:
        if error.code == 401:
            return False, "Home Assistant rejected the control token (401)."
        if error.code == 403:
            return False, (
                "Home Assistant refused the control token (403); "
                "it needs an admin user."
            )
        if error.code == 404:
            return False, (
                "Home Assistant did not recognise the add-on or service "
                "(404)."
            )
        try:
            detail = error.read(512).decode("utf-8", "replace").strip()
        except OSError:
            detail = ""
        message = f"Home Assistant returned HTTP {error.code}."
        if detail:
            message += f" {detail}"
        return False, message
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        return False, f"Home Assistant control request failed: {exc}."


WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
WS_MAX_MESSAGE = 65536


class SupervisorCallError(Exception):
    """A Supervisor call through Home Assistant failed."""


def _recv_exact(conn, size):
    chunks = []
    while size:
        chunk = conn.recv(size)
        if not chunk:
            raise ConnectionError("WebSocket connection closed.")
        chunks.append(chunk)
        size -= len(chunk)
    return b"".join(chunks)


def _ws_frame(opcode, payload):
    header = bytearray([0x80 | opcode])
    length = len(payload)
    if length < 126:
        header.append(0x80 | length)
    elif length < 65536:
        header.append(0x80 | 126)
        header += length.to_bytes(2, "big")
    else:
        header.append(0x80 | 127)
        header += length.to_bytes(8, "big")
    mask = os.urandom(4)
    header += mask
    masked = bytes(
        byte ^ mask[index & 3] for index, byte in enumerate(payload)
    )
    return bytes(header) + masked


def _ws_connect(address, port, timeout=CONTROL_TIMEOUT):
    conn = socket.create_connection((address, port), timeout=timeout)
    try:
        conn.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode("ascii")
        request = (
            "GET /api/websocket HTTP/1.1\r\n"
            f"Host: {address}:{port}\r\n"
            "Upgrade: websocket\r\n"
            "Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            "Sec-WebSocket-Version: 13\r\n\r\n"
        )
        conn.sendall(request.encode("ascii"))
        response = bytearray()
        while not response.endswith(b"\r\n\r\n"):
            byte = conn.recv(1)
            if not byte:
                raise ConnectionError("WebSocket handshake closed.")
            response += byte
            if len(response) > 16384:
                raise ConnectionError("WebSocket handshake too large.")

        lines = bytes(response).decode("iso-8859-1").split("\r\n")
        status = lines[0].split(" ", 2) if lines else []
        if len(status) < 2 or status[1] != "101":
            raise ConnectionError("Home Assistant refused the WebSocket upgrade.")
        headers = {}
        for line in lines[1:]:
            name, _, value = line.partition(":")
            if name:
                headers[name.strip().lower()] = value.strip()
        expected = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode("ascii")).digest()
        ).decode("ascii")
        if not hmac.compare_digest(
            headers.get("sec-websocket-accept", ""), expected
        ):
            raise ConnectionError(
                "Home Assistant returned an invalid WebSocket handshake."
            )
        return conn
    except Exception:
        conn.close()
        raise


class SupervisorWebSocket:
    """Minimal Home Assistant WebSocket client for Supervisor API calls."""

    API_TYPES = ("supervisor/api", "hassio/api")

    def __init__(self, conn, token):
        self.conn = conn
        self.token = token
        self.next_id = 0
        self.authenticated = False
        self.api_type = None

    def close(self):
        try:
            self.conn.close()
        except OSError:
            pass

    def _send(self, payload):
        self.conn.sendall(_ws_frame(0x1, json.dumps(payload).encode()))

    def _recv(self):
        fragments = []
        while True:
            first, second = _recv_exact(self.conn, 2)
            if first & 0x70:
                raise ConnectionError("Invalid WebSocket frame flags.")
            final = bool(first & 0x80)
            opcode = first & 0x0F
            masked = bool(second & 0x80)
            length = second & 0x7F
            if length == 126:
                length = int.from_bytes(_recv_exact(self.conn, 2), "big")
            elif length == 127:
                length = int.from_bytes(_recv_exact(self.conn, 8), "big")
            if length > WS_MAX_MESSAGE:
                raise ConnectionError("WebSocket message too large.")
            mask = _recv_exact(self.conn, 4) if masked else None
            payload = _recv_exact(self.conn, length) if length else b""
            if mask is not None:
                payload = bytes(
                    byte ^ mask[index & 3]
                    for index, byte in enumerate(payload)
                )
            if opcode == 0x8:
                raise ConnectionError("WebSocket closed by Home Assistant.")
            if opcode == 0x9:
                self.conn.sendall(_ws_frame(0xA, payload))
                continue
            if opcode == 0xA:
                continue
            if opcode == 0x1:
                fragments = [payload]
                if final:
                    break
            elif opcode == 0x0:
                if not fragments:
                    raise ConnectionError("Unexpected continuation frame.")
                fragments.append(payload)
                if final:
                    break
            else:
                raise ConnectionError("Unexpected WebSocket opcode.")
        try:
            return json.loads(b"".join(fragments).decode("utf-8"))
        except (UnicodeDecodeError, ValueError) as exc:
            raise ConnectionError("Invalid WebSocket JSON response.") from exc

    def _authenticate(self):
        hello = self._recv()
        if hello.get("type") != "auth_required":
            raise SupervisorCallError(
                "Home Assistant did not request WebSocket authentication."
            )
        self._send({"type": "auth", "access_token": self.token})
        reply = self._recv()
        if reply.get("type") == "auth_invalid":
            raise SupervisorCallError(
                "Home Assistant rejected the control token over WebSocket."
            )
        if reply.get("type") != "auth_ok":
            raise SupervisorCallError(
                "Home Assistant WebSocket authentication failed."
            )
        self.authenticated = True

    def call(self, method, endpoint, data=None):
        if not self.authenticated:
            self._authenticate()

        api_types = (
            (self.api_type,) if self.api_type else self.API_TYPES
        )
        last_detail = None
        for index, api_type in enumerate(api_types):
            self.next_id += 1
            request_id = self.next_id
            message = {
                "id": request_id,
                "type": api_type,
                "endpoint": endpoint,
                "method": method,
            }
            if data is not None:
                message["data"] = data
            self._send(message)
            while True:
                reply = self._recv()
                if reply.get("id") != request_id:
                    continue
                break
            if reply.get("type") != "result":
                raise SupervisorCallError(
                    "Home Assistant returned an unexpected WebSocket "
                    "response."
                )
            if reply.get("success"):
                self.api_type = api_type
                return reply.get("result")

            error = reply.get("error")
            detail = error.get("message") if isinstance(error, dict) else None
            code = error.get("code") if isinstance(error, dict) else None
            last_detail = detail or "Supervisor request failed."
            can_fallback = (
                index + 1 < len(api_types)
                and (
                    code == "unknown_command"
                    or detail == "Unknown command."
                )
            )
            if not can_fallback:
                raise SupervisorCallError(last_detail)

        raise SupervisorCallError(last_detail or "Supervisor request failed.")


def hassio_addon_set_options(
    address, port, token, addon, updates, timeout=CONTROL_TIMEOUT
):
    """Merge options into an add-on through HA's Supervisor API proxy."""
    websocket = None
    try:
        websocket = SupervisorWebSocket(
            _ws_connect(address, port, timeout), token
        )
        info = websocket.call("GET", f"/addons/{addon}/info")
        options = info.get("options") if isinstance(info, dict) else None
        if not isinstance(options, dict):
            return False, (
                "Supervisor did not return the add-on options; "
                "refusing to overwrite them."
            )
        merged = dict(options)
        merged.update(updates)
        websocket.call(
            "POST", f"/addons/{addon}/options", {"options": merged}
        )
        return True, f"Updated add-on options: {', '.join(sorted(updates))}."
    except (
        SupervisorCallError,
        ConnectionError,
        OSError,
        TimeoutError,
        ValueError,
    ) as exc:
        return False, f"Unable to set HA VIP add-on options: {exc}"
    finally:
        if websocket is not None:
            websocket.close()


def append_control_audit(entry):
    try:
        CONTROL_AUDIT.parent.mkdir(parents=True, exist_ok=True)
        with CONTROL_AUDIT.open("a", encoding="utf-8") as handle:
            handle.write(
                json.dumps(entry, separators=(",", ":")) + "\n"
            )
    except OSError:
        logging.exception("Unable to write control audit entry")


def vip_addon(config):
    ha = ha_settings(config)
    addon = ha.get("vip_addon")
    return addon if isinstance(addon, str) and addon else None


def active_ha_endpoint(config, side):
    """Return (address, port) for the active Home Assistant side."""
    for service in service_specs(config):
        if not isinstance(service, dict):
            continue
        if (
            service.get("component") != "home_assistant"
            and service.get("id") != "home_assistant"
        ):
            continue
        side_spec = service.get(side)
        probe = (
            side_spec.get("probe")
            if isinstance(side_spec, dict)
            else None
        )
        if not isinstance(probe, dict):
            continue
        address = probe.get("address")
        port = probe.get("port")
        if (
            isinstance(address, str)
            and address
            and isinstance(port, int)
            and not isinstance(port, bool)
        ):
            return address, port

    targets = config.get("targets")
    if isinstance(targets, dict):
        address = targets.get(
            "primary_ha" if side == "primary" else "standby_ha"
        )
        port = config.get("ha_http_port")
        if (
            isinstance(address, str)
            and address
            and isinstance(port, int)
            and not isinstance(port, bool)
        ):
            return address, port
    return None


def vip_control_context(config, controller_data):
    """Decide which side should own the HA VIP.

    A recorded active owner is authoritative. When the controller has no
    owner, a fresh and consistent radio owner is used even if the VIP is
    missing, because the VIP is what may need repairing. The observed VIP
    owner is the last fallback. Anything else fails closed.
    """
    context = {
        "active": False,
        "side": None,
        "source": None,
        "reason": None,
    }
    if not controls_enabled(config):
        context["reason"] = "Controls are disabled in the configuration."
        return context

    validation = controller_data.get("validation")
    state = controller_data.get("state")
    owner = controller_data.get("owner")

    if (
        validation == "VALID"
        and state in ACTIVE_CONTROLLER_STATES
        and owner in {"primary", "secondary"}
    ):
        context.update(active=True, side=owner, source="controller")
        return context

    if not (
        validation in {"VALID", "NOT INITIALISED"}
        and state in {"NOT INITIALISED", "UNKNOWN"}
    ):
        if validation != "VALID":
            context["reason"] = "Controller state is not valid."
        elif state not in ACTIVE_CONTROLLER_STATES:
            context["reason"] = (
                f"Controller state is {state}; "
                "VIP repair requires a known active side."
            )
        else:
            context["reason"] = "The active Home Assistant owner is unknown."
        return context

    radio_state = radio_control_state()
    if radio_state["fresh"]:
        if radio_state["consistent"] is False:
            context["reason"] = (
                "Radio ownership is inconsistent; refusing VIP repair."
            )
            return context
        if radio_state["owner"] in {"primary", "secondary"}:
            context.update(
                active=True, side=radio_state["owner"], source="radio"
            )
            return context

    observed = observed_ha_owner(config)
    if observed in {"primary", "secondary"}:
        context.update(active=True, side=observed, source="observed")
        return context

    context["reason"] = (
        "The active Home Assistant side is unknown; the controller has "
        "no recorded owner, radio ownership is unavailable and the HA VIP "
        "was not observed."
    )
    return context


def ha_vip_address(config):
    vips = config.get("vips")
    if not isinstance(vips, dict):
        return ""
    spec = vips.get("ha")
    if not isinstance(spec, dict):
        return ""
    address = spec.get("address")
    return address if isinstance(address, str) and address else ""


def vip_control_status(config, controller_data, observed_owner):
    if not controls_enabled(config):
        return None

    context = vip_control_context(config, controller_data)
    owner_address = None
    if context["side"] in {"primary", "secondary"}:
        endpoint = active_ha_endpoint(config, context["side"])
        if endpoint is not None:
            owner_address = endpoint[0]

    payload = {
        "enabled": False,
        "address": ha_vip_address(config),
        "owner_address": owner_address,
        "addon": vip_addon(config),
        "side": context["side"],
        "observed": observed_owner,
        "reason": None,
    }
    if not payload["addon"]:
        payload["reason"] = "No HA VIP add-on is configured."
    elif not context["active"]:
        payload["reason"] = (
            context["reason"] or "VIP repair is not available."
        )
    elif (
        observed_owner in {"primary", "secondary"}
        and observed_owner != context["side"]
    ):
        payload["reason"] = (
            f"The HA VIP is observed on {observed_owner}, not "
            f"{context['side']}; refusing VIP repair."
        )
    else:
        payload["enabled"] = True
    return payload


def perform_vip_control(config, controller_data, source, user):
    """Set the VIP agent owner address for the active side and restart it."""
    context = vip_control_context(config, controller_data)
    if not context["active"]:
        return 409, {
            "ok": False,
            "error": context["reason"] or "VIP repair is not available.",
        }

    side = context["side"]
    addon = vip_addon(config)
    if not addon:
        return 503, {
            "ok": False,
            "error": "No HA VIP add-on is configured.",
        }

    observed = observed_ha_owner(config)
    if observed in {"primary", "secondary"} and observed != side:
        return 409, {
            "ok": False,
            "error": (
                f"The HA VIP is currently observed on {observed}; "
                f"refusing to assert it on {side}."
            ),
        }

    endpoint = active_ha_endpoint(config, side)
    if endpoint is None:
        return 500, {
            "ok": False,
            "error": "The active Home Assistant side has no usable address.",
        }
    address, port = endpoint

    ha = ha_settings(config)
    token_file = ha.get("control_token_file") or ha.get("token_file")
    token = (
        read_token(token_file)
        if isinstance(token_file, str) and token_file
        else None
    )
    if token is None:
        return 503, {
            "ok": False,
            "error": "The Home Assistant control token is unavailable.",
        }

    vip_address = ha_vip_address(config)
    if not vip_address:
        return 500, {
            "ok": False,
            "error": "No HA VIP address is configured.",
        }
    vip_cidr = vip_address if "/" in vip_address else f"{vip_address}/32"

    options_ok, options_detail = hassio_addon_set_options(
        address,
        port,
        token,
        addon,
        {"address": vip_cidr, "owner_address": address},
    )
    if not options_ok:
        append_control_audit({
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "source": source,
            "user": user,
            "service": "home_assistant",
            "check": "vip",
            "addon": addon,
            "side": side,
            "address": address,
            "owner_address": address,
            "action": "vip",
            "result": "failure",
            "detail": options_detail,
        })
        return 502, {"ok": False, "error": options_detail}

    ok, detail = ha_service_call(
        address, port, token, "hassio", "addon_restart", {"addon": addon}
    )
    if not ok:
        started, start_detail = ha_service_call(
            address, port, token, "hassio", "addon_start", {"addon": addon}
        )
        if started:
            ok, detail = True, start_detail
        else:
            detail = f"{detail} {start_detail}".strip()

    audit_detail = f"{options_detail} {detail}".strip()
    append_control_audit({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "user": user,
        "service": "home_assistant",
        "check": "vip",
        "addon": addon,
        "side": side,
        "address": address,
        "owner_address": address,
        "action": "vip",
        "result": "success" if ok else "failure",
        "detail": audit_detail,
    })

    if not ok:
        return 502, {"ok": False, "error": detail}

    return 200, {
        "ok": True,
        "result": "vip_requested",
        "side": side,
        "address": address,
        "owner_address": address,
        "message": (
            f"Set {addon} owner_address to {address} and requested "
            f"HA VIP {vip_cidr} re-assert on {side}."
        ),
    }


def perform_control(config, payload, source, controller_data=None, user=None):
    """Validate and execute one HA add-on start or stop request."""
    if not controls_enabled(config):
        return 403, {"ok": False, "error": "Controls are disabled."}

    if not isinstance(payload, dict):
        return 400, {
            "ok": False,
            "error": "Control request must be a JSON object.",
        }

    service_id = payload.get("service")
    check_id = payload.get("check")
    action = payload.get("action")

    if service_id is not None and not isinstance(service_id, str):
        return 400, {"ok": False, "error": "service must be a string."}
    if action not in CONTROL_ACTIONS and action != VIP_ACTION:
        return 400, {
            "ok": False,
            "error": "Action must be 'start', 'stop' or 'vip'.",
        }

    if controller_data is None:
        controller_data = controller_snapshot()[0]

    if action == VIP_ACTION:
        return perform_vip_control(
            config, controller_data, source, user
        )

    if not isinstance(check_id, str) or not check_id:
        return 400, {"ok": False, "error": "A check id is required."}

    context = control_context(config, controller_data)
    if not context["active"]:
        return 409, {
            "ok": False,
            "error": context["reason"] or "Controls are not available.",
        }

    side = context["owner"]
    services = service_specs(config)
    service, check = find_control_check(services, service_id, check_id)
    if check is None:
        return 404, {
            "ok": False,
            "error": f"Unknown controllable check: {check_id}.",
        }

    probe = check_side_probe(check, side)
    if probe is None:
        return 409, {
            "ok": False,
            "error": "The active side has no probe for this app.",
        }

    value = probe_value(probe, config["probe_timeout_seconds"])
    if value is None:
        return 409, {
            "ok": False,
            "error": (
                "The current app state is unknown; refusing to toggle."
            ),
        }

    if action == "start" and value is True:
        return 200, {
            "ok": True,
            "result": "already_running",
            "check": check_id,
            "action": action,
            "side": side,
        }
    if action == "stop" and value is False:
        return 200, {
            "ok": True,
            "result": "already_stopped",
            "check": check_id,
            "action": action,
            "side": side,
        }

    addon = check["control"]["addon"]
    address = probe.get("address")
    port = probe.get("port")
    if (
        not isinstance(address, str)
        or isinstance(port, bool)
        or not isinstance(port, int)
    ):
        return 500, {
            "ok": False,
            "error": "The active HA probe has no usable address.",
        }

    ha = ha_settings(config)
    token_file = ha.get("control_token_file") or ha.get("token_file")
    token = (
        read_token(token_file)
        if isinstance(token_file, str) and token_file
        else None
    )
    if token is None:
        return 503, {
            "ok": False,
            "error": "The Home Assistant control token is unavailable.",
        }

    ok, detail = ha_service_call(
        address,
        port,
        token,
        "hassio",
        CONTROL_ACTIONS[action],
        {"addon": addon},
    )

    append_control_audit({
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "source": source,
        "user": user,
        "service": service.get("id") if isinstance(service, dict) else None,
        "check": check_id,
        "addon": addon,
        "side": side,
        "address": address,
        "action": action,
        "result": "success" if ok else "failure",
        "detail": detail,
    })

    if not ok:
        return 502, {"ok": False, "error": detail}

    return 200, {
        "ok": True,
        "result": "started" if action == "start" else "stopped",
        "check": check_id,
        "action": action,
        "side": side,
        "message": detail,
    }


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


def service_side_reason(service, service_id, side, side_spec, results):
    """Describe which parts of a service side are not healthy."""
    stopped = expected_stopped(side_spec)
    reasons = []
    core_status = health(
        results.get(f"service:{service_id}:{side}"), stopped
    )
    if core_status not in {"HEALTHY", "STANDBY"}:
        reasons.append(f"HA core={core_status}")

    for check in service_checks(service):
        if check_side_probe(check, side) is None:
            continue
        label = check.get("label") or check["id"]
        value = results.get(f"check:{service_id}:{side}:{check['id']}")
        state = health(value, stopped)
        if state not in {"HEALTHY", "STANDBY"}:
            reasons.append(f"{label}={state}")
    return ", ".join(reasons)


def build_service_rows(services, results, components, control=None):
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
                value = results.get(
                    f"check:{service_id}:{side}:{check['id']}"
                )
                item = {
                    "id": check["id"],
                    "label": check.get("label") or check["id"],
                    "health": health(value, stopped),
                }
                control_state = (
                    check_control(check, side, value, control)
                    if isinstance(control, dict)
                    else None
                )
                if control_state is not None:
                    control_state["service"] = service_id
                    item["control"] = control_state
                checks.append(item)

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
            None,
        ),
        (
            "Primary HAOS",
            health(
                results.get("host:primary_ha"),
                "primary_ha" in stopped_hosts,
            ),
            None,
        ),
    ]
    secondary_checks = [
        (
            "NAS",
            health(results.get("host:nas"), "nas" in stopped_hosts),
            None,
        ),
        (
            "Standby HAOS",
            health(
                results.get("host:standby_ha"),
                "standby_ha" in stopped_hosts,
            ),
            None,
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
                state = service_side_health(
                    service, service_id, side, side_spec, results
                )
                reason = None
                if state not in {"HEALTHY", "STANDBY"}:
                    reason = service_side_reason(
                        service, service_id, side, side_spec, results
                    )
                checks.append((label, state, reason))

    def summarise(checks):
        parts = []
        for label, state, reason in checks:
            text = f"{label}={state}"
            if reason:
                text += f" ({reason})"
            parts.append(text)
        return "; ".join(parts)

    primary = aggregate_health(
        *(host_health(state) for _, state, _ in primary_checks)
    )
    secondary = aggregate_health(
        *(host_health(state) for _, state, _ in secondary_checks)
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
    ha_vip = results.get("vip:ha")
    observed_owner = (
        ha_vip.get("owner") if isinstance(ha_vip, dict) else None
    )
    radio_state = radio_control_state()
    control = control_context(
        config,
        controller_data,
        radio_state=radio_state,
        observed_owner=observed_owner,
    )

    infrastructure = {
        f"Pi interface ({interface})": interface_status,
        f"Gateway ({config['gateway']})": health(gateway),
    }

    if isinstance(vips, dict):
        for name, spec in vips.items():
            if not isinstance(spec, dict) or name == "ha":
                continue
            address = spec.get("address")
            if not isinstance(address, str) or not address:
                continue
            label = spec.get("label") or f"{name.upper()} VIP"
            expected = None
            if name == "npm":
                owner = components.get("nginx_proxy_manager", {}).get(
                    "active_owner"
                )
                if isinstance(owner, str):
                    expected = owner.lower()
            infrastructure[f"{label} ownership ({address})"] = vip_fact(
                results.get(f"vip:{name}"), expected
            )

    rows = [
        build_host_row(
            services, results, controller_data, stopped_hosts
        ),
        *build_service_rows(services, results, components, control),
    ]
    controller_owner = controller_side(controller_data)
    ha_spec = vips.get("ha") if isinstance(vips, dict) else None
    ha_address = (
        ha_spec.get("address") if isinstance(ha_spec, dict) else None
    )
    if not isinstance(ha_address, str):
        ha_address = ""
    for row in rows:
        if row.get("id") == "host":
            row["radio"] = radio_marker(controller_owner)
        elif row.get("id") == "home_assistant" and ha_address:
            row["vip"] = vip_marker(ha_vip, ha_address, controller_owner)

    control_payload = control_status(control)
    vip_status = vip_control_status(config, controller_data, observed_owner)
    if vip_status is not None:
        control_payload["vip"] = vip_status

    return {
        "services": rows,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "controller": controller_data,
        "ownership": ownership_summary(
            controller_data, observed_owner, radio_state
        ),
        "monitor": monitor_status(),
        "infrastructure": infrastructure,
        "events": events,
        "control": control_payload,
        "mode": "CONTROL_ENABLED" if control["enabled"] else "READ_ONLY",
    }


def request_context(handler):
    """Return (config, auth settings, session) for a request."""
    try:
        config = read_config()
    except Exception:
        logging.exception("Unable to read dashboard configuration")
        return None, None, None
    settings = auth_settings(config)
    session = session_for_request(handler, settings)
    return config, settings, session


def origin_ok(handler):
    origin = handler.headers.get("Origin")
    if not origin:
        return True
    host = handler.headers.get("Host", "")
    return origin in {f"http://{host}", f"https://{host}"}


def read_json_body(handler, limit):
    """Return (payload, (status, error)) for a JSON request body."""
    content_type = (
        handler.headers.get("Content-Type", "")
        .split(";", 1)[0]
        .strip()
        .lower()
    )
    if content_type != "application/json":
        return None, (415, {
            "ok": False,
            "error": "Requests must be JSON.",
        })

    try:
        length = int(handler.headers.get("Content-Length", ""))
    except ValueError:
        length = 0
    if length <= 0:
        return None, (400, {
            "ok": False,
            "error": "A JSON request body is required.",
        })
    if length > limit:
        return None, (413, {
            "ok": False,
            "error": "Request body is too large.",
        })

    try:
        payload = json.loads(handler.rfile.read(length))
    except (ValueError, UnicodeError):
        return None, (400, {
            "ok": False,
            "error": "Invalid JSON request.",
        })
    return payload, None


class Handler(BaseHTTPRequestHandler):
    server_version = "HAResilienceDashboard/1.2"
    timeout = 15

    def handle(self):
        # A stalled or non-TLS client should only lose its own connection.
        # Without this, the handshake failure would print a traceback for
        # every browser preconnect.
        try:
            super().handle()
        except (ssl.SSLError, ConnectionError, TimeoutError):
            self.close_connection = True

    def do_GET(self):
        path = self.path.split("?", 1)[0]
        config, settings, session = request_context(self)
        if settings is None:
            self.send_json(503, {
                "ok": False,
                "error": "Configuration unavailable.",
            })
            return

        if settings["enabled"]:
            if path == "/login":
                if session is None:
                    self.serve_static(path)
                else:
                    self.redirect("/")
                return
            if path not in PUBLIC_PATHS and session is None:
                if path.startswith("/api/"):
                    self.send_json(401, {
                        "ok": False,
                        "auth_required": True,
                        "error": "Authentication required.",
                    })
                elif path in STATIC_ROUTES or path == "/":
                    self.redirect("/login")
                else:
                    self.send_error(404)
                return
        elif path == "/login":
            self.redirect("/")
            return

        if path == "/api/status":
            self.send_status(config, settings, session)
            return

        if path == "/api/control":
            self.send_json(405, {
                "ok": False,
                "error": "Control requests must use POST.",
            })
            return

        if path not in STATIC_ROUTES:
            self.send_error(404)
            return

        self.serve_static(path)

    def serve_static(self, path):
        filename, content_type = STATIC_ROUTES[path]
        try:
            body = (DASHBOARD_DIR / filename).read_bytes()
        except OSError:
            logging.exception("Dashboard asset unavailable: %s", filename)
            self.send_error(503, "Dashboard asset unavailable")
            return

        self.respond(200, content_type, body)

    def send_status(self, config, settings, session):
        try:
            data = collect_status()
            if settings["enabled"]:
                data.get("control", {}).pop("token", None)
            data["auth"] = {
                "enabled": settings["enabled"],
                "user": session["username"] if session else None,
                "role": session["role"] if session else None,
                "csrf": session["csrf"] if session else None,
            }
            data["tls"] = {"enabled": tls_settings(config)["enabled"]}
            body = json.dumps(data, separators=(",", ":")).encode()
        except Exception:
            logging.exception("Status collection failed")
            body = json.dumps({
                "error": "Status collection failed",
                "mode": "READ_ONLY",
            }).encode()
            self.respond(503, "application/json", body)
            return

        self.respond(200, "application/json", body)

    def send_json(self, status, payload, headers=None):
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.respond(status, "application/json", body, headers=headers)

    def redirect(self, location):
        self.respond(
            302, "text/plain; charset=utf-8", b"", {"Location": location}
        )

    def respond(self, status, content_type, body, headers=None):
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Security-Policy", CONTENT_SECURITY_POLICY)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        path = self.path.split("?", 1)[0]
        if path == "/api/login":
            self.handle_login()
            return
        if path == "/api/logout":
            self.handle_logout()
            return
        if path == "/api/control":
            self.handle_control()
            return

        self.send_json(405, {
            "ok": False,
            "error": "Read-only endpoint.",
        })

    def handle_login(self):
        if not origin_ok(self):
            self.send_json(403, {
                "ok": False,
                "error": "Cross-origin login request refused.",
            })
            return
        _, settings, _ = request_context(self)
        if settings is None:
            self.send_json(503, {
                "ok": False,
                "error": "Configuration unavailable.",
            })
            return
        if not settings["enabled"]:
            self.send_json(404, {
                "ok": False,
                "error": "Authentication is not enabled.",
            })
            return

        payload, error = read_json_body(self, LOGIN_MAX_BODY)
        if error is not None:
            self.send_json(*error)
            return
        if not isinstance(payload, dict):
            self.send_json(400, {
                "ok": False,
                "error": "Login request must be a JSON object.",
            })
            return

        source = self.client_address[0]
        retry = login_retry_after(source)
        if retry:
            self.send_json(429, {
                "ok": False,
                "error": "Too many failed login attempts.",
                "retry_after": retry,
            })
            return

        record = auth.load_record(settings["file"])
        if record is None:
            logging.error(
                "Dashboard credential file is missing or invalid: %s",
                settings["file"],
            )
            self.send_json(503, {
                "ok": False,
                "error": "Authentication is not configured correctly.",
            })
            return

        username = payload.get("username")
        password = payload.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self.send_json(400, {
                "ok": False,
                "error": "Username and password are required.",
            })
            return

        username_ok = constant_time_equal(username, record["username"])
        password_ok = auth.verify_password(record, password)
        if not (username_ok and password_ok):
            record_login_failure(source)
            self.send_json(401, {
                "ok": False,
                "error": "Invalid username or password.",
            })
            return

        clear_login_failures(source)
        sid, session = create_session(
            record["username"], settings["session_timeout"]
        )
        self.send_json(
            200,
            {
                "ok": True,
                "user": session["username"],
                "role": session["role"],
            },
            headers={"Set-Cookie": session_cookie(sid, settings)},
        )

    def handle_logout(self):
        if not origin_ok(self):
            self.send_json(403, {
                "ok": False,
                "error": "Cross-origin logout request refused.",
            })
            return
        _, settings, session = request_context(self)
        if settings is None:
            self.send_json(503, {
                "ok": False,
                "error": "Configuration unavailable.",
            })
            return
        if not settings["enabled"]:
            self.send_json(404, {
                "ok": False,
                "error": "Authentication is not enabled.",
            })
            return
        if session is None:
            self.send_json(401, {
                "ok": False,
                "auth_required": True,
                "error": "Authentication required.",
            })
            return
        if not csrf_matches(
            session, self.headers.get("X-CSRF-Token", "")
        ):
            self.send_json(403, {
                "ok": False,
                "error": "Missing or invalid CSRF token.",
            })
            return

        sid = cookie_value(
            self.headers.get("Cookie", ""), SESSION_COOKIE
        )
        delete_session(sid)
        self.send_json(
            200,
            {"ok": True},
            headers={"Set-Cookie": cleared_session_cookie(settings)},
        )

    def handle_control(self):
        if not origin_ok(self):
            self.send_json(403, {
                "ok": False,
                "error": "Cross-origin control request refused.",
            })
            return

        config, settings, session = request_context(self)
        if settings is None:
            self.send_json(503, {
                "ok": False,
                "error": "Configuration unavailable.",
            })
            return

        if settings["enabled"]:
            if session is None:
                self.send_json(401, {
                    "ok": False,
                    "auth_required": True,
                    "error": "Authentication required.",
                })
                return
            if session["role"] != "operator":
                self.send_json(403, {
                    "ok": False,
                    "error": "This account cannot control services.",
                })
                return
            if not csrf_matches(
                session, self.headers.get("X-CSRF-Token", "")
            ):
                self.send_json(403, {
                    "ok": False,
                    "error": "Missing or invalid CSRF token.",
                })
                return
        else:
            token = self.headers.get("X-HA-Control-Token", "")
            if not constant_time_equal(token, CONTROL_TOKEN):
                self.send_json(403, {
                    "ok": False,
                    "error": "Missing or invalid control token.",
                })
                return

        payload, error = read_json_body(self, CONTROL_MAX_BODY)
        if error is not None:
            self.send_json(*error)
            return

        if not CONTROL_LOCK.acquire(blocking=False):
            self.send_json(409, {
                "ok": False,
                "error": "Another control action is in progress.",
            })
            return

        try:
            status, response = perform_control(
                config,
                payload,
                self.client_address[0],
                user=session["username"] if session else None,
            )
        except Exception:
            logging.exception("Control request failed")
            status, response = 500, {
                "ok": False,
                "error": "Control request failed.",
            }
        finally:
            CONTROL_LOCK.release()

        self.send_json(status, response)

    def log_message(self, fmt, *args):
        logging.info("%s - %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO,
                        format="%(asctime)s %(levelname)s %(message)s")

    try:
        settings = tls_settings(read_config())
    except Exception:
        logging.exception("Unable to read dashboard configuration")
        return 1

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.daemon_threads = True

    if settings["enabled"]:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.minimum_version = ssl.TLSVersion.TLSv1_2
        try:
            context.load_cert_chain(
                certfile=settings["cert_file"],
                keyfile=settings["key_file"],
            )
            server.socket = context.wrap_socket(
                server.socket,
                server_side=True,
                do_handshake_on_connect=False,
            )
        except (OSError, ssl.SSLError) as error:
            logging.error("Unable to start HTTPS: %s", error)
            server.server_close()
            return 1

    scheme = "https" if settings["enabled"] else "http"
    logging.info(
        "Dashboard listening on %s://%s:%s", scheme, args.host, args.port
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
