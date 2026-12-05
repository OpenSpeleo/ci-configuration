"""Exercise the native slot protocol through an actual mutual TLS connection."""

import asyncio
import ssl
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock

from aiohttp import ClientError, ClientSession
from aiohttp.test_utils import TestServer
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from inventory import Inventory
from main import agent_app


def issue(root, name, issuer=None):
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    signing_key, ca = issuer or (key, None)
    now = datetime.now(UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(ca.subject if ca else subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=1))
        .not_valid_after(now + timedelta(hours=1))
        .add_extension(
            x509.BasicConstraints(ca=ca is None, path_length=None), critical=True
        )
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(
                signing_key.public_key()
            ),
            critical=False,
        )
        .add_extension(
            x509.KeyUsage(
                True, False, True, False, False, ca is None, ca is None, None, None
            ),
            critical=True,
        )
    )
    if ca:
        cert = cert.add_extension(
            x509.SubjectAlternativeName([x509.DNSName(name)]), False
        )
        cert = cert.add_extension(
            x509.ExtendedKeyUsage(
                [
                    ExtendedKeyUsageOID.SERVER_AUTH
                    if name == "localhost"
                    else ExtendedKeyUsageOID.CLIENT_AUTH
                ]
            ),
            False,
        )
    cert = cert.sign(signing_key, hashes.SHA256())
    (root / (name + ".pem")).write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / (name + ".key")).write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return key, cert


class NativeSyncTests(unittest.IsolatedAsyncioTestCase):
    async def test_authenticated_host_receives_only_its_reserved_lease(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            ca = await asyncio.to_thread(issue, root, "ca")
            for name in ("localhost", "m1", "unknown"):
                await asyncio.to_thread(issue, root, name, ca)
            tls = ssl.create_default_context(
                ssl.Purpose.CLIENT_AUTH, cafile=root / "ca.pem"
            )
            tls.load_cert_chain(root / "localhost.pem", root / "localhost.key")
            tls.verify_mode = ssl.CERT_REQUIRED
            store = Inventory(
                ":memory:", {"m1": {"pool": "ospl-macos-arm64", "slots": 1}}
            )
            self.addCleanup(store.db.close)
            pool = AsyncMock()
            pool.jit.return_value = "encoded-test"
            store.clients["ospl-macos-arm64"] = pool
            store.record(
                "ospl-macos-arm64",
                [],
                {
                    "totalRunningJobs": 0,
                    "totalAssignedJobs": 1,
                    "totalAvailableJobs": 0,
                },
            )
            server = TestServer(agent_app(store))
            await server.start_server(ssl=tls)
            self.addAsyncCleanup(server.close)
            url = server.make_url("/v1/slots/sync").with_host("localhost")
            async with ClientSession() as http:
                ctx = ssl.create_default_context(cafile=root / "ca.pem")
                report = {"slot": 1, "active": "", "finished": "", "available": True}
                with self.assertRaises(ClientError):
                    await http.post(url, ssl=ctx, json=report)
                for host in ("unknown", "m1"):
                    ctx = ssl.create_default_context(cafile=root / "ca.pem")
                    ctx.load_cert_chain(root / (host + ".pem"), root / (host + ".key"))
                    response = await http.post(url, ssl=ctx, json=report)
                    if host == "unknown":
                        self.assertEqual(response.status, 403)
                        continue
                    self.assertEqual(response.status, 200)
                    assignment = await response.json()
                    self.assertEqual(assignment["jit"], "encoded-test")
                    pool.jit.assert_awaited_once_with(assignment["lease"])
                    report.update(active=assignment["lease"], available=False)
                    self.assertEqual(
                        (await http.post(url, ssl=ctx, json=report)).status, 204
                    )
