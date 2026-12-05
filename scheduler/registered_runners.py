"""Monitor GitHub runner registrations carrying the self-hosted label."""

import asyncio
import time

import aiohttp
from scaleset import API, RequestFailed


class RegisteredRunners:
    def __init__(self, installation):
        self.api = installation
        self.endpoint = (
            API / "orgs" / installation.target_parts()[0] / "actions/runners"
        )
        self.rows = None
        self.error = None
        self.token = None
        self.renew_at = 0

    async def read(self):
        runners = {}
        page = 1
        while True:
            result = await self.api.request(
                "GET",
                self.endpoint,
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
        try:
            if not self.token or time.monotonic() >= self.renew_at:
                self.token = await self.api.installation_token()
                self.renew_at = time.monotonic() + 3000
            self.rows = await self.read()
            self.error = None
        except RequestFailed as exc:
            if exc.status in (401, 403):
                self.token = None
            self.error = (
                "GitHub denied access to organization runners. Check the app’s Self-hosted runners read permission and installation approval."
                if exc.status in (403, 404)
                else f"GitHub returned HTTP {exc.status} for organization runners."
            )
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError):
            self.error = "Could not refresh organization runners from GitHub."

    async def poll(self):
        while True:
            await self.refresh()
            await asyncio.sleep(30)

    def snapshot(self):
        return {
            "registered_runners": sorted(
                (self.rows or {}).values(),
                key=lambda r: (r["os"], r["name"].casefold()),
            ),
            "runner_error": self.error,
            "runner_inventory_read": self.rows is not None,
        }
