import importlib.util
import json
import tempfile
import unittest
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1] / "scripts/ha-ha/auth.py"
spec = importlib.util.spec_from_file_location("ha_auth", MODULE)
auth = importlib.util.module_from_spec(spec)
spec.loader.exec_module(auth)

PASSWORD = "correct horse battery"


class AuthRecordTests(unittest.TestCase):

    def test_password_round_trip(self):
        record = auth.make_record(
            "admin", PASSWORD, iterations=120_000
        )
        parsed = auth.parse_record(record)

        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["username"], "admin")
        self.assertTrue(auth.verify_password(parsed, PASSWORD))

    def test_wrong_password_is_rejected(self):
        record = auth.parse_record(auth.make_record(
            "admin", PASSWORD, iterations=120_000
        ))

        self.assertFalse(auth.verify_password(record, "wrong password"))

    def test_short_passwords_are_rejected(self):
        with self.assertRaises(ValueError):
            auth.make_record("admin", "short")

    def test_bad_usernames_are_rejected(self):
        for username in ("", "has space", "semi;colon", "a" * 65):
            with self.assertRaises(ValueError):
                auth.make_record(username, PASSWORD)

    def test_iteration_bounds_are_enforced(self):
        for iterations in (
            99_999, 2_000_001, True, 1.5, "600000",
        ):
            with self.assertRaises(ValueError):
                auth.make_record(
                    "admin", PASSWORD, iterations=iterations
                )

    def test_parse_rejects_unknown_algorithms(self):
        record = auth.make_record(
            "admin", PASSWORD, iterations=120_000
        )
        record["password"]["algorithm"] = "plain"

        self.assertIsNone(auth.parse_record(record))

    def test_parse_rejects_malformed_encoding(self):
        record = auth.make_record(
            "admin", PASSWORD, iterations=120_000
        )
        record["password"]["salt"] = "not base64!"

        self.assertIsNone(auth.parse_record(record))

    def test_parse_rejects_short_hash(self):
        record = auth.make_record(
            "admin", PASSWORD, iterations=120_000
        )
        record["password"]["hash"] = "AAAA"

        self.assertIsNone(auth.parse_record(record))

    def test_load_record_reads_a_file(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "auth.json"
            path.write_text(json.dumps(auth.make_record(
                "admin", PASSWORD, iterations=120_000
            )))

            record = auth.load_record(path)

        self.assertEqual(record["username"], "admin")

    def test_load_record_returns_none_when_missing_or_invalid(self):
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            invalid = Path(directory) / "invalid.json"
            invalid.write_text("{not json")

            self.assertIsNone(auth.load_record(missing))
            self.assertIsNone(auth.load_record(invalid))

    def test_verify_rejects_unusable_input(self):
        record = auth.parse_record(auth.make_record(
            "admin", PASSWORD, iterations=120_000
        ))

        self.assertFalse(auth.verify_password(None, PASSWORD))
        self.assertFalse(auth.verify_password(record, b"bytes"))
        self.assertFalse(
            auth.verify_password(record, "x" * 2000)
        )

    def test_stored_record_contains_no_plaintext(self):
        record = auth.make_record(
            "admin", PASSWORD, iterations=120_000
        )
        encoded = json.dumps(record)

        self.assertNotIn(PASSWORD, encoded)
        self.assertEqual(
            record["password"]["algorithm"], "pbkdf2-sha256"
        )


if __name__ == "__main__":
    unittest.main()
