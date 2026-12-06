import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

from inventory import Inventory
from placement import POOLS, Placement

STATS = {
    "totalAssignedJobs": 0,
    "totalAcquiredJobs": 0,
    "totalAvailableJobs": 0,
    "totalRunningJobs": 0,
    "totalRegisteredRunners": 0,
}


class PlacementTests(unittest.IsolatedAsyncioTestCase):
    def open(self, config):
        store = Inventory(self.path, {"host": {"pool": POOLS[0], "slots": 2}})
        self.addCleanup(store.db.close)
        return Placement(store, self.access, None, config, None)

    async def asyncSetUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "db"
        self.access = SimpleNamespace(
            ready=True,
            error="",
            binding={
                "group_id": 12,
                "organization": "example",
                "group_name": "Native CI 321",
            },
            api=SimpleNamespace(
                pages=AsyncMock(
                    side_effect=lambda path, field: (
                        {12: {"name": "Native CI 321"}}
                        if field == "runner_groups"
                        else {}
                    )
                )
            ),
        )

    def client(self):
        return SimpleNamespace(
            verify_org_group=AsyncMock(),
            lookup_group=AsyncMock(),
            runtime_group_id=45,
            resolve=AsyncMock(return_value={"id": 77}),
            admin=AsyncMock(return_value={"count": 0, "value": []}),
            session=None,
        )

    async def test_preexisting_config_state_and_lease_can_only_open_organization_listener(
        self,
    ):
        store = Inventory(self.path, {"host": {"pool": POOLS[0], "slots": 2}})
        pool = POOLS[0]
        store.db.executescript("""
        CREATE TABLE placement(pool TEXT,active TEXT,desired TEXT,parking INTEGER);
        CREATE TABLE placement_sets(pool TEXT,scope TEXT,target TEXT,group_id INTEGER,set_id INTEGER);
        INSERT INTO placement VALUES('ospl-macos-arm64','legacy','legacy',0);
        INSERT INTO placement_sets VALUES('ospl-macos-arm64','legacy','https://github.com/example/old',1,2);
        UPDATE slots SET lease='busy' WHERE slot=1;
        """)
        store.db.close()
        cfg = {"github_url": "https://github.com/example/old"}
        p = self.open(cfg)
        client = self.client()
        p.consume = AsyncMock(side_effect=asyncio.CancelledError)
        with (
            patch("placement.ScaleSet", return_value=client) as constructor,
            self.assertRaises(asyncio.CancelledError),
        ):
            await p.serve(pool)
        constructor.assert_called_once_with(None, cfg, None, pool, "example", 12)
        client.verify_org_group.assert_awaited_once_with("Native CI 321")
        client.resolve.assert_awaited_once_with(None)
        self.assertEqual(p.snapshot()[0]["group_id"], 12)
        reopened = self.open(cfg)
        self.assertEqual(
            reopened.store.db.execute(
                "SELECT lease FROM slots WHERE slot=1"
            ).fetchone()[0],
            "busy",
        )
        reopened.store.db.execute(
            "INSERT INTO acquisitions VALUES(?,?,?,?,?,?)",
            ("https://github.com/example", 77, 89, "example/project", "acquired", 1),
        )
        await reopened.resolve(
            client, pool, dict(self.access.binding, organization="renamed")
        )
        client.resolve.assert_awaited_with(77)
        self.assertEqual(reopened.requests("example/project")[0]["request"], 89)

    async def test_group_or_label_conflict_prevents_registration(self):
        p = self.open({})
        client = self.client()
        client.lookup_group.return_value = {"id": 89}
        self.access.api.pages.side_effect = None
        self.access.api.pages.return_value = {
            12: {"name": "Native CI 321"},
            6: {"name": "Another group"},
        }
        client.admin.side_effect = [
            {"count": 0, "value": []},
            {
                "count": 1,
                "value": [{"id": 1, "name": "other", "labels": [{"name": POOLS[0]}]}],
            },
        ]
        with self.assertRaisesRegex(ValueError, "group 6"):
            await p.resolve(client, POOLS[0], self.access.binding)
        self.assertEqual(client.admin.await_args.kwargs["query"]["runnerGroupId"], "89")
        client.resolve.assert_not_awaited()
        self.assertNotIn("set_id", p.snapshot()[0])

    async def test_permission_failure_cannot_open_another_listener(self):
        p = self.open({"github_url": "https://github.com/example/old"})
        self.access.ready = False
        self.access.error = "Installation permissions pending"
        with (
            patch("placement.asyncio.sleep", side_effect=asyncio.CancelledError),
            patch("placement.ScaleSet") as client,
            self.assertRaises(asyncio.CancelledError),
        ):
            await p.serve(POOLS[0])
        client.assert_not_called()
        self.assertIn("permissions", p.snapshot()[0]["error"])

    async def test_acquisitions_and_assigned_hosts_use_one_slot_budget(self):
        p = self.open({"github_url": "https://github.com/example/old"})
        pool = POOLS[0]
        store = p.store
        stats = {**STATS, "totalAssignedJobs": 2, "totalAcquiredJobs": 2}
        target = "https://github.com/example"
        client = Mock()
        store.db.execute(
            "INSERT INTO organization_pools VALUES(?,?,?,?)", (pool, target, 12, 7)
        )
        client.open = AsyncMock(return_value=stats)
        client.admin = AsyncMock(return_value={"statistics": stats})

        async def consume(capacity, record, journal, *, accepting):
            jobs = [
                {
                    "messageType": "JobAvailable",
                    "runnerRequestId": i,
                    "ownerName": "example",
                    "repositoryName": repo,
                }
                for i, repo in enumerate(("first", "second"), 1)
            ]
            journal(jobs, [1, 2], None)
            journal(jobs, [1, 2], [1, 2])
            record(pool, jobs, stats)
            self.assertEqual(p.requests("example/second")[0]["state"], "acquired")
            now = int(time.time())
            leases = []
            for slot in (1, 2):
                assignment = store.reserve(
                    "host", {"slot": slot, "available": True}, now
                )
                self.assertIs(assignment[0], client)
                leases.append(assignment[1])
                self.assertIsNone(
                    store.reserve("host", {"slot": slot, "active": leases[-1]}, now)
                )
            self.assertNotEqual(*leases)
            self.assertEqual(capacity(), 2)
            self.assertTrue(accepting())
            self.access.ready = False
            self.assertFalse(accepting())

            # A completion may report only the actual runner identity. It
            # still releases the lease after post-actions without a fake ID.
            completion = {"messageType": "JobCompleted", "runnerName": leases[0]}
            journal([jobs[0], completion], [1], [1])
            record(pool, [completion], stats)
            self.assertTrue(
                store.db.execute(
                    "SELECT finishing FROM slots WHERE lease=?", (leases[0],)
                ).fetchone()[0]
            )
            self.assertEqual(
                store.db.execute("SELECT count(*) FROM acquisitions").fetchone()[0], 2
            )

        client.consume = consume
        await p.consume(client, {"id": 7}, pool, target)
        self.assertEqual(p.requests("example/first")[0]["state"], "acquired")
