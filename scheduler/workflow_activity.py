"""Read dashboard job activity from the GitHub App installation."""

import asyncio
import logging
import time
from datetime import UTC, datetime, timedelta

import aiohttp
from scaleset import API, GitHubInstallation, RequestFailed

logger = logging.getLogger(__name__)
FAILURES = (aiohttp.ClientError, TimeoutError, RequestFailed)
OPEN_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")


class WorkflowActivity(GitHubInstallation):
    def __init__(self, http, config, key):
        super().__init__(http, config, key)
        self.repositories = {}
        self.errors = {}
        self.loading = True
        self.auth = ""
        self.token_until = 0
        self.parallel = asyncio.Semaphore(4)

    async def pages(self, url, field, **params):
        page = 1
        while True:
            response = await self.request(
                "GET", url, self.auth, params={**params, "per_page": 100, "page": page}
            )
            items = response[field]
            for item in items:
                yield item
            if len(items) < 100:
                return
            page += 1

    async def repository(self, repo, deep):
        async with self.parallel:
            runs_url = API / "repos" / repo / "actions/runs"
            now = datetime.now(UTC)
            cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            previous = self.repositories.get(repo, {})
            # Scan all newly created runs, including runs that finished between polls.
            threshold = cutoff if deep else previous.get("since", cutoff)
            runs = {}
            async for run in self.pages(runs_url, "workflow_runs"):
                if run["created_at"] < threshold:
                    break
                runs[run["id"]] = run
            if deep:
                # An old run or a rerun can still own jobs beyond the history window.
                for status in OPEN_STATUSES:
                    async for run in self.pages(
                        runs_url, "workflow_runs", status=status
                    ):
                        runs[run["id"]] = run
            for rid in previous.get("open", {}):
                if rid not in runs:
                    try:
                        runs[rid] = await self.request(
                            "GET", runs_url / str(rid), self.auth
                        )
                    except RequestFailed as exc:
                        if exc.status != 404:
                            raise
            completed = {
                j["id"]: j for j in previous.get("recent", []) if j["time"] >= cutoff
            }
            versions = {
                rid: stamp
                for rid, stamp in previous.get("versions", {}).items()
                if stamp >= cutoff
            }
            opened = {}
            for run in sorted(
                runs.values(), key=lambda r: r["updated_at"], reverse=True
            ):
                rid = run["id"]
                done = run["status"] == "completed"
                if done and (
                    versions.get(rid) == run["updated_at"] or run["updated_at"] < cutoff
                ):
                    continue
                if (
                    done
                    and len(completed) >= 25
                    and run["updated_at"] < min(j["time"] for j in completed.values())
                ):
                    continue
                live = []
                async for job in self.pages(
                    runs_url / str(rid) / "jobs", "jobs", filter="all"
                ):
                    status = job["status"]
                    row = {
                        "id": job["id"],
                        "name": job["name"],
                        "url": job["html_url"],
                        "repo": repo,
                        "runner": job.get("runner_name") or "",
                        "pool": ", ".join(job.get("labels", [])),
                        "state": job.get("conclusion") or status,
                        "time": job.get("completed_at")
                        or job.get("started_at")
                        or run["created_at"],
                    }
                    if status == "completed" and row["time"] >= cutoff:
                        completed[row["id"]] = row
                    elif status in ("queued", "in_progress"):
                        live.append(row)
                if done:
                    versions[rid] = run["updated_at"]
                else:
                    opened[rid] = live
                if len(completed) > 25:
                    completed = {
                        j["id"]: j
                        for j in sorted(completed.values(), key=order, reverse=True)[
                            :25
                        ]
                    }
            self.repositories[repo] = {
                "recent": list(completed.values()),
                "open": opened,
                "versions": versions,
                "since": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            }

    async def refresh(self, deep):
        if time.monotonic() >= self.token_until:
            self.auth = "Bearer " + await self.installation_token()
            self.token_until = time.monotonic() + 3000
        parts = self.target_parts()
        if len(parts) == 2:
            repos = ["/".join(parts)]
        else:
            repos = [
                r["full_name"]
                async for r in self.pages(
                    API / "installation/repositories", "repositories"
                )
                if r["owner"]["login"].casefold() == parts[0].casefold()
            ]
        for removed in self.repositories.keys() - set(repos):
            del self.repositories[removed]
        results = await asyncio.gather(
            *(self.repository(r, deep or r not in self.repositories) for r in repos),
            return_exceptions=True,
        )
        self.errors = {}
        for repo, result in zip(repos, results, strict=True):
            if isinstance(result, Exception):
                self.errors[repo] = self.error(result)
        self.loading = False

    def error(self, exc):
        if isinstance(exc, RequestFailed) and exc.status == 401:
            self.token_until = 0
        if isinstance(exc, RequestFailed) and exc.status == 403:
            return "GitHub denied access. Check Actions read permission, installation approval, and the API rate limit."
        return str(exc) if isinstance(exc, RequestFailed) else type(exc).__name__

    async def listen(self):
        next_scan = 0
        while True:
            try:
                deep = time.monotonic() >= next_scan
                await self.refresh(deep)
                if deep:
                    next_scan = time.monotonic() + 300
            except FAILURES as exc:
                self.errors = {"GitHub": self.error(exc)}
                self.loading = False
            await asyncio.sleep(60 if self.errors else 30)

    def snapshot(self, slots):
        locations = {
            s["lease"]: f"{s['host']} / slot {s['slot']}" for s in slots if s["lease"]
        }
        groups = {"queue": [], "active": [], "recent": []}
        for data in self.repositories.values():
            groups["recent"].extend(data["recent"])
            for jobs in data["open"].values():
                for job in jobs:
                    if job["state"] == "queued":
                        groups["queue"].append(job)
                    else:
                        runner = job["runner"]
                        if runner in locations:
                            runner = f"{locations[runner]} ({runner})"
                        groups["active"].append(
                            dict(job, runner=runner or "Awaiting runner assignment")
                        )
        for name, jobs in groups.items():
            jobs.sort(key=order, reverse=name == "recent")
        groups["recent"] = groups["recent"][:25]
        return {
            **groups,
            "activity_errors": self.errors,
            "activity_loading": self.loading,
        }


def order(job):
    return job["time"], job["id"]
