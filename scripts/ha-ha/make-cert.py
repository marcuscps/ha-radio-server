#!/usr/bin/env python3
"""Create a private CA and a dashboard TLS certificate.

The server certificate is signed by a local CA. Clients that do not trust the
CA will show a certificate warning, but the connection is still encrypted.
Install ca.crt on a client to remove the warning.
"""

import argparse
import grp
import ipaddress
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HOSTNAME = re.compile(
    r"[A-Za-z0-9](?:[A-Za-z0-9.-]{0,251}[A-Za-z0-9])?"
)
KEY_BITS = 3072
CA_DAYS = 3650
DEFAULT_DAYS = 825
CA_NAME = "Radio Server Local CA"


def fail(message):
    raise SystemExit(f"ERROR: {message}")


def valid_hostname(value):
    if ".." in value or not HOSTNAME.fullmatch(value):
        raise argparse.ArgumentTypeError(
            f"invalid DNS name: {value}"
        )
    return value


def valid_days(value):
    try:
        days = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("days must be an integer")
    if not 1 <= days <= 3650:
        raise argparse.ArgumentTypeError("days must be 1-3650")
    return days


def run(command):
    result = subprocess.run(
        command, capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        raise RuntimeError(
            result.stderr.strip() or result.stdout.strip()
            or "openssl failed"
        )


def write_extensions(path, hosts, ips):
    entries = [f"DNS:{host}" for host in hosts]
    entries += [f"IP:{address}" for address in ips]
    path.write_text(
        "basicConstraints=critical,CA:FALSE\n"
        "keyUsage=critical,digitalSignature,keyEncipherment\n"
        "extendedKeyUsage=serverAuth\n"
        f"subjectAltName={','.join(entries)}\n"
        "authorityKeyIdentifier=keyid,issuer\n"
    )


def set_owner(path, uid, gid):
    if os.geteuid() == 0 and gid is not None:
        os.chown(path, uid, gid)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--directory",
        type=Path,
        default=Path("/etc/ha-ha/tls"),
        help="output directory (default: /etc/ha-ha/tls)",
    )
    parser.add_argument(
        "--name",
        type=valid_hostname,
        default="radio-server",
        help="certificate common name and primary DNS SAN",
    )
    parser.add_argument(
        "--host",
        type=valid_hostname,
        action="append",
        default=[],
        help="additional DNS SAN (repeatable)",
    )
    parser.add_argument(
        "--ip",
        type=ipaddress.ip_address,
        action="append",
        default=[],
        help="IP SAN (repeatable)",
    )
    parser.add_argument(
        "--days",
        type=valid_days,
        default=DEFAULT_DAYS,
        help=f"server certificate lifetime (default: {DEFAULT_DAYS})",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="replace an existing CA and certificate",
    )
    args = parser.parse_args()

    if shutil.which("openssl") is None:
        fail("openssl is required")

    hosts = []
    for host in [args.name] + args.host:
        if host not in hosts:
            hosts.append(host)
    ips = []
    for address in args.ip:
        text = str(address)
        if text not in ips:
            ips.append(text)

    directory = args.directory
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        fail(f"cannot create {directory}: {error}")

    names = ("ca.key", "ca.crt", "server.key", "server.crt")
    existing = [directory / name for name in names if (directory / name).exists()]
    if existing and not args.force:
        fail(
            "refusing to overwrite existing certificate files; "
            "use --force to replace them"
        )

    try:
        gid = grp.getgrnam("ha-monitor").gr_gid
    except KeyError:
        gid = None
        if os.geteuid() == 0:
            print(
                "WARNING: group ha-monitor does not exist. The dashboard "
                "will not be able to read server.key until its group is set.",
                file=sys.stderr,
            )

    temporary = Path(tempfile.mkdtemp(prefix=".tls-", dir=directory))
    ca_key = temporary / "ca.key"
    ca_cert = temporary / "ca.crt"
    server_key = temporary / "server.key"
    server_cert = temporary / "server.crt"
    server_csr = temporary / "server.csr"
    extensions = temporary / "server.ext"

    old_umask = os.umask(0o077)
    try:
        run([
            "openssl", "genrsa", "-out", str(ca_key), str(KEY_BITS),
        ])
        run([
            "openssl", "req", "-x509", "-new", "-key", str(ca_key),
            "-sha256", "-days", str(CA_DAYS), "-out", str(ca_cert),
            "-subj", f"/CN={CA_NAME}",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash",
        ])
        run([
            "openssl", "genrsa", "-out", str(server_key),
            str(KEY_BITS),
        ])
        run([
            "openssl", "req", "-new", "-key", str(server_key),
            "-out", str(server_csr), "-subj", f"/CN={args.name}",
        ])
        write_extensions(extensions, hosts, ips)
        run([
            "openssl", "x509", "-req", "-in", str(server_csr),
            "-CA", str(ca_cert), "-CAkey", str(ca_key),
            "-CAcreateserial", "-out", str(server_cert),
            "-days", str(args.days), "-sha256",
            "-extfile", str(extensions),
        ])
        run([
            "openssl", "verify", "-CAfile", str(ca_cert),
            str(server_cert),
        ])
    except (OSError, RuntimeError) as error:
        shutil.rmtree(temporary, ignore_errors=True)
        fail(str(error))
    finally:
        os.umask(old_umask)

    os.chmod(ca_key, 0o600)
    os.chmod(server_key, 0o640)
    os.chmod(ca_cert, 0o644)
    os.chmod(server_cert, 0o644)
    if os.geteuid() == 0:
        os.chmod(directory, 0o750)
        set_owner(directory, 0, gid)
        set_owner(ca_key, 0, 0)
        set_owner(server_key, 0, gid)
        set_owner(ca_cert, 0, gid)
        set_owner(server_cert, 0, gid)

    for name in names:
        os.replace(temporary / name, directory / name)
    shutil.rmtree(temporary, ignore_errors=True)

    print(f"Wrote a private CA and server certificate to {directory}")
    print(f"  {directory / 'ca.crt'}       (install on clients to trust the server)")
    print(f"  {directory / 'server.crt'}   (certificate)")
    print(f"  {directory / 'server.key'}   (private key)")
    print(f"DNS names: {', '.join(hosts)}")
    if ips:
        print(f"IP addresses: {', '.join(ips)}")
    else:
        print(
            "WARNING: no --ip was supplied. Browsers will only match the "
            "certificate when you use one of the DNS names above.",
            file=sys.stderr,
        )

    print("\nSet these values in config/DEFS.json, then run install.sh:")
    print('  "tls_enabled": true,')
    print(f'  "tls_cert_file": "{directory / "server.crt"}",')
    print(f'  "tls_key_file": "{directory / "server.key"}",')
    print('  "cookie_secure": true')
    print(
        "\nClients that do not trust ca.crt will show a certificate "
        "warning; the connection is still encrypted."
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
