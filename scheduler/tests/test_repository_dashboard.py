import re
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from dashboard import application


class RepositoryDashboardTests(unittest.IsolatedAsyncioTestCase):
    async def test_pick_confirm_remove_and_csrf(self):
        row = {
            "id": 123,
            "full_name": "Example/Private",
            "revision": 5,
            "eligible": True,
            "reason": "",
            "effective": False,
            "pending": False,
        }
        access = SimpleNamespace(
            snapshot=lambda: {"repositories": [row], "organization": "Example"},
            add=AsyncMock(),
            remove=AsyncMock(),
        )
        placement = SimpleNamespace(
            snapshot=lambda: [
                {
                    "pool": "ospl-macos-arm64",
                    "connected": True,
                    "group_id": 9,
                    "set_id": 28,
                },
                {
                    "pool": "ospl-windows-x64",
                    "connected": False,
                    "error": "Registration returned HTTP 403",
                },
            ],
            requests=lambda name: [{"state": "acquired", "request": 13}],
        )
        permissions_url = (
            "https://github.com/organizations/Example/settings/apps/ci/permissions"
        )
        state = {
            "configured": True,
            "app_permissions_url": permissions_url,
            "queue": [
                {
                    "repo": row["full_name"],
                    "name": "CI",
                    "url": "https://github.com/example/job",
                    "state": "queued",
                }
            ],
            "active": [],
        }
        app = application(
            "op",
            "pw",
            lambda: state,
            setup=SimpleNamespace(
                status=lambda: {"managed": True, "app_permissions_url": None},
                register_routes=lambda app: None,
            ),
            management=lambda: (access, placement),
        )
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as ui:
            self.assertEqual((await ui.get("/repositories")).status, 401)
            await ui.post("/login", data={"username": "op", "password": "pw"})
            self.assertIn(permissions_url, await (await ui.get("/activity")).text())
            self.assertNotIn(
                "Example/Private",
                await (await ui.get("/repositories?q=elsewhere")).text(),
            )
            page = await (await ui.get("/repositories?q=private")).text()
            self.assertIn("Example/Private", page)
            csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
            for view in (page, await (await ui.get("/repositories/status")).text()):
                self.assertIn(
                    "ospl-macos-arm64</strong> · Connected · group 9, scale set 28",
                    view,
                )
                self.assertIn("ospl-windows-x64</strong> · Connecting", view)
                self.assertIn("Registration returned HTTP 403", view)
                self.assertNotIn("/repositories/placement", view)
            retired = await ui.post(
                "/repositories/placement",
                data={"csrf": csrf, "desired": "legacy", "pool": "ospl-windows-x64"},
            )
            self.assertEqual(retired.status, 404)
            for action in ("add", "remove"):
                form = {"selection": "123/5"}
                self.assertEqual(
                    (await ui.post("/repositories/" + action, data=form)).status, 403
                )
                form["csrf"] = csrf
                self.assertEqual(
                    (
                        await ui.post(
                            "/repositories/" + action,
                            headers={"Origin": "https://elsewhere.test"},
                            data=form,
                        )
                    ).status,
                    403,
                )
                if action == "remove":
                    row["effective"] = True
                    confirmation = await (
                        await ui.get("/repositories/123/remove")
                    ).text()
                    self.assertIn("acquired", confirmation)
                    self.assertIn("https://github.com/example/job", confirmation)
                self.assertEqual(
                    (
                        await ui.post(
                            "/repositories/" + action, data=form, allow_redirects=False
                        )
                    ).status,
                    303,
                )
                getattr(access, action).assert_awaited_once_with(123, 5)
