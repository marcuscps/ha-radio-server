import base64
import hashlib
import importlib.util
import io
import json
import socket
import tempfile
import threading
import unittest
from datetime import datetime, timezone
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
        self.assertEqual(
            web.aggregate_health("HEALTHY", "DEGRADED"), "DEGRADED"
        )
        self.assertEqual(
            web.aggregate_health("DEGRADED", "UNKNOWN"), "DEGRADED"
        )
        self.assertEqual(
            web.aggregate_health("DEGRADED", "UNHEALTHY"), "UNHEALTHY"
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
            {
                "index.html", "login.html", "app.js", "api.js",
                "ui.js", "login.js", "styles.css",
            },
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

    def test_session_bar_sits_in_the_page_header(self):
        page = (DASHBOARD / "index.html").read_text()
        header = page.split('<header class="page-header">', 1)[1]
        header = header.split("</header>", 1)[0]

        self.assertIn('id="session-bar"', header)
        self.assertIn('id="session-user"', header)
        self.assertIn('id="logout-button"', header)
        self.assertNotIn('id="session-bar"', page.replace(header, ""))
        self.assertNotIn("Signed in as", header)
        self.assertIn('class="user-icon"', header)
        self.assertIn("<svg", header)

        script = (DASHBOARD / "ui.js").read_text()
        self.assertIn("user.title = label", script)
        self.assertIn("Signed in as ${label}", script)
        self.assertNotIn("user.textContent", script)
        styles = (DASHBOARD / "styles.css").read_text()
        self.assertIn(".session-user", styles)
        self.assertIn(".user-icon", styles)
        header_style = styles.split(".page-header {", 1)[1].split("}", 1)[0]
        self.assertIn("flex-wrap: nowrap", header_style)
        self.assertIn(".page-heading", styles)
        session_style = styles.split(".session-bar {", 1)[1].split("}", 1)[0]
        self.assertIn("flex: 0 0 auto", session_style)

    def test_ownership_pills_render_in_the_row_wings_or_under_the_rocker(self):
        script = (DASHBOARD / "ui.js").read_text()
        styles = (DASHBOARD / "styles.css").read_text()
        page = (DASHBOARD / "index.html").read_text()

        self.assertIn("function ownerPill", script)
        self.assertIn("function markerWing", script)
        self.assertIn("function rockerCell", script)
        self.assertIn(
            'markerWing(service, "primary", vipControl, refresh)', script
        )
        self.assertIn(
            'markerWing(service, "secondary", vipControl, refresh)', script
        )
        self.assertIn("owner-pill", script)
        self.assertIn("problem", script)
        self.assertIn(".owner-wing-primary", styles)
        self.assertIn(".owner-wing-secondary", styles)
        self.assertIn(".owner-pill.problem", styles)
        self.assertIn(
            "grid-template-columns: minmax(125px, 1.2fr) 64px "
            "minmax(90px, 1fr) 76px minmax(90px, 1fr) 64px",
            styles,
        )
        self.assertIn("drops under the rocker in a warning colour", page)

    def test_services_panel_is_first_and_controller_status_is_last(self):
        page = (DASHBOARD / "index.html").read_text()
        script = (DASHBOARD / "ui.js").read_text()

        self.assertNotIn('id="ownership"', page)
        self.assertIn('id="controller-status"', page)
        self.assertIn('getElementById("controller-status")', script)
        self.assertIn("Controller status", page)
        self.assertNotIn("Active owner", script)
        self.assertNotIn("effective_owner", script)
        self.assertNotIn("Active owner", page)
        order = [
            page.index('aria-labelledby="services-heading"'),
            page.index('aria-labelledby="infra-heading"'),
            page.index('aria-labelledby="events-heading"'),
            page.index('aria-labelledby="controller-heading"'),
        ]
        self.assertEqual(order, sorted(order))

    def test_vip_pill_opens_the_reassert_dialog(self):
        page = (DASHBOARD / "index.html").read_text()
        infra = page.split(
            '<section class="panel" aria-labelledby="infra-heading">', 1
        )[1].split("</section>", 1)[0]
        script = (DASHBOARD / "ui.js").read_text()
        styles = (DASHBOARD / "styles.css").read_text()

        self.assertNotIn('id="vip-control"', page)
        self.assertNotIn('id="vip-control-button"', infra)
        self.assertNotIn("renderVipControl", script)
        self.assertNotIn(".vip-control", styles)
        self.assertIn("vipControl?.enabled", script)
        self.assertIn("openVipDialog(vipControl, refresh)", script)
        self.assertIn("Re-assert unavailable:", script)
        self.assertIn(".owner-pill.control", styles)
        self.assertIn('action: "vip"', script)
        self.assertIn("clicking the HA VIP pill opens", page)

    def test_tls_handshake_is_not_performed_in_the_accept_loop(self):
        source = MODULE.read_text()

        self.assertIn("do_handshake_on_connect=False", source)
        self.assertIn("timeout = 15", source)
        self.assertIn(
            "except (ssl.SSLError, ConnectionError, TimeoutError)", source
        )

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

    def test_secondary_only_service_reports_in_the_nas_column(self):
        services = [
            {
                "id": "frigate",
                "label": "Frigate",
                "secondary": {
                    "label": "NAS container",
                    "probe": {
                        "type": "agent",
                        "address": "192.0.2.30",
                        "port": 8099,
                        "target": "frigate",
                    },
                },
            }
        ]
        results = {"service:frigate:secondary": True}

        row = web.build_service_rows(services, results, {})[0]

        self.assertIsNone(row["primary"])
        self.assertEqual(row["secondary"]["label"], "NAS container")
        self.assertEqual(row["secondary"]["health"], "HEALTHY")
        self.assertNotIn("ownership", row)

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

    def ha_entity_spec(self):
        return {
            "type": "ha_entity",
            "address": "192.0.2.24",
            "port": 8123,
            "entity": "binary_sensor.zigbee2mqtt_running",
            "token_file": "/etc/ha-ha/ha_token",
        }

    def test_ha_entity_probe_reports_on(self):
        with patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web.urllib.request,
            "urlopen",
            return_value=FakeResponse({"state": "on"}),
        ) as urlopen:
            self.assertTrue(
                web.probe_value(self.ha_entity_spec(), 3)
            )

        request = urlopen.call_args.args[0]
        self.assertEqual(
            request.full_url,
            "http://192.0.2.24:8123/api/states/"
            "binary_sensor.zigbee2mqtt_running",
        )
        self.assertEqual(
            request.get_header("Authorization"), "Bearer secret"
        )

    def test_ha_entity_probe_reports_off_and_unavailable(self):
        for state in ("off", "unavailable"):
            with patch.object(
                web, "read_token", return_value="secret"
            ), patch.object(
                web.urllib.request,
                "urlopen",
                return_value=FakeResponse({"state": state}),
            ):
                self.assertFalse(
                    web.probe_value(self.ha_entity_spec(), 3)
                )

    def test_ha_entity_probe_is_unknown_without_a_token(self):
        with patch.object(web, "read_token", return_value=None):
            self.assertIsNone(
                web.probe_value(self.ha_entity_spec(), 3)
            )

    def test_ha_entity_probe_treats_unknown_state_as_indeterminate(self):
        with patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web.urllib.request,
            "urlopen",
            return_value=FakeResponse({"state": "unknown"}),
        ):
            self.assertIsNone(
                web.probe_value(self.ha_entity_spec(), 3)
            )

    def test_ha_entity_probe_is_unknown_on_auth_failure(self):
        error = web.urllib.error.HTTPError(
            "http://192.0.2.24:8123", 401, "Unauthorized", {}, None
        )
        with patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web.urllib.request, "urlopen", side_effect=error
        ):
            self.assertIsNone(
                web.probe_value(self.ha_entity_spec(), 3)
            )

    def test_ha_entity_probe_treats_missing_entity_as_stopped(self):
        error = web.urllib.error.HTTPError(
            "http://192.0.2.24:8123", 404, "Not Found", {}, None
        )
        with patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web.urllib.request, "urlopen", side_effect=error
        ):
            self.assertFalse(
                web.probe_value(self.ha_entity_spec(), 3)
            )

    def test_ha_entity_probe_treats_transport_error_as_stopped(self):
        with patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web.urllib.request,
            "urlopen",
            side_effect=OSError("unreachable"),
        ):
            self.assertFalse(
                web.probe_value(self.ha_entity_spec(), 3)
            )

    def test_ha_entity_probe_description(self):
        self.assertEqual(
            web.describe_probe(self.ha_entity_spec()),
            "HA entity binary_sensor.zigbee2mqtt_running "
            "via 192.0.2.24:8123",
        )

    def ha_service_with_checks(self):
        def check(check_id, label):
            probe = {
                "type": "ha_entity",
                "address": "192.0.2.24",
                "port": 8123,
                "entity": f"binary_sensor.{check_id}",
                "token_file": "/etc/ha-ha/ha_token",
            }
            return {
                "id": check_id,
                "label": label,
                "primary": {"probe": dict(probe)},
                "secondary": {
                    "probe": dict(
                        probe, address="192.0.2.34"
                    )
                },
            }

        return {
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
            "checks": [
                check("zigbee2mqtt", "Z2M"),
                check("otbr", "OTBR"),
            ],
        }

    def test_service_row_degrades_when_an_ha_check_fails(self):
        services = [self.ha_service_with_checks()]
        results = {
            "service:home_assistant:primary": True,
            "service:home_assistant:secondary": False,
            "check:home_assistant:primary:zigbee2mqtt": True,
            "check:home_assistant:primary:otbr": False,
            "check:home_assistant:secondary:zigbee2mqtt": False,
            "check:home_assistant:secondary:otbr": False,
        }

        row = web.build_service_rows(services, results, {})[0]

        self.assertEqual(row["primary"]["health"], "DEGRADED")
        self.assertEqual(
            [check["health"] for check in row["primary"]["checks"]],
            ["HEALTHY", "UNHEALTHY"],
        )
        self.assertEqual(row["secondary"]["health"], "STANDBY")
        self.assertEqual(
            [check["health"] for check in row["secondary"]["checks"]],
            ["STANDBY", "STANDBY"],
        )
        self.assertIn("HA core=HEALTHY", row["primary"]["detail"])
        self.assertIn("OTBR=UNHEALTHY", row["primary"]["detail"])

    def test_service_row_is_unknown_when_an_ha_check_is_indeterminate(self):
        services = [self.ha_service_with_checks()]
        results = {
            "service:home_assistant:primary": True,
            "check:home_assistant:primary:zigbee2mqtt": True,
            "check:home_assistant:primary:otbr": None,
        }

        row = web.build_service_rows(services, results, {})[0]

        self.assertEqual(row["primary"]["health"], "UNKNOWN")

    def test_host_row_degrades_when_an_ha_check_fails(self):
        services = [self.ha_service_with_checks()]
        results = {
            "host:proxmox": True,
            "host:primary_ha": True,
            "host:nas": True,
            "host:standby_ha": False,
            "service:home_assistant:primary": True,
            "service:home_assistant:secondary": False,
            "check:home_assistant:primary:zigbee2mqtt": True,
            "check:home_assistant:primary:otbr": False,
            "check:home_assistant:secondary:zigbee2mqtt": False,
            "check:home_assistant:secondary:otbr": False,
        }

        row = web.build_host_row(
            services,
            results,
            {"owner": "PRIMARY"},
            {"standby_ha"},
        )

        self.assertEqual(row["primary"]["health"], "DEGRADED")
        self.assertEqual(row["secondary"]["health"], "HEALTHY")
        self.assertIn(
            "Home Assistant=DEGRADED (OTBR=UNHEALTHY)",
            row["primary"]["detail"],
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

    def test_arp_mac_pings_before_reading_the_neighbour_table(self):
        with patch.object(
            web, "ping", return_value=True
        ) as ping, patch.object(
            web, "read_neighbor", return_value="aa:bb:cc:dd:ee:01"
        ) as neighbour:
            self.assertEqual(
                web.arp_mac("192.0.2.14"), "aa:bb:cc:dd:ee:01"
            )

        ping.assert_called_once_with("192.0.2.14")
        neighbour.assert_called_once_with("192.0.2.14")

    def test_vip_owner_matches_the_vip_mac_to_a_side(self):
        macs = {
            "192.0.2.14": "aa:bb:cc:dd:ee:01",
            "192.0.2.24": "aa:bb:cc:dd:ee:01",
            "192.0.2.34": "aa:bb:cc:dd:ee:02",
        }

        with patch.object(
            web, "arp_mac", side_effect=lambda address: macs.get(address)
        ):
            result = web.vip_owner({
                "address": "192.0.2.14",
                "primary": "192.0.2.24",
                "secondary": "192.0.2.34",
            })

        self.assertEqual(
            result, {"owner": "primary", "mac": "aa:bb:cc:dd:ee:01"}
        )

    def test_vip_owner_is_unknown_when_mac_does_not_match(self):
        macs = {
            "192.0.2.14": "aa:bb:cc:dd:ee:99",
            "192.0.2.24": "aa:bb:cc:dd:ee:01",
            "192.0.2.34": "aa:bb:cc:dd:ee:02",
        }

        with patch.object(
            web, "arp_mac", side_effect=lambda address: macs.get(address)
        ):
            result = web.vip_owner({
                "address": "192.0.2.14",
                "primary": "192.0.2.24",
                "secondary": "192.0.2.34",
            })

        self.assertIsNone(result["owner"])
        self.assertEqual(result["mac"], "aa:bb:cc:dd:ee:99")

    def test_vip_owner_returns_none_when_vip_is_unreachable(self):
        with patch.object(web, "arp_mac", return_value=None):
            self.assertIsNone(
                web.vip_owner({
                    "address": "192.0.2.14",
                    "primary": "192.0.2.24",
                    "secondary": "192.0.2.34",
                })
            )

    def test_vip_fact_reports_actual_owner(self):
        self.assertEqual(
            web.vip_fact({"owner": "primary", "mac": "aa:bb:cc:dd:ee:01"}),
            {
                "text": "primary (aa:bb:cc:dd:ee:01)",
                "status": "HEALTHY",
            },
        )

    def test_vip_fact_flags_unexpected_owner(self):
        self.assertEqual(
            web.vip_fact(
                {"owner": "secondary", "mac": "aa:bb:cc:dd:ee:02"},
                "primary",
            ),
            {
                "text": "secondary (aa:bb:cc:dd:ee:02)",
                "status": "UNHEALTHY",
            },
        )

    def test_vip_fact_handles_unknown_owner_and_missing_result(self):
        self.assertEqual(
            web.vip_fact({"owner": None, "mac": "aa:bb:cc:dd:ee:99"}),
            {
                "text": "unknown (aa:bb:cc:dd:ee:99)",
                "status": "UNKNOWN",
            },
        )
        self.assertEqual(
            web.vip_fact(None),
            {"text": "unreachable", "status": "UNKNOWN"},
        )

    def test_vip_marker_places_the_observed_owner_on_its_side(self):
        marker = web.vip_marker(
            {"owner": "primary", "mac": "aa:bb:cc:dd:ee:01"},
            "192.0.2.14",
            "primary",
        )

        self.assertEqual(marker["kind"], "vip")
        self.assertEqual(marker["label"], "VIP")
        self.assertEqual(marker["owner"], "primary")
        self.assertEqual(marker["address"], "192.0.2.14")
        self.assertEqual(marker["status"], "HEALTHY")
        self.assertFalse(marker["problem"])
        self.assertIn("HA VIP 192.0.2.14", marker["note"])
        self.assertIn("observed on primary", marker["note"])
        self.assertIn("aa:bb:cc:dd:ee:01", marker["note"])

    def test_vip_marker_flags_an_unexpected_owner_as_a_problem(self):
        marker = web.vip_marker(
            {"owner": "secondary", "mac": "aa:bb:cc:dd:ee:02"},
            "192.0.2.14",
            "primary",
        )

        self.assertEqual(marker["owner"], "secondary")
        self.assertEqual(marker["status"], "UNHEALTHY")
        self.assertTrue(marker["problem"])
        self.assertIn("problem: expected on primary", marker["note"])

    def test_npm_vip_marker_is_observed_locally_without_a_recorded_owner(self):
        marker = web.vip_marker(
            {"owner": "secondary", "mac": "aa:bb:cc:dd:ee:02"},
            "192.0.2.11",
            None,
            "NPM VIP",
        )

        self.assertEqual(marker["owner"], "secondary")
        self.assertEqual(marker["status"], "HEALTHY")
        self.assertFalse(marker["problem"])
        self.assertIn("NPM VIP 192.0.2.11", marker["note"])
        self.assertIn("observed on secondary", marker["note"])
        self.assertIn("observed locally via ARP", marker["note"])
        self.assertNotIn("action", marker)

        source = MODULE.read_text()
        self.assertIn(
            'results.get("vip:npm"), npm_address, None, "NPM VIP"',
            source,
        )

    def test_vip_marker_marks_unknown_or_missing_vip_as_a_problem(self):
        unmatched = web.vip_marker(
            {"owner": None, "mac": "aa:bb:cc:dd:ee:99"},
            "192.0.2.14",
            "primary",
        )
        missing = web.vip_marker(None, "192.0.2.14", "primary")

        for marker in (unmatched, missing):
            self.assertIsNone(marker["owner"])
            self.assertEqual(marker["status"], "UNKNOWN")
            self.assertTrue(marker["problem"])
            self.assertIn("HA VIP 192.0.2.14", marker["note"])
            self.assertIn("problem:", marker["note"])
        self.assertIn("matches neither host", unmatched["note"])
        self.assertIn("missing or unreachable", missing["note"])
        self.assertIn("expected on primary", missing["note"])

    def write_radio_status(self, payload):
        path = self.directory / "radio-status.json"
        path.write_text(json.dumps(payload))
        patcher = patch.object(web, "RADIO_STATUS", path)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_radio_fact_reports_consistent_owner(self):
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.24"],
            "owner_consistent": True,
            "errors": [],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })

        self.assertEqual(
            web.radio_fact(),
            {
                "text": "primary (192.0.2.24)",
                "status": "HEALTHY",
            },
        )

    def test_radio_fact_flags_inconsistent_owner(self):
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.34"],
            "owner_consistent": False,
            "errors": [],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })

        self.assertEqual(
            web.radio_fact(),
            {
                "text": "primary (192.0.2.34) (mismatch)",
                "status": "UNHEALTHY",
            },
        )

    def test_radio_fact_is_unknown_when_stale_or_missing(self):
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": [],
            "owner_consistent": True,
            "errors": [],
            "checked_at": "2020-01-01T00:00:00+00:00",
        })

        self.assertEqual(
            web.radio_fact(),
            {"text": "stale", "status": "UNKNOWN"},
        )

        patcher = patch.object(
            web, "RADIO_STATUS", self.directory / "missing.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.assertEqual(
            web.radio_fact(),
            {"text": "not available", "status": "UNKNOWN"},
        )

    def test_radio_fact_reports_collector_error(self):
        self.write_radio_status({
            "error": "radio-ownerctl failed",
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })

        self.assertEqual(
            web.radio_fact(),
            {"text": "error", "status": "UNKNOWN"},
        )

    def test_radio_marker_places_a_consistent_owner_on_its_side(self):
        checked = datetime.now(timezone.utc).isoformat()
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.24"],
            "owner_consistent": True,
            "errors": [],
            "checked_at": checked,
        })

        marker = web.radio_marker("primary")

        self.assertEqual(marker["kind"], "radio")
        self.assertEqual(marker["label"], "RADIO")
        self.assertEqual(marker["owner"], "primary")
        self.assertEqual(marker["status"], "HEALTHY")
        self.assertFalse(marker["problem"])
        self.assertIn("Radio ownership: primary (192.0.2.24)", marker["note"])
        self.assertIn("firewall owner matches", marker["note"])
        self.assertIn(checked, marker["note"])

    def test_radio_marker_flags_a_controller_mismatch_on_its_side(self):
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.24"],
            "owner_consistent": True,
            "errors": [],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })

        marker = web.radio_marker("secondary")

        self.assertEqual(marker["owner"], "primary")
        self.assertEqual(marker["status"], "UNHEALTHY")
        self.assertTrue(marker["problem"])
        self.assertIn("problem: recorded host owner is secondary", marker["note"])

    def test_radio_marker_drops_inconsistent_or_stale_status_under_the_rocker(self):
        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.34"],
            "owner_consistent": False,
            "errors": [],
            "checked_at": datetime.now(timezone.utc).isoformat(),
        })
        inconsistent = web.radio_marker("primary")

        self.assertIsNone(inconsistent["owner"])
        self.assertEqual(inconsistent["status"], "UNHEALTHY")
        self.assertTrue(inconsistent["problem"])
        self.assertIn("firewall owner does not match", inconsistent["note"])

        self.write_radio_status({
            "recorded_owner": "primary",
            "firewall_owner_ips": ["192.0.2.24"],
            "owner_consistent": True,
            "errors": [],
            "checked_at": "2020-01-01T00:00:00+00:00",
        })
        stale = web.radio_marker("primary")

        self.assertIsNone(stale["owner"])
        self.assertEqual(stale["status"], "UNKNOWN")
        self.assertTrue(stale["problem"])
        self.assertIn("stale (last recorded primary)", stale["note"])
        self.assertIn("problem:", stale["note"])

    def test_radio_marker_marks_missing_and_error_status_as_a_problem(self):
        self.write_radio_status({"error": "radio-ownerctl failed"})
        error = web.radio_marker("primary")
        self.assertIsNone(error["owner"])
        self.assertTrue(error["problem"])
        self.assertIn("collector reported an error", error["note"])

        patcher = patch.object(
            web, "RADIO_STATUS", self.directory / "missing.json"
        )
        patcher.start()
        self.addCleanup(patcher.stop)
        missing = web.radio_marker("primary")
        self.assertIsNone(missing["owner"])
        self.assertTrue(missing["problem"])
        self.assertIn("status file is missing", missing["note"])

    def test_radio_control_state_includes_the_check_time(self):
        checked = datetime.now(timezone.utc).isoformat()
        self.write_radio_status({
            "recorded_owner": "primary",
            "owner_consistent": True,
            "checked_at": checked,
        })

        state = web.radio_control_state()

        self.assertTrue(state["fresh"])
        self.assertEqual(state["owner"], "primary")
        self.assertEqual(state["checked_at"], checked)

    def test_ownership_summary_prefers_the_recorded_owner(self):
        summary = web.ownership_summary(
            {
                "state": "PRIMARY_ACTIVE",
                "owner": "primary",
                "updated_at": "2026-12-07T10:00:00+00:00",
                "validation": "VALID",
            },
            "secondary",
            {
                "owner": "secondary",
                "consistent": True,
                "fresh": True,
                "checked_at": "2026-12-07T10:00:05+00:00",
            },
        )

        self.assertEqual(summary["effective_owner"], "primary")
        self.assertEqual(summary["source"], "recorded")
        self.assertEqual(summary["recorded_owner"], "primary")

    def test_ownership_summary_infers_an_observed_owner(self):
        summary = web.ownership_summary(
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "NOT INITIALISED",
            },
            "primary",
            {
                "owner": "primary",
                "consistent": True,
                "fresh": True,
                "checked_at": "2026-12-07T10:00:05+00:00",
            },
        )

        self.assertEqual(summary["effective_owner"], "primary")
        self.assertEqual(summary["source"], "observed")
        self.assertEqual(
            summary["radio_checked_at"], "2026-12-07T10:00:05+00:00"
        )

    def test_ownership_summary_refuses_an_observed_owner_that_disagrees(self):
        summary = web.ownership_summary(
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "NOT INITIALISED",
            },
            "primary",
            {
                "owner": "secondary",
                "consistent": True,
                "fresh": True,
                "checked_at": "2026-12-07T10:00:05+00:00",
            },
        )

        self.assertIsNone(summary["effective_owner"])
        self.assertIsNone(summary["source"])

    def test_ownership_summary_refuses_a_stale_observed_owner(self):
        summary = web.ownership_summary(
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "updated_at": None,
                "validation": "NOT INITIALISED",
            },
            "primary",
            {
                "owner": "primary",
                "consistent": True,
                "fresh": False,
                "checked_at": "2026-12-07T10:00:05+00:00",
            },
        )

        self.assertIsNone(summary["effective_owner"])
        self.assertEqual(
            summary["radio_checked_at"], "2026-12-07T10:00:05+00:00"
        )
        self.assertFalse(summary["radio_fresh"])

    def test_radio_status_collector_files_exist(self):
        root = MODULE.parents[2]
        self.assertTrue(
            (root / "scripts/radio-server/radio-status").is_file()
        )
        self.assertTrue(
            (
                root
                / "systemd/radio-server/ha-radio-status.service"
            ).is_file()
        )
        self.assertTrue(
            (
                root
                / "systemd/radio-server/ha-radio-status.timer"
            ).is_file()
        )

    def test_post_is_explicitly_rejected(self):
        source = MODULE.read_text()
        self.assertIn("def do_POST(self):", source)
        self.assertIn('path == "/api/control"', source)
        self.assertIn('"Read-only endpoint."', source)


class ControlTests(unittest.TestCase):

    def control_config(self, enabled=True):
        probe = {
            "type": "ha_entity",
            "address": "192.0.2.24",
            "port": 8123,
            "entity": "binary_sensor.zigbee2mqtt_running",
            "token_file": "/tmp/ha_token",
        }
        secondary_probe = dict(probe, address="192.0.2.34")
        return {
            "probe_timeout_seconds": 3,
            "ha": {
                "token_file": "/tmp/ha_token",
                "control_token_file": "/tmp/ha_token",
                "controls_enabled": enabled,
                "vip_addon": "local_vip_agent",
            },
            "vips": {
                "ha": {
                    "label": "HA VIP",
                    "address": "192.0.2.14",
                    "primary": "192.0.2.24",
                    "secondary": "192.0.2.34",
                },
            },
            "services": [{
                "id": "home_assistant",
                "label": "Home Assistant",
                "primary": {"probe": probe},
                "secondary": {"probe": secondary_probe},
                "checks": [{
                    "id": "zigbee2mqtt",
                    "label": "Z2M",
                    "control": {
                        "adapter": "ha_addon",
                        "addon": "45df7312_zigbee2mqtt",
                        "confirm_name": "Zigbee2MQTT",
                    },
                    "primary": {"probe": probe},
                    "secondary": {"probe": secondary_probe},
                }],
            }],
        }

    def active_controller(self, owner="primary"):
        return {
            "state": "PRIMARY_ACTIVE" if owner == "primary"
            else "SECONDARY_ACTIVE",
            "owner": owner,
            "validation": "VALID",
        }

    def active_context(self, owner="primary", enabled=True):
        return web.control_context(
            self.control_config(enabled),
            self.active_controller(owner),
            {"owner": owner, "consistent": True, "fresh": True},
        )

    def check(self):
        return self.control_config()["services"][0]["checks"][0]

    def test_control_context_requires_enabled_config(self):
        context = web.control_context(
            self.control_config(False),
            self.active_controller(),
            {"owner": "primary", "consistent": True, "fresh": True},
        )

        self.assertFalse(context["enabled"])
        self.assertFalse(context["active"])
        self.assertIn("disabled", context["reason"])

    def test_control_context_requires_an_active_controller_state(self):
        controller = self.active_controller()
        controller["state"] = "FAILOVER_PENDING"

        context = web.control_context(
            self.control_config(),
            controller,
            {"owner": "primary", "consistent": True, "fresh": True},
        )

        self.assertFalse(context["active"])
        self.assertIn("FAILOVER_PENDING", context["reason"])

    def test_control_context_refuses_a_radio_owner_mismatch(self):
        context = web.control_context(
            self.control_config(),
            self.active_controller(),
            {"owner": "secondary", "consistent": True, "fresh": True},
        )

        self.assertFalse(context["active"])
        self.assertIn("secondary", context["reason"])

    def test_control_context_infers_owner_when_not_initialised(self):
        context = web.control_context(
            self.control_config(),
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "validation": "NOT INITIALISED",
            },
            {"owner": "primary", "consistent": True, "fresh": True},
            observed_owner="primary",
        )

        self.assertTrue(context["active"])
        self.assertEqual(context["owner"], "primary")
        self.assertEqual(context["source"], "observed")

    def test_control_context_refuses_inferred_owner_radio_mismatch(self):
        context = web.control_context(
            self.control_config(),
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "validation": "NOT INITIALISED",
            },
            {"owner": "secondary", "consistent": True, "fresh": True},
            observed_owner="primary",
        )

        self.assertFalse(context["active"])
        self.assertIn("radio ownership", context["reason"])

    def test_control_context_refuses_inference_from_stale_radio(self):
        context = web.control_context(
            self.control_config(),
            {
                "state": "NOT INITIALISED",
                "owner": "UNKNOWN",
                "validation": "NOT INITIALISED",
            },
            {"owner": "primary", "consistent": True, "fresh": False},
            observed_owner="primary",
        )

        self.assertFalse(context["active"])
        self.assertIn("not fresh", context["reason"])

    def test_control_context_refuses_an_invalid_controller(self):
        context = web.control_context(
            self.control_config(),
            {
                "state": "INVALID",
                "owner": "UNKNOWN",
                "validation": "INVALID",
            },
            {"owner": "primary", "consistent": True, "fresh": True},
            observed_owner="primary",
        )

        self.assertFalse(context["active"])
        self.assertIn("not valid", context["reason"])

    def test_check_control_offers_stop_for_a_running_app(self):
        state = web.check_control(
            self.check(), "primary", True, self.active_context()
        )

        self.assertEqual(state["action"], "stop")
        self.assertTrue(state["enabled"])

    def test_check_control_offers_start_for_a_stopped_app(self):
        state = web.check_control(
            self.check(), "primary", False, self.active_context()
        )

        self.assertEqual(state["action"], "start")
        self.assertTrue(state["enabled"])

    def test_check_control_is_disabled_on_the_standby_side(self):
        state = web.check_control(
            self.check(), "secondary", True, self.active_context()
        )

        self.assertFalse(state["enabled"])
        self.assertIn("active", state["reason"])

    def test_check_control_is_disabled_when_the_app_state_is_unknown(self):
        state = web.check_control(
            self.check(), "primary", None, self.active_context()
        )

        self.assertFalse(state["enabled"])
        self.assertIn("unknown", state["reason"])

    def test_control_status_hides_the_token_when_disabled(self):
        context = web.control_context(
            self.control_config(False), self.active_controller()
        )

        payload = web.control_status(context)

        self.assertNotIn("token", payload)
        self.assertFalse(payload["enabled"])

    def test_control_status_includes_the_token_when_enabled(self):
        payload = web.control_status(self.active_context())

        self.assertEqual(payload["token"], web.CONTROL_TOKEN)
        self.assertTrue(payload["active"])
        self.assertEqual(payload["source"], "controller")

    def test_build_service_rows_exposes_control_state(self):
        services = self.control_config()["services"]
        results = {
            "check:home_assistant:primary:zigbee2mqtt": True,
            "check:home_assistant:secondary:zigbee2mqtt": True,
        }

        rows = web.build_service_rows(
            services, results, {}, self.active_context()
        )

        control = rows[0]["primary"]["checks"][0]["control"]
        self.assertTrue(control["enabled"])
        self.assertEqual(control["action"], "stop")
        self.assertEqual(control["service"], "home_assistant")
        self.assertEqual(control["confirm_name"], "Zigbee2MQTT")

        standby = rows[0]["secondary"]["checks"][0]["control"]
        self.assertFalse(standby["enabled"])

    def test_perform_control_refuses_when_controls_are_disabled(self):
        status, payload = web.perform_control(
            self.control_config(False),
            {"check": "zigbee2mqtt", "action": "start"},
            "192.0.2.9",
            self.active_controller(),
        )

        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_perform_control_refuses_an_unknown_app_state(self):
        with patch.object(web, "probe_value", return_value=None):
            status, payload = web.perform_control(
                self.control_config(),
                {
                    "service": "home_assistant",
                    "check": "zigbee2mqtt",
                    "action": "start",
                },
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 409)
        self.assertIn("unknown", payload["error"])

    def test_perform_control_calls_the_ha_addon_service(self):
        audit = []
        with patch.object(
            web, "probe_value", return_value=False
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "ha_service_call", return_value=(True, "accepted")
        ) as caller, patch.object(
            web, "append_control_audit", side_effect=audit.append
        ):
            status, payload = web.perform_control(
                self.control_config(),
                {
                    "service": "home_assistant",
                    "check": "zigbee2mqtt",
                    "action": "start",
                },
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"], "started")
        caller.assert_called_once_with(
            "192.0.2.24",
            8123,
            "secret",
            "hassio",
            "addon_start",
            {"addon": "45df7312_zigbee2mqtt"},
        )
        self.assertEqual(audit[0]["result"], "success")

    def test_perform_control_uses_an_observed_owner_when_not_initialised(self):
        controller = {
            "state": "NOT INITIALISED",
            "owner": "UNKNOWN",
            "validation": "NOT INITIALISED",
        }
        with patch.object(
            web, "probe_value", return_value=False
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "observed_ha_owner", return_value="primary"
        ), patch.object(
            web,
            "radio_control_state",
            return_value={
                "owner": "primary",
                "consistent": True,
                "fresh": True,
            },
        ), patch.object(
            web, "ha_service_call", return_value=(True, "accepted")
        ) as caller:
            status, payload = web.perform_control(
                self.control_config(),
                {
                    "service": "home_assistant",
                    "check": "zigbee2mqtt",
                    "action": "start",
                },
                "192.0.2.9",
                controller,
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["side"], "primary")
        caller.assert_called_once_with(
            "192.0.2.24",
            8123,
            "secret",
            "hassio",
            "addon_start",
            {"addon": "45df7312_zigbee2mqtt"},
        )

    def test_perform_control_reports_an_already_running_app(self):
        with patch.object(
            web, "probe_value", return_value=True
        ), patch.object(web, "ha_service_call") as caller:
            status, payload = web.perform_control(
                self.control_config(),
                {
                    "service": "home_assistant",
                    "check": "zigbee2mqtt",
                    "action": "start",
                },
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"], "already_running")
        caller.assert_not_called()

    def test_perform_control_rejects_a_non_controllable_check(self):
        config = self.control_config()
        config["services"][0]["checks"][0].pop("control")

        status, payload = web.perform_control(
            config,
            {"check": "zigbee2mqtt", "action": "start"},
            "192.0.2.9",
            self.active_controller(),
        )

        self.assertEqual(status, 404)
        self.assertFalse(payload["ok"])

    def test_vip_control_restarts_the_agent_on_the_active_side(self):
        audit = []
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "hassio_addon_set_options",
            return_value=(True, "Updated add-on options: address, owner_address."),
        ) as setter, patch.object(
            web, "ha_service_call", return_value=(True, "accepted")
        ) as caller, patch.object(
            web, "append_control_audit", side_effect=audit.append
        ):
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                self.active_controller(),
                user="admin",
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["result"], "vip_requested")
        self.assertEqual(payload["side"], "primary")
        self.assertEqual(payload["owner_address"], "192.0.2.24")
        setter.assert_called_once_with(
            "192.0.2.24",
            8123,
            "secret",
            "local_vip_agent",
            {"address": "192.0.2.14/32", "owner_address": "192.0.2.24"},
        )
        caller.assert_called_once_with(
            "192.0.2.24",
            8123,
            "secret",
            "hassio",
            "addon_restart",
            {"addon": "local_vip_agent"},
        )
        self.assertEqual(audit[0]["action"], "vip")
        self.assertEqual(audit[0]["addon"], "local_vip_agent")
        self.assertEqual(audit[0]["user"], "admin")
        self.assertEqual(audit[0]["result"], "success")
        self.assertEqual(audit[0]["owner_address"], "192.0.2.24")

    def test_vip_control_sets_the_secondary_owner_address(self):
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "hassio_addon_set_options",
            return_value=(True, "updated"),
        ) as setter, patch.object(
            web, "ha_service_call", return_value=(True, "accepted")
        ), patch.object(web, "append_control_audit"):
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                self.active_controller("secondary"),
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["side"], "secondary")
        self.assertEqual(payload["owner_address"], "192.0.2.34")
        setter.assert_called_once_with(
            "192.0.2.34",
            8123,
            "secret",
            "local_vip_agent",
            {"address": "192.0.2.14/32", "owner_address": "192.0.2.34"},
        )

    def test_vip_control_refuses_to_restart_when_options_fail(self):
        audit = []
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "hassio_addon_set_options",
            return_value=(False, "Unable to set options."),
        ), patch.object(
            web, "ha_service_call"
        ) as caller, patch.object(
            web, "append_control_audit", side_effect=audit.append
        ):
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 502)
        self.assertIn("Unable to set options", payload["error"])
        caller.assert_not_called()
        self.assertEqual(audit[0]["result"], "failure")

    def test_vip_control_starts_the_agent_when_restart_fails(self):
        audit = []
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "hassio_addon_set_options",
            return_value=(True, "updated"),
        ), patch.object(
            web,
            "ha_service_call",
            side_effect=[
                (False, "Home Assistant returned HTTP 400."),
                (True, "Home Assistant accepted addon_start."),
            ],
        ) as caller, patch.object(
            web, "append_control_audit", side_effect=audit.append
        ):
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 200)
        self.assertEqual(caller.call_count, 2)
        self.assertEqual(
            caller.call_args_list[0].args[4], "addon_restart"
        )
        self.assertEqual(
            caller.call_args_list[1].args[4], "addon_start"
        )
        self.assertEqual(audit[0]["result"], "success")

    def test_vip_control_refuses_when_the_vip_is_on_the_other_side(self):
        with patch.object(
            web, "observed_ha_owner", return_value="secondary"
        ), patch.object(web, "hassio_addon_set_options") as setter, \
                patch.object(web, "ha_service_call") as caller:
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                self.active_controller(),
            )

        self.assertEqual(status, 409)
        self.assertIn("secondary", payload["error"])
        setter.assert_not_called()
        caller.assert_not_called()

    def test_vip_control_repairs_a_missing_vip_from_the_radio_owner(self):
        controller = {
            "state": "NOT INITIALISED",
            "owner": "UNKNOWN",
            "validation": "NOT INITIALISED",
        }
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web,
            "radio_control_state",
            return_value={
                "owner": "primary",
                "consistent": True,
                "fresh": True,
            },
        ), patch.object(
            web, "read_token", return_value="secret"
        ), patch.object(
            web, "hassio_addon_set_options",
            return_value=(True, "updated"),
        ), patch.object(
            web, "ha_service_call", return_value=(True, "accepted")
        ) as caller, patch.object(web, "append_control_audit"):
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                controller,
            )

        self.assertEqual(status, 200)
        self.assertEqual(payload["side"], "primary")
        caller.assert_called_once_with(
            "192.0.2.24",
            8123,
            "secret",
            "hassio",
            "addon_restart",
            {"addon": "local_vip_agent"},
        )

    def test_vip_control_refuses_when_the_active_side_is_unknown(self):
        controller = {
            "state": "NOT INITIALISED",
            "owner": "UNKNOWN",
            "validation": "NOT INITIALISED",
        }
        with patch.object(
            web, "observed_ha_owner", return_value=None
        ), patch.object(
            web,
            "radio_control_state",
            return_value={
                "owner": None,
                "consistent": None,
                "fresh": False,
            },
        ), patch.object(web, "ha_service_call") as caller:
            status, payload = web.perform_control(
                self.control_config(),
                {"action": "vip"},
                "192.0.2.9",
                controller,
            )

        self.assertEqual(status, 409)
        self.assertIn("unknown", payload["error"])
        caller.assert_not_called()

    def test_vip_control_refuses_when_controls_are_disabled(self):
        status, payload = web.perform_control(
            self.control_config(False),
            {"action": "vip"},
            "192.0.2.9",
            self.active_controller(),
        )

        self.assertEqual(status, 403)
        self.assertFalse(payload["ok"])

    def test_vip_control_status_is_enabled_when_the_vip_is_missing(self):
        controller = {
            "state": "NOT INITIALISED",
            "owner": "UNKNOWN",
            "validation": "NOT INITIALISED",
        }
        with patch.object(
            web,
            "radio_control_state",
            return_value={
                "owner": "primary",
                "consistent": True,
                "fresh": True,
            },
        ):
            status = web.vip_control_status(
                self.control_config(), controller, None
            )

        self.assertTrue(status["enabled"])
        self.assertEqual(status["side"], "primary")
        self.assertEqual(status["address"], "192.0.2.14")
        self.assertEqual(status["owner_address"], "192.0.2.24")
        self.assertEqual(status["addon"], "local_vip_agent")

    def test_vip_control_status_is_disabled_when_vip_is_on_the_other_side(self):
        status = web.vip_control_status(
            self.control_config(), self.active_controller(), "secondary"
        )

        self.assertFalse(status["enabled"])
        self.assertIn("secondary", status["reason"])

    def test_vip_control_status_is_none_when_controls_are_disabled(self):
        self.assertIsNone(
            web.vip_control_status(
                self.control_config(False),
                self.active_controller(),
                "primary",
            )
        )

    def test_vip_control_status_requires_an_addon(self):
        config = self.control_config()
        del config["ha"]["vip_addon"]

        status = web.vip_control_status(
            config, self.active_controller(), "primary"
        )

        self.assertFalse(status["enabled"])
        self.assertIn("add-on", status["reason"])

    def test_hassio_addon_set_options_merges_supervisor_options(self):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        received = []
        errors = []

        def read_client_text(conn):
            first, second = web._recv_exact(conn, 2)
            if (first & 0x0F) != 1 or not (second & 0x80):
                raise AssertionError("expected a masked text frame")
            length = second & 0x7F
            if length == 126:
                length = int.from_bytes(web._recv_exact(conn, 2), "big")
            elif length == 127:
                length = int.from_bytes(web._recv_exact(conn, 8), "big")
            mask = web._recv_exact(conn, 4)
            payload = web._recv_exact(conn, length)
            decoded = bytes(
                byte ^ mask[index & 3]
                for index, byte in enumerate(payload)
            )
            return json.loads(decoded.decode())

        def send_text(conn, message):
            payload = json.dumps(message).encode()
            if len(payload) < 126:
                header = bytes([0x81, len(payload)])
            else:
                header = (
                    bytes([0x81, 126]) + len(payload).to_bytes(2, "big")
                )
            conn.sendall(header + payload)

        def serve():
            try:
                conn, _ = listener.accept()
                with conn:
                    request = b""
                    while not request.endswith(b"\r\n\r\n"):
                        request += conn.recv(1)
                    key = ""
                    for line in request.decode("iso-8859-1").split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1(
                            (key + web.WS_GUID).encode("ascii")
                        ).digest()
                    ).decode("ascii")
                    conn.sendall((
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii"))
                    send_text(conn, {
                        "type": "auth_required",
                        "ha_version": "2026.12.0",
                    })
                    auth = read_client_text(conn)
                    received.append(auth)
                    if auth.get("access_token") != "secret":
                        send_text(conn, {"type": "auth_invalid"})
                        return
                    send_text(conn, {
                        "type": "auth_ok",
                        "ha_version": "2026.12.0",
                    })
                    info_call = read_client_text(conn)
                    received.append(info_call)
                    send_text(conn, {
                        "id": info_call["id"],
                        "type": "result",
                        "success": True,
                        "result": {
                            "options": {
                                "address": "192.0.2.14/32",
                                "owner_address": "192.0.2.24",
                                "interface": "",
                                "check_interval": 60,
                            },
                        },
                    })
                    options_call = read_client_text(conn)
                    received.append(options_call)
                    send_text(conn, {
                        "id": options_call["id"],
                        "type": "result",
                        "success": True,
                        "result": None,
                    })
            except Exception as exc:
                errors.append(exc)
            finally:
                listener.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            ok, detail = web.hassio_addon_set_options(
                "127.0.0.1",
                port,
                "secret",
                "local_vip_agent",
                {
                    "address": "192.0.2.14/32",
                    "owner_address": "192.0.2.34",
                },
            )
        finally:
            thread.join(timeout=5)

        self.assertTrue(ok, detail)
        self.assertEqual(errors, [])
        self.assertEqual(received[0]["type"], "auth")
        self.assertEqual(received[1]["type"], "supervisor/api")
        self.assertEqual(received[1]["method"], "GET")
        self.assertEqual(
            received[1]["endpoint"], "/addons/local_vip_agent/info"
        )
        self.assertEqual(received[2]["type"], "supervisor/api")
        self.assertEqual(received[2]["method"], "POST")
        self.assertEqual(
            received[2]["endpoint"], "/addons/local_vip_agent/options"
        )
        self.assertEqual(
            received[2]["data"]["options"],
            {
                "address": "192.0.2.14/32",
                "owner_address": "192.0.2.34",
                "interface": "",
                "check_interval": 60,
            },
        )

    def test_hassio_addon_set_options_falls_back_to_the_legacy_command(self):
        listener = socket.socket()
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind(("127.0.0.1", 0))
        listener.listen(1)
        port = listener.getsockname()[1]
        received = []
        errors = []

        def read_client_text(conn):
            first, second = web._recv_exact(conn, 2)
            length = second & 0x7F
            if length == 126:
                length = int.from_bytes(web._recv_exact(conn, 2), "big")
            elif length == 127:
                length = int.from_bytes(web._recv_exact(conn, 8), "big")
            mask = web._recv_exact(conn, 4)
            payload = web._recv_exact(conn, length)
            decoded = bytes(
                byte ^ mask[index & 3]
                for index, byte in enumerate(payload)
            )
            return json.loads(decoded.decode())

        def send_text(conn, message):
            payload = json.dumps(message).encode()
            if len(payload) < 126:
                header = bytes([0x81, len(payload)])
            else:
                header = (
                    bytes([0x81, 126]) + len(payload).to_bytes(2, "big")
                )
            conn.sendall(header + payload)

        def serve():
            try:
                conn, _ = listener.accept()
                with conn:
                    request = b""
                    while not request.endswith(b"\r\n\r\n"):
                        request += conn.recv(1)
                    key = ""
                    for line in request.decode("iso-8859-1").split("\r\n"):
                        if line.lower().startswith("sec-websocket-key:"):
                            key = line.split(":", 1)[1].strip()
                    accept = base64.b64encode(
                        hashlib.sha1(
                            (key + web.WS_GUID).encode("ascii")
                        ).digest()
                    ).decode("ascii")
                    conn.sendall((
                        "HTTP/1.1 101 Switching Protocols\r\n"
                        "Upgrade: websocket\r\n"
                        "Connection: Upgrade\r\n"
                        f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                    ).encode("ascii"))
                    send_text(conn, {"type": "auth_required"})
                    received.append(read_client_text(conn))
                    send_text(conn, {"type": "auth_ok"})
                    while True:
                        try:
                            call = read_client_text(conn)
                        except ConnectionError:
                            break
                        received.append(call)
                        if call["type"] == "supervisor/api":
                            send_text(conn, {
                                "id": call["id"],
                                "type": "result",
                                "success": False,
                                "error": {
                                    "code": "unknown_command",
                                    "message": "Unknown command.",
                                },
                            })
                            continue
                        if call["endpoint"].endswith("/info"):
                            send_text(conn, {
                                "id": call["id"],
                                "type": "result",
                                "success": True,
                                "result": {
                                    "options": {
                                        "address": "192.0.2.14/32",
                                        "owner_address": "192.0.2.24",
                                        "interface": "",
                                        "check_interval": 60,
                                    },
                                },
                            })
                            continue
                        send_text(conn, {
                            "id": call["id"],
                            "type": "result",
                            "success": True,
                            "result": None,
                        })
            except Exception as exc:
                errors.append(exc)
            finally:
                listener.close()

        thread = threading.Thread(target=serve, daemon=True)
        thread.start()
        try:
            ok, detail = web.hassio_addon_set_options(
                "127.0.0.1",
                port,
                "secret",
                "local_vip_agent",
                {"owner_address": "192.0.2.34"},
            )
        finally:
            thread.join(timeout=5)

        self.assertTrue(ok, detail)
        self.assertEqual(errors, [])
        self.assertEqual(received[0]["type"], "auth")
        self.assertEqual(
            [call["type"] for call in received[1:]],
            [
                "supervisor/api",
                "hassio/api",
                "hassio/api",
            ],
        )
        self.assertEqual(
            received[2]["endpoint"], "/addons/local_vip_agent/info"
        )
        self.assertEqual(
            received[3]["endpoint"], "/addons/local_vip_agent/options"
        )

    def test_ha_service_call_posts_to_the_addon_endpoint(self):
        captured = {}

        class Response:
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

        def fake_urlopen(request, timeout):
            captured["request"] = request
            captured["timeout"] = timeout
            return Response()

        with patch.object(web.urllib.request, "urlopen", fake_urlopen):
            ok, detail = web.ha_service_call(
                "192.0.2.24",
                8123,
                "secret",
                "hassio",
                "addon_start",
                {"addon": "45df7312_zigbee2mqtt"},
            )

        self.assertTrue(ok)
        self.assertEqual(detail, "Home Assistant accepted addon_start.")
        request = captured["request"]
        self.assertEqual(
            request.full_url,
            "http://192.0.2.24:8123/api/services/hassio/addon_start",
        )
        self.assertEqual(request.get_method(), "POST")
        self.assertEqual(
            request.get_header("Authorization"), "Bearer secret"
        )
        self.assertEqual(
            json.loads(request.data),
            {"addon": "45df7312_zigbee2mqtt"},
        )

    def test_ha_service_call_reports_an_unauthorised_token(self):
        error = web.urllib.error.HTTPError(
            "http://192.0.2.24:8123/api/services/hassio/addon_start",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b""),
        )

        with patch.object(
            web.urllib.request, "urlopen", side_effect=error
        ):
            ok, detail = web.ha_service_call(
                "192.0.2.24",
                8123,
                "secret",
                "hassio",
                "addon_start",
                {"addon": "45df7312_zigbee2mqtt"},
            )

        self.assertFalse(ok)
        self.assertIn("401", detail)


class DashboardAuthTests(unittest.TestCase):

    def setUp(self):
        web.SESSIONS.clear()
        web.LOGIN_FAILURES.clear()

    def test_auth_settings_defaults(self):
        settings = web.auth_settings({})

        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["file"], "/etc/ha-ha/auth.json")
        self.assertFalse(settings["cookie_secure"])
        self.assertEqual(
            settings["session_timeout"], web.SESSION_TIMEOUT
        )

    def test_auth_settings_accepts_configured_values(self):
        settings = web.auth_settings({
            "ha": {
                "auth_enabled": True,
                "auth_file": "/etc/ha-ha/custom.json",
                "cookie_secure": True,
                "session_timeout_seconds": 900,
            }
        })

        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["file"], "/etc/ha-ha/custom.json")
        self.assertTrue(settings["cookie_secure"])
        self.assertEqual(settings["session_timeout"], 900)

    def test_auth_settings_falls_back_for_invalid_values(self):
        settings = web.auth_settings({
            "ha": {
                "auth_file": "relative/path",
                "session_timeout_seconds": 10,
            }
        })

        self.assertEqual(settings["file"], "/etc/ha-ha/auth.json")
        self.assertEqual(
            settings["session_timeout"], web.SESSION_TIMEOUT
        )

    def test_tls_settings_defaults(self):
        settings = web.tls_settings({})

        self.assertFalse(settings["enabled"])
        self.assertEqual(settings["cert_file"], web.TLS_CERT_FILE)
        self.assertEqual(settings["key_file"], web.TLS_KEY_FILE)

    def test_tls_settings_accepts_configured_values(self):
        settings = web.tls_settings({
            "ha": {
                "tls_enabled": True,
                "tls_cert_file": "/etc/ha-ha/tls/custom.crt",
                "tls_key_file": "/etc/ha-ha/tls/custom.key",
            }
        })

        self.assertTrue(settings["enabled"])
        self.assertEqual(
            settings["cert_file"], "/etc/ha-ha/tls/custom.crt"
        )
        self.assertEqual(
            settings["key_file"], "/etc/ha-ha/tls/custom.key"
        )

    def test_tls_settings_falls_back_for_invalid_paths(self):
        settings = web.tls_settings({
            "ha": {
                "tls_enabled": True,
                "tls_cert_file": "relative.crt",
                "tls_key_file": "relative.key",
            }
        })

        self.assertTrue(settings["enabled"])
        self.assertEqual(settings["cert_file"], web.TLS_CERT_FILE)
        self.assertEqual(settings["key_file"], web.TLS_KEY_FILE)

    def test_session_is_valid_until_it_expires(self):
        sid, _ = web.create_session("admin", 60, now=1000)

        self.assertEqual(
            web.get_session(sid, now=1059)["username"], "admin"
        )
        self.assertIsNone(web.get_session(sid, now=1120))

    def test_deleted_session_is_not_valid(self):
        sid, _ = web.create_session("admin", 60, now=1000)

        web.delete_session(sid)

        self.assertIsNone(web.get_session(sid, now=1000))

    def test_login_rate_limit_locks_then_expires(self):
        source = "192.0.2.9"
        for attempt in range(web.LOGIN_MAX_FAILURES):
            web.record_login_failure(source, now=100 + attempt)

        self.assertGreater(
            web.login_retry_after(source, now=104), 0
        )
        self.assertEqual(
            web.login_retry_after(
                source, now=100 + web.LOGIN_FAILURE_WINDOW + 1
            ),
            0,
        )

    def test_login_success_clears_failures(self):
        source = "192.0.2.9"
        web.record_login_failure(source, now=100)

        web.clear_login_failures(source)

        self.assertEqual(web.login_retry_after(source, now=100), 0)

    def test_session_cookie_flags(self):
        insecure = {"session_timeout": 900, "cookie_secure": False}
        secure = {"session_timeout": 900, "cookie_secure": True}

        cookie = web.session_cookie("abc", insecure)
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertIn("Max-Age=900", cookie)
        self.assertNotIn("Secure", cookie)
        self.assertIn("Secure", web.session_cookie("abc", secure))

    def test_cookie_value_parses_a_header(self):
        header = "other=1; ha_session=abc123; last=2"

        self.assertEqual(
            web.cookie_value(header, web.SESSION_COOKIE), "abc123"
        )
        self.assertIsNone(web.cookie_value(header, "missing"))


class ControlHandlerTests(unittest.TestCase):

    class FakeHandler:
        def __init__(self, headers, body=b"{}"):
            self.headers = headers
            self.rfile = io.BytesIO(body)
            self.client_address = ("192.0.2.9", 1234)
            self.response = None
            self.response_headers = None

        def send_json(self, status, payload, headers=None):
            self.response = (status, payload)
            self.response_headers = headers

        def respond(self, status, content_type, body, headers=None):
            self.response = (status, json.loads(body))
            self.response_headers = headers

    def setUp(self):
        web.SESSIONS.clear()
        web.LOGIN_FAILURES.clear()
        patcher = patch.object(web, "read_config", return_value={})
        self.read_config = patcher.start()
        self.addCleanup(patcher.stop)

    def headers(self, **overrides):
        headers = {
            "Origin": "http://192.0.2.12:8080",
            "Host": "192.0.2.12:8080",
            "X-HA-Control-Token": web.CONTROL_TOKEN,
            "Content-Type": "application/json",
            "Content-Length": "2",
        }
        headers.update(overrides)
        return headers

    def auth_headers(self, sid, csrf, **overrides):
        headers = {
            "Origin": "http://192.0.2.12:8080",
            "Host": "192.0.2.12:8080",
            "Content-Type": "application/json",
            "Content-Length": "2",
            "Cookie": f"{web.SESSION_COOKIE}={sid}",
            "X-CSRF-Token": csrf,
        }
        headers.update(overrides)
        return headers

    def test_handler_rejects_a_cross_origin_request(self):
        handler = self.FakeHandler(
            self.headers(Origin="http://attacker.example")
        )

        web.Handler.handle_control(handler)

        self.assertEqual(handler.response[0], 403)
        self.assertIn("Cross-origin", handler.response[1]["error"])

    def test_handler_rejects_a_missing_control_token(self):
        handler = self.FakeHandler(
            self.headers(**{"X-HA-Control-Token": "wrong"})
        )

        web.Handler.handle_control(handler)

        self.assertEqual(handler.response[0], 403)
        self.assertIn("token", handler.response[1]["error"])

    def test_handler_rejects_non_json_requests(self):
        handler = self.FakeHandler(
            self.headers(**{"Content-Type": "text/plain"})
        )

        web.Handler.handle_control(handler)

        self.assertEqual(handler.response[0], 415)

    def test_handler_passes_a_valid_request_to_the_controller(self):
        handler = self.FakeHandler(self.headers())
        with patch.object(
            web, "perform_control", return_value=(200, {"ok": True})
        ) as control:
            web.Handler.handle_control(handler)

        self.assertEqual(handler.response, (200, {"ok": True}))
        control.assert_called_once()

    def test_handler_requires_a_session_when_auth_is_enabled(self):
        self.read_config.return_value = {"ha": {"auth_enabled": True}}
        handler = self.FakeHandler(self.headers())

        web.Handler.handle_control(handler)

        self.assertEqual(handler.response[0], 401)
        self.assertTrue(handler.response[1]["auth_required"])

    def test_handler_accepts_a_session_with_a_csrf_token(self):
        self.read_config.return_value = {"ha": {"auth_enabled": True}}
        sid, session = web.create_session("admin", 3600)
        handler = self.FakeHandler(
            self.auth_headers(sid, session["csrf"])
        )

        with patch.object(
            web, "perform_control", return_value=(200, {"ok": True})
        ) as control:
            web.Handler.handle_control(handler)

        self.assertEqual(handler.response, (200, {"ok": True}))
        self.assertEqual(control.call_args.kwargs["user"], "admin")

    def test_handler_rejects_a_session_without_the_csrf_token(self):
        self.read_config.return_value = {"ha": {"auth_enabled": True}}
        sid, _ = web.create_session("admin", 3600)
        handler = self.FakeHandler(
            self.auth_headers(sid, "wrong")
        )

        web.Handler.handle_control(handler)

        self.assertEqual(handler.response[0], 403)
        self.assertIn("CSRF", handler.response[1]["error"])

    def test_handler_rejects_a_wrong_password(self):
        self.read_config.return_value = self.auth_config()
        payload = json.dumps({
            "username": "admin",
            "password": "wrong password",
        }).encode()
        handler = self.FakeHandler(self.login_headers(payload), body=payload)

        web.Handler.handle_login(handler)

        self.assertEqual(handler.response[0], 401)

    def test_handler_sets_a_session_cookie_on_success(self):
        config = self.auth_config()
        self.read_config.return_value = config
        payload = json.dumps({
            "username": "admin",
            "password": "correct horse battery",
        }).encode()
        handler = self.FakeHandler(self.login_headers(payload), body=payload)

        web.Handler.handle_login(handler)

        self.assertEqual(handler.response[0], 200)
        cookie = handler.response_headers["Set-Cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=Strict", cookie)
        self.assertNotIn("Secure", cookie)
        sid = cookie.split("=", 1)[1].split(";", 1)[0]
        self.assertIsNotNone(web.get_session(sid))

    def test_session_cookie_is_secure_when_configured(self):
        config = self.auth_config(cookie_secure=True)
        self.read_config.return_value = config
        payload = json.dumps({
            "username": "admin",
            "password": "correct horse battery",
        }).encode()
        handler = self.FakeHandler(self.login_headers(payload), body=payload)

        web.Handler.handle_login(handler)

        self.assertIn(
            "Secure", handler.response_headers["Set-Cookie"]
        )

    def test_handler_logs_out_and_deletes_the_session(self):
        self.read_config.return_value = {"ha": {"auth_enabled": True}}
        sid, session = web.create_session("admin", 3600)
        handler = self.FakeHandler(
            self.auth_headers(sid, session["csrf"])
        )

        web.Handler.handle_logout(handler)

        self.assertEqual(handler.response[0], 200)
        self.assertIsNone(web.get_session(sid))

    def test_logout_requires_the_csrf_token(self):
        self.read_config.return_value = {"ha": {"auth_enabled": True}}
        sid, _ = web.create_session("admin", 3600)
        handler = self.FakeHandler(self.auth_headers(sid, "wrong"))

        web.Handler.handle_logout(handler)

        self.assertEqual(handler.response[0], 403)
        self.assertIsNotNone(web.get_session(sid))

    def test_login_fails_closed_when_the_credential_file_is_missing(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.read_config.return_value = {
            "ha": {
                "auth_enabled": True,
                "auth_file": str(Path(directory.name) / "missing.json"),
            }
        }
        payload = json.dumps({
            "username": "admin",
            "password": "correct horse battery",
        }).encode()
        handler = self.FakeHandler(self.login_headers(payload), body=payload)

        web.Handler.handle_login(handler)

        self.assertEqual(handler.response[0], 503)
        self.assertIsNone(handler.response_headers)

    def test_login_rejects_a_non_ascii_username_without_crashing(self):
        config = self.auth_config()
        self.read_config.return_value = config
        payload = json.dumps({
            "username": "\u00fcser",
            "password": "correct horse battery",
        }).encode()
        handler = self.FakeHandler(self.login_headers(payload), body=payload)

        web.Handler.handle_login(handler)

        self.assertEqual(handler.response[0], 401)

    def test_status_omits_the_control_token_when_auth_is_enabled(self):
        sid, session = web.create_session("admin", 3600)
        handler = self.FakeHandler({})
        with patch.object(
            web,
            "collect_status",
            return_value={"control": {"token": "secret", "enabled": True}},
        ):
            web.Handler.send_status(
                handler, {"ha": {"auth_enabled": True}},
                web.auth_settings({"ha": {"auth_enabled": True}}),
                session,
            )

        payload = handler.response[1]
        self.assertNotIn("token", payload["control"])
        self.assertEqual(payload["auth"]["user"], "admin")
        self.assertEqual(payload["auth"]["role"], "operator")
        self.assertEqual(payload["auth"]["csrf"], session["csrf"])
        self.assertFalse(payload["tls"]["enabled"])

    def test_status_keeps_the_control_token_when_auth_is_disabled(self):
        handler = self.FakeHandler({})
        with patch.object(
            web,
            "collect_status",
            return_value={"control": {"token": "secret", "enabled": True}},
        ):
            web.Handler.send_status(
                handler, {}, web.auth_settings({}), None
            )

        payload = handler.response[1]
        self.assertEqual(payload["control"]["token"], "secret")
        self.assertFalse(payload["auth"]["enabled"])
        self.assertIsNone(payload["auth"]["user"])

    def test_status_reports_tls_enabled(self):
        handler = self.FakeHandler({})
        config = {"ha": {"tls_enabled": True}}
        with patch.object(
            web, "collect_status", return_value={"control": {}}
        ):
            web.Handler.send_status(
                handler, config, web.auth_settings(config), None
            )

        self.assertTrue(handler.response[1]["tls"]["enabled"])

    def auth_config(self, cookie_secure=False):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "auth.json"
        path.write_text(json.dumps(web.auth.make_record(
            "admin",
            "correct horse battery",
            iterations=120_000,
        )))
        return {
            "ha": {
                "auth_enabled": True,
                "auth_file": str(path),
                "cookie_secure": cookie_secure,
            }
        }

    def login_headers(self, payload, **overrides):
        headers = {
            "Origin": "http://192.0.2.12:8080",
            "Host": "192.0.2.12:8080",
            "Content-Type": "application/json",
            "Content-Length": str(len(payload)),
        }
        headers.update(overrides)
        return headers


if __name__ == "__main__":
    unittest.main()
