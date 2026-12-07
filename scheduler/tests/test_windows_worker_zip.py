"""Launch the downloaded Windows ZIP and verify the dashboard sees both slots."""

import asyncio
import hashlib
import io
import json
import os
import ssl
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from uuid import uuid4

from aiohttp import web
from aiohttp.test_utils import TestServer
from inventory import Inventory
from main import agent_app
from worker_identity import WorkerIdentity


@unittest.skipUnless(os.name == "nt", "Requires Windows Task Scheduler")
class WindowsWorkerZipTests(unittest.IsolatedAsyncioTestCase):
    async def test_installer_connects_two_scheduled_tasks(self):
        host = "windows-test-" + uuid4().hex[:12]
        config = {"pool": "ospl-windows-x64"}
        with tempfile.TemporaryDirectory(prefix="OpenSpeleo worker ") as temp:
            root = Path(temp).resolve()
            identities = WorkerIdentity(root / "identity")
            tls = ssl.create_default_context(
                ssl.Purpose.CLIENT_AUTH, cadata=identities.ca_pem.decode()
            )
            tls.verify_mode = ssl.CERT_REQUIRED
            tls.load_cert_chain(identities.server("127.0.0.1"))
            store = Inventory(":memory:", {})
            self.addCleanup(store.db.close)

            runner = io.BytesIO()
            with zipfile.ZipFile(runner, "w") as package:
                package.writestr("bin/Runner.Listener.exe", b"test listener")
                package.writestr("externals/.keep", b"")

            async def download_package(request):
                return web.Response(body=runner.getvalue())

            assets = web.Application()
            assets.router.add_get("/runner.zip", download_package)
            asset_server = TestServer(assets)
            await asset_server.start_server()
            self.addAsyncCleanup(asset_server.close)

            def worker_zip(name, info):
                original = identities.bundle(
                    name,
                    {
                        **info,
                        "url": str(server.make_url("/")).rstrip("/"),
                        "cache_url": "http://127.0.0.1:5000/",
                    },
                )
                result = io.BytesIO()
                with (
                    zipfile.ZipFile(io.BytesIO(original)) as source,
                    zipfile.ZipFile(result, "w") as target,
                ):
                    for entry in source.infolist():
                        data = source.read(entry)
                        if entry.filename == "worker-commit":
                            data = b"c" * 40
                        if entry.filename == "ci-runner-packages.json":
                            data = json.dumps(
                                {
                                    "win-x64": {
                                        "url": str(
                                            asset_server.make_url("/runner.zip")
                                        ),
                                        "sha256": hashlib.sha256(
                                            runner.getvalue()
                                        ).hexdigest(),
                                    }
                                }
                            ).encode()
                        target.writestr(entry, data)
                return web.Response(body=result.getvalue())

            server = TestServer(
                agent_app(store, identities, worker_zip),
                host="127.0.0.1",
                scheme="https",
            )
            await server.start_server(ssl=tls)
            self.addAsyncCleanup(server.close)
            bundle = worker_zip(None, config).body
            with zipfile.ZipFile(io.BytesIO(bundle)) as archive:
                archive.extractall(root / "extracted ZIP")
            (root / "OpenSpeleo/scheduler/stale-m1/bundles").mkdir(parents=True)
            for n in (1, 2):
                slot = root / "OpenSpeleo" / "scheduler" / host / "slots" / str(n)
                (slot / "bin").mkdir(parents=True)
                (slot / "bin/Runner.Listener.exe").touch()
                (slot / ".env").write_text(f"CI_RUNNER_ROOT={slot}\n")
            try:
                process = await asyncio.create_subprocess_exec(
                    "cmd.exe",
                    "/d",
                    "/c",
                    "start.cmd",
                    cwd=root / "extracted ZIP",
                    env={
                        **os.environ,
                        "LOCALAPPDATA": str(root),
                        "PATH": str(Path(sys.executable).parent)
                        + os.pathsep
                        + os.environ["PATH"],
                    },
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                output, _ = await asyncio.wait_for(
                    process.communicate((host + "\r\n\r\n").encode()), timeout=150
                )
                self.assertEqual(process.returncode, 0, output.decode(errors="replace"))
                self.assertIn(b"all 2 slots received a heartbeat", output)
                import winreg

                with winreg.OpenKey(
                    winreg.HKEY_LOCAL_MACHINE,
                    r"SYSTEM\CurrentControlSet\Control\FileSystem",
                    access=winreg.KEY_READ | winreg.KEY_WOW64_64KEY,
                ) as filesystem:
                    self.assertEqual(
                        winreg.QueryValueEx(filesystem, "LongPathsEnabled"),
                        (1, winreg.REG_DWORD),
                    )
                machines = store.snapshot()["machines"]
                self.assertGreater(machines[0].pop("last_seen"), 0)
                self.assertEqual(
                    machines,
                    [
                        {
                            "name": host,
                            "capacity": 2,
                            "workers": 2,
                            "commits": ["c" * 40],
                        }
                    ],
                )
                # Install a second, legacy service on this same PC. It has a valid
                # host certificate and startup task but no hardware binding or claim.
                alias = "old-" + host
                store.configure(alias, config["pool"], 1)
                old = root / "legacy"
                with zipfile.ZipFile(
                    io.BytesIO(
                        worker_zip(
                            alias, {**store.hosts[alias], "replacement": True}
                        ).body
                    )
                ) as archive:
                    archive.extractall(old)
                legacy = await asyncio.create_subprocess_exec(
                    sys.executable,
                    str(old / "install-scheduled-host.py"),
                    env={**os.environ, "LOCALAPPDATA": str(root)},
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                legacy_out, _ = await asyncio.wait_for(
                    legacy.communicate(), timeout=150
                )
                self.assertEqual(
                    legacy.returncode, 0, legacy_out.decode(errors="replace")
                )
                updater = root / "extracted ZIP/update-worker.py"
                # Keep the deployment CA beside the launcher while removing both
                # installed copies, as can happen after an interrupted replacement.
                for machine in (host, alias):
                    for ca in (
                        root / "OpenSpeleo/scheduler" / machine / "bundles"
                    ).glob("*/server-ca.pem"):
                        ca.unlink()
                updater.unlink()  # Exercise the standalone launcher bootstrap.
                for expected in (f"Updated {host}",):
                    upgrade = await asyncio.create_subprocess_exec(
                        "cmd.exe",
                        "/d",
                        "/c",
                        "start.cmd",
                        "update",
                        cwd=updater.parent,
                        env={
                            **os.environ,
                            "LOCALAPPDATA": str(root),
                            "PATH": str(Path(sys.executable).parent)
                            + os.pathsep
                            + os.environ["PATH"],
                        },
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    result, _ = await asyncio.wait_for(
                        upgrade.communicate(), timeout=180
                    )
                    self.assertEqual(
                        upgrade.returncode, 0, result.decode(errors="replace")
                    )
                    self.assertIn(expected.encode(), result)
                self.assertEqual(set(store.hosts), {host})
                self.assertFalse((root / "OpenSpeleo/scheduler" / alias).exists())
                retired = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "schtasks.exe",
                        "/Query",
                        "/TN",
                        f"org.openspeleo.scheduler.{alias}.1",
                    ],
                    capture_output=True,
                    check=False,
                )
                self.assertNotEqual(retired.returncode, 0)
                self.assertEqual(
                    updater.read_bytes(),
                    (
                        Path(__file__).resolve().parents[2] / "scripts/update-worker.py"
                    ).read_bytes(),
                )
                for n in (1, 2):
                    label = f"org.openspeleo.scheduler.{host}.{n}"
                    probe = await asyncio.to_thread(
                        subprocess.run,
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-Command",
                            (
                                f"$t = Get-ScheduledTask -TaskName '{label}'; "
                                "if ($t.Triggers.CimClass.CimClassName -ne 'MSFT_TaskBootTrigger') { exit 1 }; "
                                "if ($t.Principal.LogonType -ne 'S4U') { exit 2 }; "
                                f"$p = @(Get-CimInstance Win32_Process | Where-Object {{ $_.Name -eq 'python.exe' -and $_.CommandLine -like '*{host}*' -and $_.CommandLine -like '*--slot {n} *' }}); "
                                "if ($p.Count -ne 1 -or $p[0].SessionId -ne 0) { exit 3 }"
                            ),
                        ],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(probe.returncode, 0, probe.stderr)
                stopped = await asyncio.create_subprocess_exec(
                    "cmd.exe",
                    "/d",
                    "/c",
                    "start.cmd",
                    "shutdown",
                    cwd=updater.parent,
                    env={
                        **os.environ,
                        "LOCALAPPDATA": str(root),
                        "PATH": str(Path(sys.executable).parent)
                        + os.pathsep
                        + os.environ["PATH"],
                    },
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                )
                output, _ = await asyncio.wait_for(stopped.communicate(), timeout=90)
                self.assertEqual(stopped.returncode, 0, output.decode(errors="replace"))
                for n in (1, 2):
                    state = await asyncio.to_thread(
                        subprocess.check_output,
                        [
                            "powershell.exe",
                            "-NoProfile",
                            "-Command",
                            f"(Get-ScheduledTask -TaskName 'org.openspeleo.scheduler.{host}.{n}').State",
                        ],
                        text=True,
                    )
                    self.assertEqual(state.strip(), "Ready")

                # One slot task survived a failed replacement and one vanished.
                # Both the old registration and its crash backup must disappear.
                machine = root / "OpenSpeleo/scheduler" / host
                deep = (
                    machine
                    / "slots/1/current-job"
                    / ("a" * 100)
                    / ("b" * 100)
                    / "source.rs"
                )
                deep.parent.mkdir(parents=True)
                deep.touch()
                deep.chmod(0o444)
                (machine / "slots/1/.scheduler-lease").write_text("abandoned")
                await asyncio.to_thread(
                    subprocess.run,
                    [
                        "schtasks.exe",
                        "/Delete",
                        "/TN",
                        f"org.openspeleo.scheduler.{host}.1",
                        "/F",
                    ],
                    check=True,
                    capture_output=True,
                )
                backup = machine.with_name(f".replacing-{uuid4().hex}-{host}")
                backup.mkdir()
                (machine / "slots/1").rename(backup / "abandoned-slot")
                # Verify uninstall actually stops a running supervisor too.
                started = await asyncio.to_thread(
                    subprocess.run,
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        (
                            f"$t=Get-ScheduledTask -TaskName 'org.openspeleo.scheduler.{host}.2'; "
                            "$since=[datetime]::UtcNow; $t | Start-ScheduledTask; "
                            "$beat=Join-Path $t.Actions[0].WorkingDirectory '.scheduler-heartbeat'; "
                            "for ($i=0; $i -lt 30; $i++) { "
                            "if ((Get-Item -LiteralPath $beat -ErrorAction SilentlyContinue).LastWriteTimeUtc -gt $since) { exit 0 }; "
                            "Start-Sleep -Seconds 1 }; exit 1"
                        ),
                    ],
                    capture_output=True,
                )
                self.assertEqual(started.returncode, 0, started.stderr)
                profile = root / "isolated profile"
                (profile / ".ospl-jobs/abandoned").mkdir(parents=True)
                store.configure("unrelated", config["pool"], 1)
                for _ in range(2):
                    uninstall = await asyncio.create_subprocess_exec(
                        "cmd.exe",
                        "/d",
                        "/c",
                        "start.cmd",
                        "uninstall",
                        cwd=updater.parent,
                        env={
                            **os.environ,
                            "LOCALAPPDATA": str(root),
                            "USERPROFILE": str(profile),
                            "PATH": str(Path(sys.executable).parent)
                            + os.pathsep
                            + os.environ["PATH"],
                        },
                        stdout=subprocess.PIPE,
                        stderr=subprocess.STDOUT,
                    )
                    output, _ = await asyncio.wait_for(
                        uninstall.communicate(), timeout=120
                    )
                    self.assertEqual(
                        uninstall.returncode, 0, output.decode(errors="replace")
                    )
                    self.assertEqual(set(store.hosts), {"unrelated"})
                    self.assertFalse(machine.parent.exists())
                    self.assertFalse((profile / ".ospl-jobs").exists())
                    self.assertTrue((updater.parent / "enroll.pem").is_file())
            finally:
                if "alias" in locals():
                    for cmd in ("/End", "/Delete"):
                        await asyncio.to_thread(
                            subprocess.run,
                            [
                                "schtasks.exe",
                                cmd,
                                "/TN",
                                f"org.openspeleo.scheduler.{alias}.1",
                                *(["/F"] if cmd == "/Delete" else []),
                            ],
                            capture_output=True,
                            check=False,
                        )
                for n in (1, 2):
                    task = f"org.openspeleo.scheduler.{host}.{n}"
                    for cmd in (["/End", "/TN", task], ["/Delete", "/TN", task, "/F"]):
                        await asyncio.to_thread(
                            subprocess.run,
                            ["schtasks.exe", *cmd],
                            capture_output=True,
                            check=False,
                        )
                for n in (1, 2):
                    lock = (
                        root
                        / "OpenSpeleo"
                        / "scheduler"
                        / host
                        / "slots"
                        / str(n)
                        / ".scheduler.lock"
                    )
                    for attempt in range(50):
                        try:
                            lock.unlink(missing_ok=True)
                            break
                        except PermissionError:
                            if attempt == 49:
                                raise
                            await asyncio.sleep(0.2)
