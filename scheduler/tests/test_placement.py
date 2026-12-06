import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
            refresh=AsyncMock(),
            binding={"group_id": 12, "legacy_repository_id": 42, "legacy_seeded": True},
            snapshot=lambda: {
                "repositories": [{"id": 42, "eligible": True, "effective": True}]
            },
        )

    async def test_restart_with_legacy_reservation_and_drain_in_progress(self):
        config = {"github_url": "https://github.com/example/old"}
        placement = self.open(config)
        pool = POOLS[0]
        placement.prepare_organization = AsyncMock()
        with placement.store.db:
            placement.store.db.execute("UPDATE slots SET lease='existing' WHERE slot=1")
        await placement.request(pool, "organization", "legacy")
        placement.prepare_organization.assert_awaited_once_with(pool)
        reopened = self.open(config)
        self.assertEqual(reopened.state(pool)["active"], "legacy")
        self.assertEqual(reopened.state(pool)["desired"], "organization")
        self.assertFalse(reopened.empty(STATS, pool))
        with reopened.store.db:
            reopened.store.db.execute("UPDATE slots SET lease=''")
        for key in STATS:
            self.assertFalse(reopened.empty({**STATS, key: 1}, pool))
        self.assertTrue(reopened.empty(STATS, pool))

    async def test_preflight_failure_preserves_active_and_requested_scope(self):
        placement = self.open({"github_url": "https://github.com/example/old"})
        placement.prepare_organization = AsyncMock(
            side_effect=ValueError("duplicate pool")
        )
        with self.assertRaisesRegex(ValueError, "duplicate"):
            await placement.request(POOLS[1], "organization", "legacy")
        self.assertEqual(placement.state(POOLS[1])["desired"], "legacy")

    async def test_static_installation_without_legacy_target(self):
        placement = self.open({})
        self.assertEqual(placement.state(POOLS[0])["active"], "organization")
        with self.assertRaises(ValueError):
            await placement.request(POOLS[0], "legacy", "organization")

    async def test_acquisitions_and_assigned_hosts_use_one_slot_budget(self):
        from unittest.mock import Mock

        p = self.open({"github_url": "https://github.com/example/old"})
        pool = POOLS[0]
        store = p.store
        stats = {**STATS, "totalAssignedJobs": 2, "totalAcquiredJobs": 2}
        target = "https://github.com/example"
        client = Mock()
        client.rename = AsyncMock()
        client.open = AsyncMock(return_value=stats)
        client.admin = AsyncMock(return_value={"statistics": stats})

        async def consume(capacity, record, journal, draining, drained):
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
            self.assertFalse(drained())

        client.consume = consume
        await p.consume(client, {"id": 7}, pool, "organization", target)
        self.assertEqual(p.requests("example/first")[0]["state"], "acquired")

    async def test_rollback_uses_original_repository_registration_without_group_write(
        self,
    ):
        from unittest.mock import patch

        p = self.open({"github_url": "https://github.com/example/original"})
        pool = POOLS[0]
        api = SimpleNamespace(
            installation_id=71,
            app=AsyncMock(
                return_value={"id": 71, "account": {"type": "Organization", "id": 54}}
            ),
            installed=AsyncMock(
                return_value={
                    "id": 42,
                    "owner": {"id": 54},
                    "private": True,
                    "archived": False,
                }
            ),
        )
        self.access.api = api
        self.access.ready = False
        self.access.binding.update(installation_id=71, organization_id=54)
        with p.store.db:
            p.store.db.execute(
                "UPDATE placement SET active='organization', desired='organization' WHERE pool=?",
                (pool,),
            )
            p.store.db.execute(
                "INSERT INTO placement_sets VALUES(?,?,?,?,?)",
                (pool, "legacy", p.config["github_url"], 7, 18),
            )
        with patch("placement.ScaleSet") as scale:
            scale.return_value.resolve = AsyncMock()
            await p.request(pool, "legacy", "organization")
            scale.return_value.resolve.assert_awaited_once_with(18)
            self.access.refresh.assert_not_awaited()
            self.assertEqual(p.state(pool)["desired"], "legacy")
            api.installed.return_value["id"] = 99
            with self.assertRaisesRegex(ValueError, "verified eligible"):
                await p.verify_legacy(pool)

    async def test_parked_set_restart_with_late_assignment(self):
        from unittest.mock import Mock

        cfg = {"github_url": "https://github.com/example/old"}
        p = self.open(cfg)
        pool = POOLS[0]
        with p.store.db:
            p.store.db.execute(
                "UPDATE placement SET desired='organization',parking=1 WHERE pool=?",
                (pool,),
            )
        client = Mock()
        client.rename = AsyncMock()
        client.path = "set/8"
        parked = {
            "id": 8,
            "name": pool + "-parked-8",
            "statistics": {**STATS, "totalAcquiredJobs": 1},
        }
        client.admin = AsyncMock(return_value=parked)
        self.assertFalse(
            await p.park(
                client, {"id": 8, "name": pool, "statistics": STATS}, pool, "legacy"
            )
        )
        self.assertEqual(p.state(pool)["active"], "legacy")
        reopened = self.open(cfg)
        self.assertFalse(await reopened.park(client, parked, pool, "legacy"))
        self.assertEqual(reopened.state(pool)["parking"], 1)
        parked["statistics"] = STATS
        self.assertTrue(await reopened.park(client, parked, pool, "legacy"))
        self.assertEqual(reopened.state(pool)["active"], "organization")

    async def test_migration_ingests_earlier_requests_and_unseen_assignments(self):
        from unittest.mock import Mock

        cfg = {"github_url": "https://github.com/example/old"}
        p = self.open(cfg)
        pool = POOLS[0]
        stats = {**STATS, "totalAssignedJobs": 2, "totalRunningJobs": 1}
        job = {
            "messageType": "JobAvailable",
            "runnerRequestId": 91,
            "jobDisplayName": "old",
            "repositoryName": "old",
            "ownerName": "example",
        }
        p.store.record(pool, [job], None)
        reopened = self.open(cfg)
        client = Mock()
        client.rename = AsyncMock()
        client.open = AsyncMock(return_value=stats)
        client.admin = AsyncMock(return_value={"statistics": stats})

        async def consume(capacity, record, journal, draining, drained):
            self.assertEqual(
                reopened.requests("example/old")[0]["state"],
                "available (acquisition unknown)",
            )
            record(
                pool, [dict(job, runnerRequestId=92, messageType="JobStarted")], stats
            )
            record(
                pool, [dict(job, runnerRequestId=92, messageType="JobAssigned")], stats
            )

        client.consume = consume
        await reopened.consume(client, {"id": 7}, pool, "legacy", cfg["github_url"])
        self.assertEqual(
            {row["state"] for row in reopened.requests("example/old")},
            {"available (acquisition unknown)", "JobStarted"},
        )

    async def test_operator_can_cancel_parked_drain_with_unavailable_destination(self):
        p = self.open({"github_url": "https://github.com/example/old"})
        pool = POOLS[1]
        with p.store.db:
            p.store.db.execute(
                "UPDATE placement SET active='organization',desired='legacy',parking=1 WHERE pool=?",
                (pool,),
            )
        self.access.ready = False
        await p.request(pool, "organization", "legacy")
        self.assertEqual(p.state(pool)["desired"], "organization")
        self.assertFalse(p.state(pool)["parking"])
        self.access.refresh.assert_not_awaited()

    async def test_snapshot_maps_request_counts_to_active_set(self):
        p = self.open({"github_url": "https://github.com/example/old"})
        pool = POOLS[0]
        with p.store.db:
            p.store.db.execute(
                "INSERT INTO placement_sets VALUES(?,?,?,?,?)",
                (pool, "legacy", p.config["github_url"], 73, 9),
            )
            p.store.db.executemany(
                "INSERT INTO acquisitions VALUES(?,?,?,?,?,?)",
                [
                    (p.config["github_url"], set_id, request, "example/old", state, 2)
                    for request, (set_id, state) in enumerate(
                        [
                            (9, "available"),
                            (9, "unconfirmed"),
                            (9, "acquired"),
                            (9, "JobAssigned"),
                            (9, "JobStarted"),
                            (9, "released"),
                            (10, "acquired"),
                        ],
                        1,
                    )
                ],
            )
        row = next(row for row in p.snapshot() if row["pool"] == pool)
        self.assertEqual(
            (row["set_id"], row["group_id"], row["target"]),
            (9, 73, p.config["github_url"]),
        )
        for name in (
            "available_requests",
            "unconfirmed_requests",
            "acquired_requests",
            "assigned_requests",
            "running_requests",
        ):
            self.assertEqual(row[name], 1)
