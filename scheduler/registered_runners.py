"""Monitor GitHub runner registrations carrying the self-hosted label."""

import asyncio
import time

import aiohttp
from scaleset import API, RequestFailed
from yarl import URL


class RegisteredRunners:
    def __init__(self, installation):
        self.api = installation
        self.endpoint = (
            API / "orgs" / installation.target_parts()[0] / "actions/runners"
        )
        org = installation.target_parts()[0]
        self.org_settings = (
            URL("https://github.com") / "organizations" / org / "settings"
        )
        self.installation_url = (
            self.org_settings
            / "installations"
            / str(installation.config["app_installation_id"])
        )
        self.permission_denied = False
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
        self.permission_denied = False
        try:
            if not self.token or time.monotonic() >= self.renew_at:
                self.token = await self.api.installation_token()
                self.renew_at = time.monotonic() + 3000
            self.rows = await self.read()
            self.error = None
        except RequestFailed as exc:
            if exc.status in (401, 403, 404):
                self.token = None
            self.permission_denied = exc.status in (403, 404)
            self.error = (
                "Set Organization permissions → Self-hosted runners to Read-only, save, then approve the update for the organization."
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
            "runner_permission_denied": self.permission_denied,
            "org_app_settings_url": str(self.org_settings / "apps"),
            "installation_settings_url": str(self.installation_url),
            "runner_inventory_read": self.rows is not None,
        }
