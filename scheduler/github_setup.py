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
            if "github_url" in cfg:
                del cfg["github_url"]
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
            "offline_hosts": self.inventory.offline_hosts() if self.inventory else [],
            "host_names": sorted(self.hosts),
            "app_permissions_url": str(
                URL("https://github.com")
                / "organizations"
                / self.app["organization"]
                / "settings/apps"
                / URL(self.app["html_url"]).name
                / "permissions"
            )
            if self.app and self.app.get("organization")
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
        ui.router.add_post("/setup/workers/{host}/forget", self.forget)
        ui.router.add_get(
            "/setup/download/{platform:macos|windows|linux}",
            self.platform_download,
            name="worker-download",
            allow_head=False,
        )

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
        organization = str(form.get("organization", "")).strip()
        if not re.fullmatch(
            r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?", organization
        ):
            raise web.HTTPBadRequest(text="Enter the GitHub organization login")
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
            organization,
        )
        manifest = {
            "name": "Native CI " + secrets.token_hex(3),
            "url": "https://github.com/OpenSpeleo/ci-configuration",
            "public": False,
            "redirect_url": str(origin / "setup/github/callback"),
            "setup_url": str(origin / "setup/github/installed"),
            "hook_attributes": {
                "active": False,
                "url": "https://github.com/OpenSpeleo/ci-configuration",
            },
            "default_permissions": {
                "actions": "read",
                "metadata": "read",
                "organization_self_hosted_runners": "write",
            },
        }
        return request.app[RENDER](
            "register.html",
            {
                "action": str(
                    (
                        URL("https://github.com/organizations")
                        / organization
                        / "settings/apps/new"
                    ).with_query(state=token)
                ),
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
            if (
                app["owner"]["type"] != "Organization"
                or app["owner"]["login"].casefold() != pending[4].casefold()
                or URL(app["html_url"]).origin() != URL("https://github.com")
            ):
                raise web.HTTPForbidden(
                    text="GitHub returned an App owned by a different organization"
                )
            saved = {k: app[k] for k in ("client_id", "pem", "html_url")}
            saved.update(
                worker_host=pending[3],
                organization=app["owner"]["login"],
                organization_id=app["owner"]["id"],
            )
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
        headers = {"Authorization": "Bearer " + token}
        async with self.http.get(
            "https://api.github.com/app", headers=headers, allow_redirects=False
        ) as response:
            if response.status != 200:
                logger.warning("GitHub App lookup returned HTTP %d", response.status)
                return
            app = await response.json()
        owner = app["owner"]
        if owner["type"] != "Organization" or owner["id"] != self.app.get(
            "organization_id", owner["id"]
        ):
            logger.warning(
                "The GitHub App owner differs from the selected organization"
            )
            return
        async with self.http.get(
            f"https://api.github.com/orgs/{owner['login']}/installation",
            headers=headers,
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
        account = installation["account"]
        if (
            account["type"] != "Organization"
            or account["id"] != owner["id"]
            or installation["app_id"] != app["id"]
            or installation.get("suspended_at")
        ):
            logger.warning(
                "GitHub installation is suspended or does not match the registered organization and App"
            )
            return
        cfg = {
            "organization_id": account["id"],
            "app_client_id": self.app["client_id"],
            "app_installation_id": int(installation["id"]),
            "hosts": {},
        }
        self.identities.server(self.app["worker_host"])
        publish(self.config_path, json.dumps(cfg).encode())

    async def installed(self, request):
        return web.Response(status=303, headers={"Location": "/"})

    async def platform_download(self, request):
        if self.inventory is None:
            raise web.HTTPServiceUnavailable(
                text="Connect GitHub before downloading a runner."
            )
        platform = request.match_info["platform"]
        pool = {
            "windows": "ospl-windows-x64",
            "linux": "ospl-linux-x64",
            "macos": "ospl-macos-arm64",
        }[platform]
        return self.worker_zip(None, {"pool": pool})

    async def forget(self, request):
        host = request.match_info["host"]
        if self.inventory is None or host not in self.inventory.hosts:
            raise web.HTTPNotFound()
        try:
            self.inventory.forget(host)
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        raise web.HTTPSeeOther(location="/")

    async def download(self, request):
        host = request.match_info["host"]
        hosts = self.inventory.hosts if self.inventory else self.hosts
        if host not in hosts or not self.config_path.exists():
            raise web.HTTPNotFound()
        return self.worker_zip(host, hosts[host])

    def worker_zip(self, host, config):
        filename = (
            (host + "-tls")
            if host
            else config["pool"].removeprefix("ospl-") + "-runner"
        )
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
                certificate_name=self.inventory.certificate_name(host)
                if host and self.inventory
                else None,
            ),
            content_type="application/zip",
            headers={
                "Content-Disposition": f'attachment; filename="{filename}.zip"',
                "Cache-Control": "no-store",
            },
        )


RENDER = web.AppKey("render_setup", object)
