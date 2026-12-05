"""Browser-driven GitHub App registration and organization installation discovery."""

import asyncio
import json
import logging
import os
import re
import secrets
import time
from ipaddress import ip_address
from pathlib import Path

import jwt
from aiohttp import web
from worker_identity import WorkerIdentity, publish
from yarl import URL

logger = logging.getLogger(__name__)
ORGANIZATION = "OpenSpeleo"
PLACEMENT_REPOSITORY = "OpenSpeleo/TitanMesh-StrataCore"
HOSTS = {
    "windows-1": {"pool": "ospl-windows-x64", "slots": 2},
    "mac-1": {"pool": "ospl-macos-arm64", "slots": 2},
    "windows-2": {"pool": "ospl-windows-x64", "slots": 2},
}
REGISTER = "https://github.com/organizations/OpenSpeleo/settings/apps/new"


class GitHubSetup:
    def __init__(self, root, http):
        self.root = Path(root)
        self.http = http
        self.identities = WorkerIdentity(self.root)
        self.app_path = self.root / "github-app.json"
        self.config_path = self.root / "scheduler.json"
        self.inventory = None
        self.hosts = {}
        if self.config_path.is_file():
            cfg = json.loads(self.config_path.read_bytes())
            previous = {
                "mac-1": {"pool": "ospl-macos-arm64", "slots": 2},
                "mac-2": {"pool": "ospl-macos-arm64", "slots": 2},
                "windows-1": {"pool": "ospl-windows-x64", "slots": 2},
            }
            if cfg["hosts"] == previous:
                cfg["hosts"] = HOSTS
                publish(self.config_path, json.dumps(cfg).encode())
            self.hosts = cfg["hosts"]
        self.app = (
            json.loads(self.app_path.read_bytes()) if self.app_path.exists() else None
        )
        self.pending = None
        self.lock = asyncio.Lock()

    def status(self):
        return {
            "managed": True,
            "host_names": sorted(self.hosts),
            "app_permissions_url": str(
                URL("https://github.com")
                / "organizations"
                / ORGANIZATION
                / "settings/apps"
                / URL(self.app["html_url"]).name
                / "permissions"
            )
            if self.app
            else None,
            "install_url": self.app["html_url"] + "/installations/new"
            if self.app
            else None,
        }

    def register_routes(self, ui):
        ui.router.add_post("/setup/github", self.begin)
        ui.router.add_get("/setup/github/callback", self.complete)
        ui.router.add_get("/setup/github/installed", self.installed)
        ui.router.add_post("/setup/workers/{host}", self.download)
        ui.router.add_get("/setup/download/{platform:macos|windows}", self.runner_form)
        ui.router.add_post("/setup/download/{platform:macos|windows}", self.runner_form)

    async def begin(self, request):
        if self.app:
            return web.Response(
                status=303,
                headers={"Location": self.app["html_url"] + "/installations/new"},
            )
        origin = request.url.origin()
        if request.headers.get("X-Forwarded-Proto") == "https":
            origin = origin.with_scheme("https")
        form = await request.post()
        hostname = str(form.get("worker_host") or origin.host).strip()
        try:
            ip_address(hostname)
            valid = True
        except ValueError:
            valid = len(hostname) <= 253 and all(
                re.fullmatch(r"[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?", part)
                for part in hostname.split(".")
            )
        if not valid:
            raise web.HTTPBadRequest(text="Enter a NAS hostname or IP address")
        token = secrets.token_urlsafe(32)
        self.pending = (
            token,
            request["dashboard_session"],
            time.monotonic() + 3600,
            hostname,
        )
        manifest = {
            "name": "OpenSpeleo CI " + secrets.token_hex(3),
            "url": "https://github.com/OpenSpeleo/ci-configuration",
            "public": False,
            "redirect_url": str(origin / "setup/github/callback"),
            "setup_url": str(origin / "setup/github/installed"),
            "hook_attributes": {
                "active": False,
                "url": "https://github.com/OpenSpeleo/ci-configuration",
            },
            "default_permissions": {
                "administration": "write",
                "metadata": "read",
            },
        }
        return request.app[RENDER](
            "register.html",
            {
                "action": str(URL(REGISTER).with_query(state=token)),
                "manifest": json.dumps(manifest),
            },
        )

    async def complete(self, request):
        async with self.lock:
            pending = self.pending
            if (
                not pending
                or not secrets.compare_digest(
                    request.query.get("state", "").encode(), pending[0].encode()
                )
                or request["dashboard_session"] != pending[1]
                or time.monotonic() > pending[2]
            ):
                raise web.HTTPForbidden(
                    text="Registration expired. Start again from the dashboard."
                )
            code = request.query.get("code", "")
            if not code or not code.isalnum():
                raise web.HTTPBadRequest(text="Missing GitHub registration code")
            async with self.http.post(
                f"https://api.github.com/app-manifests/{code}/conversions",
                allow_redirects=False,
            ) as response:
                if response.status != 201:
                    raise web.HTTPBadGateway(
                        text="GitHub declined the registration code. Start again."
                    )
                app = await response.json()
            if app["owner"]["login"].lower() != "openspeleo" or URL(
                app["html_url"]
            ).origin() != URL("https://github.com"):
                raise web.HTTPForbidden(text="Expected an OpenSpeleo GitHub App")
            saved = {k: app[k] for k in ("client_id", "pem", "html_url")}
            saved["worker_host"] = pending[3]
            publish(self.app_path, json.dumps(saved).encode())
            self.app = saved
            self.pending = None
            return web.Response(
                status=303,
                headers={"Location": saved["html_url"] + "/installations/new"},
            )

    async def discover(self):
        if not self.app or self.config_path.exists():
            return
        now = int(time.time())
        token = jwt.encode(
            {"iat": now - 60, "exp": now + 480, "iss": self.app["client_id"]},
            self.app["pem"],
            algorithm="RS256",
        )
        async with self.http.get(
            f"https://api.github.com/orgs/{ORGANIZATION}/installation",
            headers={"Authorization": "Bearer " + token},
            allow_redirects=False,
        ) as response:
            if response.status != 200:
                if response.status != 404:
                    logger.warning(
                        "GitHub installation discovery returned HTTP %d",
                        response.status,
                    )
                return
            installation = await response.json()
        cfg = {
            "github_url": "https://github.com/" + PLACEMENT_REPOSITORY,
            "app_client_id": self.app["client_id"],
            "app_installation_id": int(installation["id"]),
            "hosts": {},
        }
        self.identities.server(self.app["worker_host"])
        publish(self.config_path, json.dumps(cfg).encode())

    async def installed(self, request):
        return web.Response(status=303, headers={"Location": "/"})

    async def runner_form(self, request):
        if self.inventory is None:
            raise web.HTTPServiceUnavailable(
                text="Connect GitHub before downloading a runner."
            )
        platform = request.match_info["platform"]
        ctx = {"platform": "macOS" if platform == "macos" else "Windows", "count": 2}
        if request.method == "GET":
            return request.app[RENDER]("runner-download.html", ctx)
        fields = await request.post()
        name = str(fields.get("name", "")).strip().lower()
        count = str(fields.get("processes", "")).strip()
        ctx.update(name=name, count=count)
        pool = "ospl-macos-arm64" if platform == "macos" else "ospl-windows-x64"
        try:
            if not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name
            ) or re.fullmatch(r"(con|prn|aux|nul|com[1-9]|lpt[1-9])", name):
                raise ValueError(
                    "Enter a machine name using letters, numbers and hyphens."
                )
            if not re.fullmatch(r"[0-9]{1,2}", count) or not 1 <= int(count) <= 64:
                raise ValueError("Enter a process count from 1 to 64.")
            config = {"pool": pool, "slots": int(count)}
            result = self.worker_zip(name, config)
            self.inventory.configure(name, pool, int(count))
        except ValueError as exc:
            return request.app[RENDER](
                "runner-download.html", {**ctx, "error": str(exc)}, status=400
            )
        return result

    async def download(self, request):
        host = request.match_info["host"]
        hosts = self.inventory.hosts if self.inventory else self.hosts
        if host not in hosts or not self.config_path.exists():
            raise web.HTTPNotFound()
        return self.worker_zip(host, hosts[host])

    def worker_zip(self, host, config):
        return web.Response(
            body=self.identities.bundle(
                host,
                {
                    **config,
                    "url": str(
                        URL.build(
                            scheme="https",
                            host=self.app["worker_host"],
                            port=int(os.getenv("WORKER_PORT", "8443")),
                        )
                    ),
                    "cache_url": os.getenv("CUSTOM_ACTIONS_RESULTS_URL")
                    or str(
                        URL.build(
                            scheme="http",
                            host=self.app["worker_host"],
                            port=5000,
                            path="/",
                        )
                    ),
                },
            ),
            content_type="application/zip",
            headers={"Content-Disposition": f'attachment; filename="{host}-tls.zip"'},
        )


RENDER = web.AppKey("render_setup", object)
