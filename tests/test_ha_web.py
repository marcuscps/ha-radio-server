import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "scripts/ha-ha/web.py"
spec = importlib.util.spec_from_file_location("ha_web", MODULE)
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class DashboardTests(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.directory = Path(self.tmp.name)
        self.state_file = self.directory / "state.json"
        self.journal_file = self.directory / "journal.jsonl"
        self.paths = (
            patch.object(web, "STATE_FILE", self.state_file),
            patch.object(web, "JOURNAL", self.journal_file),
        )
        for path_patch in self.paths:
            path_patch.start()
            self.addCleanup(path_patch.stop)

    def tearDown(self):
        self.tmp.cleanup()

    def write_initialised_controller(
        self,
        timestamp="2026-12-02T12:00:00+00:00",
    ):
        state = web.controller.new_state(timestamp)

        event = {
            "timestamp": timestamp,
            "event": "INITIALISED",
            "state": "UNKNOWN",
            "active_owner": None,
        }

        self.state_file.write_text(json.dumps(state))
        self.journal_file.write_text(json.dumps(event) + "\n")
        return state

    def test_both_missing_is_not_initialised(self):
        result = web.controller_status()
        self.assertEqual(result["state"], "NOT INITIALISED")
        self.assertEqual(result["owner"], "UNKNOWN")

    def test_state_without_journal_is_invalid(self):
        self.state_file.write_text("{}")
        result = web.controller_status()
        self.assertEqual(result["state"], "INVALID")
        self.assertEqual(result["owner"], "UNKNOWN")

    def test_journal_without_state_is_invalid(self):
        self.journal_file.write_text("{}\n")
        result = web.controller_status()
        self.assertEqual(result["state"], "INVALID")

    def test_valid_state_and_journal_are_accepted(self):
        self.write_initialised_controller()
        result = web.controller_status()
        self.assertEqual(result["state"], "UNKNOWN")
        self.assertEqual(result["owner"], "UNKNOWN")
        self.assertEqual(result["validation"], "VALID")

    def test_incomplete_state_is_invalid(self):
        self.write_initialised_controller()
        self.state_file.write_text(
            '{"state":"PRIMARY_ACTIVE","active_owner":"primary",'
            '"updated_at":"2026-12-02T12:00:00+00:00"}'
        )
        result = web.controller_status()
        self.assertEqual(result["state"], "INVALID")
        self.assertEqual(result["owner"], "UNKNOWN")

    def test_state_journal_disagreement_is_invalid(self):
        self.write_initialised_controller()
        state = json.loads(self.state_file.read_text())
        state["updated_at"] = "2026-12-02T12:01:00+00:00"
        self.state_file.write_text(json.dumps(state))

        result = web.controller_status()
        self.assertEqual(result["state"], "INVALID")

    def test_corrupt_journal_is_invalid(self):
        self.write_initialised_controller()
        self.journal_file.write_text("{invalid json}\n")

        result = web.controller_status()
        self.assertEqual(result["state"], "INVALID")

    def test_controller_snapshot_reads_journal_once(self):
        self.write_initialised_controller()

        with patch.object(
            web.controller, "read_journal",
            wraps=web.controller.read_journal,
        ) as read_journal:
            status, events = web.controller_snapshot()

        self.assertEqual(status["validation"], "VALID")
        self.assertEqual(len(events), 1)
        read_journal.assert_called_once()

    def test_health_values(self):
        self.assertEqual(web.health(True), "HEALTHY")
        self.assertEqual(web.health(False), "UNHEALTHY")
        self.assertEqual(web.health(None), "UNKNOWN")

    def test_recent_events_missing_journal(self):
        self.assertEqual(web.recent_events(), [])

    def test_recent_events_uses_validated_journal(self):
        self.write_initialised_controller()
        events = web.recent_events()
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]["event"], "INITIALISED")

    def test_aggregate_health_requires_every_check_healthy(self):
        self.assertEqual(
            web.aggregate_health("HEALTHY", "HEALTHY"), "HEALTHY"
        )
        self.assertEqual(
            web.aggregate_health("HEALTHY", "UNHEALTHY"), "UNHEALTHY"
        )
        self.assertEqual(
            web.aggregate_health("HEALTHY", "UNKNOWN"), "UNKNOWN"
        )
        self.assertEqual(
            web.aggregate_health("UNKNOWN", "UNHEALTHY"), "UNHEALTHY"
        )

    def test_switchboard_is_present_and_read_only(self):
        self.assertIn('id="switchboard"', web.PAGE)
        self.assertIn("NginX Proxy Manager", web.PAGE)
        self.assertIn("Home Assistant", web.PAGE)
        self.assertIn("renderSwitchboard(d)", web.PAGE)
        self.assertIn("function rocker(owner,tooltip)", web.PAGE)
        self.assertIn("They are not controls", web.PAGE)

    def test_controller_snapshot_exposes_component_ownership(self):
        self.write_initialised_controller()
        status = web.controller_status()

        self.assertEqual(
            set(status["components"]),
            {"nginx_proxy_manager", "home_assistant"},
        )

        for component in status["components"].values():
            self.assertEqual(component["state"], "UNKNOWN")
            self.assertIsNone(component["active_owner"])

    def test_page_has_no_switch_controls(self):
        self.assertNotIn("Switch to Primary", web.PAGE)
        self.assertNotIn("Switch to Secondary", web.PAGE)

    def test_post_is_explicitly_rejected(self):
        source = MODULE.read_text()
        self.assertIn("def do_POST(self):", source)
        self.assertIn("self.send_error(405", source)


if __name__ == "__main__":
    unittest.main()
