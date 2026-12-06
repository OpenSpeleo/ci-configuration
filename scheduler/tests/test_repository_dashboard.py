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
            binding={},
            snapshot=lambda: {"repositories": [row], "organization": "Example"},
            add=AsyncMock(),
            remove=AsyncMock(),
        )
        placement = SimpleNamespace(
            snapshot=list, requests=lambda name: [{"state": "acquired", "request": 13}]
        )
        state = {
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
            "op", "pw", lambda: state, management=lambda: (access, placement)
        )
        async with TestClient(TestServer(app), cookie_jar=CookieJar(unsafe=True)) as ui:
            self.assertEqual((await ui.get("/repositories")).status, 401)
            await ui.post("/login", data={"username": "op", "password": "pw"})
            self.assertNotIn(
                "Example/Private",
                await (await ui.get("/repositories?q=elsewhere")).text(),
            )
            page = await (await ui.get("/repositories?q=private")).text()
            self.assertIn("Example/Private", page)
            csrf = re.search(r'name="csrf" value="([^"]+)"', page)[1]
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
