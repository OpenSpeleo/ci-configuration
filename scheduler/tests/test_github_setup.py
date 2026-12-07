import base64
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
            self.assertEqual(
                (
                    await ui.post("/setup/github", data={"organization": "wrong/path"})
                ).status,
                400,
            )
            page = await ui.post(
                "/setup/github",
                data={"worker_host": "nas.example", "organization": "Test-Fleet"},
            )
            self.assertIn(
                "organizations/Test-Fleet/settings/apps/new", await page.text()
            )
            self.assertIn("organization_self_hosted_runners", await page.text())
            self.assertNotIn("administration", await page.text())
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
                "id": 45,
                "owner": {"login": "Test-Fleet", "id": 99, "type": "Organization"},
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
                "https://github.com/organizations/Test-Fleet/settings/apps/test-scheduler/permissions",
            )
            api.get.side_effect = [reply(200, app), reply(404, {})]
            await recovered.discover()
            self.assertFalse(recovered.config_path.exists())
            api.get.side_effect = [
                reply(200, app),
                reply(200, {"id": 123, "app_id": 45, "account": app["owner"]}),
            ]
            await recovered.discover()
            self.assertEqual(
                json.loads(recovered.config_path.read_bytes()),
                {
                    "app_client_id": "test-client",
                    "app_installation_id": 123,
                    "organization_id": 99,
                    "hosts": {},
                },
            )
            self.assertEqual(
                api.get.call_args_list[-2].args, ("https://api.github.com/app",)
            )
            self.assertEqual(
                api.get.call_args.args,
                ("https://api.github.com/orgs/Test-Fleet/installation",),
            )
            self.assertEqual(recovered.identities.ca_pem, setup.identities.ca_pem)
            server = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            server.load_cert_chain(recovered.identities.server("nas.example"))
            setup.inventory = Inventory(root / "scheduler.db", {})
            self.addCleanup(setup.inventory.db.close)
            setup.identities.binary_dir = root / "test-binaries"
            for platform, pool, launcher, binary in (
                ("macos", "ospl-macos-arm64", "start.sh", "ospl-worker"),
                ("linux", "ospl-linux-x64", "start.sh", "ospl-worker"),
                ("windows", "ospl-windows-x64", "start.cmd", "ospl-worker.exe"),
            ):
                folder = setup.identities.binary_dir / pool
                folder.mkdir(parents=True)
                (folder / binary).write_bytes(pool.encode())
                response = await ui.get("/setup/download/" + platform)
                self.assertEqual(response.content_type, "application/zip")
                with zipfile.ZipFile(io.BytesIO(await response.read())) as bundle:
                    settings = json.loads(bundle.read("worker.json"))
                    self.assertEqual(set(settings), {"pool", "url", "cache_url"})
                    self.assertEqual(settings["url"], "https://nas.example:8443")
                    self.assertTrue(bundle.read(launcher))
                    self.assertTrue(bundle.read("enroll.pem"))
                    self.assertEqual(bundle.read(binary), pool.encode())
            self.assertEqual(setup.inventory.hosts, {})
            setup.inventory.configure("retired", "ospl-windows-x64", 2)
            response = await ui.post(
                "/setup/workers/retired/forget", allow_redirects=False
            )
            self.assertEqual(response.status, 303)
            self.assertNotIn("retired", setup.inventory.hosts)
            restarted = Inventory(
                root / "scheduler.db",
                {"retired": {"pool": "ospl-windows-x64", "slots": 2}},
            )
            self.addCleanup(restarted.db.close)
            self.assertNotIn("retired", restarted.hosts)

    async def test_bootstrap_commands_and_authenticated_downloads(self):
        with tempfile.TemporaryDirectory() as temp:
            setup = GitHubSetup(Path(temp), None)
            setup.app = {
                "worker_host": "nas.example",
                "html_url": "https://github.com/apps/test",
            }
            setup.inventory = Inventory(Path(temp) / "db", {})
            self.addCleanup(setup.inventory.db.close)
            setup.identities.binary_dir = Path(temp) / "binaries"
            for pool in ("ospl-linux-x64", "ospl-macos-arm64", "ospl-windows-x64"):
                folder = setup.identities.binary_dir / pool
                folder.mkdir(parents=True)
                (
                    folder / ("ospl-worker.exe" if "windows" in pool else "ospl-worker")
                ).write_bytes(b"worker")
            app = application("admin", "t:est", lambda: {"configured": True}, setup)
            async with TestClient(
                TestServer(app), cookie_jar=CookieJar(unsafe=True)
            ) as ui:
                origin = str(ui.make_url("/").origin())
                for ext in ("sh", "ps1"):
                    script = await ui.get("/setup/install." + ext)
                    self.assertEqual(script.status, 200)
                    self.assertIn(origin + "/setup/download/", await script.text())
                    self.assertNotIn("t:est", await script.text())
                headers = {
                    "Authorization": "Basic "
                    + base64.b64encode(b"admin:t:est").decode()
                }
                for platform in ("macos", "linux", "windows"):
                    url = "/setup/download/" + platform
                    self.assertEqual((await ui.get(url)).status, 401)
                    self.assertEqual(
                        (
                            await ui.get(url, headers={"Authorization": "Basic !!!"})
                        ).status,
                        401,
                    )
                    self.assertEqual(
                        (
                            await ui.get(url, headers={"Authorization": "Basic YTpi"})
                        ).status,
                        401,
                    )
                    response = await ui.get(url, headers=headers)
                    self.assertEqual(response.status, 200)
                    with zipfile.ZipFile(io.BytesIO(await response.read())) as kit:
                        self.assertIn("enroll-key.pem", kit.namelist())
                self.assertEqual(
                    (await ui.get("/activity", headers=headers)).status, 401
                )
                await ui.post("/login", data={"username": "admin", "password": "t:est"})
                for _ in range(2):
                    html = await (
                        await ui.get("/", headers={"X-Forwarded-Proto": "https"})
                    ).text()
                    for ext in ("sh", "ps1"):
                        self.assertIn(
                            origin.replace("http:", "https:") + "/setup/install." + ext,
                            html,
                        )
                    self.assertNotIn("t:est", html)

    def test_reopening_managed_inventory_preserves_configured_host_identity(self):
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
            path.write_text(
                json.dumps(dict(config, github_url="https://github.com/Org/product"))
            )
            database = root / "scheduler.db"
            Inventory(database, config["hosts"]).db.close()
            setup = GitHubSetup(root, None)
            saved = json.loads(path.read_bytes())
            self.assertEqual(saved, config)
            inventory = Inventory(database, saved["hosts"])
            self.addCleanup(inventory.db.close)
            expected = {
                "mac-1": "ospl-macos-arm64",
                "windows-1": "ospl-windows-x64",
                "mac-2": "ospl-macos-arm64",
            }
            self.assertEqual(set(setup.status()["host_names"]), set(expected))
            self.assertEqual(
                [
                    (s["host"], s["slot"], s["pool"])
                    for s in inventory.snapshot()["slots"]
                ],
                [
                    (host, slot, pool)
                    for host, pool in sorted(expected.items())
                    for slot in (1, 2)
                ],
            )
            saved["hosts"]["windows-1"]["slots"] = 3
            path.write_text(json.dumps(saved))
            self.assertEqual(GitHubSetup(root, None).hosts, saved["hosts"])
