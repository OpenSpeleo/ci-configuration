"""Check enrollment and slot credentials against the worker TLS listener."""

import asyncio
import io
import runpy
import ssl
import tempfile
import unittest
import zipfile
from pathlib import Path

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from inventory import Inventory
from main import agent_app
from worker_identity import WorkerIdentity


class HostEnrollmentTests(unittest.IsolatedAsyncioTestCase):
    async def test_platform_kit_enrolls_and_protects_machine_name(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            identity = WorkerIdentity(root)
            store = Inventory(root / "inventory.db", {})
            self.addCleanup(store.db.close)
            server = TestServer(
                agent_app(
                    store, identity, lambda name, cfg: web.json_response({"host": name})
                )
            )
            tls = ssl.create_default_context(
                ssl.Purpose.CLIENT_AUTH, cadata=identity.ca_pem.decode()
            )
            tls.verify_mode = ssl.CERT_REQUIRED
            tls.load_cert_chain(identity.server("127.0.0.1"))
            await server.start_server(ssl=tls)
            self.addAsyncCleanup(server.close)
            pool = "ospl-macos-arm64"
            with zipfile.ZipFile(
                io.BytesIO(identity.bundle(None, {"pool": pool}))
            ) as archive:
                archive.extractall(root)
            kit = ssl.create_default_context(cafile=root / "server-ca.pem")
            kit.load_cert_chain(root / "enroll.pem", root / "enroll-key.pem")
            enroll = server.make_url("/v1/hosts/enroll")
            sync = server.make_url("/v1/slots/sync")
            params = {
                "host": "studio",
                "pool": pool,
                "slots": 2,
                "claim": "a" * 64,
                "machine": "c" * 64,
            }
            async with ClientSession() as http:
                for override, status in (
                    ({"host": "../escape"}, 400),
                    ({"slots": 0}, 400),
                    ({"pool": "ospl-windows-x64"}, 403),
                ):
                    response = await http.post(enroll, json=params | override, ssl=kit)
                    self.assertEqual(response.status, status)
                response = await http.post(enroll, json=params, ssl=kit)
                self.assertEqual(response.status, 200)
                self.assertEqual(
                    (
                        await http.post(
                            enroll, json=params | {"host": "duplicate"}, ssl=kit
                        )
                    ).status,
                    409,
                )
                creds = await response.json()
                self.assertEqual(
                    (
                        await http.post(enroll, json=params | {"slots": 3}, ssl=kit)
                    ).status,
                    200,
                )
                self.assertEqual(
                    (
                        await http.post(
                            enroll, json=params | {"claim": "b" * 64}, ssl=kit
                        )
                    ).status,
                    409,
                )
                report = {"slot": 3, "available": True}
                self.assertEqual(
                    (await http.post(sync, json=report, ssl=kit)).status, 403
                )
                for key in ("cert", "key"):
                    (root / key).write_text(creds[key])
                named = ssl.create_default_context(cafile=root / "server-ca.pem")
                named.load_cert_chain(root / "cert", root / "key")
                self.assertEqual(
                    (await http.post(sync, json=report, ssl=named)).status, 204
                )
                self.assertEqual(
                    (
                        await http.post(
                            enroll, json=params | {"host": "other"}, ssl=named
                        )
                    ).status,
                    403,
                )
                upgrade = server.make_url("/v1/hosts/update")
                headers = {"X-Update-ID": "a" * 32}
                self.assertEqual(
                    (await http.post(upgrade, headers=headers, ssl=kit)).status, 403
                )
                self.assertEqual(
                    await (await http.post(upgrade, headers=headers, ssl=named)).json(),
                    {"host": "studio"},
                )
                self.assertEqual(
                    (
                        await http.post(
                            upgrade, headers={"X-Update-ID": "b" * 32}, ssl=named
                        )
                    ).status,
                    409,
                )
                self.assertEqual(
                    (await http.post(sync, json=report, ssl=named)).status, 204
                )
                self.assertFalse(
                    store.db.execute(
                        "SELECT available FROM slots WHERE host='studio' AND slot=3"
                    ).fetchone()[0]
                )
                self.assertEqual(
                    (await http.delete(upgrade, headers=headers, ssl=named)).status, 204
                )
                await http.post(sync, json=report, ssl=named)
                self.assertTrue(
                    store.db.execute(
                        "SELECT available FROM slots WHERE host='studio' AND slot=3"
                    ).fetchone()[0]
                )
                store.db.execute(
                    "UPDATE slots SET lease='job' WHERE host='studio' AND slot=3"
                )
                self.assertEqual(
                    (await http.post(upgrade, headers=headers, ssl=named)).status, 409
                )
                reopened = Inventory(root / "inventory.db", {})
                self.addCleanup(reopened.db.close)
                self.assertEqual(reopened.hosts, {"studio": {"pool": pool, "slots": 3}})

                await http.post(sync, json={"slot": 1}, ssl=named)
                # A clean reinstall generates a new claim and must exclude the old host certificate.
                with self.assertRaises(ValueError):
                    store.forget("studio")
                unregister = server.make_url("/v1/hosts/studio/registration")
                store.configure("other", pool, 1)
                self.assertEqual(
                    (
                        await http.delete(
                            server.make_url("/v1/hosts/other/registration"), ssl=named
                        )
                    ).status,
                    403,
                )
                self.assertEqual((await http.delete(unregister, ssl=kit)).status, 403)
                self.assertEqual(
                    (
                        await http.delete(
                            unregister,
                            ssl=named,
                            headers={"X-Worker-Machine": "d" * 64},
                        )
                    ).status,
                    409,
                )
                retire = runpy.run_path(str(root / "update-worker.py"))[
                    "retire_registration"
                ]
                for _ in range(2):
                    await asyncio.to_thread(
                        retire,
                        "studio",
                        str(server.make_url("/")),
                        [(root / "cert", root / "key", root / "server-ca.pem")],
                        [],
                        root,
                        params["machine"],
                    )
                self.assertEqual(set(store.hosts), {"other"})
                rebuilt = await http.post(
                    enroll, json=params | {"claim": "b" * 64}, ssl=kit
                )
                self.assertEqual(rebuilt.status, 200)
                self.assertEqual(
                    (await http.post(sync, json={"slot": 1}, ssl=named)).status, 403
                )
                fresh_creds = await rebuilt.json()
                for field in ("cert", "key"):
                    (root / field).write_text(fresh_creds[field])
                fresh = ssl.create_default_context(cafile=root / "server-ca.pem")
                fresh.load_cert_chain(root / "cert", root / "key")
                self.assertEqual(
                    (await http.post(sync, json={"slot": 1}, ssl=fresh)).status, 204
                )
                with self.assertRaises(ValueError):
                    store.forget("studio")
                self.assertEqual((await http.delete(unregister, ssl=named)).status, 403)
                self.assertEqual(
                    (
                        await http.delete(
                            unregister, ssl=kit, headers={"X-Worker-Claim": "a" * 64}
                        )
                    ).status,
                    403,
                )
                self.assertEqual(
                    (
                        await http.delete(
                            unregister,
                            ssl=kit,
                            headers={
                                "X-Worker-Claim": "b" * 64,
                                "X-Worker-Machine": params["machine"],
                            },
                        )
                    ).status,
                    204,
                )
                after = Inventory(root / "inventory.db", {})
                self.addCleanup(after.db.close)
                self.assertEqual(set(after.hosts), {"other"})
