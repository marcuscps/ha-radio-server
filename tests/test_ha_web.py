import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

MODULE = Path(__file__).resolve().parents[1] / "scripts/ha-ha/web.py"
DASHBOARD = MODULE.parent / "dashboard"
spec = importlib.util.spec_from_file_location("ha_web", MODULE)
web = importlib.util.module_from_spec(spec)
spec.loader.exec_module(web)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def read(self, *args):
        return json.dumps(self.payload).encode()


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

    def test_expected_stopped_health_is_standby(self):
        self.assertEqual(web.health(False, True), "STANDBY")
        self.assertEqual(web.health(None, True), "UNKNOWN")
        self.assertEqual(web.health(True, True), "HEALTHY")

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
        self.assertEqual(
            web.aggregate_health("HEALTHY", "STANDBY"), "STANDBY"
        )
        self.assertEqual(
            web.aggregate_health("STANDBY", "UNHEALTHY"), "UNHEALTHY"
        )
        self.assertEqual(
            web.aggregate_health("STANDBY", "UNKNOWN"), "UNKNOWN"
        )

    def test_dashboard_assets_exist(self):
        for name in (
            "index.html", "app.js", "api.js", "ui.js", "styles.css",
        ):
            self.assertTrue((DASHBOARD / name).is_file(), name)

    def test_static_routes_cover_dashboard_assets(self):
        files = {name for name, _ in web.STATIC_ROUTES.values()}
        self.assertEqual(
            files,
            {"index.html", "app.js", "api.js", "ui.js", "styles.css"},
        )

    def test_page_is_read_only(self):
        page = (DASHBOARD / "index.html").read_text()
        scripts = (
            (DASHBOARD / "app.js").read_text()
            + (DASHBOARD / "ui.js").read_text()
        )

        self.assertIn('id="switchboard"', page)
        self.assertIn(
            "Rockers show recorded ownership only. They are not controls.",
            page,
        )

        for source in (page, scripts):
            self.assertNotIn("Switch to Primary", source)
            self.assertNotIn("Switch to Secondary", source)

    def test_page_uses_external_assets_only(self):
        page = (DASHBOARD / "index.html").read_text()
        self.assertNotIn("<style", page)
        self.assertNotIn("<script>", page)
        self.assertIn('<script type="module" src="/app.js"></script>', page)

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

    def test_service_specs_requires_configured_services(self):
        for services in (None, [], {}):
            config = {"services": services} if services is not None else {}
            with self.assertRaises(ValueError):
                web.service_specs(config)

    def test_service_specs_returns_configured_services(self):
        services = [{"id": "inadyn", "label": "Inadyn"}]
        self.assertEqual(
            web.service_specs({"services": services}),
            services,
        )

    def test_service_rows_support_single_sided_services(self):
        services = [
            {
                "id": "inadyn",
                "label": "Inadyn DDNS",
                "primary": {
                    "label": "Shared record",
                    "probe": {"type": "dns", "name": "ha.example.net"},
                },
            }
        ]
        results = {"service:inadyn:primary": True}

        rows = web.build_service_rows(services, results, {})

        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["label"], "Inadyn DDNS")
        self.assertEqual(rows[0]["primary"]["label"], "Shared record")
        self.assertEqual(rows[0]["primary"]["health"], "HEALTHY")
        self.assertIsNone(rows[0]["secondary"])
        self.assertNotIn("ownership", rows[0])

    def test_service_row_reports_standby_for_expected_stopped_side(self):
        services = [
            {
                "id": "home_assistant",
                "label": "Home Assistant",
                "primary": {
                    "label": "Primary",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.24",
                        "port": 8123,
                    },
                },
                "secondary": {
                    "label": "Secondary",
                    "expected_state": "stopped",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.34",
                        "port": 8123,
                    },
                },
            }
        ]
        results = {
            "service:home_assistant:primary": True,
            "service:home_assistant:secondary": False,
        }

        row = web.build_service_rows(services, results, {})[0]

        self.assertEqual(row["primary"]["health"], "HEALTHY")
        self.assertEqual(row["secondary"]["health"], "STANDBY")
        self.assertIn("expected stopped", row["secondary"]["detail"])

    def test_invalid_expected_state_is_rejected(self):
        services = [
            {
                "id": "home_assistant",
                "secondary": {
                    "expected_state": "hibernating",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.34",
                        "port": 8123,
                    },
                },
            }
        ]

        with self.assertRaises(ValueError):
            web.service_specs({"services": services})

    def test_expected_stopped_hosts_must_be_known(self):
        config = {
            "targets": {"proxmox": "192.0.2.20"},
            "expected_stopped_hosts": ["standby_ha"],
        }

        with self.assertRaises(ValueError):
            web.expected_stopped_hosts(config)

    def test_host_row_treats_expected_stopped_side_as_healthy(self):
        services = [
            {
                "id": "home_assistant",
                "label": "Home Assistant",
                "component": "home_assistant",
                "primary": {
                    "label": "Primary",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.24",
                        "port": 8123,
                    },
                },
                "secondary": {
                    "label": "Secondary",
                    "expected_state": "stopped",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.34",
                        "port": 8123,
                    },
                },
            }
        ]
        results = {
            "host:proxmox": True,
            "host:primary_ha": True,
            "host:nas": True,
            "host:standby_ha": False,
            "service:home_assistant:primary": True,
            "service:home_assistant:secondary": False,
        }

        row = web.build_host_row(
            services,
            results,
            {"owner": "PRIMARY"},
            {"standby_ha"},
        )

        self.assertEqual(row["primary"]["health"], "HEALTHY")
        self.assertEqual(row["secondary"]["health"], "HEALTHY")
        self.assertIn("Standby HAOS=STANDBY", row["secondary"]["detail"])
        self.assertIn("Home Assistant=STANDBY", row["secondary"]["detail"])

    def test_host_row_keeps_indeterminate_side_unknown(self):
        services = [
            {
                "id": "home_assistant",
                "label": "Home Assistant",
                "component": "home_assistant",
                "secondary": {
                    "label": "Secondary",
                    "expected_state": "stopped",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.34",
                        "port": 8123,
                    },
                },
            }
        ]
        results = {
            "host:proxmox": True,
            "host:primary_ha": True,
            "host:nas": True,
            "host:standby_ha": None,
            "service:home_assistant:secondary": None,
        }

        row = web.build_host_row(
            services,
            results,
            {"owner": "PRIMARY"},
            {"standby_ha"},
        )

        self.assertEqual(row["secondary"]["health"], "UNKNOWN")

    def test_host_row_uses_double_separator(self):
        scripts = (DASHBOARD / "ui.js").read_text()
        styles = (DASHBOARD / "styles.css").read_text()

        self.assertIn('service.id === "host"', scripts)
        self.assertIn(".switch-row.host-row", styles)
        self.assertIn("double", styles)

    def test_host_row_aggregates_component_services(self):
        services = [
            {
                "id": "home_assistant",
                "label": "Home Assistant",
                "component": "home_assistant",
                "primary": {
                    "label": "Primary",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.24",
                        "port": 8123,
                    },
                },
                "secondary": {
                    "label": "Secondary",
                    "probe": {
                        "type": "http",
                        "address": "192.0.2.34",
                        "port": 8123,
                    },
                },
            }
        ]
        results = {
            "host:proxmox": True,
            "host:primary_ha": True,
            "host:nas": True,
            "host:standby_ha": False,
            "service:home_assistant:primary": True,
            "service:home_assistant:secondary": True,
        }

        row = web.build_host_row(
            services, results, {"owner": "PRIMARY"}
        )

        self.assertEqual(row["primary"]["health"], "HEALTHY")
        self.assertEqual(row["secondary"]["health"], "UNHEALTHY")
        self.assertEqual(row["ownership"]["owner"], "primary")

    def test_http_probe_uses_configured_path(self):
        with patch.object(
            web, "http_probe", return_value=True
        ) as probe:
            self.assertTrue(
                web.probe_value(
                    {
                        "type": "http",
                        "address": "192.0.2.24",
                        "port": 8123,
                        "path": "/healthz",
                    },
                    3,
                )
            )
            probe.assert_called_once_with(
                "192.0.2.24", 8123, 3, "/healthz"
            )

    def test_http_probe_rejects_invalid_path(self):
        self.assertIsNone(
            web.probe_value(
                {
                    "type": "http",
                    "address": "192.0.2.24",
                    "port": 8123,
                    "path": "healthz",
                },
                3,
            )
        )

    def test_agent_probe_reports_running(self):
        with patch.object(
            web.urllib.request,
            "urlopen",
            return_value=FakeResponse({"state": "running"}),
        ) as urlopen:
            self.assertTrue(
                web.probe_value(
                    {
                        "type": "agent",
                        "address": "192.0.2.20",
                        "port": 8099,
                        "target": "inadyn-primary",
                    },
                    3,
                )
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://192.0.2.20:8099/status/inadyn-primary",
        )

    def test_agent_probe_reports_stopped(self):
        with patch.object(
            web.urllib.request,
            "urlopen",
            return_value=FakeResponse({"state": "stopped"}),
        ):
            self.assertFalse(
                web.probe_value(
                    {
                        "type": "agent",
                        "address": "192.0.2.30",
                        "port": 8099,
                        "target": "inadyn-secondary",
                    },
                    3,
                )
            )

    def test_agent_probe_reports_unknown_state(self):
        with patch.object(
            web.urllib.request,
            "urlopen",
            return_value=FakeResponse({"state": "paused"}),
        ):
            self.assertIsNone(
                web.probe_value(
                    {
                        "type": "agent",
                        "address": "192.0.2.30",
                        "port": 8099,
                        "target": "inadyn-secondary",
                    },
                    3,
                )
            )

    def test_agent_probe_rejects_invalid_spec(self):
        self.assertIsNone(
            web.probe_value(
                {
                    "type": "agent",
                    "address": "192.0.2.20",
                    "port": 8099,
                },
                3,
            )
        )

    def test_agent_probe_transport_error_is_unknown(self):
        with patch.object(
            web.urllib.request,
            "urlopen",
            side_effect=OSError("unreachable"),
        ):
            self.assertIsNone(
                web.probe_value(
                    {
                        "type": "agent",
                        "address": "192.0.2.30",
                        "port": 8099,
                        "target": "inadyn-secondary",
                    },
                    3,
                )
            )

    def test_agent_probe_description(self):
        self.assertEqual(
            web.describe_probe(
                {
                    "type": "agent",
                    "address": "192.0.2.20",
                    "port": 8099,
                    "target": "inadyn-primary",
                }
            ),
            "Agent 192.0.2.20:8099 inadyn-primary",
        )

    def test_dns_probe_reports_resolution(self):
        with patch.object(
            web.shutil, "which", return_value="/usr/bin/getent"
        ), patch.object(web.subprocess, "run") as run:
            run.return_value = SimpleNamespace(
                returncode=0,
                stdout="192.0.2.24  ha.example\n",
            )
            self.assertTrue(
                web.probe_value(
                    {"type": "dns", "name": "ha.example"}, 3
                )
            )

    def test_dns_probe_can_require_an_address(self):
        with patch.object(
            web.shutil, "which", return_value="/usr/bin/getent"
        ), patch.object(web.subprocess, "run") as run:
            run.return_value = SimpleNamespace(
                returncode=0,
                stdout="192.0.2.24  ha.example\n",
            )
            self.assertTrue(
                web.probe_value(
                    {
                        "type": "dns",
                        "name": "ha.example",
                        "expect": "192.0.2.24",
                    },
                    3,
                )
            )
            self.assertFalse(
                web.probe_value(
                    {
                        "type": "dns",
                        "name": "ha.example",
                        "expect": "192.0.2.99",
                    },
                    3,
                )
            )

    def test_dns_probe_reports_failure(self):
        with patch.object(
            web.shutil, "which", return_value="/usr/bin/getent"
        ), patch.object(web.subprocess, "run") as run:
            run.return_value = SimpleNamespace(
                returncode=2, stdout=""
            )
            self.assertFalse(
                web.probe_value(
                    {"type": "dns", "name": "missing.example"}, 3
                )
            )

    def test_unknown_probe_type_is_unknown(self):
        self.assertIsNone(
            web.probe_value({"type": "carrier-pigeon"}, 3)
        )
        self.assertIsNone(web.probe_value(None, 3))

    def test_post_is_explicitly_rejected(self):
        source = MODULE.read_text()
        self.assertIn("def do_POST(self):", source)
        self.assertIn("self.send_error(405", source)


if __name__ == "__main__":
    unittest.main()
