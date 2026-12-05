"""Upgrade installed OpenSpeleo worker services using their scheduler credentials."""

import argparse
import ctypes
import io
import json
import os
import platform
import plistlib
import re
import runpy
import shlex
import shutil
import ssl
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
import uuid
import zipfile
from contextlib import ExitStack, contextmanager
from pathlib import Path

PREFIX = "org.openspeleo.scheduler."
WINDOWS = os.name == "nt"


def installations():
    """Discover credentials and scheduler addresses from registered slot actions."""
    if WINDOWS:
        if not ctypes.windll.shell32.IsUserAnAdmin():
            raise SystemExit(
                "Open PowerShell as administrator under the runner account."
            )
        command = (
            "$ErrorActionPreference='Stop'; "
            "$tasks=@(Get-ScheduledTask | Where-Object { $_.TaskName -like 'org.openspeleo.scheduler.*' } | "
            "ForEach-Object { @{ name=$_.TaskName; args=$_.Actions[0].Arguments } }); "
            "ConvertTo-Json -InputObject $tasks -Compress"
        )
        raw = subprocess.check_output(
            ["powershell.exe", "-NoProfile", "-Command", command], text=True
        )
        tasks = [
            (r["name"], [v.strip('"') for v in shlex.split(r["args"], posix=False)])
            for r in json.loads(raw)
        ]
        folder = Path(os.environ["LOCALAPPDATA"])
    else:
        if platform.system() != "Darwin":
            raise SystemExit("Run this on the Windows or macOS worker.")
        tasks = []
        for path in (Path.home() / "Library/LaunchAgents").glob(PREFIX + "*.plist"):
            record = plistlib.loads(path.read_bytes())
            tasks.append((record["Label"], record["ProgramArguments"]))
        folder = Path.home() / "Library/Application Support"
    hosts = {}
    for label, args in sorted(tasks):
        match = re.fullmatch(re.escape(PREFIX) + r"([a-z0-9-]+)\.[0-9]+", label)
        if not match:
            continue
        host = match[1]
        base = folder / "OpenSpeleo/scheduler" / host
        cert, key, ca = (
            Path(args[args.index(flag) + 1]) for flag in ("--cert", "--key", "--ca")
        )
        if not cert.resolve().is_relative_to((base / "bundles").resolve()):
            continue
        if host not in hosts:
            url = args[args.index("--url") + 1]
            if not url.startswith("https://"):
                raise ValueError("Worker requires an HTTPS scheduler address")
            hosts[host] = (base, url.rstrip("/"), [], [])
        hosts[host][2].append((cert, key, ca))
        hosts[host][3].append(label)
    if not hosts:
        raise SystemExit("No installed workers found for this account.")
    return hosts


def publish(path, data):
    with tempfile.NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        temp = Path(stream.name)
        stream.write(data)
    try:
        temp.chmod(path.stat().st_mode if path.exists() else 0o600)
        os.replace(temp, path)
    finally:
        temp.unlink(missing_ok=True)


def stop_slots(labels):
    for label in labels:
        if WINDOWS:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"$ErrorActionPreference='Stop'; Stop-ScheduledTask -TaskName '{label}'",
                ],
                check=True,
            )
        else:
            target = f"gui/{os.getuid()}/{label}"
            if (
                subprocess.run(
                    ["launchctl", "print", target],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode
                == 0
            ):
                subprocess.run(["launchctl", "bootout", target], check=True)


@contextmanager
def service_update(labels):
    """Retain the installed service definitions until the new workers connect."""
    folder = Path.home() / "Library/LaunchAgents"
    definitions = {}
    running = set()
    for label in labels:
        if WINDOWS:
            if (
                subprocess.check_output(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"(Get-ScheduledTask -TaskName '{label}').State",
                    ],
                    text=True,
                ).strip()
                == "Running"
            ):
                running.add(label)
            definitions[label] = subprocess.check_output(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"[Console]::OutputEncoding=[Text.Encoding]::UTF8; Export-ScheduledTask -TaskName '{label}'",
                ]
            ).decode("utf-8-sig")
        else:
            if (
                subprocess.run(
                    ["launchctl", "print", f"gui/{os.getuid()}/{label}"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                ).returncode
                == 0
            ):
                running.add(label)
            definitions[label] = (folder / (label + ".plist")).read_bytes()
    try:
        stop_slots(running)
        for label in labels:
            if WINDOWS:
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"$ErrorActionPreference='Stop'; Unregister-ScheduledTask -TaskName '{label}' -Confirm:$false",
                    ],
                    check=True,
                )
            else:
                (folder / (label + ".plist")).unlink()
        yield
    except BaseException:
        for label, definition in definitions.items():
            if WINDOWS:
                subprocess.run(
                    [
                        "powershell.exe",
                        "-NoProfile",
                        "-Command",
                        f"$ErrorActionPreference='Stop'; Register-ScheduledTask -TaskName '{label}' -Xml $env:OSPL_RESTORE_TASK -Force | Out-Null"
                        + (
                            f"; Start-ScheduledTask -TaskName '{label}'"
                            if label in running
                            else ""
                        ),
                    ],
                    env={**os.environ, "OSPL_RESTORE_TASK": definition},
                    check=True,
                )
            else:
                stop_slots([label])
                path = folder / (label + ".plist")
                publish(path, definition)
                if label not in running:
                    continue
                subprocess.run(
                    ["launchctl", "bootstrap", f"gui/{os.getuid()}", str(path)],
                    check=True,
                )
        raise


def worker_tls(base, credentials, launcher_dir):
    """Load a host keypair and the NAS trust anchor before replacing any services."""
    candidates = list(credentials)
    for cert in sorted(
        (base / "bundles").glob("*/host.pem"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    ):
        candidates.append(
            (cert, cert.with_name("host-key.pem"), cert.with_name("server-ca.pem"))
        )
    # A platform ZIP contains the deployment CA even when it has no named host key.
    authorities = list(dict.fromkeys(ca for _, _, ca in candidates))
    authorities.append(launcher_dir / "server-ca.pem")
    for cert, key, ca in candidates:
        if not cert.is_file() or not key.is_file():
            continue
        authority = next((p for p in (ca, *authorities) if p.is_file()), None)
        if authority:
            tls = ssl.create_default_context(cafile=str(authority))
            tls.load_cert_chain(cert, key)
            return tls
    searched = ", ".join(map(str, authorities))
    raise SystemExit(
        f"{base.name}: could not find a complete installed host.pem/host-key.pem pair and server-ca.pem. Checked {base / 'bundles'} and the CA paths: {searched}"
    )


def connection(values, owner):
    base, url, credentials, _ = values
    tls = worker_tls(base, credentials, Path(__file__).resolve().parent)

    def contact(method, payload=None):
        req = urllib.request.Request(
            url + "/v1/hosts/update",
            method=method,
            data=json.dumps(payload).encode() if payload else None,
            headers={
                "X-Update-ID": owner,
                "X-Worker-Replace": "1",
                "Content-Type": "application/json",
            },
        )
        with urllib.request.urlopen(req, context=tls, timeout=30) as response:
            return response.read()

    return contact


def canonical_host(hosts):
    if len(hosts) == 1:
        return next(iter(hosts))
    claimed = [
        name
        for name, (base, _, _, _) in hosts.items()
        if (base / "enrollment-claim").is_file()
    ]
    if len(claimed) == 1:
        return claimed[0]
    custom = [
        name
        for name in claimed or hosts
        if name not in {"mac-1", "mac-2", "windows-1", "windows-2"}
    ]
    if len(custom) == 1:
        return custom[0]
    choices = ", ".join(sorted(hosts))
    if sys.stdin.isatty():
        choice = input(
            f"Multiple machine registrations exist. Which name should remain ({choices})? "
        ).strip()
        if choice in hosts:
            return choice
    raise SystemExit(
        f"Cannot identify the machine to keep among {choices}. Run update interactively."
    )


def update(hosts):
    host = canonical_host(hosts)
    base, url, _, labels = hosts[host]
    if any(v[1] != url or v[0].parent != base.parent for v in hosts.values()):
        raise SystemExit(
            "The installations belong to different schedulers or accounts."
        )
    owner = uuid.uuid4().hex
    with ExitStack() as drains:
        for name, values in hosts.items():
            # Preserve the TLS context across local directory replacement.
            contact = connection(values, owner)
            data = contact("POST")
            drains.callback(contact, "DELETE")
            if name == host:
                payload = data
                primary = contact
        with (
            zipfile.ZipFile(io.BytesIO(payload)) as archive,
            tempfile.TemporaryDirectory() as temp,
        ):
            config = json.loads(archive.read("worker.json"))
            if config["host"] != host or config["url"].rstrip("/") != url:
                raise ValueError("Update bundle does not match the installed worker")
            names = sorted(archive.namelist())
            if any(Path(n).name != n or n in (".", "..") for n in names):
                raise ValueError("Unexpected path in worker bundle")
            script = Path(__file__).resolve()
            newest = archive.read("update-worker.py")
            if script.read_bytes() != newest:
                publish(script, newest)
            if launcher := os.environ.get("OSPL_UPDATE_LAUNCHER"):
                path = Path(launcher).resolve()
                expected = "start.cmd" if WINDOWS else "start.sh"
                if path != script.with_name(expected):
                    raise ValueError("Unexpected update launcher path")
                latest_launcher = archive.read(expected)
                if path.read_bytes() != latest_launcher:
                    publish(path, latest_launcher)
            archive.extractall(temp)
            machine = runpy.run_path(str(Path(temp) / "worker-machine.py"))[
                "machine_id"
            ]()
            if any(
                any((v[0] / "slots").glob("*/.scheduler-lease")) for v in hosts.values()
            ):
                raise RuntimeError("A worker still owns a local job.")
            all_labels = [label for values in hosts.values() for label in values[3]]
            with service_update(all_labels), ExitStack() as restore:
                started = time.time()
                old_dirs = []
                for name, (directory, _, _, _) in hosts.items():
                    old = directory.with_name(".replacing-" + owner + "-" + name)
                    directory.rename(old)
                    old_dirs.append(old)
                    restore.callback(restore_directory, directory, old)
                    if name == host:
                        directory.mkdir(mode=0o700)
                        claim = old / "enrollment-claim"
                        if claim.exists():
                            shutil.copy2(claim, directory / claim.name)
                restore.callback(stop_replacements, labels)
                subprocess.run(
                    [sys.executable, str(Path(temp) / "install-scheduled-host.py")],
                    check=True,
                    timeout=300,
                )
                if not WINDOWS:
                    beats = [
                        base / "slots" / str(n) / ".scheduler-heartbeat"
                        for n in range(1, config["slots"] + 1)
                    ]
                    for attempt in range(60):
                        if all(
                            p.exists() and p.stat().st_mtime >= started for p in beats
                        ):
                            break
                        time.sleep(1)
                    else:
                        raise RuntimeError(
                            "Updated workers did not connect to the scheduler."
                        )
                primary("PATCH", {"machine": machine, "hosts": list(hosts)})
                restore.pop_all()
            for old in old_dirs:
                shutil.rmtree(old)
            print(f"Updated {host} ({config['slots']} slots).")


def stop_replacements(labels):
    if WINDOWS:
        for label in labels:
            subprocess.run(
                [
                    "powershell.exe",
                    "-NoProfile",
                    "-Command",
                    f"$t=Get-ScheduledTask -TaskName '{label}' -ErrorAction SilentlyContinue; if ($t) {{ $t | Stop-ScheduledTask; $t | Unregister-ScheduledTask -Confirm:$false }}",
                ],
                check=True,
            )
    else:
        stop_slots(labels)


def restore_directory(directory, old):
    if directory.exists():
        shutil.rmtree(directory)
    old.rename(directory)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.parse_args()
    try:
        update(installations())
    except urllib.error.HTTPError as exc:
        raise SystemExit(
            f"Scheduler returned {exc.code}: {exc.read().decode()}"
        ) from None


if __name__ == "__main__":
    main()
