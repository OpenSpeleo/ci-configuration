import asyncio
import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from scaleset import RequestFailed
from workflow_activity import WorkflowActivity


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_rate_limit_defers_new_job_requests(self):
        feed = WorkflowActivity(None, {}, None, lambda: "org")
        feed.request = AsyncMock()
        self.assertIn("120", feed.error(RequestFailed(429, 120)))
        with self.assertRaises(RequestFailed):
            await feed.read_jobs("org/repo", 42, "")
        feed.request.assert_not_awaited()

    async def test_github_jobs_paginate_and_preserve_outcomes_and_assignment(self):
        feed = WorkflowActivity(None, {}, None, lambda: "org")
        feed.installation_token = AsyncMock(return_value="token")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        run = {"id": 123, "status": "in_progress", "created_at": now, "updated_at": now}

        def job(i, status, conclusion=None):
            return {
                "id": i,
                "name": f"job-{i}",
                "status": status,
                "conclusion": conclusion,
                "runner_name": "worker-lease" if status == "in_progress" else None,
                "labels": ["macos"],
                "html_url": f"https://github.com/org/repo/actions/runs/123/job/{i}",
                "completed_at": now if conclusion else None,
            }

        jobs = [job(i, "queued") for i in range(105)] + [
            job(105, "in_progress"),
            job(106, "completed", "success"),
            job(107, "completed", "failure"),
            job(108, "completed", "skipped"),
        ]

        async def api(method, url, auth, params):
            if url.path == "/installation/repositories":
                return {
                    "repositories": [
                        {"full_name": "org/repo", "owner": {"login": "org"}}
                    ]
                }
            if url.path.endswith("/runs"):
                return {
                    "workflow_runs": [run]
                    if params.get("status", run["status"]) == run["status"]
                    else []
                }
            self.assertEqual(url.path, "/repos/org/repo/actions/runs/123/jobs")
            n = (params["page"] - 1) * 100
            return {"jobs": jobs[n : n + 100]}

        feed.request = api
        await feed.refresh(True)
        await feed.poll_live()
        slots = [{"host": "mac-1", "slot": 2, "lease": "worker-lease"}]
        machines = [{"name": "mac-1"}, {"name": "win-1"}]
        view = feed.snapshot(slots, machines)
        self.assertEqual([m["jobs"] for m in view["machines"]], [1, 0])
        self.assertEqual(len(view["queue"]), 105)
        self.assertEqual(view["active"][0]["runner"], "mac-1 / slot 2 (worker-lease)")
        self.assertTrue(view["queue"][0]["url"].endswith("/job/0"))
        self.assertEqual(
            {j["state"] for j in view["recent"]}, {"failure", "success", "skipped"}
        )
        jobs[0] = job(0, "in_progress")
        jobs[0]["runner_name"] = "github-hosted"
        jobs[105] = job(105, "completed", "success")
        # A live poll moves both jobs without a repository or history scan.
        await feed.poll_live()
        view = feed.snapshot(slots, machines)
        self.assertEqual(len(view["queue"]), 104)
        self.assertEqual(view["active"][0]["runner"], "github-hosted")
        self.assertEqual([m["jobs"] for m in view["machines"]], [0, 0])
        run["status"] = "completed"
        jobs[:] = [job(105, "completed", "cancelled")]
        await feed.refresh(False)
        view = feed.snapshot([])
        self.assertEqual(view["queue"], [])
        self.assertEqual(view["active"], [])
        self.assertIn("cancelled", [j["state"] for j in view["recent"]])

        async def denied(method, url, auth, params):
            if url.path == "/installation/repositories":
                return await api(method, url, auth, params)
            raise RequestFailed(403)

        feed.request = denied
        await feed.refresh(False)
        self.assertIn("Actions read", feed.snapshot([])["activity_errors"]["org/repo"])

    async def test_machine_counts_match_jobs_across_slots_and_released_leases(self):
        feed = WorkflowActivity(None, {}, None, lambda: "org")
        names = ["win-m1", "win-m2", "win-m1"]
        slots = [
            {
                "host": host,
                "slot": i,
                "lease": f"{host}-00000000-0000-4000-8000-{i:012d}",
            }
            for i, host in enumerate(names, 1)
        ]
        jobs = [
            {"state": "in_progress", "runner": s["lease"], "id": i, "time": "now"}
            for i, s in enumerate(slots)
        ]
        feed.tracked[("org/repo", 9)] = {"live": jobs, "recent": []}
        machines = [{"name": h} for h in ("mac", "win-m1", "win-m2")]
        # GitHub's third job is still running in its snapshot after the lease cleared.
        view = feed.snapshot(slots[:2], machines)
        self.assertEqual([m["jobs"] for m in view["machines"]], [0, 2, 1])
        self.assertEqual(len(view["active"]), 3)

    async def test_job_assignment_refreshes_while_history_is_loading(self):
        feed = WorkflowActivity(None, {}, None, lambda: "org")
        feed.installation_token = AsyncMock(return_value="token")
        now = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        history_started, release_history = asyncio.Event(), asyncio.Event()
        status = "queued"

        async def api(method, url, auth, params):
            if url.path == "/installation/repositories":
                return {
                    "repositories": [
                        {"full_name": "org/repo", "owner": {"login": "org"}}
                    ]
                }
            if url.path.endswith("/runs"):
                runs = [
                    {"id": i, "status": s, "created_at": now, "updated_at": now}
                    for i, s in [(1, "in_progress"), (2, "completed")]
                ]
                return {
                    "workflow_runs": [
                        r
                        for r in runs
                        if r["status"] == params.get("status", r["status"])
                    ]
                }
            if url.path.endswith("/2/jobs"):
                history_started.set()
                await release_history.wait()
                return {"jobs": []}
            return {
                "jobs": [
                    {
                        "id": 7,
                        "name": "compile",
                        "status": status,
                        "html_url": "https://github.com/org/repo/actions/runs/1/job/7",
                        "runner_name": "lease",
                    }
                ]
            }

        feed.request = api
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(feed.refresh(True))
            try:
                await asyncio.wait_for(history_started.wait(), 2)
                await feed.poll_live()
                self.assertEqual([j["id"] for j in feed.snapshot([])["queue"]], [7])
                status = "in_progress"
                await feed.poll_live()
                view = feed.snapshot(
                    [{"lease": "lease", "host": "win", "slot": 1}], [{"name": "win"}]
                )
                self.assertEqual(view["queue"], [])
                self.assertEqual(view["machines"][0]["jobs"], 1)
            finally:
                release_history.set()
