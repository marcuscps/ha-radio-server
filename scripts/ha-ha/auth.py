"""Local dashboard authentication helpers.

The dashboard stores one operator record on the radio server. Passwords are
derived with PBKDF2-HMAC-SHA256; the plaintext is never written anywhere.
Nothing in this module logs or returns a password.

PBKDF2 is used instead of scrypt because it is available in the standard
library on every supported Python build. The iteration count is stored in the
record so it can be raised later without invalidating the format.
"""

import base64
import hashlib
import hmac
import json
import re
import secrets
from pathlib import Path

PBKDF2_ALGORITHM = "pbkdf2-sha256"
PBKDF2_ITERATIONS = 600_000
PBKDF2_MIN_ITERATIONS = 100_000
PBKDF2_MAX_ITERATIONS = 2_000_000
PBKDF2_DKLEN = 32
SALT_BYTES = 16
MIN_PASSWORD_LENGTH = 12
MAX_PASSWORD_LENGTH = 1024
USERNAME = re.compile(r"[A-Za-z0-9_.-]{1,64}")


def make_record(
    username,
    password,
    *,
    iterations=PBKDF2_ITERATIONS,
    salt=None,
):
    """Build a storable credential record for one user."""
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        raise ValueError(
            "username must be 1-64 characters of letters, digits, '.', '_' or '-'"
        )
    if not isinstance(password, str):
        raise ValueError("password must be a string")
    if not MIN_PASSWORD_LENGTH <= len(password) <= MAX_PASSWORD_LENGTH:
        raise ValueError(
            f"password must be {MIN_PASSWORD_LENGTH}-"
            f"{MAX_PASSWORD_LENGTH} characters"
        )
    validate_iterations(iterations)

    if salt is None:
        salt = secrets.token_bytes(SALT_BYTES)
    elif not isinstance(salt, bytes) or not 16 <= len(salt) <= 64:
        raise ValueError("salt must be 16-64 bytes")

    derived = hashlib.pbkdf2_hmac(
        "sha256",
        password.encode("utf-8"),
        salt,
        iterations,
        dklen=PBKDF2_DKLEN,
    )
    return {
        "username": username,
        "password": {
            "algorithm": PBKDF2_ALGORITHM,
            "iterations": iterations,
            "salt": base64.b64encode(salt).decode("ascii"),
            "hash": base64.b64encode(derived).decode("ascii"),
        },
    }


def validate_iterations(iterations):
    if isinstance(iterations, bool) or not isinstance(iterations, int):
        raise ValueError("PBKDF2 iterations must be an integer")
    if not PBKDF2_MIN_ITERATIONS <= iterations <= PBKDF2_MAX_ITERATIONS:
        raise ValueError("PBKDF2 iterations are outside the accepted range")


def parse_record(data):
    """Validate an in-memory record. Returns None when it is unusable."""
    if not isinstance(data, dict):
        return None

    username = data.get("username")
    password = data.get("password")
    if not isinstance(username, str) or not USERNAME.fullmatch(username):
        return None
    if not isinstance(password, dict):
        return None
    if password.get("algorithm") != PBKDF2_ALGORITHM:
        return None

    try:
        validate_iterations(password.get("iterations"))
        salt = base64.b64decode(password["salt"], validate=True)
        expected = base64.b64decode(password["hash"], validate=True)
    except (KeyError, TypeError, ValueError):
        return None

    if not 16 <= len(salt) <= 64:
        return None
    if not 16 <= len(expected) <= 64:
        return None

    return {
        "username": username,
        "iterations": password["iterations"],
        "salt": salt,
        "hash": expected,
    }


def load_record(path):
    """Read and validate a credential file, or return None."""
    try:
        data = json.loads(Path(path).read_text())
    except (OSError, UnicodeError, ValueError):
        return None
    return parse_record(data)


def verify_password(record, password):
    """Return True when the password matches the validated record."""
    if not isinstance(record, dict):
        return False
    if not isinstance(password, str):
        return False
    if not 1 <= len(password) <= MAX_PASSWORD_LENGTH:
        return False

    try:
        derived = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            record["salt"],
            record["iterations"],
            dklen=len(record["hash"]),
        )
    except (KeyError, TypeError, ValueError):
        return False

    return hmac.compare_digest(derived, record["hash"])
