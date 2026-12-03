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
            ["nginx_proxy_manager", "home_assistant", "inadyn"],
        )
        self.assertNotIn("npm_http_port", rendered)
        self.assertEqual(
            set(rendered["targets"]),
            {"proxmox", "primary_ha", "nas", "standby_ha"},
        )
        self.assertEqual(
            rendered["services"][0]["primary"]["probe"],
            {
                "type": "http",
                "address": "192.0.2.21",
                "port": 81,
            },
        )
        self.assertEqual(
            rendered["services"][2]["primary"]["probe"],
            {"type": "dns", "name": "ha.example.net"},
        )
        self.assertNotIn("secondary", rendered["services"][2])


if __name__ == "__main__":
    unittest.main()
