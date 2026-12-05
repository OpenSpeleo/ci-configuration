import io
import json
import ssl
import tempfile
import unittest
import zipfile
from contextlib import asynccontextmanager
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from dashboard import application
from github_setup import GitHubSetup


@asynccontextmanager
async def reply(status, data):
    yield Mock(status=status, json=AsyncMock(return_value=data))


class RegistrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_register_install_restart_and_enroll(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            api = Mock()
            setup = GitHubSetup(root, api)
            ui = TestClient(
                TestServer(
                    application("admin", "test", lambda: {"configured": False}, setup)
                ),
                cookie_jar=CookieJar(unsafe=True),
            )
            await ui.start_server()
            self.addAsyncCleanup(ui.close)
            self.assertEqual((await ui.post("/setup/workers/mac-1")).status, 401)
            await ui.post("/login", data={"username": "admin", "password": "test"})
            page = await ui.post("/setup/github", data={"worker_host": "nas.example"})
            self.assertIn(
                "organizations/OpenSpeleo/settings/apps/new", await page.text()
            )
            callback = "/setup/github/callback"
            self.assertEqual((await ui.get(callback + "?state=wrong")).status, 403)
            key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
            app = {
                "client_id": "test-client",
                "pem": key.private_bytes(
                    serialization.Encoding.PEM,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                ).decode(),
                "owner": {"login": "OpenSpeleo"},
                "html_url": "https://github.com/apps/test-scheduler",
            }
            api.post.return_value = reply(201, app)
            response = await ui.get(
                callback,
                params={"code": "once", "state": setup.pending[0]},
                allow_redirects=False,
            )
            self.assertEqual(
                response.headers["Location"], app["html_url"] + "/installations/new"
            )
            recovered = GitHubSetup(root, api)
            api.get.return_value = reply(404, {})
            await recovered.discover()
            self.assertFalse(recovered.config_path.exists())
            api.get.return_value = reply(200, {"id": 123})
            await recovered.discover()
            self.assertEqual(
                json.loads(recovered.config_path.read_bytes())["app_installation_id"],
                123,
            )
            self.assertEqual(recovered.identities.ca_pem, setup.identities.ca_pem)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(recovered.identities.server("nas.example"))
            response = await ui.post("/setup/workers/mac-1")
            self.assertEqual(response.status, 200)
            with zipfile.ZipFile(io.BytesIO(await response.read())) as bundle:
                bundle.extractall(root / "worker")
            worker = root / "worker"
            client = ssl.create_default_context(cafile=str(worker / "server-ca.pem"))
            client.load_cert_chain(worker / "host.pem", worker / "host-key.pem")
