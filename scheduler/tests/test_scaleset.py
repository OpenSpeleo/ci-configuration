import asyncio
import json
import unittest
from unittest.mock import patch

import jwt
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from scaleset import ScaleSet


class ScaleSetTests(unittest.IsolatedAsyncioTestCase):
    async def test_bootstrap_renew_acquire_ack_and_jit(self):
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        cfg = {
            "github_url": "https://github.com/example/repo",
            "app_client_id": "app",
            "app_installation_id": 1,
        }
        stats = {"totalAssignedJobs": 1, "totalRunningJobs": 0, "totalAvailableJobs": 0}
        events, calls = [], []
        message = {
            "messageId": 3,
            "messageType": "RunnerScaleSetJobMessages",
            "statistics": stats,
            "body": json.dumps(
                [{"MessageType": "JobAvailable", "RunnerRequestId": 12}]
            ),
        }
        acknowledged = asyncio.Event()

        async def api(r):
            path = r.path
            token = r.headers["Authorization"]
            calls.append((r.method, path))
            if path == "/app/installations/1/access_tokens":
                signed = token.removeprefix("Bearer ")
                jwt.decode(signed, key.public_key(), algorithms=["RS256"], issuer="app")
                return web.json_response({"token": "install"}, status=201)
            if path.endswith("/registration-token"):
                self.assertEqual(token, "Bearer install")
                return web.json_response({"token": "registration"}, status=201)
            if path == "/actions/runner-registration":
                self.assertEqual(token, "RemoteAuth registration")
                self.assertEqual((await r.json())["runner_event"], "register")
                return web.json_response(
                    {"url": str(server.make_url("/tenant")), "token": "admin"}
                )
            if path.startswith("/tenant/"):
                self.assertEqual(r.query["api-version"], "6.0-preview")
                if not path.endswith("/acquirejobs"):
                    self.assertEqual(token, "Bearer admin")
            if path.endswith("/runnerscalesets"):
                if r.method == "GET":
                    self.assertEqual(r.query["runnerGroupId"], "1")
                    return web.json_response({"value": []})
                self.assertTrue((await r.json())["RunnerSetting"]["disableUpdate"])
                return web.json_response({"id": 2})
            if path.endswith("/sessions") or r.method == "PATCH":
                return web.json_response(
                    {
                        "sessionId": "s1",
                        "statistics": stats,
                        "messageQueueUrl": str(server.make_url("/queue?api=1")),
                        "messageQueueAccessToken": "renewed"
                        if r.method == "PATCH"
                        else "expired",
                    }
                )
            if path == "/queue":
                if token == "Bearer expired":
                    raise web.HTTPUnauthorized()
                self.assertEqual(token, "Bearer renewed")
                self.assertEqual(r.headers["X-ScaleSetMaxCapacity"], "2")
                if "lastMessageId" in r.query:
                    self.assertEqual(r.query["lastMessageId"], "3")
                    await asyncio.sleep(0.02)
                    return web.Response(status=202)
                return web.json_response(message)
            if path.endswith("/acquirejobs"):
                self.assertEqual(token, "Bearer renewed")
                self.assertEqual(await r.json(), [12])
                return web.json_response({"value": [12]})
            if path == "/queue/3" and r.method == "DELETE":
                self.assertEqual(r.query["api"], "1")
                self.assertEqual(len(events), 1)
                acknowledged.set()
                return web.Response(status=204)
            if path.endswith("/generatejitconfig"):
                self.assertEqual(
                    await r.json(), {"name": "host-lease", "workFolder": "_work"}
                )
                return web.json_response({"encodedJITConfig": "test-jit"})
            self.fail(f"unexpected route {r.method} {path}")

        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", api)
        async with TestServer(app) as server, ClientSession() as http:
            with patch("scaleset.API", server.make_url("/")):
                pool = ScaleSet(http, cfg, key, "ospl-macos-arm64")
                self.assertEqual(await pool.open(), stats)
                task = asyncio.create_task(
                    pool.consume(lambda: 2, lambda *args: events.append(args))
                )
                try:
                    await asyncio.wait_for(acknowledged.wait(), 3)
                    self.assertEqual(await pool.jit("host-lease"), "test-jit")
                finally:
                    task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self.assertIn(
                    ("PATCH", "/tenant/_apis/runtime/runnerscalesets/2/sessions/s1"),
                    calls,
                )
