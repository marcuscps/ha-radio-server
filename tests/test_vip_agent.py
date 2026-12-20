import hashlib
import json
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/vip-agent"


class VipAgentAddonTests(unittest.TestCase):

    def test_addon_files_exist(self):
        for name in ("config.yaml", "Dockerfile", "run.sh", "README.md"):
            self.assertTrue((ADDON / name).is_file(), name)

    def test_repository_metadata_exposes_the_addon(self):
        repository_file = ROOT / "repository.yaml"
        self.assertTrue(repository_file.is_file())
        metadata = repository_file.read_text()
        url = "https://github.com/marcuscps/ha-radio-server"
        self.assertIn("name: HA Radio Server Add-ons\n", metadata)
        self.assertIn(f"url: {url}\n", metadata)
        self.assertIn("maintainer: Marcus do Nascimento\n", metadata)
        configs = [
            path
            for path in ROOT.glob("**/config.yaml")
            if ".git" not in path.parts
        ]
        self.assertIn(ADDON / "config.yaml", configs)
        slug = hashlib.sha1(url.lower().encode()).hexdigest()[:8]
        definitions = json.loads(
            (ROOT / "config/DEFS.example.json").read_text()
        )
        self.assertEqual(
            definitions["ha"]["vip_addon"], f"{slug}_vip_agent"
        )

    def test_addon_runs_on_the_host_network_with_minimal_privileges(self):
        config = (ADDON / "config.yaml").read_text()
        self.assertIn("host_network: true", config)
        self.assertIn("startup: system", config)
        self.assertIn("boot: auto", config)
        self.assertIn(
            "privileges:\n  - NET_ADMIN\n  - NET_RAW\n", config
        )
        self.assertNotIn("SYS_ADMIN", config)
        privileges = config.split("privileges:\n", 1)[1].split(
            "options:", 1
        )[0]
        self.assertEqual(
            privileges.strip(), "- NET_ADMIN\n  - NET_RAW"
        )

    def test_addon_has_no_environment_specific_default_address(self):
        config = (ADDON / "config.yaml").read_text()
        self.assertIn('  address: ""\n', config)
        self.assertIn('  owner_address: ""\n', config)
        self.assertIn("  interface: \"\"\n", config)

    def test_addon_requires_the_host_owner_address(self):
        script = (ADDON / "run.sh").read_text()
        self.assertIn('OWNER_ADDRESS=$(jq -r \'.owner_address // ""\' "$OPTIONS")', script)
        self.assertIn("host_has_owner_address", script)
        self.assertIn("Not asserting $ADDRESS", script)
        # The guard must run before the address is added.
        guard = script.index("if ! host_has_owner_address; then")
        add = script.index('ip addr add "$ADDRESS" dev "$iface"')
        self.assertLess(guard, add)

    def test_addon_only_adds_the_configured_address(self):
        script = (ADDON / "run.sh").read_text()
        self.assertIn('ip addr add "$ADDRESS" dev "$iface"', script)
        self.assertNotIn("ip addr replace", script)
        self.assertNotIn("ip addr flush", script)
        self.assertNotIn("keepalived", script)
        self.assertNotIn("SUPERVISOR_TOKEN", script)

    def test_addon_removes_the_vip_when_the_owner_address_does_not_match(self):
        script = (ADDON / "run.sh").read_text()
        self.assertIn('ip addr del "$ADDRESS" dev "$vip_iface"', script)
        self.assertIn(
            "if ! host_has_owner_address; then\n"
            "        if vip_interfaces | grep -q .; then\n"
            "            remove_vip_everywhere",
            script,
        )

    def test_addon_announces_the_vip_with_gratuitous_arp(self):
        script = (ADDON / "run.sh").read_text()
        dockerfile = (ADDON / "Dockerfile").read_text()
        add = script.index('ip addr add "$ADDRESS" dev "$iface"')
        announce = script.index('announce_vip "$iface"', add)
        self.assertLess(add, announce)
        self.assertIn("arping -c 3 -A -I", script)
        self.assertIn("arping -c 3 -U -I", script)
        self.assertIn("iputils-arping", dockerfile)

    def test_addon_script_is_executable(self):
        mode = (ADDON / "run.sh").stat().st_mode
        self.assertTrue(mode & 0o111)


if __name__ == "__main__":
    unittest.main()
