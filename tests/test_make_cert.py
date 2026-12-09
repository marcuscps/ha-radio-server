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

    def test_renew_preserves_the_ca_and_replaces_the_certificate(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)
            ca_cert = (directory / "ca.crt").read_bytes()
            ca_key = (directory / "ca.key").read_bytes()
            server_cert = (directory / "server.crt").read_bytes()

            renewed = self.run_helper(directory, "--renew")

            self.assertEqual(renewed.returncode, 0, renewed.stderr)
            self.assertEqual((directory / "ca.crt").read_bytes(), ca_cert)
            self.assertEqual((directory / "ca.key").read_bytes(), ca_key)
            self.assertNotEqual(
                (directory / "server.crt").read_bytes(), server_cert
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
            self.assertIn("IP Address:192.0.2.12", certificate.stdout)

    def test_renew_skips_a_certificate_that_is_not_near_expiry(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)
            original = (directory / "server.crt").read_bytes()

            renewed = self.run_helper(
                directory, "--renew", "--if-expiring", "30"
            )

            self.assertEqual(renewed.returncode, 0, renewed.stderr)
            self.assertIn("no renewal needed", renewed.stdout)
            self.assertEqual(
                (directory / "server.crt").read_bytes(), original
            )

    def test_renew_uses_the_configured_certificate_paths(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)

            renewed = self.run_helper(
                directory, "--renew",
                "--cert-file", str(directory / "server.crt"),
                "--key-file", str(directory / "server.key"),
            )

            self.assertEqual(renewed.returncode, 0, renewed.stderr)

    def test_renew_recovers_a_certificate_without_metadata(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(
                directory, "--name", "radio-server",
                "--ip", "192.0.2.12",
            )
            self.assertEqual(first.returncode, 0, first.stderr)
            (directory / "certificate.json").unlink()

            renewed = self.run_helper(directory, "--renew")

            self.assertEqual(renewed.returncode, 0, renewed.stderr)
            self.assertIn("reusing the names", renewed.stdout)
            self.assertTrue((directory / "certificate.json").is_file())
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

    def test_renew_rejects_replacement_arguments(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary) / "tls"
            first = self.run_helper(directory, "--ip", "192.0.2.12")
            self.assertEqual(first.returncode, 0, first.stderr)

            renewed = self.run_helper(
                directory, "--renew", "--ip", "192.0.2.99"
            )

            self.assertNotEqual(renewed.returncode, 0)
            self.assertIn("--renew uses", renewed.stderr)


if __name__ == "__main__":
    unittest.main()
