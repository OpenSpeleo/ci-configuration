import unittest
from datetime import UTC, datetime
from unittest.mock import AsyncMock

from scaleset import RequestFailed
from workflow_activity import WorkflowActivity


class ActivityTests(unittest.IsolatedAsyncioTestCase):
    async def test_github_jobs_paginate_and_preserve_outcomes_and_assignment(self):
        feed = WorkflowActivity(None, {"github_url": "https://github.com/org"}, None)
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
        view = feed.snapshot([{"host": "mac-1", "slot": 2, "lease": "worker-lease"}])
        self.assertEqual(len(view["queue"]), 105)
        self.assertEqual(view["active"][0]["runner"], "mac-1 / slot 2 (worker-lease)")
        self.assertTrue(view["queue"][0]["url"].endswith("/job/0"))
        self.assertEqual(
            {j["state"] for j in view["recent"]}, {"failure", "success", "skipped"}
        )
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
