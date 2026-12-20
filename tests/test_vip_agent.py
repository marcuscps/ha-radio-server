import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/vip-agent"


class VipAgentAddonTests(unittest.TestCase):

    def test_addon_files_exist(self):
        for name in ("config.yaml", "Dockerfile", "run.sh", "README.md"):
            self.assertTrue((ADDON / name).is_file(), name)

    def test_addon_runs_on_the_host_network_with_net_admin_only(self):
        config = (ADDON / "config.yaml").read_text()
        self.assertIn("host_network: true", config)
        self.assertIn("startup: system", config)
        self.assertIn("boot: auto", config)
        self.assertIn("privileges:\n  - NET_ADMIN\n", config)
        self.assertNotIn("SYS_ADMIN", config)
        self.assertNotIn("NET_ADMIN\n  -", config)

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
        self.assertNotIn("ip addr del", script)
        self.assertNotIn("ip addr flush", script)
        self.assertNotIn("keepalived", script)
        self.assertNotIn("SUPERVISOR_TOKEN", script)

    def test_addon_script_is_executable(self):
        mode = (ADDON / "run.sh").stat().st_mode
        self.assertTrue(mode & 0o111)


if __name__ == "__main__":
    unittest.main()
