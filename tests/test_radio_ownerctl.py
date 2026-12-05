import importlib.util
import json
import unittest
from importlib.machinery import SourceFileLoader
from pathlib import Path
from unittest.mock import patch

MODULE = (
    Path(__file__).resolve().parents[1]
    / "scripts/radio-server/radio-ownerctl"
)
loader = SourceFileLoader("radio_ownerctl", str(MODULE))
spec = importlib.util.spec_from_loader("radio_ownerctl", loader)
ownerctl = importlib.util.module_from_spec(spec)
loader.exec_module(ownerctl)


class StatusTests(unittest.TestCase):

    def config(self):
        return {
            "owners": {
                "primary": "192.0.2.24",
                "standby": "192.0.2.34",
            },
            "ports": [6638, 6639],
        }

    def test_collect_status_reports_consistent_owner(self):
        with patch.object(
            ownerctl, "service_status", return_value=("loaded", "active")
        ), patch.object(
            ownerctl, "firewall_elements", return_value={"192.0.2.24"}
        ), patch.object(ownerctl, "sessions", return_value=[]):
            data = ownerctl.collect_status(
                self.config(), {"owner": "primary"}
            )

        self.assertEqual(data["recorded_owner"], "primary")
        self.assertEqual(data["firewall_owner_ips"], ["192.0.2.24"])
        self.assertEqual(data["expected_owner_ip"], "192.0.2.24")
        self.assertTrue(data["owner_consistent"])
        self.assertEqual(data["errors"], [])
        json.dumps(data)

    def test_collect_status_flags_mismatch(self):
        with patch.object(
            ownerctl, "service_status", return_value=("loaded", "active")
        ), patch.object(
            ownerctl, "firewall_elements", return_value={"192.0.2.34"}
        ), patch.object(ownerctl, "sessions", return_value=[]):
            data = ownerctl.collect_status(
                self.config(), {"owner": "primary"}
            )

        self.assertFalse(data["owner_consistent"])

    def test_collect_status_records_firewall_error(self):
        with patch.object(
            ownerctl, "service_status", return_value=("loaded", "active")
        ), patch.object(
            ownerctl,
            "firewall_elements",
            side_effect=RuntimeError("nft failed"),
        ), patch.object(ownerctl, "sessions", return_value=[]):
            data = ownerctl.collect_status(
                self.config(), {"owner": None}
            )

        self.assertIsNone(data["owner_consistent"])
        self.assertTrue(
            any("nft failed" in error for error in data["errors"])
        )

    def test_collect_status_records_session_query_errors(self):
        with patch.object(
            ownerctl, "service_status", return_value=("loaded", "active")
        ), patch.object(
            ownerctl, "firewall_elements", return_value=set()
        ), patch.object(
            ownerctl, "sessions", side_effect=RuntimeError("ss failed")
        ):
            data = ownerctl.collect_status(
                self.config(), {"owner": None}
            )

        self.assertTrue(
            any("ss failed" in error for error in data["errors"])
        )


if __name__ == "__main__":
    unittest.main()
