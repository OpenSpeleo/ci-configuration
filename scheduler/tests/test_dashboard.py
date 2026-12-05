import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from aiohttp import CookieJar
from aiohttp.test_utils import TestClient, TestServer
from dashboard import COOKIE, SESSION_SECONDS, application


class DashboardTests(unittest.IsolatedAsyncioTestCase):
    def test_invalid_credentials(self):
        for u, p in (("", "p"), ("u", ""), ("a:b", "p")):
            with self.assertRaises(ValueError):
                application(u, p, dict)

    async def asyncSetUp(self):
        self.ui = TestClient(
            TestServer(
                application("admin", "test:pass", lambda: {"configured": False})
            ),
            cookie_jar=CookieJar(unsafe=True),
        )
        await self.ui.start_server()
        self.addAsyncCleanup(self.ui.close)

    async def test_login_and_logout(self):
        login = await self.ui.get("/")
        self.assertEqual(login.url.path, "/login")
        self.assertEqual(login.headers["Referrer-Policy"], "same-origin")
        self.assertIn('autocomplete="current-password"', await login.text())
        for path in ("/activity", "/refresh.js"):
            response = await self.ui.get(path)
            self.assertEqual(response.status, 401)
            self.assertNotIn("WWW-Authenticate", response.headers)
        denied = await self.ui.post(
            "/login", data={"username": "admin", "password": "wrong"}
        )
        self.assertEqual(denied.status, 401)
        self.assertIn("Incorrect username or password", await denied.text())
        response = await self.ui.post(
            "/login",
            data={"username": "admin", "password": "test:pass"},
            headers={"Origin": str(login.url.origin())},
            allow_redirects=False,
        )
        cookie = response.cookies[COOKIE]
        self.assertEqual(response.status, 303)
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertIn("Sign out", await (await self.ui.get("/")).text())
        self.assertEqual((await self.ui.get("/activity")).status, 200)
        self.assertEqual((await self.ui.post("/logout")).url.path, "/login")
        replay = await self.ui.get("/activity", cookies={COOKIE: cookie.value})
        self.assertEqual(replay.status, 401)

    async def test_expiry_and_cross_site_login(self):
        data = {"username": "admin", "password": "test:pass"}
        self.assertEqual(
            (
                await self.ui.post(
                    "/login", data=data, headers={"Origin": "https://elsewhere.example"}
                )
            ).status,
            403,
        )
        with patch("dashboard_sessions.time", autospec=True) as clock:
            clock.time.return_value = 1000
            await self.ui.post("/login", data=data)
            clock.time.return_value += SESSION_SECONDS
            self.assertEqual((await self.ui.get("/activity")).status, 401)

    async def test_reopening_dashboard_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sessions.db"

            def start(password):
                return TestClient(
                    TestServer(application("admin", password, dict, session_path=path)),
                    cookie_jar=CookieJar(unsafe=True),
                )

            async with start("secret") as ui:
                response = await ui.post(
                    "/login",
                    data={"username": "admin", "password": "secret"},
                    allow_redirects=False,
                )
                cookie = response.cookies[COOKIE]
                self.assertEqual(int(cookie["max-age"]), SESSION_SECONDS)
                saved = {COOKIE: cookie.value}
            async with start("secret") as reopened:
                self.assertEqual(
                    (await reopened.get("/activity", cookies=saved)).status, 200
                )
            async with start("changed") as rotated:
                self.assertEqual(
                    (await rotated.get("/activity", cookies=saved)).status, 401
                )
