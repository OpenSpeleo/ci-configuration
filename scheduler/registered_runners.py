"""Monitor GitHub runner registrations carrying the self-hosted label."""

import asyncio
import time

import aiohttp
from scaleset import API, RequestFailed


class RegisteredRunners:
    def __init__(self, installation):
        self.api = installation
        parts = installation.target_parts()
        self.scopes = {"organization": API / "orgs" / parts[0]}
        if len(parts) == 2:
            self.scopes["repository"] = API / "repos" / parts[0] / parts[1]
        self.rows = {}
        self.errors = {}
        self.token = None
        self.renew_at = 0

    async def read(self, scope):
        runners = {}
        page = 1
        while True:
            result = await self.api.request(
                "GET",
                scope / "actions/runners",
                "Bearer " + self.token,
                params={"per_page": 100, "page": page},
            )
            for runner in result["runners"]:
                labels = [label["name"] for label in runner["labels"]]
                if any(label.casefold() == "self-hosted" for label in labels):
                    runners[runner["id"]] = {
                        "name": runner["name"],
                        "os": runner["os"],
                        "labels": labels,
                        "status": ("Busy" if runner["busy"] else "Idle")
                        if runner["status"] == "online"
                        else runner["status"].capitalize(),
                    }
            if len(result["runners"]) < 100:
                return runners
            page += 1

    async def refresh(self):
        for name, scope in self.scopes.items():
            try:
                if not self.token or time.monotonic() >= self.renew_at:
                    self.token = await self.api.installation_token()
                    self.renew_at = time.monotonic() + 3000
                self.rows[name] = await self.read(scope)
                self.errors.pop(name, None)
            except RequestFailed as exc:
                if exc.status == 401:
                    self.token = None
                self.errors[name] = (
                    "To see organization runners, grant the GitHub App read access to the organization's Self-hosted runners permission and approve the update."
                    if name == "organization" and exc.status in (403, 404)
                    else f"GitHub returned HTTP {exc.status} for {name} runners."
                )
            except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
                self.errors[name] = f"Could not refresh {name} runners from GitHub."

    async def poll(self):
        while True:
            await self.refresh()
            await asyncio.sleep(30)

    def snapshot(self):
        merged = {}
        for rows in self.rows.values():
            merged.update(rows)
        return {
            "registered_runners": sorted(
                merged.values(), key=lambda r: (r["os"], r["name"].casefold())
            ),
            "runner_errors": list(self.errors.values()),
            "runner_inventory_read": bool(self.rows),
        }
