"""Login, browser sessions and read-only views for runner activity."""

from hashlib import sha256
from hmac import compare_digest
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from dashboard_sessions import SESSION_SECONDS, DashboardSessions
from github_setup import RENDER
from jinja2 import Environment, FileSystemLoader, select_autoescape

ASSETS = Path(__file__).with_name("web")
COOKIE = "ospl_dashboard_session"


def application(username, password, snapshot, setup=None, *, session_path=":memory:"):
    if not username or not password or ":" in username:
        raise ValueError(
            "Set DASHBOARD_USERNAME (without a colon) and DASHBOARD_PASSWORD"
        )
    expected_user = sha256(username.encode()).digest()
    expected_password = sha256(password.encode()).digest()
    templates = Environment(
        loader=FileSystemLoader(ASSETS), autoescape=select_autoescape(["html"])
    )
    sessions = DashboardSessions(session_path, expected_user + expected_password)

    def signed_in(request):
        return sessions.valid(request.cookies.get(COOKIE))

    def render(name, context, status=200):
        return web.Response(
            text=templates.get_template(name).render(context),
            content_type="text/html",
            status=status,
        )

    @web.middleware
    async def authenticate(request, handler):
        origin = request.headers.get("Origin")
        if (
            request.method == "POST"
            and origin
            and urlsplit(origin).netloc != request.host
        ):
            response = web.Response(status=403)
        elif request.path in ("/login", "/dashboard.css") or signed_in(request):
            request["dashboard_session"] = request.cookies.get(COOKIE)
            response = await handler(request)
        elif request.path == "/" or request.path == "/logout":
            response = web.Response(status=303, headers={"Location": "/login"})
        else:
            response = web.Response(status=401)
        response.headers["Cache-Control"] = "private, no-store"
        # Browsers apply this policy to the Origin of ordinary HTML form posts.
        response.headers["Referrer-Policy"] = "same-origin"
        response.headers["Content-Security-Policy"] = (
            "default-src 'self'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
            + (" https://github.com" if request.path == "/setup/github" else "")
        )
        return response

    async def login(request):
        if request.method != "POST":
            if signed_in(request):
                return web.Response(status=303, headers={"Location": "/"})
            return render("login.html", {})
        if request.content_type != "application/x-www-form-urlencoded":
            return web.Response(status=415)
        form = await request.post()
        user = form.get("username", "")
        valid_user = compare_digest(sha256(user.encode()).digest(), expected_user)
        valid_password = compare_digest(
            sha256(form.get("password", "").encode()).digest(), expected_password
        )
        if not (valid_user and valid_password):
            return render("login.html", {"error": True, "username": user}, status=401)
        token = sessions.issue(request.cookies.get(COOKIE))
        response = web.Response(status=303, headers={"Location": "/"})
        response.set_cookie(
            COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            samesite="Lax",
            secure=request.secure
            or request.headers.get("X-Forwarded-Proto") == "https",
        )
        return response

    async def logout(request):
        sessions.revoke(request.cookies.get(COOKIE))
        response = web.Response(status=303, headers={"Location": "/login"})
        response.del_cookie(COOKIE)
        return response

    async def page(request):
        return render(
            "index.html" if request.path == "/" else "activity.html",
            {**snapshot(), **(setup.status() if setup else {})},
        )

    async def static(request):
        return web.FileResponse(ASSETS / request.path[1:])

    app = web.Application(middlewares=[authenticate], client_max_size=8192)

    async def close_sessions(app):
        sessions.db.close()

    app.on_cleanup.append(close_sessions)
    if setup:
        app[RENDER] = render
        setup.register_routes(app)
    app.router.add_get("/login", login)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    for path in ("/", "/activity"):
        app.router.add_get(path, page)
    for path in ("/dashboard.css", "/refresh.js"):
        app.router.add_get(path, static)
    return app
