import os
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "install.sh"


class InstallScriptTests(unittest.TestCase):

    def test_script_exists_and_is_executable(self):
        self.assertTrue(SCRIPT.is_file())
        self.assertTrue(os.access(SCRIPT, os.X_OK))

    def test_script_syntax(self):
        result = subprocess.run(
            ["sh", "-n", str(SCRIPT)],
            capture_output=True,
            text=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_script_does_not_activate_radio_services(self):
        source = SCRIPT.read_text()

        self.assertIn("radio-guard-init resets", source)
        for command in (
            "systemctl restart radio-guard",
            "systemctl start radio-guard",
            "systemctl restart ser2net",
            "systemctl start ser2net",
        ):
            self.assertNotIn(command, source)


if __name__ == "__main__":
    unittest.main()
