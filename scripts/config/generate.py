#!/usr/bin/env python3
"""Render runtime configuration files from a definitions JSON file."""

import argparse
import ipaddress
import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]

TEMPLATES = {
    "templates/ha-ha/config.json": "opt/ha-ha/config.json",
    "templates/ha-ha/ha-dashboard.nft": "etc/ha-dashboard.nft",
    "templates/ha-ha/ha-ha-web.service": "etc/systemd/system/ha-ha-web.service",
    "templates/ha-ha/ha-ha-certificate-renew.service": "etc/systemd/system/ha-ha-certificate-renew.service",
    "templates/radio-ownership/config.json": "opt/radio-ownership/config.json",
    "templates/radio-server/ser2net.yaml": "etc/ser2net.yaml",
    "templates/radio-server/radio-guard.nft": "etc/radio-guard.nft",
    "templates/radio-server/default-ser2net": "etc/default/ser2net",
}

EXPECTED_KEYS = {
    "root": {
        "network", "addresses", "endpoints",
        "ports", "devices", "names",
    },
    "network": {"interface"},
    "addresses": {
        "gateway", "radio_server", "ha_vip", "proxmox",
        "primary_ha", "nas", "standby_ha"
    },
    "endpoints": {"primary_npm", "secondary_npm"},
    "ports": {"ha_http", "npm_http", "skyconnect", "zbt1"},
    "devices": {"skyconnect", "zbt1"},
    "names": {"inadyn"},
}

OPTIONAL_KEYS = {
    "root": {"ha"},
    "endpoints": {"dashboard_clients", "npm_vip"},
    "ha": {
        "token_file", "control_token_file", "controls_enabled",
        "zigbee2mqtt_entity", "otbr_entity",
        "zigbee2mqtt_addon", "otbr_addon", "vip_addon",
        "auth_enabled", "auth_file", "cookie_secure",
        "session_timeout_seconds",
        "tls_enabled", "tls_cert_file", "tls_key_file",
    },
}

HA_DEFAULTS = {
    "token_file": "/etc/ha-ha/ha_token",
    "controls_enabled": False,
    "zigbee2mqtt_entity": "binary_sensor.zigbee2mqtt_running",
    "otbr_entity": "binary_sensor.openthread_border_router_running",
    "zigbee2mqtt_addon": "45df7312_zigbee2mqtt",
    "otbr_addon": "core_openthread_border_router",
    "vip_addon": "d1524961_vip_agent",
    "auth_enabled": False,
    "auth_file": "/etc/ha-ha/auth.json",
    "cookie_secure": False,
    "session_timeout_seconds": 43200,
    "tls_enabled": False,
    "tls_cert_file": "/etc/ha-ha/tls/server.crt",
    "tls_key_file": "/etc/ha-ha/tls/server.key",
}

ENTITY_ID = re.compile(r"[a-z0-9_]+\.[a-z0-9_]+")
ADDON_SLUG = re.compile(r"[A-Za-z0-9_-]+")

PLACEHOLDER = re.compile(r"\{\{\s*([a-zA-Z0-9_.]+)\s*\}\}")

# Always allowed to reach the dashboard, in addition to the configured
# dashboard_clients. This is the VPN client network.
ALWAYS_ALLOWED_DASHBOARD_CLIENTS = ("192.168.3.0/24",)


def fail(message):
    raise ValueError(message)


def validate_ha(ha):
    if not isinstance(ha, dict):
        fail("ha must be an object")
    if not set(ha) <= OPTIONAL_KEYS["ha"]:
        fail("Invalid keys in definitions section: ha")

    for key in (
        "token_file", "control_token_file", "auth_file",
        "tls_cert_file", "tls_key_file",
    ):
        token_file = ha.get(key)
        if token_file is not None:
            if not isinstance(token_file, str) or not token_file.startswith("/"):
                fail(f"ha.{key} must be an absolute path")
            if any(char in token_file for char in ",\r\n"):
                fail(f"ha.{key} contains unsafe characters")

    for key in (
        "controls_enabled", "auth_enabled", "cookie_secure", "tls_enabled",
    ):
        value = ha.get(key)
        if value is not None and not isinstance(value, bool):
            fail(f"ha.{key} must be true or false")

    if ha.get("tls_enabled") is True and ha.get("cookie_secure") is not True:
        fail("ha.cookie_secure must be true when ha.tls_enabled is true")

    if (
        ha.get("tls_cert_file") is not None
        and ha.get("tls_cert_file") == ha.get("tls_key_file")
    ):
        fail("ha.tls_cert_file and ha.tls_key_file must be different")

    session_timeout = ha.get("session_timeout_seconds")
    if session_timeout is not None and (
        isinstance(session_timeout, bool)
        or not isinstance(session_timeout, int)
        or not 300 <= session_timeout <= 604800
    ):
        fail("ha.session_timeout_seconds must be 300-604800 seconds")

    for key in ("zigbee2mqtt_entity", "otbr_entity"):
        entity = ha.get(key)
        if entity is not None and (
            not isinstance(entity, str)
            or not ENTITY_ID.fullmatch(entity)
        ):
            fail(f"ha.{key} must be a Home Assistant entity ID")

    for key in ("zigbee2mqtt_addon", "otbr_addon", "vip_addon"):
        addon = ha.get(key)
        if addon is not None and (
            not isinstance(addon, str)
            or not ADDON_SLUG.fullmatch(addon)
        ):
            fail(f"ha.{key} must be a Home Assistant add-on slug")


def validate(defs):
    root_required = EXPECTED_KEYS["root"]
    root_allowed = root_required | OPTIONAL_KEYS.get("root", set())
    if (
        not isinstance(defs, dict)
        or not root_required <= set(defs)
        or not set(defs) <= root_allowed
    ):
        fail(
            "Definitions must contain: network, addresses, endpoints, "
            "ports, devices, names (optional: ha)"
        )

    for section in (
        "network", "addresses", "endpoints", "ports", "devices", "names",
    ):
        value = defs[section]
        if not isinstance(value, dict):
            fail(f"Invalid keys in definitions section: {section}")
        required = EXPECTED_KEYS[section]
        allowed = required | OPTIONAL_KEYS.get(section, set())
        if not required <= set(value) or not set(value) <= allowed:
            fail(f"Invalid keys in definitions section: {section}")

    if "ha" in defs:
        validate_ha(defs["ha"])

    interface = defs["network"]["interface"]
    if not isinstance(interface, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,15}", interface):
        fail("network.interface must be a valid interface name (maximum 15 characters)")

    parsed_addresses = {}
    for name, value in defs["addresses"].items():
        if not isinstance(value, str):
            fail(f"addresses.{name} must be an IPv4 address string")
        try:
            parsed_addresses[name] = ipaddress.IPv4Address(value)
        except ipaddress.AddressValueError:
            fail(f"addresses.{name} is not a valid IPv4 address: {value}")

    if len(set(parsed_addresses.values())) != len(parsed_addresses):
        fail("All configured IPv4 addresses must be unique; an address is duplicated")

    for name, value in defs["endpoints"].items():
        if name == "dashboard_clients":
            if not isinstance(value, str) or not value.strip():
                fail("endpoints.dashboard_clients must be a non-empty string")
            for client in value.split(","):
                client = client.strip()
                try:
                    ipaddress.IPv4Network(client, strict=False)
                except ValueError:
                    fail(
                        "endpoints.dashboard_clients contains an invalid "
                        f"IPv4 address or network: {client}"
                    )
            continue
        if name == "npm_vip":
            if not isinstance(value, str) or not value:
                fail("endpoints.npm_vip must be an IPv4 address string")
            try:
                ipaddress.IPv4Address(value)
            except ipaddress.AddressValueError:
                fail(f"endpoints.npm_vip is not a valid IPv4 address: {value}")
            continue
        if not isinstance(value, str):
            fail(f"endpoints.{name} must be an IPv4 address string")
        try:
            ipaddress.IPv4Address(value)
        except ipaddress.AddressValueError:
            fail(f"endpoints.{name} is not a valid IPv4 address: {value}")

    for name, value in defs["ports"].items():
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
            fail(f"ports.{name} must be an integer between 1 and 65535")

    radio_ports = (defs["ports"]["skyconnect"], defs["ports"]["zbt1"])
    if len(set(radio_ports)) != len(radio_ports):
        fail("SkyConnect and ZBT-1 TCP ports must be different")

    for name, value in defs["devices"].items():
        if not isinstance(value, str) or not value.startswith("/"):
            fail(f"devices.{name} must be an absolute device path")
        if "REPLACE_WITH_" in value:
            fail(f"devices.{name} is still an example placeholder")
        if any(char in value for char in ",\r\n"):
            fail(f"devices.{name} contains characters unsafe for ser2net configuration")
    if len(set(defs["devices"].values())) != len(defs["devices"]):
        fail("The two serial device paths must be different")

    for name, value in defs["names"].items():
        if not isinstance(value, str) or not value.strip():
            fail(f"names.{name} must be a non-empty hostname")
        if "REPLACE_WITH_" in value:
            fail(f"names.{name} is still an example placeholder")
        if ".." in value or not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?",
            value,
        ):
            fail(f"names.{name} is not a valid hostname: {value}")


def dashboard_clients(value):
    """Return configured clients plus the always-allowed VPN network."""
    clients = []
    for client in value.split(","):
        client = client.strip()
        if client and client not in clients:
            clients.append(client)

    for client in ALWAYS_ALLOWED_DASHBOARD_CLIENTS:
        if client not in clients:
            clients.append(client)

    return ", ".join(clients)


def values_for(defs):
    values = {}
    for section, entries in defs.items():
        for key, value in entries.items():
            values[f"{section}.{key}"] = value

    if "endpoints.dashboard_clients" not in values:
        values["endpoints.dashboard_clients"] = ", ".join(
            str(values[f"endpoints.{name}"])
            for name in ("primary_npm", "secondary_npm")
        )

    values["endpoints.dashboard_clients"] = dashboard_clients(
        values["endpoints.dashboard_clients"]
    )
    values.setdefault("endpoints.npm_vip", "")

    for key, default in HA_DEFAULTS.items():
        values.setdefault(f"ha.{key}", default)

    values.setdefault("ha.control_token_file", values["ha.token_file"])

    if Path(values["ha.tls_cert_file"]).parent != Path(
        values["ha.tls_key_file"]
    ).parent:
        fail(
            "ha.tls_cert_file and ha.tls_key_file must be in the "
            "same directory so certificate renewal can find the CA"
        )

    return values


def render(source, values, name):
    def replace(match):
        key = match.group(1)
        if key not in values:
            fail(f"{name}: unknown placeholder {{{{{key}}}}}")
        value = values[key]
        if isinstance(value, bool):
            return "true" if value else "false"
        if not isinstance(value, (str, int)):
            fail(f"{name}: unsupported placeholder value for {key}")
        return str(value)

    result = PLACEHOLDER.sub(replace, source)
    if "{{" in result or "}}" in result:
        fail(f"{name}: unresolved template placeholder")
    return result


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--defs", type=Path, default=ROOT / "config/DEFS.json",
        help="Definitions file (default: config/DEFS.json)"
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "config/generated",
        help="Output directory (default: config/generated)"
    )
    args = parser.parse_args()

    defs_path = args.defs.resolve()
    output = args.output.resolve()

    try:
        if output.exists():
            fail(f"Output already exists; refusing to overwrite: {output}")

        defs = json.loads(defs_path.read_text())
        validate(defs)
        values = values_for(defs)

        rendered = {}
        for template_name, output_name in TEMPLATES.items():
            source_path = ROOT / "config" / template_name
            source = source_path.read_text()
            result = render(source, values, template_name)

            if output_name.endswith(".json"):
                json.loads(result)

            rendered[output_name] = result

        output.parent.mkdir(parents=True, exist_ok=True)
        temporary = Path(tempfile.mkdtemp(
            prefix=".generated-", dir=output.parent
        ))
        try:
            for relative_name, content in rendered.items():
                destination = temporary / relative_name
                destination.parent.mkdir(parents=True, exist_ok=True)
                destination.write_text(content)
            if output.exists():
                fail(f"Output appeared during generation; refusing to overwrite: {output}")
            os.rename(temporary, output)
        except Exception:
            shutil.rmtree(temporary, ignore_errors=True)
            raise

        print(f"Generated {len(rendered)} configuration files in {output}")

    except (OSError, json.JSONDecodeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
