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
from inventory import Inventory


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
            self.assertEqual(
                recovered.status()["app_permissions_url"],
                "https://github.com/organizations/OpenSpeleo/settings/apps/test-scheduler/permissions",
            )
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
            setup.inventory = Inventory(root / "scheduler.db", {})
            self.addCleanup(setup.inventory.db.close)
            page = await ui.get("/setup/download/macos")
            self.assertIn('name="processes" type="number" value="2"', await page.text())
            response = await ui.post(
                "/setup/download/macos", data={"name": "studio", "processes": "3"}
            )
            self.assertEqual(response.status, 200)
            with zipfile.ZipFile(io.BytesIO(await response.read())) as bundle:
                settings = json.loads(bundle.read("worker.json"))
                self.assertEqual(
                    (settings["slots"], settings["url"], settings["cache_url"]),
                    (3, "https://nas.example:8443", "http://nas.example:5000/"),
                )
                for entry in (
                    "start.sh",
                    "install-scheduled-host.py",
                    "setup-ci-runner.py",
                    "ci-runner-cleanup.py",
                    "ci-runner-packages.json",
                    "run-scheduled-slot.py",
                ):
                    self.assertTrue(bundle.read(entry))
                bundle.extractall(root / "worker")
            for name, count in (
                ("../escape", "2"),
                ("studio", "0"),
                ("NUL", "2"),
                ("studio", "2"),
            ):
                denied = await ui.post(
                    "/setup/download/windows", data={"name": name, "processes": count}
                )
                self.assertEqual(denied.status, 400)
            win_response = await ui.post(
                "/setup/download/windows", data={"name": "windows-2", "processes": "2"}
            )
            with zipfile.ZipFile(io.BytesIO(await win_response.read())) as bundle:
                self.assertTrue(bundle.read("start.ps1"))
                self.assertTrue(bundle.read("start.cmd"))
                self.assertEqual(
                    json.loads(bundle.read("worker.json"))["host"], "windows-2"
                )
            self.assertEqual(
                setup.inventory.capacity, {"ospl-macos-arm64": 3, "ospl-windows-x64": 2}
            )
            repeated = await ui.post(
                "/setup/download/macos", data={"name": "studio", "processes": "4"}
            )
            self.assertEqual(repeated.status, 200)
            self.assertEqual(setup.inventory.capacity["ospl-macos-arm64"], 4)
            reopened = Inventory(root / "scheduler.db", {})
            self.addCleanup(reopened.db.close)
            self.assertEqual(reopened.hosts, setup.inventory.hosts)
            worker = root / "worker"
            client = ssl.create_default_context(cafile=str(worker / "server-ca.pem"))
            client.load_cert_chain(worker / "host.pem", worker / "host-key.pem")

    def test_upgrade_managed_inventory_preserves_registration(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            config = {
                "app_installation_id": 123,
                "hosts": {
                    "windows-1": {"pool": "ospl-windows-x64", "slots": 2},
                    "mac-1": {"pool": "ospl-macos-arm64", "slots": 2},
                    "mac-2": {"pool": "ospl-macos-arm64", "slots": 2},
                },
            }
            path = root / "scheduler.json"
            path.write_text(json.dumps(config))
            database = root / "scheduler.db"
            Inventory(database, config["hosts"]).db.close()
            setup = GitHubSetup(root, None)
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved["app_installation_id"], 123)
            inventory = Inventory(database, saved["hosts"])
            self.addCleanup(inventory.db.close)
            expected = {
                "mac-1": "ospl-macos-arm64",
                "windows-1": "ospl-windows-x64",
                "windows-2": "ospl-windows-x64",
            }
            self.assertEqual(set(setup.status()["host_names"]), set(expected))
            self.assertEqual(
                [
                    (s["host"], s["slot"], s["pool"])
                    for s in inventory.snapshot()["slots"]
                ],
                [
                    (host, slot, pool)
                    for host, pool in expected.items()
                    for slot in (1, 2)
                ],
            )
            saved["hosts"]["windows-1"]["slots"] = 3
            path.write_text(json.dumps(saved))
            self.assertEqual(GitHubSetup(root, None).hosts, saved["hosts"])
