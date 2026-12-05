"""Install a downloaded host bundle for the current runner account."""

import hashlib
import json
import os
import platform
import plistlib
import shutil
import subprocess
import sys
from pathlib import Path

SOURCE = Path(__file__).resolve().parent


def install():
    cfg = json.loads((SOURCE / "worker.json").read_text())
    windows = os.name == "nt"
    expected = "ospl-windows-x64" if windows else "ospl-macos-arm64"
    if cfg["pool"] != expected or platform.system() not in ("Darwin", "Windows"):
        raise SystemExit("Download the bundle for this machine's operating system.")
    if not windows:
        os.umask(0o077)
    base = (
        (
            Path(os.environ["LOCALAPPDATA"])
            if windows
            else Path.home() / "Library/Application Support"
        )
        / "OpenSpeleo"
        / "scheduler"
        / cfg["host"]
    )
    # Give each set of credentials its own location so issuing a new bundle
    # cannot partially overwrite a certificate/key pair used by another process.
    version = hashlib.sha256((SOURCE / "host.pem").read_bytes()).hexdigest()
    bundle = base / "bundles" / version
    bundle.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name in (
        "server-ca.pem",
        "host.pem",
        "host-key.pem",
        "run-scheduled-slot.py",
        "setup-ci-runner.py",
        "ci-runner-packages.json",
        "ci-runner-cleanup.py",
        "start.ps1" if windows else "start.sh",
    ):
        dest = bundle / name
        if not dest.exists():
            shutil.copyfile(SOURCE / name, dest)
            dest.chmod(0o600)

    scheduled_slots = []
    powershell = [
        "powershell.exe",
        "-NoProfile",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(bundle / "start.ps1"),
    ]
    for slot in range(1, cfg["slots"] + 1):
        root = base / "slots" / str(slot)
        listener = (
            root / "bin" / ("Runner.Listener.exe" if windows else "Runner.Listener")
        )
        if not listener.is_file() or not (root / ".env").is_file():
            subprocess.run(
                [
                    sys.executable,
                    str(bundle / "setup-ci-runner.py"),
                    "--root",
                    str(root),
                ],
                check=True,
                env={
                    **os.environ,
                    "CUSTOM_ACTIONS_RESULTS_URL": cfg["cache_url"],
                    "CI_RUNNER_SCCACHE_PORT": str(4400 + slot),
                },
            )
        args = [
            str(bundle / "run-scheduled-slot.py"),
            "--root",
            str(root),
            "--slot",
            str(slot),
            "--url",
            cfg["url"],
            "--cert",
            str(bundle / "host.pem"),
            "--ca",
            str(bundle / "server-ca.pem"),
            "--key",
            str(bundle / "host-key.pem"),
        ]
        label = f"org.openspeleo.scheduler.{cfg['host']}.{slot}"
        if windows:
            subprocess.run(
                [*powershell, "-RegisterSlot", label],
                env={
                    **os.environ,
                    "OSPL_SLOT_EXE": sys.base_prefix + "\\python.exe"
                    if sys.prefix != sys.base_prefix
                    else sys.executable,
                    "OSPL_SLOT_ROOT": str(root),
                    "OSPL_SLOT_ARGS": subprocess.list2cmdline(
                        ["-u", *args, "--log", str(root / "agent.log")]
                    ),
                },
                check=True,
            )
            scheduled_slots.append({"root": str(root), "label": label})
        else:
            folder = Path.home() / "Library/LaunchAgents"
            folder.mkdir(exist_ok=True, parents=True)
            path = folder / (label + ".plist")
            path.write_bytes(
                plistlib.dumps(
                    {
                        "Label": label,
                        "ProgramArguments": [sys.executable, *args],
                        "RunAtLoad": True,
                        "KeepAlive": True,
                        "ThrottleInterval": 15,
                        "StandardErrorPath": str(root / "agent.log"),
                        "StandardOutPath": str(root / "agent.log"),
                        "EnvironmentVariables": {"PATH": os.environ["PATH"]},
                    }
                )
            )
            domain = f"gui/{os.getuid()}"
            running = subprocess.run(
                ["launchctl", "print", domain + "/" + label],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            if running.returncode:
                subprocess.run(
                    ["launchctl", "bootstrap", domain, str(path)], check=True
                )
        print(
            f"Installed {cfg['host']} slot {slot} for the current account.", flush=True
        )

    if windows:
        print(
            f"Waiting for {len(scheduled_slots)} agents to connect to {cfg['url']} ...",
            flush=True,
        )
        subprocess.run(
            [*powershell, "-VerifySlots"],
            check=True,
            env={
                **os.environ,
                "OSPL_VERIFY_SLOTS": json.dumps(scheduled_slots),
                "OSPL_SCHEDULER_URL": cfg["url"],
            },
        )


if __name__ == "__main__":
    install()
