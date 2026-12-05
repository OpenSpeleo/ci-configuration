import unittest
from unittest.mock import AsyncMock, Mock

from registered_runners import RegisteredRunners
from scaleset import RequestFailed


def registration(identity, label="self-hosted", status="online", busy=False):
    return {
        "id": identity,
        "name": f"runner-{identity}",
        "os": "Windows",
        "labels": [{"name": label}],
        "status": status,
        "busy": busy,
    }


class RegistrationMonitorTests(unittest.IsolatedAsyncioTestCase):
    async def test_paginated_inventory_tracks_additions_removals_and_access_failures(
        self,
    ):
        api = Mock()
        api.config = {"app_installation_id": 123}
        api.target_parts.return_value = ["org", "repo"]
        api.installation_token = AsyncMock(return_value="token")
        first = registration(1, "Self-Hosted", busy=True)
        second = registration(2, status="offline")
        pages = [first] + [registration(i, "other") for i in range(10, 109)]
        api.request = AsyncMock(
            side_effect=[
                {"runners": pages},
                {"runners": [second]},
                RequestFailed(403),
                {"runners": [registration(3)]},
            ]
        )
        monitor = RegisteredRunners(api)
        await monitor.refresh()
        self.assertEqual(api.request.await_args_list[1].kwargs["params"]["page"], 2)
        self.assertEqual(
            [r["status"] for r in monitor.snapshot()["registered_runners"]],
            ["Busy", "Offline"],
        )
        await monitor.refresh()
        self.assertTrue(monitor.snapshot()["runner_permission_denied"])
        self.assertEqual(
            monitor.snapshot()["installation_settings_url"],
            "https://github.com/organizations/org/settings/installations/123",
        )
        self.assertTrue(monitor.snapshot()["runner_error"])
        self.assertEqual(len(monitor.snapshot()["registered_runners"]), 2)
        await monitor.refresh()
        self.assertEqual(
            [
                (r["name"], r["status"])
                for r in monitor.snapshot()["registered_runners"]
            ],
            [("runner-3", "Idle")],
        )
        self.assertFalse(monitor.snapshot()["runner_permission_denied"])
        self.assertFalse(monitor.snapshot()["runner_error"])
        self.assertEqual(api.installation_token.await_count, 2)
        self.assertEqual(
            {call.args[1].path for call in api.request.await_args_list},
            {"/orgs/org/actions/runners"},
        )
