#!/usr/bin/env python3
"""Create or replace the dashboard operator password record."""

import argparse
import getpass
import grp
import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import auth  # noqa: E402


def write_record(path, record):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temporary = tempfile.mkstemp(prefix=".auth-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(json.dumps(record, indent=2) + "\n")
            handle.flush()
            os.fsync(handle.fileno())

        os.chmod(temporary, 0o640)
        if os.geteuid() == 0:
            try:
                gid = grp.getgrnam("ha-monitor").gr_gid
            except KeyError:
                gid = -1
            if gid >= 0:
                os.chown(temporary, 0, gid)

        os.replace(temporary, path)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--file",
        type=Path,
        default=Path("/etc/ha-ha/auth.json"),
        help="credential file (default: /etc/ha-ha/auth.json)",
    )
    parser.add_argument(
        "--username",
        default="admin",
        help="dashboard username (default: admin)",
    )
    args = parser.parse_args()

    password = getpass.getpass("New dashboard password: ")
    if len(password) < auth.MIN_PASSWORD_LENGTH:
        print(
            f"Password must be at least {auth.MIN_PASSWORD_LENGTH} characters.",
            file=sys.stderr,
        )
        return 1
    confirm = getpass.getpass("Repeat password: ")
    if password != confirm:
        print("Passwords do not match.", file=sys.stderr)
        return 1

    try:
        record = auth.make_record(args.username, password)
    except ValueError as error:
        print(error, file=sys.stderr)
        return 1

    write_record(args.file, record)
    if os.geteuid() != 0:
        print(
            "WARNING: run this with sudo so the file can be owned by "
            "root:ha-monitor and read by the dashboard service.",
            file=sys.stderr,
        )
    else:
        try:
            grp.getgrnam("ha-monitor")
        except KeyError:
            print(
                "WARNING: group ha-monitor does not exist. Run install.sh "
                "first or set the file group manually.",
                file=sys.stderr,
            )
    print(f"Wrote {args.file}")
    print(
        "Set ha.auth_enabled to true and reinstall to require sign-in. "
        "Set ha.cookie_secure to true when the dashboard is served over HTTPS."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
