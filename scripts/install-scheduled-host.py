"""Install a downloaded host bundle for the current runner account."""

import argparse
import hashlib
import json
import os
import platform
import plistlib
import re
import runpy
import secrets
import shutil
import ssl
import subprocess
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

SOURCE = Path(__file__).resolve().parent


def prompt_machine():
    while True:
        name = input("Machine name: ").strip().lower()
        if re.fullmatch(
            r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", name
        ) and not re.fullmatch(r"con|prn|aux|nul|com[1-9]|lpt[1-9]", name):
            break
        print("Enter a unique machine name using letters, numbers and hyphens.")
    while True:
        count = input("Number of processes [2]: ").strip() or "2"
        if re.fullmatch(r"[0-9]{1,2}", count) and 1 <= int(count) <= 64:
            return name, int(count)
        print("Enter a number from 1 to 64.")


def replacement_backups(base):
    """Find completed rename operations for exactly this machine."""
    pattern = re.compile(r"\.replacing-[a-f0-9]{32}-" + re.escape(base.name))
    return sorted(
        (
            p
            for p in base.parent.glob(".replacing-*")
            if pattern.fullmatch(p.name) and p.is_dir() and p.resolve() == p
        ),
        key=lambda p: (p.stat().st_mtime_ns, p.name),
        reverse=True,
    )


def stage_recovery(base, processes, force):
    """Keep the previous enrollment and files available until the new slots connect."""
    if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", base.name):
        raise SystemExit(f"Invalid machine name: {base.name}")
    if base.resolve() != base:
        raise SystemExit(f"Refusing redirected worker directory: {base}")
    backups = replacement_backups(base)
    paths = [base, *backups]
    # Without tasks, there is no reliable process tree to stop. Never replace
    # files beneath a surviving supervisor or disposable job listener.
    roots = [
        os.path.normcase(str(p) + os.sep) for p in (*paths, Path.home() / ".ospl-jobs")
    ]
    for pid, (_, _, command) in processes.items():
        if pid == os.getpid():
            continue
        cmd = os.path.normcase(command)
        if any(root in cmd for root in roots) or re.search(
            r'(?:^|[\\/ ])(?:update-worker|install-scheduled-host)\.py(?:[" ]|$)', cmd
        ):
            raise SystemExit(
                f"Worker process {pid} is still running. Wait for it to exit before cleanup."
            )
    if not force and any(
        marker for p in paths for marker in p.glob("slots/*/.scheduler-lease")
    ):
        raise SystemExit(
            "A local job lease remains. Confirm the job has ended and run cleanup --force."
        )
    if base.exists():
        backup = base.with_name(f".replacing-{uuid.uuid4().hex}-{base.name}")
        base.rename(backup)
        backups.insert(0, backup)
    return backups


def enroll(cfg, base, backups=()):
    base.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = base / "enrollment-claim"
    try:
        with path.open("x") as stream:
            for backup in backups:
                saved = backup / "enrollment-claim"
                if saved.is_file() and saved.resolve() == saved:
                    claim = saved.read_text().strip()
                    if re.fullmatch(r"[0-9a-f]{64}", claim):
                        stream.write(claim)
                        break
            else:
                stream.write(secrets.token_hex(32))
    except FileExistsError:
        pass
    tls = ssl.create_default_context(cafile=str(SOURCE / "server-ca.pem"))
    role = "enroll" if (SOURCE / "enroll.pem").exists() else "host"
    tls.load_cert_chain(SOURCE / f"{role}.pem", SOURCE / f"{role}-key.pem")
    body = {k: cfg[k] for k in ("host", "pool", "slots")}
    body["claim"] = path.read_text()
    body["machine"] = runpy.run_path(str(SOURCE / "worker-machine.py"))["machine_id"]()
    request = urllib.request.Request(
        cfg["url"] + "/v1/hosts/enroll",
        data=json.dumps(body).encode(),
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(request, context=tls, timeout=30) as response:
            credentials = json.load(response)
    except urllib.error.HTTPError as exc:
        if exc.code == 409:
            # An earlier personalized ZIP installed a host identity before claims existed.
            for previous in sorted(
                (
                    cert
                    for directory in (base, *backups)
                    for cert in (directory / "bundles").glob("*/host.pem")
                ),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            ):
                if (
                    not (previous.parent / "server-ca.pem").is_file()
                    or not (previous.parent / "host-key.pem").is_file()
                ):
                    continue
                if (previous.parent / "server-ca.pem").read_bytes() == (
                    SOURCE / "server-ca.pem"
                ).read_bytes():
                    tls.load_cert_chain(previous, previous.parent / "host-key.pem")
                    try:
                        with urllib.request.urlopen(
                            request, context=tls, timeout=30
                        ) as response:
                            credentials = json.load(response)
                        break
                    except urllib.error.URLError:
                        continue
            else:
                raise SystemExit(exc.read().decode()) from None
        else:
            raise SystemExit(
                f"Enrollment failed ({exc.code}): {exc.read().decode()}"
            ) from None
    return credentials["cert"].encode(), credentials["key"].encode()


def registered_names(windows):
    if windows:
        labels = subprocess.check_output(
            [
                "powershell.exe",
                "-NoProfile",
                "-Command",
                "$ErrorActionPreference='Stop'; Get-ScheduledTask | Select-Object -ExpandProperty TaskName",
            ],
            text=True,
        ).splitlines()
    else:
        labels = [
            p.stem
            for p in (Path.home() / "Library/LaunchAgents").glob(
                "org.openspeleo.scheduler.*.plist"
            )
        ]
        labels.extend(
            row.split()[-1]
            for row in subprocess.check_output(
                ["launchctl", "list"], text=True
            ).splitlines()
            if row.split()
        )
    return sorted(
        {
            m[1]
            for label in labels
            if (
                m := re.fullmatch(
                    r"org\.openspeleo\.scheduler\.([a-z0-9-]+)\.\d+", label.strip()
                )
            )
        }
    )


def install(*, cleanup=False, force=False):
    cfg = json.loads((SOURCE / "worker.json").read_text())
    windows = os.name == "nt"
    expected = "ospl-windows-x64" if windows else "ospl-macos-arm64"
    if cfg["pool"] != expected or platform.system() not in ("Darwin", "Windows"):
        raise SystemExit("Download the bundle for this machine's operating system.")
    if windows:
        import ctypes
        import winreg

        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise SystemExit(
                "Right-click start.cmd and select Run as administrator to register workers at Windows startup."
            )
        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE,
            r"SYSTEM\CurrentControlSet\Control\FileSystem",
            access=winreg.KEY_SET_VALUE | winreg.KEY_WOW64_64KEY,
        ) as filesystem:
            winreg.SetValueEx(filesystem, "LongPathsEnabled", 0, winreg.REG_DWORD, 1)
    else:
        os.umask(0o077)
    if cleanup:
        if not windows:
            raise SystemExit("This cleanup command requires Windows.")
        updater = runpy.run_path(str(SOURCE / "update-worker.py"))
        if registered_names(windows):
            hosts = updater["installations"]()
            old = [
                p for base, _, _, _ in hosts.values() for p in replacement_backups(base)
            ]
            updater["update"](hosts, force=force)
            remove = runpy.run_path(str(SOURCE / "run-scheduled-slot.py"))[
                "remove_job_tree"
            ]
            for backup in old:
                remove(backup)
            return
        if cfg.get("replacement") or cfg.get("upgrade_client"):
            raise SystemExit(
                "Use the extracted Windows Runner enrollment ZIP to restore missing tasks."
            )
    starter = "host" not in cfg
    if starter:
        cfg["host"], cfg["slots"] = prompt_machine()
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
    if not cfg.get("replacement") and not cfg.get("upgrade_client"):
        registered = registered_names(windows)
        if registered:
            raise SystemExit(
                f"This computer has registered worker services for {', '.join(registered)}. Run the launcher with update."
            )
    if cfg.get("upgrade_client"):
        raise SystemExit(
            "The updater itself has been upgraded. Run the same update command again to replace the machine registration."
        )
    backups = []
    if cleanup:
        backups = stage_recovery(base, updater["process_snapshot"](), force)
        print(
            f"Rebuilding {base.name} with {len(backups)} saved installation(s).",
            flush=True,
        )
    # Give each set of credentials its own location so issuing a new bundle
    # cannot partially overwrite a certificate/key pair used by another process.
    cert, key = (
        enroll(cfg, base, backups)
        if not cfg.get("replacement")
        else (
            (SOURCE / "host.pem").read_bytes(),
            (SOURCE / "host-key.pem").read_bytes(),
        )
    )
    version = hashlib.sha256(cert).hexdigest()
    bundle = base / "bundles" / version
    bundle.mkdir(mode=0o700, parents=True, exist_ok=True)
    for name, data in (("host.pem", cert), ("host-key.pem", key)):
        dest = bundle / name
        if not dest.exists():
            dest.write_bytes(data)
            dest.chmod(0o600)
    for name in (
        "server-ca.pem",
        "worker-commit",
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

    if backups:
        remove = runpy.run_path(str(SOURCE / "run-scheduled-slot.py"))[
            "remove_job_tree"
        ]
        for backup in backups:
            remove(backup)
        print(
            f"Removed {len(backups)} saved installation(s) for {base.name}.", flush=True
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cleanup", action="store_true")
    parser.add_argument("--force", action="store_true")
    args = parser.parse_args()
    install(cleanup=args.cleanup, force=args.force)
