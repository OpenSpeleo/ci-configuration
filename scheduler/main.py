#!/app/scheduler/.venv/bin/python
"""Start the native runner controller, or probe its health/readiness."""

import asyncio
import hashlib
import json
import logging
import os
import re
import signal
import ssl
import sys
import time
from contextlib import AsyncExitStack
from pathlib import Path
from urllib.error import URLError
from urllib.request import urlopen

import aiohttp
import dashboard
from aiohttp import web
from github_setup import GitHubSetup
from inventory import Inventory
from placement import POOLS, Placement
from repository_access import RepositoryAccess
from scaleset import RequestFailed
from workflow_activity import WorkflowActivity

logger = logging.getLogger(__name__)


def agent_app(store, identities=None, worker_zip=None):
    def peer_name(request):
        peer = request.transport.get_extra_info("peercert") or {}
        names = [v for k, v in peer.get("subjectAltName", ()) if k == "DNS"]
        if len(names) != 1:
            return ""
        identity = names[0]
        if identity.startswith("enroll."):
            return identity
        return store.authenticated_host(identity)

    async def enroll(request):
        peer = peer_name(request)
        try:
            body = await request.json()
            name, pool, slots, claim = (
                body[k] for k in ("host", "pool", "slots", "claim")
            )
            if not re.fullmatch(
                r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name
            ) or re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name):
                raise ValueError
            if (
                pool not in ("ospl-windows-x64", "ospl-macos-arm64")
                or type(slots) is not int
                or not 1 <= slots <= 64
                or not isinstance(body.get("machine"), str)
                or not re.fullmatch(r"[0-9a-f]{64}", claim)
            ):
                raise ValueError
        except (ValueError, TypeError, KeyError):
            raise web.HTTPBadRequest(
                text="Invalid machine name, pool, process count or enrollment claim."
            ) from None
        if peer != "enroll." + pool and not (peer == name and name in store.hosts):
            raise web.HTTPForbidden()
        try:
            store.configure(
                name,
                pool,
                slots,
                claim=hashlib.sha256(claim.encode()).hexdigest(),
                authenticated=peer == name,
                machine=body["machine"],
            )
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        key, cert = identities.credentials(store.certificate_name(name))
        return web.json_response(
            {"cert": cert.decode(), "key": key.decode()},
            headers={"Cache-Control": "no-store"},
        )

    async def update(request):
        host = peer_name(request)
        if (
            request.method == "DELETE"
            and not host.startswith("enroll.")
            and host not in store.hosts
        ):
            return web.Response(status=204)
        if host.startswith("enroll.") or host not in store.hosts:
            raise web.HTTPForbidden()
        owner = request.headers.get("X-Update-ID", "")
        if not re.fullmatch("[0-9a-f]{32}", owner):
            raise web.HTTPBadRequest(text="Invalid update ID")
        force = request.headers.get("X-Worker-Force") == "1"
        if request.method == "PATCH":
            try:
                info = await request.json()
                names, machine = info["hosts"], info["machine"]
                if (
                    not isinstance(names, list)
                    or not all(isinstance(n, str) for n in names)
                    or not isinstance(machine, str)
                ):
                    raise ValueError("Invalid machine replacement")
                store.replace_machine(
                    host, names, machine, owner, int(time.time()), force=force
                )
            except (TypeError, KeyError, ValueError) as exc:
                raise web.HTTPConflict(text=str(exc)) from None
            return web.Response(status=204)
        if request.method == "DELETE":
            store.end_update(host, owner)
            return web.Response(status=204)
        try:
            store.begin_update(host, owner, int(time.time()), force=force)
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        try:
            return worker_zip(
                host,
                {
                    **store.hosts[host],
                    **(
                        {"replacement": True}
                        if request.headers.get("X-Worker-Replace") == "1"
                        else {"upgrade_client": True}
                    ),
                },
            )
        except Exception:
            store.end_update(host, owner)
            raise

    async def unregister(request):
        host = request.match_info["host"]
        peer = peer_name(request)
        if host not in store.hosts:
            return web.Response(status=204)
        if peer != host:
            # Missing services can leave only the enrollment claim and the platform kit.
            claim = request.headers.get("X-Worker-Claim", "")
            if peer != "enroll." + store.hosts[host]["pool"] or not re.fullmatch(
                "[a-f0-9]{64}", claim
            ):
                raise web.HTTPForbidden()
            if not store.owns_claim(host, hashlib.sha256(claim.encode()).hexdigest()):
                raise web.HTTPForbidden()
        try:
            store.unregister(host, machine=request.headers.get("X-Worker-Machine", ""))
        except ValueError as exc:
            raise web.HTTPConflict(text=str(exc)) from None
        return web.Response(status=204)

    async def sync(request):
        host = peer_name(request)
        if host.startswith("enroll.") or host not in store.hosts:
            raise web.HTTPForbidden()
        try:
            report = await request.json()
            if (
                not isinstance(report, dict)
                or type(report.get("slot")) is not int
                or not 1 <= report["slot"] <= store.hosts[host]["slots"]
                or not isinstance(report.get("commit", ""), str)
                or not re.fullmatch(r"(?:[0-9a-f]{40})?", report.get("commit", ""))
                or type(report.get("available", False)) is not bool
                or any(
                    not isinstance(report.get(k, ""), str)
                    for k in ("active", "finished")
                )
            ):
                raise ValueError("Invalid slot report")
        except (ValueError, UnicodeError):
            raise web.HTTPBadRequest(text="Invalid slot report") from None
        try:
            assignment = store.reserve(host, report, int(time.time()))
        except ValueError:
            raise web.HTTPConflict(text="Unexpected lease") from None
        if assignment is None:
            return web.Response(status=204)
        client, lease = assignment
        try:
            jit = await client.jit(lease)
        except (RequestFailed, aiohttp.ClientError, TimeoutError, KeyError, ValueError):
            logger.warning("JIT registration failed for %s", lease)
            raise web.HTTPServiceUnavailable(text="Registration failed") from None
        return web.json_response(
            {"lease": lease, "jit": jit}, headers={"Cache-Control": "no-store"}
        )

    app = web.Application(client_max_size=4097)
    if worker_zip:
        app.router.add_post("/v1/hosts/update", update)
        app.router.add_delete("/v1/hosts/update", update)
        app.router.add_patch("/v1/hosts/update", update)
    if identities:
        app.router.add_post("/v1/hosts/enroll", enroll)
        app.router.add_delete(r"/v1/hosts/{host:[a-z0-9-]+}/registration", unregister)
    app.router.add_post("/v1/slots/sync", sync)
    return app


async def serve(stack, app, host, port, tls=None):
    runner = web.AppRunner(app, access_log=None, shutdown_timeout=5)
    await runner.setup()
    stack.push_async_callback(runner.cleanup)
    await web.TCPSite(runner, host, port, ssl_context=tls).start()


async def run():
    store = None
    access = placement = None
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        loop.add_signal_handler(sig, stop.set)

    async def probe(request):
        ready = request.path == "/health" or (store and store.ready())
        return web.Response(status=200 if ready else 503)

    config_path = Path("/etc/ospl/scheduler.json")
    secrets = Path("/run/secrets/ospl")
    async with AsyncExitStack() as stack:
        http = await stack.enter_async_context(
            aiohttp.ClientSession(
                headers={"User-Agent": "OpenSpeleo-ci-configuration"},
                timeout=aiohttp.ClientTimeout(total=30),
            )
        )
        setup = (
            None
            if config_path.exists()
            else GitHubSetup("/var/lib/ospl/identity", http)
        )
        if setup:
            config_path = setup.config_path

        def dashboard_state():
            if store is None:
                return {"configured": False}
            state = store.snapshot()
            return {
                **state,
                **activity.snapshot(state["slots"], state["machines"]),
                "app_permissions_url": access.binding.get("app_permissions_url"),
                "installation_settings_url": access.binding.get(
                    "installation_settings_url"
                ),
                "placement": placement.snapshot(),
            }

        ui = dashboard.application(
            os.getenv("DASHBOARD_USERNAME"),
            os.getenv("DASHBOARD_PASSWORD"),
            dashboard_state,
            setup=setup,
            management=lambda: (access, placement),
            session_path="/var/lib/ospl/dashboard-sessions.db",
        )
        await serve(stack, ui, "0.0.0.0", 8080)
        health = web.Application()
        health.router.add_get("/health", probe)
        health.router.add_get("/ready", probe)
        await serve(stack, health, "127.0.0.1", 9080)
        logger.info("Dashboard ready")
        while not config_path.is_file():
            try:
                if setup and setup.app:
                    try:
                        await setup.discover()
                    except (aiohttp.ClientError, TimeoutError) as exc:
                        logger.warning(
                            "GitHub installation lookup unavailable (%s)",
                            type(exc).__name__,
                        )
                    if config_path.exists():
                        break
                await asyncio.wait_for(stop.wait(), timeout=10)
                return
            except TimeoutError:
                continue
        cfg = json.loads(config_path.read_text())
        if not cfg.get("app_client_id") or int(cfg["app_installation_id"]) < 1:
            raise ValueError("Configure the GitHub App credentials")
        if setup:
            private_key = setup.app["pem"].encode()
            secrets = setup.root
            cert_path = key_path = setup.identities.server(setup.app["worker_host"])
        else:
            private_key = (secrets / "github-app.pem").read_bytes()
            cert_path, key_path = secrets / "server.pem", secrets / "server-key.pem"
        tls = ssl.create_default_context(
            ssl.Purpose.CLIENT_AUTH, cafile=str(secrets / "agents-ca.pem")
        )
        tls.minimum_version = ssl.TLSVersion.TLSv1_3
        tls.verify_mode = ssl.CERT_REQUIRED
        tls.load_cert_chain(cert_path, key_path)
        store = Inventory("/var/lib/ospl/scheduler.db", cfg["hosts"])
        access = RepositoryAccess(http, cfg, private_key, store.db)
        placement = Placement(store, access, http, cfg, private_key)
        store.can_issue = lambda pool: access.ready
        activity = WorkflowActivity(
            http, cfg, private_key, lambda: access.binding.get("organization")
        )
        if setup:
            setup.inventory = store
        stack.callback(store.db.close)
        await serve(
            stack,
            agent_app(
                store,
                setup.identities if setup else None,
                setup.worker_zip if setup else None,
            ),
            "0.0.0.0",
            9443,
            tls,
        )
        async with asyncio.TaskGroup() as listeners:
            tasks = [listeners.create_task(placement.serve(name)) for name in POOLS]
            tasks.append(listeners.create_task(activity.listen()))
            tasks.append(listeners.create_task(access.run()))
            await stop.wait()
            for task in tasks:
                task.cancel()


if __name__ == "__main__":
    if sys.argv[1:] in (["health"], ["ready"]):
        try:
            with urlopen("http://127.0.0.1:9080/" + sys.argv[1], timeout=2):
                sys.exit(0)
        except (URLError, TimeoutError):
            sys.exit(1)
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s"
    )
    asyncio.run(run())
