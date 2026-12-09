import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCRIPT = ROOT / "scripts/ha-ha/make-cert.py"
OPENSSL = shutil.which("openssl")


@unittest.skipUnless(OPENSSL, "openssl is required")
class MakeCertTests(unittest.TestCase):

    def run_helper(self, directory, *arguments):
        return subprocess.run(
            [
                sys.executable, str(SCRIPT),
                "--directory", str(directory),
                *arguments,
            ],
            capture_output=True,
            text=True,
        )

    def test_creates_a_ca_and_server_certificate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"

            result = self.run_helper(
                directory, "--name", "radio-server",
                "--ip", "192.0.2.12",
            )

            self.assertEqual(result.returncode, 0, result.stderr)
            for name in ("ca.crt", "ca.key", "server.crt", "server.key"):
                self.assertTrue((directory / name).is_file(), name)
            self.assertEqual(
                (directory / "server.key").stat().st_mode & 0o777,
                0o640,
            )

            verified = subprocess.run(
                [
                    OPENSSL, "verify", "-CAfile",
                    str(directory / "ca.crt"),
                    str(directory / "server.crt"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertEqual(verified.returncode, 0, verified.stderr)

            certificate = subprocess.run(
                [
                    OPENSSL, "x509", "-noout", "-ext",
                    "subjectAltName", "-in",
                    str(directory / "server.crt"),
                ],
                capture_output=True,
                text=True,
            )
            self.assertIn("DNS:radio-server", certificate.stdout)
            self.assertIn("IP Address:192.0.2.12", certificate.stdout)

    def test_refuses_to_overwrite_without_force(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)

            second = self.run_helper(directory, "--ip", "192.0.2.12")

            self.assertNotEqual(second.returncode, 0)
            self.assertIn("refusing to overwrite", second.stderr)

    def test_force_replaces_an_existing_certificate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)
            original = (directory / "server.crt").read_bytes()

            second = self.run_helper(
                directory, "--ip", "192.0.2.12", "--force"
            )

            self.assertEqual(second.returncode, 0, second.stderr)
            self.assertNotEqual(
                (directory / "server.crt").read_bytes(), original
            )

    def test_rejects_an_invalid_dns_name(self):
        with tempfile.TemporaryDirectory() as temporary:
            result = self.run_helper(
                Path(temporary) / "tls", "--name", "bad name"
            )

            self.assertNotEqual(result.returncode, 0)
            self.assertIn("invalid DNS name", result.stderr)


if __name__ == "__main__":
    unittest.main()
