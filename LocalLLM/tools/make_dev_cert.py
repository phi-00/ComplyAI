"""Generate a self-signed development TLS certificate for the ComplyAI server.

The server (server.py) serves HTTPS when a certificate and key are present, so the admin password and login
token travel encrypted and a man-in-the-middle cannot read or alter them. This makes a *self-signed*
certificate: good for localhost and a trusted LAN during development. For a real deployment, replace it with a
certificate signed by a CA the client machines already trust, and point config.TLS_CERT / TLS_KEY at it.

Usage:
    python tools/make_dev_cert.py                 # writes into the default certs dir (config.CERTS_DIR)
    python tools/make_dev_cert.py --out certs      # writes certs/complyai.crt and certs/complyai.key
    python tools/make_dev_cert.py --host 10.0.0.5  # add an extra hostname / IP to the certificate

It prints the certificate's SHA-256 fingerprint, which the C# app pins (Rede.cs) so it trusts this exact
self-signed certificate while still rejecting any other untrusted one.
"""
import argparse
import datetime
import hashlib
import ipaddress
import socket
import sys
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID


def _san_entries(extra_hosts):
    """Default subject-alternative names: localhost + this machine's name and loopback IPs, plus any extras."""
    names, ips = ["localhost"], [ipaddress.ip_address("127.0.0.1"), ipaddress.ip_address("::1")]
    try:
        host = socket.gethostname()
        if host and host not in names:
            names.append(host)
    except OSError:
        pass
    for h in extra_hosts or []:
        try:
            ips.append(ipaddress.ip_address(h))
        except ValueError:
            if h not in names:
                names.append(h)
    return [x509.DNSName(n) for n in names] + [x509.IPAddress(i) for i in ips], names, ips


def make_cert(out_dir: Path, name: str, days: int, extra_hosts):
    out_dir.mkdir(parents=True, exist_ok=True)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    san, names, ips = _san_entries(extra_hosts)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ComplyAI dev server")])
    now = datetime.datetime.now(datetime.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(minutes=1))
        .not_valid_after(now + datetime.timedelta(days=days))
        .add_extension(x509.SubjectAlternativeName(san), critical=False)
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )

    crt_path = out_dir / f"{name}.crt"
    key_path = out_dir / f"{name}.key"
    crt_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    ))

    der = cert.public_bytes(serialization.Encoding.DER)
    fingerprint = hashlib.sha256(der).hexdigest().upper()
    return crt_path, key_path, fingerprint, names, ips


def main(argv=None):
    ap = argparse.ArgumentParser(description="Make a self-signed TLS certificate for the ComplyAI server.")
    ap.add_argument("--out", help="output directory (default: config.CERTS_DIR)")
    ap.add_argument("--name", default="complyai", help="file name prefix (default: complyai)")
    ap.add_argument("--days", type=int, default=3650, help="validity in days (default: 3650)")
    ap.add_argument("--host", action="append", help="extra hostname or IP to add (repeatable)")
    ap.add_argument("--force", action="store_true", help="overwrite an existing certificate")
    args = ap.parse_args(argv)

    if args.out:
        out_dir = Path(args.out)
    else:
        from complyai import config
        out_dir = config.CERTS_DIR

    crt = out_dir / f"{args.name}.crt"
    if crt.exists() and not args.force:
        print(f"{crt} already exists; use --force to overwrite.", file=sys.stderr)
        return 1

    crt_path, key_path, fingerprint, names, ips = make_cert(out_dir, args.name, args.days, args.host)
    print(f"certificate: {crt_path}")
    print(f"private key: {key_path}")
    print(f"valid for:   {args.days} days")
    print(f"names:       {', '.join(names + [str(i) for i in ips])}")
    print(f"SHA-256 fingerprint (pin this in the app): {fingerprint}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
