import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = (
    Path(__file__).resolve().parents[1]
    / "scripts/agent/probe_agent.py"
)
spec = importlib.util.spec_from_file_location("probe_agent", MODULE)
agent = importlib.util.module_from_spec(spec)
spec.loader.exec_module(agent)


class TargetTypeTests(unittest.TestCase):

    def test_auto_detects_target_types(self):
        cases = {
            "lxc": {"lxc": "inadyn"},
            "docker": {"container": "inadyn-secondary"},
            "systemd": {"unit": "inadyn.service"},
            "process": {"process": "inadyn"},
            "ping": {"address": "192.0.2.30"},
        }

        for expected, target in cases.items():
            with self.subTest(expected=expected):
                self.assertEqual(agent.target_type(target), expected)

    def test_explicit_type_wins(self):
        self.assertEqual(
            agent.target_type({"type": "docker", "address": "192.0.2.30"}),
            "docker",
        )

    def test_unknown_target_type_is_none(self):
        self.assertIsNone(agent.target_type({}))


class TargetCheckTests(unittest.TestCase):

    def check(self, target, which, run_result):
        def fake_which(name):
            return which.get(name)

        with patch.object(agent.shutil, "which", side_effect=fake_which):
            with patch.object(agent, "run", return_value=run_result):
                return agent.check_target("target", target)

    def test_lxc_running(self):
        result = self.check(
            {"type": "lxc", "name": "inadyn"},
            {"pct": "/usr/sbin/pct"},
            (0, "VMID Status Lock Name\n123 running inadyn\n", ""),
        )

        self.assertEqual(result["state"], "running")
        self.assertEqual(result["detail"], "lxc 123")

    def test_lxc_stopped(self):
        result = self.check(
            {"type": "lxc", "name": "inadyn"},
            {"pct": "/usr/sbin/pct"},
            (0, "VMID Status Lock Name\n123 stopped inadyn\n", ""),
        )

        self.assertEqual(result["state"], "stopped")

    def test_lxc_missing(self):
        result = self.check(
            {"type": "lxc", "name": "inadyn"},
            {"pct": "/usr/sbin/pct"},
            (0, "VMID Status Lock Name\n123 running other\n", ""),
        )

        self.assertEqual(result["state"], "unknown")

    def test_docker_running(self):
        result = self.check(
            {"type": "docker", "name": "inadyn-secondary"},
            {"docker": "/usr/bin/docker"},
            (0, "running\n", ""),
        )

        self.assertEqual(result["state"], "running")

    def test_docker_exited_is_stopped(self):
        result = self.check(
            {"type": "docker", "name": "inadyn-secondary"},
            {"docker": "/usr/bin/docker"},
            (0, "exited\n", ""),
        )

        self.assertEqual(result["state"], "stopped")

    def test_docker_missing(self):
        result = self.check(
            {"type": "docker", "name": "inadyn-secondary"},
            {"docker": "/usr/bin/docker"},
            (1, "", "No such object"),
        )

        self.assertEqual(result["state"], "unknown")

    def test_systemd_inactive_is_stopped(self):
        result = self.check(
            {"type": "systemd", "unit": "inadyn.service"},
            {"systemctl": "/usr/bin/systemctl"},
            (3, "inactive\n", ""),
        )

        self.assertEqual(result["state"], "stopped")

    def test_process_absent_is_stopped(self):
        result = self.check(
            {"type": "process", "name": "inadyn"},
            {"pgrep": "/usr/bin/pgrep"},
            (1, "", ""),
        )

        self.assertEqual(result["state"], "stopped")

    def test_ping_failure_is_stopped(self):
        result = self.check(
            {"type": "ping", "address": "192.0.2.30"},
            {"ping": "/usr/bin/ping"},
            (1, "", ""),
        )

        self.assertEqual(result["state"], "stopped")

    def test_missing_command_is_unknown(self):
        result = self.check(
            {"type": "docker", "name": "inadyn-secondary"},
            {},
            (0, "", ""),
        )

        self.assertEqual(result["state"], "unknown")

    def test_unsupported_type_is_unknown(self):
        result = agent.check_target(
            "target", {"type": "carrier-pigeon"}
        )

        self.assertEqual(result["state"], "unknown")


class ConfigTests(unittest.TestCase):

    def write_config(self, payload):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "config.json"
        path.write_text(json.dumps(payload))
        return path

    def test_valid_config(self):
        path = self.write_config({
            "host": "proxmox",
            "listen": "192.0.2.20",
            "port": 8099,
            "targets": {"inadyn-primary": {"type": "lxc"}},
        })

        config = agent.load_config(path)
        self.assertEqual(config["port"], 8099)

    def test_targets_are_required(self):
        path = self.write_config({"listen": "192.0.2.20"})

        with self.assertRaises(ValueError):
            agent.load_config(path)

    def test_invalid_port_is_rejected(self):
        path = self.write_config({
            "listen": "192.0.2.20",
            "port": 70000,
            "targets": {"inadyn": {"type": "lxc"}},
        })

        with self.assertRaises(ValueError):
            agent.load_config(path)


if __name__ == "__main__":
    unittest.main()
