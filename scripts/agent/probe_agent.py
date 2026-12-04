#!/usr/bin/env python3
"""Read-only status agent for host-local services.

The agent exposes a small HTTP API over a management address. It runs only
fixed, read-only commands against targets listed in a root-owned
configuration file. It cannot start, stop or modify anything.
"""

import argparse
import json
import logging
import shutil
import subprocess
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit

TIMEOUT = 3
CONFIG = {}


def run(args):
    """Run a fixed command and return (returncode, stdout, stderr)."""
    try:
        result = subprocess.run(
            args,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=TIMEOUT,
        )
        return result.returncode, result.stdout, result.stderr
    except (OSError, subprocess.TimeoutExpired) as exc:
        return None, "", str(exc)


def lxc_state(spec):
    pct = shutil.which("pct")
    if not pct:
        return "unknown", "pct not found"

    name = spec.get("name") or spec.get("lxc")
    if not isinstance(name, str) or not name:
        return "unknown", "lxc target requires name"

    code, output, _ = run([pct, "list"])
    if code != 0:
        return "unknown", "pct list failed"

    for line in output.splitlines():
        fields = line.split()
        if len(fields) < 3 or not fields[0].isdigit():
            continue
        if fields[-1] != name:
            continue

        status = fields[1]
        if status == "running":
            return "running", f"lxc {fields[0]}"
        if status in ("stopped", "stopping"):
            return "stopped", f"lxc {fields[0]}"
        return "unknown", f"lxc {fields[0]}: {status}"

    return "unknown", f"lxc {name} not found"


def docker_state(spec):
    docker = shutil.which("docker")
    if not docker:
        return "unknown", "docker not found"

    name = spec.get("name") or spec.get("container")
    if not isinstance(name, str) or not name:
        return "unknown", "docker target requires name"

    code, output, _ = run([
        docker, "inspect", "--format", "{{.State.Status}}", name,
    ])
    if code != 0:
        return "unknown", f"docker {name} not found"

    status = output.strip()
    if status == "running":
        return "running", f"docker {name}"
    if status in ("exited", "dead", "created"):
        return "stopped", f"docker {name}"
    return "unknown", f"docker {name}: {status}"


def systemd_state(spec):
    systemctl = shutil.which("systemctl")
    if not systemctl:
        return "unknown", "systemctl not found"

    unit = spec.get("unit")
    if not isinstance(unit, str) or not unit:
        return "unknown", "systemd target requires unit"

    _, output, _ = run([systemctl, "is-active", unit])
    status = output.strip()
    if status == "active":
        return "running", f"systemd {unit}"
    if status in ("inactive", "failed"):
        return "stopped", f"systemd {unit}"
    return "unknown", f"systemd {unit}: {status or 'unknown'}"


def process_state(spec):
    pgrep = shutil.which("pgrep")
    if not pgrep:
        return "unknown", "pgrep not found"

    name = spec.get("name") or spec.get("process")
    if not isinstance(name, str) or not name:
        return "unknown", "process target requires name"

    code, _, _ = run([pgrep, "-x", name])
    if code == 0:
        return "running", f"process {name}"
    if code == 1:
        return "stopped", f"process {name}"
    return "unknown", f"pgrep {name} failed"


def ping_state(spec):
    ping = shutil.which("ping")
    if not ping:
        return "unknown", "ping not found"

    address = spec.get("address")
    if not isinstance(address, str) or not address:
        return "unknown", "ping target requires address"

    code, _, _ = run([ping, "-n", "-c", "1", "-W", "2", address])
    if code == 0:
        return "running", f"ping {address}"
    if code == 1:
        return "stopped", f"ping {address}"
    return "unknown", f"ping {address} failed"


CHECKS = {
    "lxc": lxc_state,
    "docker": docker_state,
    "systemd": systemd_state,
    "process": process_state,
    "ping": ping_state,
}


def target_type(spec):
    kind = spec.get("type")
    if isinstance(kind, str) and kind:
        return kind
    if "vmid" in spec or "lxc" in spec:
        return "lxc"
    if "container" in spec or "docker" in spec:
        return "docker"
    if "unit" in spec:
        return "systemd"
    if "process" in spec:
        return "process"
    if "address" in spec:
        return "ping"
    return None


def check_target(name, spec):
    if not isinstance(spec, dict):
        return {
            "target": name,
            "state": "unknown",
            "detail": "invalid target",
        }

    kind = target_type(spec)
    check = CHECKS.get(kind)
    if check is None:
        return {
            "target": name,
            "state": "unknown",
            "detail": f"unsupported target type: {kind}",
        }

    try:
        state, detail = check(spec)
    except Exception:
        logging.exception("Target check failed: %s", name)
        state, detail = "unknown", "check failed"

    return {"target": name, "state": state, "detail": detail}


def load_config(path):
    config = json.loads(Path(path).read_text())
    if not isinstance(config, dict):
        raise ValueError("configuration must be an object")

    listen = config.get("listen", "127.0.0.1")
    port = config.get("port", 8099)
    targets = config.get("targets")

    if not isinstance(listen, str) or not listen:
        raise ValueError("listen must be a non-empty string")
    if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
        raise ValueError("port must be an integer between 1 and 65535")
    if not isinstance(targets, dict) or not targets:
        raise ValueError("targets must be a non-empty object")

    for name, spec in targets.items():
        if not isinstance(name, str) or not name:
            raise ValueError("target names must be non-empty strings")
        if not isinstance(spec, dict):
            raise ValueError(f"target {name} must be an object")

    return config


class Handler(BaseHTTPRequestHandler):
    server_version = "HAProbeAgent/1.0"

    def do_GET(self):
        path = urlsplit(self.path).path

        if path == "/healthz":
            self.respond(200, {"status": "ok"})
            return

        if path == "/status":
            targets = {
                name: check_target(name, spec)
                for name, spec in CONFIG["targets"].items()
            }
            self.respond(200, {
                "host": CONFIG.get("host"),
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "targets": targets,
            })
            return

        if path.startswith("/status/"):
            name = unquote(path[len("/status/"):])
            spec = CONFIG["targets"].get(name)
            if spec is None:
                self.respond(404, {"error": "unknown target"})
                return
            self.respond(200, check_target(name, spec))
            return

        self.respond(404, {"error": "not found"})

    def do_POST(self):
        self.respond(405, {"error": "read-only agent"})

    def respond(self, status, payload):
        body = json.dumps(payload, separators=(",", ":")).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):
        logging.info("%s - %s", self.address_string(), fmt % args)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--config",
        type=Path,
        default=Path("/etc/ha-probe-agent/config.json"),
    )
    args = parser.parse_args()

    global CONFIG
    try:
        CONFIG = load_config(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as exc:
        raise SystemExit(f"Invalid agent configuration: {exc}")

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )

    server = ThreadingHTTPServer(
        (CONFIG["listen"], CONFIG["port"]), Handler
    )
    server.daemon_threads = True
    logging.info(
        "Probe agent listening on %s:%s",
        CONFIG["listen"],
        CONFIG["port"],
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
