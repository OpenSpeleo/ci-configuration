import asyncio
import sqlite3
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import jwt
from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from cryptography.hazmat.primitives.asymmetric import rsa
from repository_access import AccessError, RepositoryAccess


class AccessTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "scheduler.db"
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.config = {"app_client_id": "ci", "app_installation_id": 52}
        self.org = {"id": 400, "type": "Organization", "login": "Private-Org"}
        self.permissions = {
            "actions": "read",
            "organization_self_hosted_runners": "write",
            "metadata": "read",
        }
        self.repos = {
            i: {
                "id": i,
                "full_name": f"Private-Org/repo-{i}",
                "private": True,
                "archived": False,
                "owner": self.org,
            }
            for i in range(1, 103)
        }
        self.group = None
        self.members = set()
        self.lose_creation = False
        self.writes = []
        self.fail_after_write = self.fail_page = self.rate_limit = self.expire = False
        self.tokens = 0
        app = web.Application()
        app.router.add_route("*", "/{path:.*}", self.github)
        server = TestServer(app)
        await server.start_server()
        self.addAsyncCleanup(server.close)
        self.enterContext(patch("repository_access.API", server.make_url("/")))
        self.session = ClientSession()
        self.addAsyncCleanup(self.session.close)
        self.reopen()

    def reopen(self):
        if getattr(self, "db", None):
            self.db.close()
        self.db = sqlite3.connect(self.path)
        self.db.row_factory = sqlite3.Row
        self.access = RepositoryAccess(self.session, self.config, self.key, self.db)

    def tearDown(self):
        self.db.close()

    async def github(self, request):
        path = request.path
        auth = request.headers["Authorization"].removeprefix("Bearer ")
        if path == "/app" or path.startswith("/app/"):
            jwt.decode(auth, self.key.public_key(), algorithms=["RS256"], issuer="ci")
            if path == "/app":
                return web.json_response(
                    {"id": 24, "slug": "ci-fixture", "owner": self.org}
                )
            if path.endswith("/access_tokens"):
                self.tokens += 1
                return web.json_response(
                    {
                        "token": str(self.tokens),
                        "expires_at": (
                            datetime.now(UTC) + timedelta(hours=1)
                        ).isoformat(),
                    },
                    status=201,
                )
            return web.json_response(
                {
                    "id": 52,
                    "app_id": 24,
                    "account": self.org,
                    "permissions": self.permissions,
                }
            )
        if self.expire:
            self.expire = False
            return web.Response(status=401)
        self.assertEqual(auth, str(self.tokens))
        if self.rate_limit:
            return web.Response(status=429, headers={"Retry-After": "17"})
        if path == "/installation/repositories":
            page = int(request.query["page"])
            if self.fail_page and page == 2:
                return web.Response(status=503)
            return web.json_response(
                {
                    "total_count": len(self.repos),
                    "repositories": list(self.repos.values())[
                        100 * (page - 1) : 100 * page
                    ],
                }
            )
        group = f"/orgs/{self.org['login']}/actions/runner-groups"
        if path == group and request.method == "GET":
            return web.json_response(
                {
                    "total_count": int(bool(self.group)),
                    "runner_groups": [self.group] if self.group else [],
                }
            )
        if path == group and request.method == "POST":
            self.assertIsNone(self.group)
            self.group = dict(
                await request.json(),
                id=9,
                default=False,
                inherited=False,
                restricted_to_workflows=False,
            )
            if self.lose_creation:
                self.lose_creation = False
                return web.Response(status=503)
            return web.json_response(self.group, status=201)
        if path == group + "/9":
            return web.json_response(self.group)
        if path == group + "/9/repositories":
            return web.json_response(
                {
                    "total_count": len(self.members),
                    "repositories": [
                        self.repos.get(
                            i, {"id": i, "full_name": f"Private-Org/repo-{i}"}
                        )
                        for i in self.members
                    ],
                }
            )
        if path.startswith(group + "/9/repositories/"):
            rid = int(path.split("/")[-1])
            self.writes.append((request.method, rid))
            if request.method == "PUT":
                self.members.add(rid)
            else:
                self.assertEqual(request.method, "DELETE")
                self.members.remove(rid)
            if self.fail_after_write:
                self.fail_after_write = False
                return web.Response(status=503)
            return web.Response(status=204)
        self.fail(path)

    def row(self, rid):
        return next(
            row for row in self.access.snapshot()["repositories"] if row["id"] == rid
        )

    async def test_fresh_concurrent_external_changes_and_conflicts(self):
        await self.access.refresh()
        self.assertEqual(len(self.access.snapshot()["repositories"]), 102)
        self.assertFalse(self.members)
        await asyncio.gather(self.access.add(5, 0), self.access.add(102, 0))
        await self.access.add(5, 0)
        self.assertEqual(self.members, {5, 102})
        with self.assertRaisesRegex(AccessError, "Refresh"):
            await self.access.remove(5, 0)
        self.members.discard(5)
        self.repos[102]["full_name"] = "Private-Org/renamed"
        await self.access.refresh()
        self.assertFalse(self.row(5)["effective"])
        self.assertTrue(self.row(5)["desired"])
        self.assertEqual(self.row(102)["full_name"], "Private-Org/renamed")
        await self.access.remove(102, self.row(102)["revision"])
        self.assertFalse(self.members)
        self.assertEqual(self.writes, [("PUT", 5), ("PUT", 102), ("DELETE", 102)])

    async def test_restart_after_lost_operator_grant(self):
        await self.access.refresh()
        self.fail_after_write = True
        with self.assertRaisesRegex(AccessError, "503"):
            await self.access.add(73, self.row(73)["revision"])
        self.assertTrue(self.row(73)["pending"])
        group = self.group.copy()
        self.reopen()
        await self.access.refresh()
        self.assertEqual(self.members, {73})
        self.assertEqual(self.writes, [("PUT", 73)])
        self.assertEqual(self.group, group)
        self.assertFalse(self.row(73)["pending"])

    async def test_existing_database_requires_explicit_repository_selection(self):
        self.config["github_url"] = "https://github.com/Different-Owner/repo-73"
        await self.access.refresh()
        self.assertEqual(self.members, set())
        self.members.update({3, 5})
        await self.access.refresh()
        group = self.group.copy()
        with self.db:
            self.db.execute(
                "ALTER TABLE fleet_binding ADD COLUMN legacy_repository_id INTEGER"
            )
            self.db.execute(
                "ALTER TABLE fleet_binding ADD COLUMN legacy_seeded INTEGER NOT NULL DEFAULT 0"
            )
            self.db.execute("UPDATE fleet_binding SET legacy_repository_id=73")
            # Repository 73 was automatically selected by the previous image.
            # Repository 81 has a pending change explicitly requested in the UI.
            self.db.execute(
                "UPDATE fleet_repositories SET desired=1,pending=1 WHERE id IN (73,81)"
            )
        self.reopen()
        await self.access.refresh()
        self.assertEqual(self.group, group)
        self.assertEqual(self.members, {3, 5, 81})
        self.assertEqual(self.writes, [("PUT", 81)])
        self.assertIsNone(self.row(73)["desired"])
        self.assertFalse(self.row(73)["pending"])
        self.assertNotIn("legacy_repository_id", self.access.binding)
        self.assertNotIn("legacy_seeded", self.access.binding)
        self.reopen()
        await self.access.refresh()
        self.assertEqual(self.writes, [("PUT", 81)])

    async def test_partial_reads_permissions_rate_limit_and_policy(self):
        await self.access.refresh()
        await self.access.add(2, 0)
        self.fail_page = True
        self.members.clear()
        with self.assertRaisesRegex(AccessError, "503"):
            await self.access.refresh()
        self.assertTrue(self.row(2)["effective"])
        self.fail_page = False
        self.permissions["organization_self_hosted_runners"] = "read"
        with self.assertRaisesRegex(AccessError, "approve"):
            await self.access.add(1, 0)
        self.permissions["organization_self_hosted_runners"] = "write"
        self.rate_limit = True
        with self.assertRaisesRegex(AccessError, "Retry in"):
            await self.access.refresh()
        self.rate_limit = False
        with self.assertRaisesRegex(AccessError, "rate limit"):
            await self.access.refresh()
        self.access.api.retry_at = 0
        self.expire = True
        self.group["inherited"] = True
        with self.assertRaisesRegex(AccessError, "policy"):
            await self.access.add(1, 0)
        self.assertEqual(self.tokens, 2)
        self.assertFalse(self.members)

    async def test_lost_create_and_lost_remove_reconciled_on_reopen(self):
        self.lose_creation = True
        with self.assertRaisesRegex(AccessError, "503"):
            await self.access.refresh()
        saved_name = self.access.binding["group_name"]
        self.assertIsNone(self.access.binding["group_id"])
        self.reopen()
        await self.access.refresh()
        self.assertEqual(self.group["name"], saved_name)
        await self.access.add(8, 0)
        self.fail_after_write = True
        with self.assertRaisesRegex(AccessError, "503"):
            await self.access.remove(8, self.row(8)["revision"])
        await self.access.add(2, 0)
        self.reopen()
        await self.access.refresh()
        self.assertFalse(self.row(8)["pending"])
        self.assertFalse(self.row(8)["effective"])
        self.assertTrue(self.row(2)["effective"])
        self.assertEqual(self.writes, [("PUT", 8), ("DELETE", 8), ("PUT", 2)])

    async def test_installation_mismatch_or_restricted_group_stops_preparation(self):
        self.config["organization_id"] = self.org["id"] + 1
        with self.assertRaisesRegex(AccessError, "configured organization"):
            await self.access.refresh()
        self.assertIsNone(self.group)
        del self.config["organization_id"]
        await self.access.refresh()
        self.assertTrue(self.access.ready)
        self.group["restricted_to_workflows"] = True
        with self.assertRaisesRegex(AccessError, "restricts"):
            await self.access.add(1, 0)
        self.assertFalse(self.access.ready)
        self.assertFalse(self.writes)

    async def test_revocation_after_loss_of_visibility(self):
        await self.access.refresh()
        await self.access.add(8, 0)
        del self.repos[8]
        self.repos[1]["private"] = False
        self.repos[2]["archived"] = True
        await self.access.refresh()
        self.assertFalse(self.access.ready)
        self.assertTrue(self.row(8)["effective"])
        self.assertIn("assignments are paused", self.access.snapshot()["error"])
        for rid in (1, 2, 8):
            self.assertFalse(self.row(rid)["eligible"])
            with self.assertRaises(AccessError):
                await self.access.add(rid, self.row(rid)["revision"])
        await self.access.remove(8, self.row(8)["revision"])
        self.assertFalse(self.members)
        self.assertTrue(self.access.ready)
