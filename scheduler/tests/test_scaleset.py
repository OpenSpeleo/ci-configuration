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
            "github_url": "https://github.com/ignored/product",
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
            if path == "/orgs/example/actions/runners/registration-token":
                self.assertEqual(token, "Bearer install")
                return web.json_response({"token": "registration"}, status=201)
            if path == "/actions/runner-registration":
                self.assertEqual(token, "RemoteAuth registration")
                self.assertEqual(
                    await r.json(),
                    {"runner_event": "register", "url": "https://github.com/example"},
                )
                return web.json_response(
                    {"url": str(server.make_url("/tenant")), "token": "admin"}
                )
            if path.startswith("/tenant/"):
                self.assertEqual(r.query["api-version"], "6.0-preview")
                if not path.endswith("/acquirejobs"):
                    self.assertEqual(token, "Bearer admin")
            if path.endswith("/runnergroups/"):
                self.assertEqual(r.query["groupName"], "Private CI")
                return web.json_response(
                    {"count": 1, "value": [{"id": 71, "name": "Private CI"}]}
                )
            if path.endswith("/runnerscalesets"):
                if r.method == "GET":
                    self.assertEqual(r.query["runnerGroupId"], "71")
                    return web.json_response({"value": []})
                payload = await r.json()
                self.assertEqual(payload["runnerGroupId"], 71)
                self.assertTrue(payload["RunnerSetting"]["disableUpdate"])
                return web.json_response(
                    {
                        "id": 2,
                        "name": "ospl-macos-arm64",
                        "runnerGroupId": 71,
                        "labels": [{"name": "ospl-macos-arm64"}],
                    }
                )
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
                pool = ScaleSet(http, cfg, key, "ospl-macos-arm64", "example", 5)
                await pool.verify_org_group("Private CI")
                await pool.resolve()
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

    def test_registration_requires_organization_login_and_group_id(self):
        for org in (
            None,
            "",
            "example/repo",
            "https://github.com/Example",
            "..",
            "example?",
        ):
            with (
                self.subTest(org=org),
                self.assertRaisesRegex(ValueError, "organization login"),
            ):
                ScaleSet(None, {}, None, "native", org, 5)
        for gid in (None, False, 0, -1, "1"):
            with self.subTest(gid=gid), self.assertRaisesRegex(ValueError, "group ID"):
                ScaleSet(None, {}, None, "native", "example", gid)

    async def test_name_lookup_and_existing_id_verify_scope_and_labels(self):
        from unittest.mock import AsyncMock

        client = ScaleSet(None, {}, None, "native", "example", 52)
        client.admin = AsyncMock()
        with self.assertRaisesRegex(ValueError, "Verify"):
            await client.resolve(23)
        client.admin.assert_not_awaited()
        client.admin.return_value = {"value": [{"id": 52, "name": "Private CI"}]}
        await client.verify_org_group("Private CI")
        entry = {
            "id": 23,
            "name": "native",
            "runnerGroupId": 52,
            "labels": [{"name": "native"}],
        }
        for malformed in (
            dict(entry, runnerGroupId=7),
            dict(entry, runnerGroupName="another group"),
            dict(entry, id=True),
            dict(entry, name="different"),
            dict(entry, labels=[{"name": "other"}]),
            dict(entry, labels=[{"name": "native"}, {"name": "another-label"}]),
        ):
            client.admin = AsyncMock(return_value={"value": [malformed]})
            with self.assertRaises(ValueError):
                await client.resolve()
            self.assertEqual(client.admin.await_count, 1)
            client.admin = AsyncMock(return_value=malformed)
            with self.assertRaises(ValueError):
                await client.resolve(23)
            self.assertIsNone(client.path)
        client.admin = AsyncMock(return_value=entry)
        for invalid_id in (0, True, "23"):
            with self.assertRaisesRegex(ValueError, "saved scale-set ID"):
                await client.resolve(invalid_id)
        client.admin.assert_not_awaited()
        self.assertEqual(await client.resolve(23), entry)
        client.admin = AsyncMock(return_value={"value": [entry, entry]})
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            await client.resolve()
        client.admin = AsyncMock(return_value={"value": [], "count": 1})
        with self.assertRaisesRegex(ValueError, "incomplete"):
            await client.resolve()

    async def test_bad_acquire_result_is_never_acknowledged(self):
        from unittest.mock import AsyncMock, Mock

        client = ScaleSet(None, {}, None, "native", "example", 42)
        message = {
            "messageId": 5,
            "messageType": "RunnerScaleSetJobMessages",
            "body": json.dumps([{"messageType": "JobAvailable", "runnerRequestId": 1}]),
        }
        for response in (
            None,
            {},
            {"value": [True]},
            {"value": [[1]]},
            {"value": [2]},
            {"value": [1, 1]},
            {"value": [1], "count": 2},
        ):
            with self.subTest(response=response):
                client.queue = AsyncMock(side_effect=[message, response])
                journal = Mock()
                with self.assertRaises(ValueError):
                    await client.consume(lambda: 1, Mock(), journal)
                self.assertEqual(client.queue.await_count, 2)
                self.assertEqual(journal.call_count, 1)
                self.assertIsNone(journal.call_args.args[-1])

    async def test_queue_failure_redacts_url_and_preserves_retry(self):
        from scaleset import RequestFailed

        async def reject(_):
            return web.Response(
                status=429,
                headers={"Retry-After": "31", "X-GitHub-Request-Id": "ref-73"},
            )

        app = web.Application()
        app.router.add_get("/private-queue", reject)
        async with TestServer(app) as server, ClientSession() as http:
            client = ScaleSet(http, {}, None, "native", "example", 52)
            client.session = {
                "messageQueueUrl": str(server.make_url("/private-queue?sig=secret")),
                "messageQueueAccessToken": "private-bearer",
            }
            with self.assertRaises(RequestFailed) as ctx:
                await client.queue("GET", capacity=2)
            self.assertEqual(ctx.exception.retry_after, 31)
            self.assertIn("poll messages returned HTTP 429", str(ctx.exception))
            self.assertIn("ref-73", str(ctx.exception))
            self.assertNotIn("private", str(ctx.exception))
            self.assertNotIn("sig", str(ctx.exception))

    async def test_actions_service_verifies_rest_organization_group(self):
        from unittest.mock import AsyncMock

        client = ScaleSet(
            None,
            {"github_url": "https://github.com/example"},
            None,
            "native",
            "example",
            95,
        )
        group = {"id": 95, "name": "fixture", "isDefaultGroup": False}
        client.admin = AsyncMock(return_value={"count": 1, "value": [group]})
        await client.verify_org_group("fixture")
        client.admin.assert_awaited_once_with(
            "GET", "_apis/runtime/runnergroups/", query={"groupName": "fixture"}
        )
        client.admin = AsyncMock(
            return_value={"count": 1, "value": [{"id": 95, "name": "fixture"}]}
        )
        await client.verify_org_group("fixture")
        client.admin = AsyncMock(return_value={"value": [dict(group, id=28)]})
        self.assertEqual(await client.verify_org_group("fixture"), 28)
        self.assertEqual(client.group_id, 95)
        self.assertEqual(client.runtime_group_id, 28)
        default = {"id": 2, "name": "Default", "isDefaultGroup": True}
        client.admin = AsyncMock(return_value={"value": [default]})
        self.assertEqual(await client.lookup_group("Default"), default)
        self.assertEqual(client.runtime_group_id, 28)
        client.admin.return_value = {"value": [group, group]}
        with self.assertRaisesRegex(ValueError, "expected one"):
            await client.lookup_group("fixture")
        for changed in (
            dict(group, id=0),
            dict(group, id=True),
            dict(group, isDefaultGroup=None),
            dict(group, isDefaultGroup=True),
            dict(group, name="unrelated"),
        ):
            client.admin = AsyncMock(return_value={"value": [changed]})
            with self.assertRaisesRegex(ValueError, "identity"):
                await client.verify_org_group("fixture")

    async def test_unverified_access_stops_acquisitions_and_keeps_recording(self):
        from unittest.mock import AsyncMock, Mock, call

        client = ScaleSet(None, {}, None, "native", "example", 73)
        events = [{"messageType": "JobAvailable", "runnerRequestId": 96}]
        msg = {
            "messageId": 4,
            "messageType": "RunnerScaleSetJobMessages",
            "body": json.dumps(events),
            "statistics": {"totalAssignedJobs": 0},
        }
        client.queue = AsyncMock(side_effect=[msg, None, StopAsyncIteration])
        record = Mock()
        journal = Mock()
        with self.assertRaises(StopAsyncIteration):
            await client.consume(lambda: 2, record, journal, accepting=lambda: False)
        self.assertEqual(
            client.queue.await_args_list,
            [
                call("GET", last_id=0, capacity=0),
                call("DELETE", ack=4),
                call("GET", last_id=4, capacity=0),
            ],
        )
        record.assert_called_once_with("native", events, msg["statistics"])
        journal.assert_not_called()

    async def test_zero_envelope_unknown_variants_and_null_batch(self):
        from unittest.mock import AsyncMock, Mock, call

        client = ScaleSet(None, {}, None, "native", "example", 42)
        stats = {"totalAssignedJobs": 2}
        available = {"messageType": "JobAvailable", "runnerRequestId": 47}
        completion = {"messageType": "JobCompleted", "runnerName": "machine-lease"}
        body = json.dumps(
            [{"messageType": "FutureNotification"}, available, completion, None]
        )
        zero = {
            "messageType": "RunnerScaleSetJobMessages",
            "messageId": 0,
            "body": body,
            "statistics": stats,
        }
        empty = dict(zero, messageId=2, body="null")
        client.queue = AsyncMock(
            side_effect=[zero, {"value": [47]}, None, empty, None, StopAsyncIteration]
        )
        record = Mock()
        journal = Mock()
        with self.assertRaises(StopAsyncIteration):
            await client.consume(lambda: 2, record, journal)
        client.queue.assert_has_awaits(
            [
                call("GET", last_id=0, capacity=2),
                call("POST", acquire=[47]),
                call("DELETE", ack=0),
                call("GET", last_id=0, capacity=2),
                call("DELETE", ack=2),
                call("GET", last_id=2, capacity=2),
            ]
        )
        record.assert_has_calls(
            [call("native", [available, completion], stats), call("native", [], stats)]
        )
        journal.assert_has_calls(
            [
                call([available, completion], [47], None),
                call([available, completion], [47], [47]),
            ]
        )

    async def test_unusable_acquire_id_is_not_posted_or_acknowledged(self):
        from unittest.mock import AsyncMock, Mock

        for request in (None, 0, True, "7", 2**63):
            client = ScaleSet(None, {}, None, "native", "example", 42)
            client.queue = AsyncMock(
                return_value={
                    "messageType": "RunnerScaleSetJobMessages",
                    "messageId": 0,
                    "body": json.dumps(
                        [{"messageType": "JobAvailable", "runnerRequestId": request}]
                    ),
                }
            )
            journal = Mock()
            with self.assertRaisesRegex(ValueError, "JobAvailable"):
                await client.consume(lambda: 2, Mock(), journal)
            journal.assert_not_called()
            self.assertEqual(client.queue.await_count, 1)
