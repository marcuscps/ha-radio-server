#!/usr/bin/env python3
"""Create or renew a private CA and dashboard TLS certificate.

Creation writes a local CA and a server certificate. Renewal reuses the
existing CA and only replaces the server certificate and key, so clients that
trust the CA keep working. Clients that do not trust the CA will show a
certificate warning, but the connection is still encrypted.
"""

import argparse
import grp
import ipaddress
import json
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
UNIT = re.compile(r"[A-Za-z0-9@_.-]+\.service")
KEY_BITS = 3072
CA_DAYS = 3650
DEFAULT_DAYS = 825
CA_NAME = "Radio Server Local CA"
METADATA = "certificate.json"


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


def write_metadata(path, name, hosts, ips, days):
    path.write_text(json.dumps({
        "name": name,
        "hosts": hosts,
        "ips": ips,
        "days": days,
    }, indent=2) + "\n")


def load_metadata(path):
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError, UnicodeError):
        fail(f"cannot read certificate metadata: {path}")

    if not isinstance(data, dict):
        fail(f"invalid certificate metadata: {path}")

    name = data.get("name")
    hosts = data.get("hosts")
    ips = data.get("ips")
    days = data.get("days")

    if (
        not isinstance(name, str)
        or ".." in name
        or not HOSTNAME.fullmatch(name)
    ):
        fail(f"invalid certificate name in {path}")
    if (
        not isinstance(hosts, list)
        or not hosts
        or not all(
            isinstance(host, str)
            and ".." not in host
            and HOSTNAME.fullmatch(host)
            for host in hosts
        )
    ):
        fail(f"invalid host list in {path}")
    if not isinstance(ips, list) or not all(
        isinstance(address, str) for address in ips
    ):
        fail(f"invalid address list in {path}")
    try:
        for address in ips:
            ipaddress.ip_address(address)
    except ValueError:
        fail(f"invalid address in {path}")
    if (
        isinstance(days, bool)
        or not isinstance(days, int)
        or not 1 <= days <= 3650
    ):
        fail(f"invalid lifetime in {path}")

    return name, hosts, ips, days


def certificate_details(certificate):
    """Derive renewal parameters from an existing certificate.

    Certificates created before renewal support have no metadata file. The
    names in the certificate itself are sufficient to renew it.
    """
    subject = subprocess.run(
        [
            "openssl", "x509", "-noout", "-subject",
            "-in", str(certificate),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if subject.returncode != 0:
        raise RuntimeError(
            subject.stderr.strip()
            or f"unable to read the subject of {certificate}"
        )

    match = re.search(r"CN\s*=\s*([^,/\n]+)", subject.stdout)
    if match is None:
        raise RuntimeError(
            f"cannot determine the common name of {certificate}"
        )
    name = match.group(1).strip()
    if ".." in name or not HOSTNAME.fullmatch(name):
        raise RuntimeError(f"invalid common name in {certificate}")

    san = subprocess.run(
        [
            "openssl", "x509", "-noout", "-ext", "subjectAltName",
            "-in", str(certificate),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if san.returncode != 0:
        raise RuntimeError(
            san.stderr.strip()
            or f"unable to read the names in {certificate}"
        )

    hosts = [name]
    ips = []
    for kind, value in re.findall(r"(DNS|IP Address):([^,\n]+)", san.stdout):
        value = value.strip()
        if kind == "IP Address":
            try:
                ipaddress.ip_address(value)
            except ValueError:
                raise RuntimeError(
                    f"invalid address in {certificate}: {value}"
                )
            if value not in ips:
                ips.append(value)
        else:
            if ".." in value or not HOSTNAME.fullmatch(value):
                raise RuntimeError(
                    f"invalid DNS name in {certificate}: {value}"
                )
            if value not in hosts:
                hosts.append(value)

    return name, hosts, ips


def set_owner(path, gid):
    if os.geteuid() == 0 and gid is not None:
        os.chown(path, 0, gid)


def set_mode(path, mode, gid=None):
    os.chmod(path, mode)
    if gid is not None:
        set_owner(path, gid)


def make_ca(ca_key, ca_cert):
    run(["openssl", "genrsa", "-out", str(ca_key), str(KEY_BITS)])
    run([
        "openssl", "req", "-x509", "-new", "-key", str(ca_key),
        "-sha256", "-days", str(CA_DAYS), "-out", str(ca_cert),
        "-subj", f"/CN={CA_NAME}",
        "-addext", "basicConstraints=critical,CA:TRUE",
        "-addext", "keyUsage=critical,keyCertSign,cRLSign",
        "-addext", "subjectKeyIdentifier=hash",
    ])


def make_server(
    temporary, name, hosts, ips, days, ca_key, ca_cert,
    server_key, server_cert,
):
    csr = temporary / "server.csr"
    extensions = temporary / "server.ext"

    run(["openssl", "genrsa", "-out", str(server_key), str(KEY_BITS)])
    run([
        "openssl", "req", "-new", "-key", str(server_key),
        "-out", str(csr), "-subj", f"/CN={name}",
    ])
    write_extensions(extensions, hosts, ips)
    run([
        "openssl", "x509", "-req", "-in", str(csr),
        "-CA", str(ca_cert), "-CAkey", str(ca_key),
        "-CAcreateserial", "-out", str(server_cert),
        "-days", str(days), "-sha256", "-extfile", str(extensions),
    ])
    run([
        "openssl", "verify", "-CAfile", str(ca_cert),
        str(server_cert),
    ])


def expires_within(certificate, days):
    result = subprocess.run(
        [
            "openssl", "x509", "-checkend", str(days * 86400),
            "-noout", "-in", str(certificate),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        return True
    raise RuntimeError(
        result.stderr.strip() or "unable to check certificate expiry"
    )


def restart_unit(unit):
    if not UNIT.fullmatch(unit):
        fail(f"invalid systemd unit name: {unit}")
    result = subprocess.run(
        ["systemctl", "try-restart", unit],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(
            f"WARNING: certificate renewed but {unit} did not restart: "
            f"{result.stderr.strip() or result.stdout.strip()}",
            file=sys.stderr,
        )
        return False
    print(f"Restarted {unit}")
    return True


def monitor_gid():
    try:
        return grp.getgrnam("ha-monitor").gr_gid
    except KeyError:
        if os.geteuid() == 0:
            print(
                "WARNING: group ha-monitor does not exist. The dashboard "
                "will not be able to read server.key until its group is set.",
                file=sys.stderr,
            )
        return None


def renew(args, gid):
    if args.cert_file or args.key_file:
        if not (args.cert_file and args.key_file):
            fail("--cert-file and --key-file must be used together")
        certificate = args.cert_file
        server_key = args.key_file
        directory = certificate.parent
        if server_key.parent != directory:
            fail("certificate and key must be in the same directory")
    else:
        directory = args.directory
        certificate = directory / "server.crt"
        server_key = directory / "server.key"

    ca_key = directory / "ca.key"
    ca_cert = directory / "ca.crt"
    metadata = directory / METADATA
    for path in (ca_key, ca_cert, certificate, server_key):
        if not path.is_file():
            fail(f"cannot renew: missing {path}")

    if args.if_expiring is not None:
        try:
            soon = expires_within(certificate, args.if_expiring)
        except RuntimeError as error:
            fail(str(error))
        if not soon:
            print(
                f"{certificate} is valid for more than "
                f"{args.if_expiring} days; no renewal needed."
            )
            return 0

    derived = not metadata.is_file()
    if derived:
        try:
            name, hosts, ips = certificate_details(certificate)
        except RuntimeError as error:
            fail(str(error))
        days = DEFAULT_DAYS
        print(
            f"NOTE: {metadata} is missing; reusing the names from "
            f"{certificate}."
        )
    else:
        name, hosts, ips, days = load_metadata(metadata)

    temporary = Path(tempfile.mkdtemp(prefix=".renew-", dir=directory))
    old_umask = os.umask(0o077)
    try:
        new_key = temporary / "server.key"
        new_cert = temporary / "server.crt"
        make_server(
            temporary, name, hosts, ips, days,
            ca_key, ca_cert, new_key, new_cert,
        )
        set_mode(new_key, 0o640, gid)
        set_mode(new_cert, 0o644, gid)
        os.replace(new_key, server_key)
        os.replace(new_cert, certificate)
        if derived:
            fresh = temporary / METADATA
            write_metadata(fresh, name, hosts, ips, days)
            set_mode(fresh, 0o644, gid)
            os.replace(fresh, metadata)
    except (OSError, RuntimeError) as error:
        fail(str(error))
    finally:
        os.umask(old_umask)
        shutil.rmtree(temporary, ignore_errors=True)

    print(f"Renewed {certificate} using the existing CA")
    if derived:
        print(f"Wrote {metadata} for future renewals")
    print(f"DNS names: {', '.join(hosts)}")
    if ips:
        print(f"IP addresses: {', '.join(ips)}")
    if args.restart_unit and not restart_unit(args.restart_unit):
        return 1
    return 0


def create(args, gid):
    if args.cert_file or args.key_file:
        fail("--cert-file and --key-file are only used with --renew")

    directory = args.directory
    try:
        directory.mkdir(parents=True, exist_ok=True)
    except OSError as error:
        fail(f"cannot create {directory}: {error}")

    names = ("ca.key", "ca.crt", "server.key", "server.crt", METADATA)
    existing = [
        directory / name for name in names
        if (directory / name).exists()
    ]
    if existing and not args.force:
        fail(
            "refusing to overwrite existing certificate files; "
            "use --force to replace them"
        )

    hosts = []
    for host in [args.name] + args.host:
        if host not in hosts:
            hosts.append(host)
    ips = []
    for address in args.ip:
        text = str(address)
        if text not in ips:
            ips.append(text)

    temporary = Path(tempfile.mkdtemp(prefix=".tls-", dir=directory))
    ca_key = temporary / "ca.key"
    ca_cert = temporary / "ca.crt"
    server_key = temporary / "server.key"
    server_cert = temporary / "server.crt"
    metadata = temporary / METADATA

    old_umask = os.umask(0o077)
    try:
        make_ca(ca_key, ca_cert)
        make_server(
            temporary, args.name, hosts, ips, args.days,
            ca_key, ca_cert, server_key, server_cert,
        )
        write_metadata(metadata, args.name, hosts, ips, args.days)
        set_mode(ca_key, 0o600)
        set_mode(ca_cert, 0o644, gid)
        set_mode(server_key, 0o640, gid)
        set_mode(server_cert, 0o644, gid)
        set_mode(metadata, 0o644, gid)
        if os.geteuid() == 0:
            os.chmod(directory, 0o750)
            set_owner(directory, gid)
        for name in names:
            os.replace(temporary / name, directory / name)
    except (OSError, RuntimeError) as error:
        fail(str(error))
    finally:
        os.umask(old_umask)
        shutil.rmtree(temporary, ignore_errors=True)

    print(f"Wrote a private CA and server certificate to {directory}")
    print(
        f"  {directory / 'ca.crt'}       "
        "(install on clients to trust the server)"
    )
    print(f"  {directory / 'server.crt'}   (certificate)")
    print(f"  {directory / 'server.key'}   (private key)")
    print(f"  {directory / METADATA}  (used by automatic renewal)")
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


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--directory",
        type=Path,
        default=Path("/etc/ha-ha/tls"),
        help="certificate directory (default: /etc/ha-ha/tls)",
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
        help="replace the CA and certificate",
    )
    parser.add_argument(
        "--renew",
        action="store_true",
        help="renew the server certificate using the existing CA",
    )
    parser.add_argument(
        "--if-expiring",
        type=valid_days,
        default=None,
        metavar="DAYS",
        help="with --renew, skip unless the certificate expires within DAYS",
    )
    parser.add_argument(
        "--cert-file",
        type=Path,
        default=None,
        help="with --renew, certificate path from the runtime configuration",
    )
    parser.add_argument(
        "--key-file",
        type=Path,
        default=None,
        help="with --renew, key path from the runtime configuration",
    )
    parser.add_argument(
        "--restart-unit",
        default=None,
        help="systemd unit to try-restart after a renewal",
    )
    args = parser.parse_args()

    if shutil.which("openssl") is None:
        fail("openssl is required")

    if args.if_expiring is not None and not args.renew:
        fail("--if-expiring requires --renew")
    if args.restart_unit and not args.renew:
        fail("--restart-unit requires --renew")
    if args.renew and args.force:
        fail("--renew and --force cannot be combined")
    if args.renew and (
        args.host or args.ip
        or args.name != "radio-server"
        or args.days != DEFAULT_DAYS
    ):
        fail(
            "--renew uses the names and lifetime stored in "
            f"{METADATA}; use --force to replace them"
        )

    gid = monitor_gid()
    if args.renew:
        return renew(args, gid)
    return create(args, gid)


if __name__ == "__main__":
    raise SystemExit(main())
