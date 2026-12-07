"""Login, browser sessions and read-only views for runner activity."""

import base64
import re
from datetime import UTC, datetime
from hashlib import sha256
from hmac import compare_digest, digest
from pathlib import Path
from urllib.parse import urlsplit

from aiohttp import web
from dashboard_sessions import SESSION_SECONDS, DashboardSessions
from github_setup import RENDER
from jinja2 import Environment, FileSystemLoader, select_autoescape
from repository_access import AccessError

ASSETS = Path(__file__).with_name("web")
COOKIE = "ospl_dashboard_session"


def application(
    username,
    password,
    snapshot,
    setup=None,
    *,
    management=None,
    session_path=":memory:",
):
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

    def valid_credentials(user, secret):
        valid_user = compare_digest(sha256(user.encode()).digest(), expected_user)
        return (
            compare_digest(sha256(secret.encode()).digest(), expected_password)
            and valid_user
        )

    def download_login(request):
        scheme, _, encoded = request.headers.get("Authorization", "").partition(" ")
        if scheme.lower() != "basic":
            return False
        try:
            user, secret = (
                base64.b64decode(encoded, validate=True).decode().split(":", 1)
            )
        except ValueError:
            return False
        return valid_credentials(user, secret)

    def render(name, context, status=200):
        return web.Response(
            text=templates.get_template(name).render(context),
            content_type="text/html",
            status=status,
        )

    def dashboard_origin(request):
        origin = request.url.origin()
        if not re.fullmatch(r"[A-Za-z0-9.:\[\]-]+", origin.raw_authority):
            raise web.HTTPBadRequest(text="Invalid dashboard address")
        if request.headers.get("X-Forwarded-Proto") == "https":
            origin = origin.with_scheme("https")
        return str(origin)

    @web.middleware
    async def authenticate(request, handler):
        origin = request.headers.get("Origin")
        if (
            request.method == "POST"
            and origin
            and (
                urlsplit(origin).netloc != request.host
                or urlsplit(origin).scheme
                != (
                    "https"
                    if request.headers.get("X-Forwarded-Proto") == "https"
                    else request.scheme
                )
            )
        ):
            response = web.Response(status=403)
        elif request.match_info.route.name == "worker-bootstrap":
            response = await handler(request)
        elif request.match_info.route.name == "worker-download" and not signed_in(
            request
        ):
            if download_login(request):
                response = await handler(request)
            else:
                response = web.Response(
                    status=401,
                    headers={
                        "WWW-Authenticate": 'Basic realm="Worker setup", charset="UTF-8"'
                    },
                )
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
        if not valid_credentials(user, form.get("password", "")):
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
        context = {**(setup.status() if setup else {}), **snapshot()}
        if request.path == "/" and setup and context.get("configured"):
            context["install_origin"] = dashboard_origin(request)
        return render(
            "index.html" if request.path == "/" else "activity.html",
            context,
        )

    async def bootstrap(request):
        script = templates.get_template("install." + request.match_info["shell"])
        return web.Response(
            text=script.render(origin=dashboard_origin(request)),
            content_type="text/plain",
        )

    def csrf(request):
        return digest(
            expected_password,
            b"repository-management/" + request["dashboard_session"].encode(),
            "sha256",
        ).hex()

    async def repositories(request):
        access, placement = management()
        if access is None:
            raise web.HTTPServiceUnavailable(
                text="Connect the GitHub installation first."
            )
        if request.method == "POST":
            if request.content_type != "application/x-www-form-urlencoded":
                raise web.HTTPUnsupportedMediaType()
            form = await request.post()
            if not compare_digest(
                form.get("csrf", "").encode(), csrf(request).encode()
            ):
                raise web.HTTPForbidden(text="Refresh the page before submitting.")
            try:
                repo, revision = (int(i) for i in form["selection"].split("/"))
                if request.match_info["action"] == "add":
                    await access.add(repo, revision)
                else:
                    await access.remove(repo, revision)
            except AccessError as exc:
                return render(
                    "management_error.html", {"message": str(exc)}, status=exc.status
                )
            except (TypeError, ValueError, KeyError) as exc:
                return render(
                    "management_error.html", {"message": str(exc)}, status=409
                )
            raise web.HTTPSeeOther(location="/repositories")

        state = access.snapshot()
        rows = state["repositories"]
        state["verified"] = (
            datetime.fromtimestamp(state["verified_at"], UTC).strftime(
                "%Y-%m-%d %H:%M:%S UTC"
            )
            if state.get("verified_at")
            else ""
        )
        context = {**state, "csrf": csrf(request), "placement": placement.snapshot()}
        if request.path == "/repositories/status":
            return render("repository_status.html", context)
        if "repo" in request.match_info:
            row = next(
                (r for r in rows if str(r["id"]) == request.match_info["repo"]), None
            )
            if not row:
                raise web.HTTPNotFound(text="Repository is no longer listed.")
            activity = snapshot()
            work = [
                j
                for j in activity["queue"] + activity["active"]
                if j["repo"].casefold() == row["full_name"].casefold()
            ]
            context.update(
                selected=row,
                work=work,
                acquisitions=placement.requests(row["full_name"]),
                incomplete=activity.get("activity_errors")
                or activity.get("activity_loading"),
            )
            return render("remove.html", context)
        query = request.query.get("q", "").strip()
        matches = [
            r
            for r in rows
            if query.casefold() in r["full_name"].casefold() and not r["effective"]
        ]
        try:
            page = max(1, int(request.query.get("page", "1")))
        except ValueError:
            raise web.HTTPBadRequest(text="Invalid page") from None
        context.update(
            query=query,
            page=page,
            more=len(matches) > page * 50,
            choices=matches[(page - 1) * 50 : page * 50],
        )
        return render("repositories.html", context)

    async def static(request):
        return web.FileResponse(ASSETS / request.path[1:])

    app = web.Application(middlewares=[authenticate], client_max_size=8192)

    async def close_sessions(app):
        sessions.db.close()

    app.on_cleanup.append(close_sessions)
    if setup:
        app[RENDER] = render
        setup.register_routes(app)
        app.router.add_get(
            "/setup/install.{shell:sh|ps1}",
            bootstrap,
            name="worker-bootstrap",
            allow_head=False,
        )
    app.router.add_get("/login", login)
    app.router.add_post("/login", login)
    app.router.add_post("/logout", logout)
    for path in ("/", "/activity"):
        app.router.add_get(path, page)
    for path in ("/dashboard.css", "/refresh.js", "/repository-status.js"):
        app.router.add_get(path, static)
    if management:
        app.router.add_get("/repositories", repositories)
        app.router.add_get("/repositories/status", repositories)
        app.router.add_get(r"/repositories/{repo:\d+}/remove", repositories)
        app.router.add_post("/repositories/{action:add|remove}", repositories)
    return app
