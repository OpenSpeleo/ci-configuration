import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from inventory import Inventory

POOL = "ospl-macos-arm64"


class InventoryTests(unittest.TestCase):
    def test_windows_machine_identity_is_bound_to_one_host(self):
        pool = "ospl-windows-x64"
        machine = "win:" + "a" * 64
        self.store.configure("win-one", pool, 2, claim="first", machine=machine)
        with self.assertRaisesRegex(ValueError, "win-one"):
            self.store.configure("duplicate", pool, 2, claim="other", machine=machine)
        self.assertNotIn("duplicate", self.store.hosts)
        with self.assertRaisesRegex(ValueError, "Invalid machine identifier"):
            self.store.configure(
                "wrong-platform", pool, 2, claim="third", machine="a" * 64
            )

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "scheduler.db"
        self.hosts = {h: {"pool": POOL, "slots": 2} for h in ("m1", "m2")}
        self.store = Inventory(self.path, self.hosts)
        self.addCleanup(self.store.db.close)
        self.now = int(time.time())
        for h in self.hosts:
            for slot in (1, 2):
                self.poll(h, slot)
        self.store.clients[POOL] = object()
        self.stats = {
            "totalAvailableJobs": 0,
            "totalAssignedJobs": 2,
            "totalRunningJobs": 0,
        }
        self.store.record(POOL, [], self.stats)

    def poll(self, host, slot=1, **extra):
        return self.store.reserve(
            host, {"slot": slot, "available": True, **extra}, self.now
        )

    def test_burst_balance_and_deduplication(self):
        self.assertTrue(self.store.ready())
        self.assertIsNone(self.poll("m1", 2))
        _, lease = self.poll("m1")
        self.assertIsNone(self.poll("m1", 2))
        self.assertIsNotNone(self.poll("m2"))
        self.assertIsNone(self.poll("m1"))
        self.assertIsNone(self.poll("m1", active=lease))
        with self.assertRaises(ValueError):
            self.poll("m1", active="wrong lease")

    def test_force_update_replaces_busy_slots_after_owning_the_update(self):
        _, lease = self.poll("m1")
        self.poll("m1", active=lease)
        with self.assertRaisesRegex(ValueError, "has a job"):
            self.store.begin_update("m1", "owner", self.now)
        self.store.begin_update("m1", "owner", self.now, force=True)
        with self.assertRaisesRegex(ValueError, "already running"):
            self.store.begin_update("m1", "other", self.now, force=True)
        self.assertIsNone(self.poll("m1", 2))
        self.store.confirm_update("m1", "a" * 64, "owner", self.now, force=True)
        self.store.end_update("m1", "owner")
        self.assertEqual(
            self.store.db.execute(
                "SELECT lease FROM slots WHERE host='m1' AND slot=1"
            ).fetchone()[0],
            "",
        )

    def test_all_slots_busy_until_one_finishes(self):
        self.store.record(POOL, [], {**self.stats, "totalAssignedJobs": 5})
        occupied = {}
        for host, slot in (("m1", 1), ("m2", 1), ("m1", 2), ("m2", 2)):
            _, lease = self.poll(host, slot)
            occupied[host, slot] = lease
        for (host, slot), lease in occupied.items():
            self.assertIsNone(self.poll(host, slot, active=lease))
        self.assertIsNotNone(self.poll("m2", 2, finished=occupied["m2", 2]))

    def test_connected_machines_count_live_slots(self):
        _, lease = self.poll("m1")
        self.poll("m1", active=lease)
        idle = {
            "last_seen": self.now,
            "name": "m1",
            "workers": 2,
            "capacity": 2,
            "commits": [""],
        }
        self.assertEqual(self.store.snapshot()["machines"][0], idle)
        self.now += 25
        self.poll("m1", active=lease)
        with patch("inventory.time.time", return_value=self.now + 6):
            self.assertEqual(
                self.store.snapshot()["machines"],
                [
                    {**idle, "last_seen": self.now, "workers": 1},
                    {**idle, "name": "m2", "workers": 0},
                ],
            )
        with patch("inventory.time.time", return_value=self.now + 31):
            self.assertEqual(
                [m["workers"] for m in self.store.snapshot()["machines"]], [0, 0]
            )

    def test_dashboard_tracks_commits_of_live_slots(self):
        self.poll("m1", commit="a" * 40)
        self.assertEqual(
            self.store.snapshot()["machines"][0]["commits"], ["", "a" * 40]
        )
        self.poll("m1", 2, commit="b" * 40)
        self.assertEqual(
            self.store.snapshot()["machines"][0]["commits"], ["a" * 40, "b" * 40]
        )
        self.poll("m1", commit="b" * 40)
        self.assertEqual(self.store.snapshot()["machines"][0]["commits"], ["b" * 40])

    def test_restart_keeps_reservations_and_history(self):
        _, lease = self.poll("m1")
        self.stats["totalRunningJobs"] = 1
        event = {
            "messageType": "JobStarted",
            "runnerRequestId": 23,
            "jobDisplayName": "Test <models>",
            "runnerName": lease,
            "ownerName": "example",
            "repositoryName": "repo",
            "workflowRunId": 60,
        }
        self.store.record(POOL, [event, event], self.stats)
        v = self.store.snapshot()
        self.assertEqual(v["pools"][0]["queued"], 1)
        self.stats["totalRunningJobs"] = 0
        self.store.record(
            POOL,
            [{**event, "messageType": "JobCompleted", "result": "success"}, event],
            self.stats,
        )
        reopened = Inventory(self.path, self.hosts)
        self.addCleanup(reopened.db.close)
        self.assertFalse(reopened.ready())
        self.assertEqual(
            reopened.db.execute("SELECT result FROM jobs WHERE request=23").fetchone()[
                0
            ],
            "success",
        )
        self.assertEqual(
            reopened.db.execute(
                "SELECT lease FROM slots WHERE host='m1' AND slot=1"
            ).fetchone()[0],
            lease,
        )
        self.assertIsNone(
            reopened.reserve("m1", {"slot": 1, "finished": lease}, self.now)
        )
        self.assertEqual(
            reopened.db.execute(
                "SELECT lease FROM slots WHERE host='m1' AND slot=1"
            ).fetchone()[0],
            "",
        )
