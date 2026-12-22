import hashlib
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ADDON = ROOT / "addons/vip-agent"
HOST_AGENT = ROOT / "scripts/host-vip-agent/vip-agent.sh"
HOST_INSTALLER = ROOT / "scripts/host-vip-agent/install-vip-agent.sh"
HOST_UNIT = ROOT / "systemd/host-vip-agent/ha-vip-agent.service"
HOST_SYSV = ROOT / "scripts/host-vip-agent/ha-vip-agent.init"
HOST_OPENRC = ROOT / "scripts/host-vip-agent/ha-vip-agent.openrc"
HOST_DOCKERFILE = ROOT / "scripts/host-vip-agent/Dockerfile"
HOST_DOCKER_INSTALLER = (
    ROOT / "scripts/host-vip-agent/install-vip-agent-docker.sh"
)
HOST_DOCKER_COMPOSE = (
    ROOT / "scripts/host-vip-agent/docker-compose.example.yml"
)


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


class HostVipAgentTests(unittest.TestCase):

    def test_host_agent_files_exist_and_are_executable(self):
        self.assertTrue(HOST_AGENT.is_file())
        self.assertTrue(HOST_INSTALLER.is_file())
        self.assertTrue(HOST_UNIT.is_file())
        self.assertTrue(HOST_SYSV.is_file())
        self.assertTrue(HOST_OPENRC.is_file())
        self.assertTrue(HOST_AGENT.stat().st_mode & 0o111)
        self.assertTrue(HOST_INSTALLER.stat().st_mode & 0o111)
        self.assertTrue(HOST_SYSV.stat().st_mode & 0o111)
        self.assertTrue(HOST_OPENRC.stat().st_mode & 0o111)

    def test_host_docker_agent_files_exist_and_are_executable(self):
        self.assertTrue(HOST_DOCKERFILE.is_file())
        self.assertTrue(HOST_DOCKER_INSTALLER.is_file())
        self.assertTrue(HOST_DOCKER_COMPOSE.is_file())
        self.assertTrue(HOST_DOCKER_INSTALLER.stat().st_mode & 0o111)

    def test_docker_sidecar_shares_the_npm_network_namespace_safely(self):
        installer = HOST_DOCKER_INSTALLER.read_text()
        self.assertIn("--network \"container:$CONTAINER\"", installer)
        self.assertIn("--cap-drop ALL", installer)
        self.assertIn("--cap-add NET_ADMIN", installer)
        self.assertIn("--cap-add NET_RAW", installer)
        self.assertIn("--security-opt no-new-privileges", installer)
        self.assertIn("--read-only", installer)
        self.assertIn("--restart unless-stopped", installer)
        self.assertIn("VIP_OWNER_ADDRESS=$OWNER_ADDRESS", installer)
        self.assertIn("docker build -t ha-vip-agent:local", installer)
        self.assertNotIn("--privileged", installer)
        self.assertNotIn("--network host", installer)
        # A stopped target must not be started automatically.
        self.assertIn("cannot be", installer)
        self.assertNotIn("docker start", installer)

    def test_docker_sidecar_image_has_iproute2_and_arping(self):
        dockerfile = HOST_DOCKERFILE.read_text()
        self.assertIn("FROM alpine:", dockerfile)
        self.assertIn("iproute2", dockerfile)
        self.assertIn("iputils-arping", dockerfile)
        self.assertIn("COPY vip-agent.sh /vip-agent.sh", dockerfile)
        self.assertIn("chmod 0755 /vip-agent.sh", dockerfile)
        self.assertIn('ENTRYPOINT ["/vip-agent.sh"]', dockerfile)

    def test_docker_sidecar_compose_example_uses_service_network_mode(self):
        compose = HOST_DOCKER_COMPOSE.read_text()
        self.assertIn('network_mode: "service:nginx-proxy-manager"', compose)
        self.assertIn("cap_drop:", compose)
        self.assertIn("- ALL", compose)
        self.assertIn("- NET_ADMIN", compose)
        self.assertIn("- NET_RAW", compose)
        self.assertIn("no-new-privileges:true", compose)
        self.assertIn("read_only: true", compose)
        self.assertIn("VIP_ADDRESS:", compose)
        self.assertIn("VIP_OWNER_ADDRESS:", compose)

    def test_host_shell_scripts_pass_syntax_check(self):
        for script in (
            HOST_AGENT,
            HOST_INSTALLER,
            HOST_DOCKER_INSTALLER,
            HOST_SYSV,
            HOST_OPENRC,
        ):
            result = subprocess.run(
                ["/bin/sh", "-n", str(script)],
                capture_output=True, text=True, timeout=10,
            )
            self.assertEqual(result.returncode, 0, result.stderr)

    def test_host_installer_supports_non_systemd_init(self):
        installer = HOST_INSTALLER.read_text()
        self.assertIn("auto|systemd|openrc|sysv", installer)
        self.assertIn("rc-service", installer)
        self.assertIn("rc-update", installer)
        self.assertIn("update-rc.d", installer)
        self.assertIn("chkconfig", installer)
        self.assertIn("/etc/init.d/ha-vip-agent", installer)
        self.assertIn("ha-vip-agent.openrc", installer)
        self.assertIn("ha-vip-agent.init", installer)

    def test_sysv_init_script_starts_agent_and_leaves_vip_on_stop(self):
        script = HOST_SYSV.read_text()
        self.assertIn("### BEGIN INIT INFO", script)
        self.assertIn("/opt/ha-vip-agent/vip-agent.sh", script)
        self.assertIn("/etc/ha-vip-agent/config.env", script)
        self.assertIn('while IFS=\'=\' read -r key value', script)
        self.assertNotIn('. "$CONFIG"', script)
        self.assertIn("start_agent", script)
        self.assertIn("stop_agent", script)
        self.assertIn("the VIP is left in place", script)
        self.assertIn("return 3", script)

    def test_openrc_script_runs_agent_in_the_background(self):
        script = HOST_OPENRC.read_text()
        self.assertIn("/opt/ha-vip-agent/vip-agent.sh", script)
        self.assertIn("command_background", script)
        self.assertIn("pidfile", script)
        self.assertIn("depend()", script)
        self.assertIn("start_pre()", script)
        self.assertIn("/etc/ha-vip-agent/config.env", script)
        self.assertNotIn('. /etc/ha-vip-agent/config.env', script)

    def test_host_unit_runs_the_agent_with_only_network_capabilities(self):
        unit = HOST_UNIT.read_text()
        self.assertIn("EnvironmentFile=/etc/ha-vip-agent/config.env", unit)
        self.assertIn("ExecStart=/opt/ha-vip-agent/vip-agent.sh", unit)
        self.assertIn("After=network-online.target", unit)
        self.assertIn("Restart=on-failure", unit)
        self.assertIn(
            "CapabilityBoundingSet=CAP_NET_ADMIN CAP_NET_RAW", unit
        )
        self.assertIn("AF_NETLINK", unit)
        self.assertIn("AF_PACKET", unit)

    def test_host_agent_reuses_the_owner_guard_and_gratuitous_arp(self):
        script = HOST_AGENT.read_text()
        installer = HOST_INSTALLER.read_text()
        self.assertIn("OWNER_ADDRESS=${VIP_OWNER_ADDRESS:-}", script)
        self.assertIn('ADDRESS=${VIP_ADDRESS:-}', script)
        guard = script.index("if ! host_has_owner_address; then")
        add = script.index('ip addr add "$ADDRESS" dev "$iface"')
        self.assertLess(guard, add)
        self.assertNotIn("ip addr replace", script)
        self.assertNotIn("ip addr flush", script)
        self.assertNotIn("keepalived", script)
        self.assertIn("arping -c 3 -A -I", script)
        self.assertIn("arping -c 3 -U -I", script)
        self.assertIn("--owner-address", installer)
        self.assertIn("/etc/ha-vip-agent/config.env", installer)
        self.assertIn("systemctl enable ha-vip-agent.service", installer)
        self.assertIn("iputils-arping", installer)

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.dir = Path(self.tmp.name)
        self.bin = self.dir / "bin"
        self.bin.mkdir()
        self.log = self.dir / "calls.log"
        self.vip_state = self.dir / "vip.present"
        self.write_command(
            "ip",
            """#!/bin/sh
printf 'ip %s\\n' "$*" >> "$FAKE_LOG"
case "$*" in
  "route show default") echo "default via 192.0.2.1 dev eth0" ;;
  "-4 -o addr show")
    echo "2: eth0    inet ${FAKE_OWNER:-192.0.2.21}/24 brd 192.0.2.255 scope global eth0"
    if [ -f "$FAKE_VIP_PRESENT" ]; then
      echo "2: eth0    inet 192.0.2.11/32 scope global eth0"
    fi
    ;;
  "link show eth0") exit 0 ;;
  "addr add 192.0.2.11/32 dev eth0") : > "$FAKE_VIP_PRESENT" ;;
  "addr del 192.0.2.11/32 dev eth0") rm -f "$FAKE_VIP_PRESENT" ;;
  *) echo "unexpected ip call: $*" >&2; exit 2 ;;
esac
""",
        )
        self.write_command(
            "arping",
            """#!/bin/sh
printf 'arping %s\\n' "$*" >> "$FAKE_LOG"
""",
        )

    def write_command(self, name, content):
        path = self.bin / name
        path.write_text(content)
        path.chmod(0o755)

    def run_agent(self, owner="192.0.2.21", interface="eth0", present=False,
                  overrides=None):
        if present:
            self.vip_state.write_text("")
        elif self.vip_state.exists():
            self.vip_state.unlink()
        if self.log.exists():
            self.log.unlink()
        env = os.environ.copy()
        env["PATH"] = f"{self.bin}:{env['PATH']}"
        env.update({
            "VIP_ADDRESS": "192.0.2.11/32",
            "VIP_OWNER_ADDRESS": owner,
            "VIP_INTERFACE": interface,
            "VIP_CHECK_INTERVAL": "0",
            "FAKE_LOG": str(self.log),
            "FAKE_VIP_PRESENT": str(self.vip_state),
        })
        if overrides:
            env.update(overrides)
        result = subprocess.run(
            ["/bin/sh", str(HOST_AGENT)],
            capture_output=True, text=True, env=env, timeout=10,
        )
        calls = (
            self.log.read_text().splitlines()
            if self.log.exists()
            else []
        )
        return result, calls

    def test_host_agent_adds_a_missing_vip_and_announces_it(self):
        result, calls = self.run_agent(present=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ip addr add 192.0.2.11/32 dev eth0", calls)
        self.assertIn("arping -c 3 -A -I eth0 192.0.2.11", calls)
        self.assertTrue(self.vip_state.exists())
        self.assertIn("Asserted 192.0.2.11/32 on eth0", result.stdout)

    def test_host_agent_uses_the_default_route_interface(self):
        result, calls = self.run_agent(interface="", present=False)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ip addr add 192.0.2.11/32 dev eth0", calls)

    def test_host_agent_announces_an_existing_vip_without_readding_it(self):
        result, calls = self.run_agent(present=True)

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("addr add" in call for call in calls))
        self.assertIn("arping -c 3 -A -I eth0 192.0.2.11", calls)
        self.assertIn("is present on eth0", result.stdout)

    def test_host_agent_removes_vip_on_a_host_with_the_wrong_owner(self):
        result, calls = self.run_agent(
            owner="192.0.2.34", present=True,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("ip addr del 192.0.2.11/32 dev eth0", calls)
        self.assertFalse(any("addr add" in call for call in calls))
        self.assertFalse(any(call.startswith("arping") for call in calls))
        self.assertFalse(self.vip_state.exists())
        self.assertIn("Not asserting 192.0.2.11/32", result.stdout)
        self.assertIn("Removed 192.0.2.11/32 from eth0", result.stdout)

    def test_host_agent_does_not_assert_vip_on_a_host_with_the_wrong_owner(self):
        result, calls = self.run_agent(
            owner="192.0.2.34", present=False,
        )

        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse(any("addr add" in call for call in calls))
        self.assertFalse(any(call.startswith("arping") for call in calls))
        self.assertFalse(self.vip_state.exists())

    def test_host_agent_rejects_missing_or_invalid_configuration(self):
        result, _ = self.run_agent(owner="")
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("VIP_OWNER_ADDRESS", result.stderr)

        result, _ = self.run_agent(
            overrides={"VIP_ADDRESS": "192.0.2.11"},
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("prefix", result.stderr)


if __name__ == "__main__":
    unittest.main()
