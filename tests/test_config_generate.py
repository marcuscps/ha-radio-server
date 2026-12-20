import importlib.util
import json
import unittest
from pathlib import Path

MODULE = (
    Path(__file__).resolve().parents[1] / "scripts/config/generate.py"
)
spec = importlib.util.spec_from_file_location("ha_generate", MODULE)
generate = importlib.util.module_from_spec(spec)
spec.loader.exec_module(generate)


class DefinitionsTests(unittest.TestCase):

    def example_definitions(self):
        return json.loads(
            (generate.ROOT / "config/DEFS.example.json").read_text()
        )

    def valid_definitions(self):
        definitions = self.example_definitions()
        definitions["devices"]["skyconnect"] = (
            "/dev/serial/by-id/usb-SkyConnect"
        )
        definitions["devices"]["zbt1"] = "/dev/serial/by-id/usb-ZBT1"
        definitions["names"]["inadyn"] = "ha.example.net"
        return definitions

    def test_valid_definitions_are_accepted(self):
        generate.validate(self.valid_definitions())

    def test_missing_names_section_is_rejected(self):
        definitions = self.valid_definitions()
        del definitions["names"]

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_example_inadyn_name_is_rejected(self):
        definitions = self.example_definitions()
        definitions["devices"]["skyconnect"] = (
            "/dev/serial/by-id/usb-SkyConnect"
        )
        definitions["devices"]["zbt1"] = "/dev/serial/by-id/usb-ZBT1"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_invalid_inadyn_hostname_is_rejected(self):
        definitions = self.valid_definitions()
        definitions["names"]["inadyn"] = "not a hostname"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_npm_port_must_be_in_range(self):
        definitions = self.valid_definitions()
        definitions["ports"]["npm_http"] = 70000

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_npm_endpoints_must_be_ipv4(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["primary_npm"] = "not-an-address"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_dashboard_clients_are_optional(self):
        definitions = self.valid_definitions()
        del definitions["endpoints"]["dashboard_clients"]

        generate.validate(definitions)

    def test_dashboard_clients_accepts_addresses_and_networks(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["dashboard_clients"] = (
            "192.0.2.21, 192.0.2.0/24"
        )

        generate.validate(definitions)

    def test_dashboard_clients_rejects_invalid_network(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["dashboard_clients"] = (
            "192.0.2.21, not-a-network"
        )

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ser2net_template_uses_full_device_paths(self):
        definitions = self.valid_definitions()
        values = generate.values_for(definitions)
        template = (
            generate.ROOT
            / "config/templates/radio-server/ser2net.yaml"
        ).read_text()

        rendered = generate.render(template, values, "ser2net.yaml")

        self.assertIn(
            "serialdev,/dev/serial/by-id/usb-SkyConnect,",
            rendered,
        )
        self.assertIn(
            "serialdev,/dev/serial/by-id/usb-ZBT1,",
            rendered,
        )
        self.assertNotIn("/dev/serial/by-id//dev/serial/by-id", rendered)

    def test_dashboard_templates_render_environment_values(self):
        definitions = self.valid_definitions()
        values = generate.values_for(definitions)

        nft_source = (
            generate.ROOT / "config/templates/ha-ha/ha-dashboard.nft"
        ).read_text()
        nft = generate.render(nft_source, values, "ha-dashboard.nft")

        self.assertIn("192.0.2.0/24", nft)
        self.assertNotIn("{{", nft)

        unit_source = (
            generate.ROOT / "config/templates/ha-ha/ha-ha-web.service"
        ).read_text()
        unit = generate.render(unit_source, values, "ha-ha-web.service")

        self.assertIn("--host 192.0.2.12", unit)
        self.assertNotIn("{{", unit)

        renew_source = (
            generate.ROOT
            / "config/templates/ha-ha/ha-ha-certificate-renew.service"
        ).read_text()
        renew = generate.render(
            renew_source, values, "ha-ha-certificate-renew.service"
        )

        self.assertIn("--renew", renew)
        self.assertIn("--if-expiring 30", renew)
        self.assertIn("/etc/ha-ha/tls/server.crt", renew)
        self.assertIn("/etc/ha-ha/tls/server.key", renew)
        self.assertNotIn("{{", renew)

    def test_dashboard_clients_default_to_npm_addresses(self):
        definitions = self.valid_definitions()
        del definitions["endpoints"]["dashboard_clients"]
        values = generate.values_for(definitions)

        self.assertEqual(
            values["endpoints.dashboard_clients"],
            "192.0.2.21, 192.0.2.31, 192.168.3.0/24",
        )

        nft_source = (
            generate.ROOT / "config/templates/ha-ha/ha-dashboard.nft"
        ).read_text()
        nft = generate.render(nft_source, values, "ha-dashboard.nft")

        self.assertIn("192.0.2.21", nft)
        self.assertIn("192.0.2.31", nft)
        self.assertIn("192.168.3.0/24", nft)

    def test_dashboard_clients_override_npm_addresses(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["dashboard_clients"] = "192.0.2.0/24"
        values = generate.values_for(definitions)

        nft_source = (
            generate.ROOT / "config/templates/ha-ha/ha-dashboard.nft"
        ).read_text()
        nft = generate.render(nft_source, values, "ha-dashboard.nft")

        self.assertIn("192.0.2.0/24", nft)
        self.assertIn("192.168.3.0/24", nft)
        self.assertNotIn("192.0.2.21", nft)

    def test_dashboard_clients_always_include_vpn_clients(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["dashboard_clients"] = "192.0.2.21"
        values = generate.values_for(definitions)

        self.assertEqual(
            values["endpoints.dashboard_clients"],
            "192.0.2.21, 192.168.3.0/24",
        )

    def test_dashboard_clients_do_not_duplicate_the_vpn_network(self):
        definitions = self.valid_definitions()
        definitions["endpoints"]["dashboard_clients"] = (
            "192.0.2.21, 192.168.3.0/24"
        )
        values = generate.values_for(definitions)

        self.assertEqual(
            values["endpoints.dashboard_clients"],
            "192.0.2.21, 192.168.3.0/24",
        )

    def test_npm_vip_is_optional(self):
        definitions = self.valid_definitions()
        del definitions["endpoints"]["npm_vip"]
        generate.validate(definitions)
        values = generate.values_for(definitions)

        self.assertEqual(values["endpoints.npm_vip"], "")

        template = (
            generate.ROOT / "config/templates/ha-ha/config.json"
        ).read_text()
        rendered = json.loads(
            generate.render(template, values, "config.json")
        )

        self.assertEqual(rendered["vips"]["npm"]["address"], "")

    def test_ha_section_is_optional(self):
        definitions = self.valid_definitions()
        del definitions["ha"]
        generate.validate(definitions)
        values = generate.values_for(definitions)

        self.assertEqual(
            values["ha.token_file"], "/etc/ha-ha/ha_token"
        )
        self.assertEqual(
            values["ha.control_token_file"], "/etc/ha-ha/ha_token"
        )
        self.assertFalse(values["ha.controls_enabled"])
        self.assertEqual(
            values["ha.zigbee2mqtt_entity"],
            "binary_sensor.zigbee2mqtt_running",
        )
        self.assertEqual(
            values["ha.otbr_entity"],
            "binary_sensor.openthread_border_router_running",
        )
        self.assertEqual(
            values["ha.zigbee2mqtt_addon"], "45df7312_zigbee2mqtt"
        )
        self.assertEqual(
            values["ha.otbr_addon"], "core_openthread_border_router"
        )
        self.assertEqual(
            values["ha.auth_file"], "/etc/ha-ha/auth.json"
        )
        self.assertFalse(values["ha.auth_enabled"])
        self.assertFalse(values["ha.cookie_secure"])
        self.assertEqual(
            values["ha.session_timeout_seconds"], 43200
        )

        self.assertFalse(values["ha.tls_enabled"])
        self.assertEqual(
            values["ha.tls_cert_file"], "/etc/ha-ha/tls/server.crt"
        )
        self.assertEqual(
            values["ha.tls_key_file"], "/etc/ha-ha/tls/server.key"
        )

    def test_ha_tls_file_must_be_absolute(self):
        for key in ("tls_cert_file", "tls_key_file"):
            definitions = self.valid_definitions()
            definitions["ha"][key] = "relative/cert"

            with self.assertRaises(ValueError):
                generate.validate(definitions)

    def test_ha_tls_enabled_must_be_boolean(self):
        definitions = self.valid_definitions()
        definitions["ha"]["tls_enabled"] = "yes"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_tls_requires_secure_cookies(self):
        definitions = self.valid_definitions()
        definitions["ha"]["tls_enabled"] = True
        definitions["ha"]["cookie_secure"] = False

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_tls_certificate_and_key_must_differ(self):
        definitions = self.valid_definitions()
        definitions["ha"]["tls_cert_file"] = "/etc/ha-ha/tls/shared"
        definitions["ha"]["tls_key_file"] = "/etc/ha-ha/tls/shared"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_tls_configuration_is_valid(self):
        definitions = self.valid_definitions()
        definitions["ha"]["tls_enabled"] = True
        definitions["ha"]["cookie_secure"] = True

        generate.validate(definitions)
        values = generate.values_for(definitions)

        self.assertTrue(values["ha.tls_enabled"])
        self.assertTrue(values["ha.cookie_secure"])

    def test_ha_secure_cookies_are_allowed_without_local_tls(self):
        definitions = self.valid_definitions()
        definitions["ha"]["cookie_secure"] = True

        generate.validate(definitions)

    def test_ha_tls_files_must_share_a_directory(self):
        definitions = self.valid_definitions()
        definitions["ha"]["tls_cert_file"] = "/etc/ha-ha/tls/server.crt"
        definitions["ha"]["tls_key_file"] = "/etc/ha-ha/keys/server.key"

        with self.assertRaises(ValueError):
            generate.values_for(definitions)

    def test_ha_vip_addon_must_be_a_slug(self):
        definitions = self.valid_definitions()
        definitions["ha"]["vip_addon"] = "not a slug"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_auth_file_must_be_absolute(self):
        definitions = self.valid_definitions()
        definitions["ha"]["auth_file"] = "relative/auth.json"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_auth_flags_must_be_boolean(self):
        for key in ("auth_enabled", "cookie_secure"):
            definitions = self.valid_definitions()
            definitions["ha"][key] = "yes"

            with self.assertRaises(ValueError):
                generate.validate(definitions)

    def test_ha_session_timeout_must_be_in_range(self):
        for value in (299, 604801, True, "3600"):
            definitions = self.valid_definitions()
            definitions["ha"]["session_timeout_seconds"] = value

            with self.assertRaises(ValueError):
                generate.validate(definitions)

    def test_ha_token_file_must_be_absolute(self):
        definitions = self.valid_definitions()
        definitions["ha"]["token_file"] = "relative/token"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_control_token_file_must_be_absolute(self):
        definitions = self.valid_definitions()
        definitions["ha"]["control_token_file"] = "relative/token"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_controls_enabled_must_be_boolean(self):
        definitions = self.valid_definitions()
        definitions["ha"]["controls_enabled"] = "yes"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_addon_slugs_are_validated(self):
        definitions = self.valid_definitions()
        definitions["ha"]["zigbee2mqtt_addon"] = "not a slug"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_ha_entity_ids_are_validated(self):
        definitions = self.valid_definitions()
        definitions["ha"]["zigbee2mqtt_entity"] = "not an entity"

        with self.assertRaises(ValueError):
            generate.validate(definitions)

    def test_nas_example_uses_the_frigate_container_name(self):
        data = json.loads(
            (generate.ROOT / "config/agent/nas.example.json").read_text()
        )

        self.assertEqual(data["targets"]["frigate"]["name"], "frigate")

    def test_monitor_template_renders_generic_services(self):
        definitions = self.valid_definitions()
        values = generate.values_for(definitions)
        template = (
            generate.ROOT / "config/templates/ha-ha/config.json"
        ).read_text()

        rendered = json.loads(
            generate.render(template, values, "ha-ha/config.json")
        )

        self.assertEqual(
            [service["id"] for service in rendered["services"]],
            [
                "inadyn",
                "nginx_proxy_manager",
                "home_assistant",
                "nextcloud",
                "nextcloud_mariadb",
                "frigate",
                "inadyn_ddns",
            ],
        )
        self.assertNotIn("npm_http_port", rendered)
        self.assertEqual(
            set(rendered["targets"]),
            {"proxmox", "primary_ha", "nas", "standby_ha"},
        )
        self.assertEqual(
            rendered["expected_stopped_hosts"], ["standby_ha"]
        )
        self.assertEqual(
            rendered["vips"]["ha"],
            {
                "label": "HA VIP",
                "address": "192.0.2.14",
                "primary": "192.0.2.24",
                "secondary": "192.0.2.34",
            },
        )
        self.assertEqual(
            rendered["vips"]["npm"],
            {
                "label": "NPM VIP",
                "address": "192.0.2.11",
                "primary": "192.0.2.21",
                "secondary": "192.0.2.31",
            },
        )
        self.assertEqual(
            rendered["ha"]["token_file"], "/etc/ha-ha/ha_token"
        )
        self.assertEqual(
            rendered["ha"]["control_token_file"], "/etc/ha-ha/ha_token"
        )
        self.assertFalse(rendered["ha"]["controls_enabled"])
        self.assertFalse(rendered["ha"]["auth_enabled"])
        self.assertEqual(
            rendered["ha"]["auth_file"], "/etc/ha-ha/auth.json"
        )
        self.assertFalse(rendered["ha"]["cookie_secure"])
        self.assertEqual(
            rendered["ha"]["session_timeout_seconds"], 43200
        )
        self.assertFalse(rendered["ha"]["tls_enabled"])
        self.assertEqual(
            rendered["ha"]["tls_cert_file"],
            "/etc/ha-ha/tls/server.crt",
        )
        self.assertEqual(
            rendered["ha"]["tls_key_file"],
            "/etc/ha-ha/tls/server.key",
        )
        self.assertEqual(
            rendered["ha"]["vip_addon"], "d1524961_vip_agent"
        )
        self.assertEqual(
            [check["id"] for check in rendered["services"][2]["checks"]],
            ["zigbee2mqtt", "otbr"],
        )
        self.assertEqual(
            rendered["services"][2]["checks"][0]["control"],
            {
                "adapter": "ha_addon",
                "addon": "45df7312_zigbee2mqtt",
                "confirm_name": "Zigbee2MQTT",
            },
        )
        self.assertEqual(
            rendered["services"][2]["checks"][1]["control"],
            {
                "adapter": "ha_addon",
                "addon": "core_openthread_border_router",
                "confirm_name": "OTBR",
            },
        )
        self.assertEqual(
            rendered["services"][2]["checks"][0]["primary"]["probe"],
            {
                "type": "ha_entity",
                "address": "192.0.2.24",
                "port": 8123,
                "entity": "binary_sensor.zigbee2mqtt_running",
                "token_file": "/etc/ha-ha/ha_token",
            },
        )
        self.assertEqual(
            rendered["services"][2]["checks"][1]["secondary"]["probe"][
                "address"
            ],
            "192.0.2.34",
        )
        self.assertEqual(
            rendered["services"][2]["checks"][1]["primary"]["probe"][
                "entity"
            ],
            "binary_sensor.openthread_border_router_running",
        )
        self.assertEqual(
            rendered["services"][0]["primary"]["probe"],
            {
                "type": "agent",
                "address": "192.0.2.20",
                "port": 8099,
                "target": "inadyn-primary",
            },
        )
        self.assertEqual(
            rendered["services"][0]["secondary"]["expected_state"],
            "stopped",
        )
        self.assertEqual(
            rendered["services"][0]["secondary"]["probe"],
            {
                "type": "agent",
                "address": "192.0.2.30",
                "port": 8099,
                "target": "inadyn-secondary",
            },
        )
        self.assertEqual(
            rendered["services"][1]["secondary"]["expected_state"],
            "stopped",
        )
        self.assertNotIn(
            "expected_state", rendered["services"][1]["primary"]
        )
        self.assertEqual(
            rendered["services"][1]["primary"]["probe"],
            {
                "type": "http",
                "address": "192.0.2.21",
                "port": 81,
            },
        )
        self.assertEqual(
            rendered["services"][2]["secondary"]["expected_state"],
            "stopped",
        )
        self.assertEqual(rendered["services"][3]["label"], "NextCloud")
        self.assertNotIn("primary", rendered["services"][3])
        self.assertEqual(
            rendered["services"][3]["secondary"]["probe"],
            {
                "type": "agent",
                "address": "192.0.2.30",
                "port": 8099,
                "target": "nextcloud",
            },
        )
        self.assertEqual(
            rendered["services"][4]["label"], "NextCloud database"
        )
        self.assertNotIn("primary", rendered["services"][4])
        self.assertEqual(
            rendered["services"][4]["secondary"]["probe"],
            {
                "type": "agent",
                "address": "192.0.2.30",
                "port": 8099,
                "target": "nextcloud-mariadb",
            },
        )
        self.assertEqual(rendered["services"][5]["label"], "Frigate")
        self.assertNotIn("primary", rendered["services"][5])
        self.assertEqual(
            rendered["services"][5]["secondary"]["probe"],
            {
                "type": "agent",
                "address": "192.0.2.30",
                "port": 8099,
                "target": "frigate",
            },
        )
        self.assertEqual(
            rendered["services"][6]["primary"]["probe"],
            {"type": "dns", "name": "ha.example.net"},
        )
        self.assertNotIn("secondary", rendered["services"][6])
        self.assertTrue(rendered["services"][6]["separator"])


if __name__ == "__main__":
    unittest.main()
