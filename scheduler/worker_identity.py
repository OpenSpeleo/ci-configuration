"""Provision a deployment-local CA and issue server and per-host TLS identities."""

import hashlib
import io
import ipaddress
import json
import os
import tempfile
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID


def publish(path, data):
    """Publish complete owner-only credentials before exposing a configuration."""
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as out:
        tmp = Path(out.name)
        try:
            out.write(data)
            out.flush()
            os.fsync(out.fileno())
        except BaseException:
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def issue(name, issuer=None, server=False):
    key = ec.generate_private_key(ec.SECP256R1())
    now = datetime.now(UTC)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signing_key, authority = issuer or (key, None)
    ca = authority is None
    duration = timedelta(days=3650 if ca else 365)
    expires = (
        now + duration if ca else min(now + duration, authority.not_valid_after_utc)
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject if ca else authority.subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5))
        .not_valid_after(expires)
        .add_extension(x509.BasicConstraints(ca, 0 if ca else None), True)
        .add_extension(
            x509.KeyUsage(True, False, False, False, False, ca, ca, None, None), True
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                signing_key.public_key()
            ),
            False,
        )
    )
    if not ca:
        try:
            san = x509.IPAddress(ipaddress.ip_address(name))
        except ValueError:
            san = x509.DNSName(name)
        cert = cert.add_extension(
            x509.SubjectAlternativeName([san]), False
        ).add_extension(
            x509.ExtendedKeyUsage(
                [
                    ExtendedKeyUsageOID.SERVER_AUTH
                    if server
                    else ExtendedKeyUsageOID.CLIENT_AUTH
                ]
            ),
            False,
        )
    return (
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
        cert.sign(signing_key, hashes.SHA256()).public_bytes(
            serialization.Encoding.PEM
        ),
    )


class WorkerIdentity:
    def __init__(self, root):
        self.root = root
        self.binary_dir = Path(__file__).resolve().parents[1] / "worker-binaries"
        self.root.mkdir(mode=0o700, parents=True, exist_ok=True)
        path = root / "authority.pem"
        if not path.exists():
            key, cert = issue("OpenSpeleo runner CA")
            publish(path, key + cert)
        pem = path.read_bytes()
        self.key = serialization.load_pem_private_key(
            pem.partition(b"-----END PRIVATE KEY-----")[0]
            + b"-----END PRIVATE KEY-----\n",
            password=None,
        )
        self.ca = x509.load_pem_x509_certificate(
            pem[pem.index(b"-----BEGIN CERTIFICATE-----") :]
        )
        self.ca_pem = self.ca.public_bytes(serialization.Encoding.PEM)
        publish(root / "agents-ca.pem", self.ca_pem)

    def server(self, hostname):
        # Keep key and chain in one atomic file so an interrupted renewal is recoverable.
        path = self.root / "worker-server.pem"
        if path.exists():
            pem = path.read_bytes()
            cert = x509.load_pem_x509_certificate(pem)
            if cert.subject.get_attributes_for_oid(NameOID.COMMON_NAME)[
                0
            ].value == hostname and (
                cert.not_valid_after_utc > datetime.now(UTC) + timedelta(days=30)
            ):
                return path
        key, cert = issue(hostname, (self.key, self.ca), server=True)
        publish(path, cert + key)
        return path

    def credentials(self, name):
        return issue(name, (self.key, self.ca))

    def bundle(self, host, config, *, certificate_name=None):
        identity = "host" if host else "enroll"
        key, cert = self.credentials(
            certificate_name or host or "enroll." + config["pool"]
        )
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as archive:
            kit = Path(__file__).resolve().parents[1] / "src-runner/kit"
            pool = config["pool"]
            if pool not in ("ospl-windows-x64", "ospl-macos-arm64", "ospl-linux-x64"):
                raise ValueError("Unsupported worker platform")
            windows = pool == "ospl-windows-x64"
            launcher = "start.cmd" if windows else "start.sh"
            archive.write(kit / launcher, launcher)
            name = "ospl-worker.exe" if windows else "ospl-worker"
            data = (self.binary_dir / pool / name).read_bytes()
            entry = zipfile.ZipInfo(name)
            entry.create_system = 3
            entry.external_attr = 0o100755 << 16
            entry.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(entry, data)
            archive.writestr("binary.sha256", hashlib.sha256(data).hexdigest())
            archive.write(kit / "ci-runner-packages.json", "ci-runner-packages.json")
            revision = kit / "worker-commit"
            archive.writestr(
                "worker-commit", revision.read_bytes() if revision.exists() else b""
            )
            archive.writestr(
                "worker.json", json.dumps(dict(config, host=host) if host else config)
            )
            archive.writestr("server-ca.pem", self.ca_pem)
            archive.writestr(f"{identity}.pem", cert)
            archive.writestr(f"{identity}-key.pem", key)
        return buffer.getvalue()
