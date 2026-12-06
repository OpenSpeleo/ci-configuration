"""Read dashboard job activity from the GitHub App installation."""

import asyncio
import logging
import re
import time
from collections import Counter
from datetime import UTC, datetime, timedelta

import aiohttp
from scaleset import API, GitHubInstallation, RequestFailed

logger = logging.getLogger(__name__)
FAILURES = (aiohttp.ClientError, TimeoutError, RequestFailed)
OPEN_STATUSES = ("queued", "in_progress", "waiting", "pending", "requested")


class WorkflowActivity(GitHubInstallation):
    def __init__(self, http, config, key):
        super().__init__(http, config, key)
        self.organization = None
        self.repositories = {}
        self.errors = {}
        self.loading = True
        self.auth = ""
        self.token_until = 0
        self.retry_at = 0
        self.tracked = {}
        self.live_errors = {}
        self.wake = asyncio.Event()
        self.parallel = asyncio.Semaphore(4)
        self.discovery = asyncio.Semaphore(4)

    async def pages(self, url, field, **params):
        page = 1
        while True:
            if self.retry_at > time.monotonic():
                raise RequestFailed(429, int(self.retry_at - time.monotonic()) + 1)
            response = await self.request(
                "GET", url, self.auth, params={**params, "per_page": 100, "page": page}
            )
            if response is None:
                raise RequestFailed(202)
            items = response[field]
            for item in items:
                yield item
            if len(items) < 100:
                return
            page += 1

    async def read_jobs(self, repo, rid, created_at):
        url = API / "repos" / repo / "actions/runs" / str(rid) / "jobs"
        live = []
        completed = []
        async for job in self.pages(url, "jobs", filter="all"):
            status = job["status"]
            row = {
                "id": job["id"],
                "name": job["name"],
                "url": job["html_url"],
                "repo": repo,
                "runner": job.get("runner_name") or "",
                "group": job.get("runner_group_name") or "",
                "group_id": job.get("runner_group_id"),
                "pool": ", ".join(job.get("labels", [])),
                "state": job.get("conclusion") or status,
                "time": job.get("completed_at") or job.get("started_at") or created_at,
            }
            if status == "completed":
                completed.append(row)
            elif status in ("queued", "in_progress"):
                live.append(row)
        return live, sorted(completed, key=order, reverse=True)[:25]

    def track(self, repo, run):
        key = (repo, run["id"])
        if key not in self.tracked:
            self.tracked[key] = {"created": run["created_at"], "live": [], "recent": []}
            self.wake.set()

    async def poll_live(self):
        async def poll(key, entry):
            if time.monotonic() < entry.get("retry_at", 0):
                return
            try:
                async with self.parallel:
                    live, recent = await self.read_jobs(*key, entry["created"])
            except FAILURES as exc:
                if self.tracked.get(key) is entry:
                    self.live_errors[key] = self.error(exc)
                    entry["retry_at"] = max(time.monotonic() + 60, self.retry_at)
                return
            if self.tracked.get(key) is entry:
                entry.update(live=live, recent=recent)
                self.live_errors.pop(key, None)

        await asyncio.gather(
            *(poll(key, entry) for key, entry in list(self.tracked.items()))
        )

    async def watch_jobs(self):
        while True:
            self.wake.clear()
            started = time.monotonic()
            await self.poll_live()
            # Spread requests over more time as the number of live workflows grows.
            interval = max(5, len(self.tracked) * 2)
            try:
                await asyncio.wait_for(
                    self.wake.wait(), max(0.1, interval - (time.monotonic() - started))
                )
            except TimeoutError:
                pass

    async def repository(self, repo, deep):
        async with self.discovery:
            runs_url = API / "repos" / repo / "actions/runs"
            now = datetime.now(UTC)
            cutoff = (now - timedelta(days=7)).strftime("%Y-%m-%dT%H:%M:%SZ")
            previous = self.repositories.get(repo, {})
            # Scan all newly created runs, including runs that finished between polls.
            threshold = cutoff if deep else previous.get("since", cutoff)
            runs = {}
            async for run in self.pages(runs_url, "workflow_runs"):
                if run["status"] != "completed":
                    self.track(repo, run)
                    runs[run["id"]] = run
                if run["created_at"] < threshold:
                    break
                runs[run["id"]] = run
            # Reruns keep their original creation date. Discover queued and
            # executing workflows even when they are far behind the first page.
            for status in OPEN_STATUSES if deep else ("queued", "in_progress"):
                async for run in self.pages(runs_url, "workflow_runs", status=status):
                    runs[run["id"]] = run
                    self.track(repo, run)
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
            opened = set()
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
                if not done:
                    self.track(repo, run)
                    opened.add(rid)
                    continue
                _, results = await self.read_jobs(repo, rid, run["created_at"])
                completed.update((j["id"], j) for j in results if j["time"] >= cutoff)
                versions[rid] = run["updated_at"]
                if len(completed) > 25:
                    completed = {
                        j["id"]: j
                        for j in sorted(completed.values(), key=order, reverse=True)[
                            :25
                        ]
                    }
            for key in list(self.tracked):
                if key[0] == repo and key[1] not in opened:
                    self.tracked.pop(key)
                    self.live_errors.pop(key, None)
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
        if self.organization:
            login = self.organization()
            if not login:
                return
            parts = [login]
        else:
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
            for key in [key for key in self.tracked if key[0] == removed]:
                del self.tracked[key]
                self.live_errors.pop(key, None)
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
        if isinstance(exc, RequestFailed) and exc.retry_after:
            self.retry_at = max(self.retry_at, time.monotonic() + exc.retry_after)
            return f"GitHub rate limit. Retry in {exc.retry_after} seconds."
        if isinstance(exc, RequestFailed) and exc.status == 401:
            self.token_until = 0
        if isinstance(exc, RequestFailed) and exc.status == 403:
            return "GitHub denied access. Check Actions read permission, installation approval, and the API rate limit."
        return str(exc) if isinstance(exc, RequestFailed) else type(exc).__name__

    async def discover(self):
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
            interval = max(8, 5 * len(self.repositories))
            await asyncio.sleep(
                max(60 if self.errors else interval, self.retry_at - time.monotonic())
            )

    async def listen(self):
        async with asyncio.TaskGroup() as tasks:
            tasks.create_task(self.discover())
            tasks.create_task(self.watch_jobs())

    def snapshot(self, slots, machines=()):
        locations = {s["lease"]: s for s in slots if s["lease"]}
        counts = Counter()
        hosts = {m["name"] for m in machines}
        recent = {
            j["id"]: j for data in self.repositories.values() for j in data["recent"]
        }
        groups = {"queue": [], "active": []}
        for entry in self.tracked.values():
            recent.update((j["id"], j) for j in entry["recent"])
            for job in entry["live"]:
                if job["state"] == "queued":
                    groups["queue"].append(job)
                else:
                    runner = job["runner"]
                    if slot := locations.get(runner):
                        counts[slot["host"]] += 1
                        runner = f"{slot['host']} / slot {slot['slot']} ({runner})"
                    # An assignment can outlive the local lease in GitHub’s snapshot.
                    elif (
                        match := re.fullmatch(
                            r"(.+)-[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", runner
                        )
                    ) and match[1] in hosts:
                        counts[match[1]] += 1
                    groups["active"].append(
                        dict(job, runner=runner or "Awaiting runner assignment")
                    )
        groups["recent"] = list(recent.values())
        for name, jobs in groups.items():
            jobs.sort(key=order, reverse=name == "recent")
        groups["recent"] = groups["recent"][:25]
        return {
            **groups,
            "machines": [dict(m, jobs=counts[m["name"]]) for m in machines],
            "activity_errors": {
                **self.errors,
                **{
                    f"{repo} / run {rid}": error
                    for (repo, rid), error in self.live_errors.items()
                },
            },
            "activity_loading": self.loading,
        }


def order(job):
    return job["time"], job["id"]
